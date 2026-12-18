"""Compose and run the analysis agent with table-backed runtime configuration."""

import asyncio
import json
import logging
import math
import os
import sys
from logging.config import dictConfig
from typing import Any, Optional
from urllib.error import URLError
from urllib.request import urlopen

import boto3
from langchain_mcp_adapters.client import MultiServerMCPClient
from langfuse import Langfuse
from langfuse.langchain import CallbackHandler

from code_analysis import prompts as prompt_registry
from code_analysis.application.analyse_code_use_case import (
    AnalyseCodeUseCase,
    exit_code_for_task,
)
from code_analysis.application.scan_failure import ScanFailure
from code_analysis.domain.entities.task_entity import TaskSource
from code_analysis.domain.entities.task_failure import TaskFailure
from code_analysis.domain.notification_service import NotificationService
from code_analysis.domain.ports.ia_agent import AsyncAgentToolsFactory
from code_analysis.infra.adapters.cli_snapshot import CliSnapshotRepository
from code_analysis.infra.adapters.dynamo_task_repository import DynamoTaskRepository
from code_analysis.infra.adapters.lambda_bitbucket_repository import (
    LambdaBitbucketRepository,
)
from code_analysis.infra.adapters.lambda_github_repository import (
    LambdaGitHubRepository,
)
from code_analysis.infra.adapters.lambda_report_repository import (
    LambdaReportRepository,
)
from code_analysis.infra.adapters.langchain_agent_adapter import (
    AsyncMCPToolsFactory,
    LangchainAgentModelFactory,
)
from code_analysis.infra.adapters.langgraph.nodes.base_expert_node import (
    ExpertRuntimeConfig,
)
from code_analysis.infra.adapters.langgraph.nodes.cli_retrieval_node import (
    CliRetrievalNode,
)
from code_analysis.infra.adapters.langgraph.nodes.rag_retrieval_node import (
    RagRetrievalNode,
)
from code_analysis.infra.adapters.langgraph_agent import LangGraphAgent
from code_analysis.infra.adapters.s3_rag_index_status_adapter import (
    create_s3_rag_index_status_adapter,
)
from code_analysis.infra.adapters.s3_sqlite_rag_context_adapter import (
    S3SqliteRagContextAdapter,
)
from logging_config import config
from rag_indexer_trigger.rag_indexer_batch_trigger import (
    create_rag_indexer_batch_trigger,
)
from shared.infra.adapters.aws_configuration_adapter import AwsConfigurationAdapter
from shared.infra.adapters.aws_secrets_adapter import AwsSecretsAdapter
from shared.infra.services.encryption_service import EncryptionService

dictConfig(config)

LOGGER = logging.getLogger(__name__)

# Preserve the historical ten-minute budget for configurations predating this key.
DEFAULT_RAG_INDEXING_TIMEOUT_SECONDS = 600.0


def _load_container_metadata() -> dict[str, Any]:
    """Load ECS container metadata when running under AWS Batch/ECS."""
    metadata_uri = os.getenv("ECS_CONTAINER_METADATA_URI_V4")
    if not metadata_uri:
        return {}

    try:
        with urlopen(metadata_uri, timeout=2) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, URLError, json.JSONDecodeError) as exc:
        LOGGER.warning("Unable to load ECS container metadata: %s", exc)
        return {}


def log_runtime_identity(task_id: str | None) -> None:
    """Log enough runtime data to confirm which container image is running."""
    metadata = _load_container_metadata()
    LOGGER.info(
        "Agent runtime identity: task_id=%s batch_job_id=%s "
        "batch_attempt=%s image=%s image_id=%s docker_id=%s "
        "git_sha=%s image_digest=%s",
        task_id,
        os.getenv("AWS_BATCH_JOB_ID"),
        os.getenv("AWS_BATCH_JOB_ATTEMPT"),
        metadata.get("Image"),
        metadata.get("ImageID"),
        metadata.get("DockerId"),
        os.getenv("TITVO_AGENT_GIT_SHA"),
        os.getenv("TITVO_AGENT_IMAGE_DIGEST"),
    )


def read_rag_indexing_timeout_seconds(configuration_provider: Any) -> float:
    """Read the RAG wait budget for Git and CLI scans; default absent/blank values."""
    key = "rag_indexing_timeout_seconds"
    raw = configuration_provider.get_value(key)
    if raw is None or not str(raw).strip():
        LOGGER.info(
            "Using %s=%gs (default: configuration absent or blank)",
            key,
            DEFAULT_RAG_INDEXING_TIMEOUT_SECONDS,
        )
        return DEFAULT_RAG_INDEXING_TIMEOUT_SECONDS
    try:
        value = float(str(raw).strip())
    except ValueError:
        raise ValueError(
            f"{key} must be configured as finite positive seconds"
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{key} must be configured as finite positive seconds")
    LOGGER.info("Using %s=%gs from configuration table", key, value)
    return value


def create_boto3_client(service_name: str) -> Any:
    aws_endpoint = os.getenv("AWS_ENDPOINT")
    if aws_endpoint is not None:
        return boto3.client(service_name, endpoint_url=aws_endpoint)
    return boto3.client(service_name)


class NoToolsFactory(AsyncAgentToolsFactory):
    """CLI snapshots do not require an MCP network connection."""

    async def create_tools(self):
        """Return no external tools for uploaded snapshots."""
        return []


async def create_langgraph_agent(
    ai_provider: str,
    ai_model: str,
    ai_api_key: str,
    mcp_server_url: str,
    langfuse_handler: Optional[CallbackHandler],
    langfuse_metadata: Optional[dict[str, Any]],
    rag_node: Optional[RagRetrievalNode] = None,
    ai_base_url: Optional[str] = None,
    retrieval_node: Optional[CliRetrievalNode] = None,
):
    """Create LangGraph agent with expert nodes."""
    LOGGER.info("Using LANGGRAPH agent mode (LangGraphAgent with expert nodes)")

    # Load prompts from registry (embedded in code). Expert system messages are
    # composed inside the LangGraph nodes (common preamble + domain prompt).
    content_template = prompt_registry.get_content_template()

    model_factory = LangchainAgentModelFactory(
        ai_provider=ai_provider,
        ai_model=ai_model,
        ai_api_key=ai_api_key,
        ai_base_url=ai_base_url,
    )
    if retrieval_node is not None:
        tools_factory = NoToolsFactory()
    else:
        tools_factory = AsyncMCPToolsFactory(
            mcp_client=MultiServerMCPClient(
                {
                    "titvo-mcp-server": {
                        "transport": "streamable_http",
                        "url": mcp_server_url,
                    }
                }
            ),
        )
    expert_config = ExpertRuntimeConfig.from_env()
    LOGGER.info("Expert runtime config: %s", expert_config.to_dict())
    agent = LangGraphAgent(
        model_factory=model_factory,
        tools_factory=tools_factory,
        langfuse_callback_handler=langfuse_handler,
        langfuse_metadata=langfuse_metadata,
        rag_node=rag_node,
        expert_config=expert_config,
        retrieval_node=retrieval_node,
        usage_provider=ai_provider,
        usage_model=ai_model,
        usage_base_url=ai_base_url,
    )
    return agent, content_template


async def main() -> int:
    task_id = os.getenv("TITVO_SCAN_TASK_ID")
    with ScanFailure(task_id, TaskFailure.BOOTSTRAP_FAILED) as failure:
        log_runtime_identity(task_id)
        LOGGER.debug("Starting the application with task id %s", task_id)
        if not task_id:
            raise ValueError("TITVO_SCAN_TASK_ID is not set")
        task_table_name = os.getenv("TITVO_DYNAMO_TASK_TABLE_NAME")
        if not task_table_name:
            raise ValueError("TITVO_DYNAMO_TASK_TABLE_NAME is not set")
        task_repository = DynamoTaskRepository(
            dynamo_client=create_boto3_client("dynamodb"),
            table_name=task_table_name,
        )
        failure.repository = task_repository
        failure.code = TaskFailure.TASK_READ_FAILED
        task = task_repository.get_task(task_id)
        if task.status.is_terminal and not task.is_retryable_failure:
            LOGGER.info("Task %s already terminal: %s", task_id, task.status.value)
            return exit_code_for_task(task)
        failure.code = TaskFailure.CONFIGURATION_FAILED
        use_case = await _build_use_case(task_id, task_repository, task.source)

    task = await use_case.execute(task_id)
    exit_code = exit_code_for_task(task)
    if exit_code:
        LOGGER.error(
            "Task %s ended with status %s: %s. Exiting with code %d",
            task_id,
            task.status.value,
            task.result["error"] if task.has_scan_diagnostic else None,
            exit_code,
        )
    return exit_code


async def _build_use_case(
    task_id: str, task_repository: DynamoTaskRepository, source: TaskSource
) -> AnalyseCodeUseCase:
    config_table_name = os.getenv("TITVO_DYNAMO_CONFIGURATION_TABLE_NAME")
    LOGGER.debug("Config table name %s", config_table_name)
    if config_table_name is None:
        raise ValueError("TITVO_DYNAMO_CONFIGURATION_TABLE_NAME is not set")
    encryption_key_name = os.getenv("TITVO_ENCRYPTION_KEY_NAME")
    LOGGER.debug("Encryption key name %s", encryption_key_name)
    bitbucket_repository_function_name = os.getenv(
        "TITVO_BITBUCKET_CODE_INSIGHTS_FUNCTION_NAME"
    )
    LOGGER.debug(
        "Bitbucket repository function name %s", bitbucket_repository_function_name
    )
    if bitbucket_repository_function_name is None:
        raise ValueError("TITVO_BITBUCKET_CODE_INSIGHTS_FUNCTION_NAME is not set")
    github_repository_function_name = os.getenv("TITVO_GITHUB_ISSUE_FUNCTION_NAME")
    LOGGER.debug("Github repository function name %s", github_repository_function_name)
    if github_repository_function_name is None:
        raise ValueError("TITVO_GITHUB_ISSUE_FUNCTION_NAME is not set")
    report_repository_function_name = os.getenv("TITVO_REPORT_FUNCTION_NAME")
    LOGGER.debug("Report repository function name %s", report_repository_function_name)
    if report_repository_function_name is None:
        raise ValueError("TITVO_REPORT_FUNCTION_NAME is not set")
    if encryption_key_name is None:
        raise ValueError("TITVO_ENCRYPTION_KEY_NAME is not set")
    LOGGER.debug("Creating configuration provider")
    configuration_provider = AwsConfigurationAdapter(
        dynamodb_client=create_boto3_client("dynamodb"),
        table_name=config_table_name,
        encryption_service=EncryptionService(
            secrets_provider=AwsSecretsAdapter(
                client=create_boto3_client("secretsmanager"),
                key_name=encryption_key_name,
            ),
        ),
    )
    cli_source = source == TaskSource.CLI
    rag_indexing_timeout_seconds = read_rag_indexing_timeout_seconds(
        configuration_provider
    )
    mcp_server_url = configuration_provider.get_value("mcp_server_url")
    LOGGER.debug("MCP server url %s", mcp_server_url)
    if mcp_server_url is None and not cli_source:
        raise ValueError("mcp_server_url is not set")
    # Note: scan_system_prompt and content_template now loaded from embedded code
    # No longer read from DynamoDB
    ai_provider = configuration_provider.get_value("ai_provider")
    LOGGER.debug("AI provider %s", ai_provider)
    if ai_provider is None:
        raise ValueError("ai_provider is not set")
    ai_model = configuration_provider.get_value("ai_model")
    LOGGER.debug("AI model %s", ai_model)
    if ai_model is None:
        raise ValueError("ai_model is not set")
    ai_api_key = configuration_provider.get_secret("ai_api_key")
    if ai_api_key is None:
        raise ValueError("ai_api_key is not set")
    ai_base_url = configuration_provider.get_value("ai_base_url")
    LOGGER.debug("AI base url %s", ai_base_url)
    retrieval_node = None
    if cli_source:
        cli_bucket = os.getenv(
            "TITVO_DYNAMO_CLI_FILES_BUCKET_NAME"
        ) or configuration_provider.get_value("cli_files_bucket_name")
        cli_table = os.getenv("TITVO_DYNAMO_CLI_FILES_TABLE_NAME")
        if not cli_bucket or not cli_table:
            raise ValueError("CLI files bucket and table must be configured")
        retrieval_node = CliRetrievalNode(
            CliSnapshotRepository(
                create_boto3_client("s3"),
                create_boto3_client("dynamodb"),
                cli_bucket,
                cli_table,
            )
        )

    # Setup Langfuse
    langfuse_public_key = configuration_provider.get_secret("langfuse_public_key")
    langfuse_secret_key = configuration_provider.get_secret("langfuse_secret_key")
    langfuse_host = configuration_provider.get_value("langfuse_host")
    langfuse_callback_handler: Optional[CallbackHandler] = None
    langfuse_metadata: Optional[dict[str, Any]] = None
    if (
        langfuse_public_key is not None
        and langfuse_secret_key is not None
        and langfuse_host is not None
    ):
        Langfuse(
            public_key=langfuse_public_key,
            secret_key=langfuse_secret_key,
            host=langfuse_host,
        )
        langfuse_callback_handler = CallbackHandler()
        langfuse_metadata = {
            "langfuse_session_id": task_id,
        }

    # RAG context enrichment setup
    rag_indexer_bucket = os.getenv("TITVO_RAG_INDEXER_BUCKET")
    embedding_provider = configuration_provider.get_value("embedding_provider")
    embedding_model = configuration_provider.get_value("embedding_model")
    embedding_api_key = configuration_provider.get_secret("embedding_api_key")
    # Same key the rag-indexer reads, so agent queries hit the endpoint that
    # built the index (e.g. an OpenAI-compatible provider instead of OpenAI).
    embedding_base_url = configuration_provider.get_value("embedding_base_url")
    rag_node: Optional[RagRetrievalNode] = None
    if (
        rag_indexer_bucket
        and embedding_provider
        and embedding_model
        and embedding_api_key
    ):
        rag_context_adapter = S3SqliteRagContextAdapter(
            s3_client=create_boto3_client("s3"),
            bucket_name=rag_indexer_bucket,
            embedding_provider=embedding_provider,
            embedding_model=embedding_model,
            embedding_api_key=embedding_api_key,
            embedding_base_url=embedding_base_url,
        )
        rag_node = RagRetrievalNode(rag_context_adapter)
        LOGGER.info(
            "RAG context enrichment enabled (bucket=%s, layout=%s, "
            "embedding_base_url=%s)",
            rag_indexer_bucket,
            "cli/latest" if cli_source else "branches",
            embedding_base_url or "default",
        )
    else:
        LOGGER.warning(
            "RAG context enrichment disabled: missing bucket (%s) or embedding config",
            rag_indexer_bucket,
        )

    agent, content_template = await create_langgraph_agent(
        ai_provider=ai_provider,
        ai_model=ai_model,
        ai_api_key=ai_api_key,
        mcp_server_url=mcp_server_url,
        langfuse_handler=langfuse_callback_handler,
        langfuse_metadata=langfuse_metadata,
        rag_node=rag_node,
        ai_base_url=ai_base_url,
        retrieval_node=retrieval_node,
    )

    notification_service = NotificationService(
        bitbucket_repository=LambdaBitbucketRepository(
            function_name=bitbucket_repository_function_name,
        ),
        github_repository=LambdaGitHubRepository(
            function_name=github_repository_function_name,
        ),
        report_repository=LambdaReportRepository(
            function_name=report_repository_function_name,
        ),
    )

    rag_index_status = create_s3_rag_index_status_adapter()
    rag_indexer_trigger = create_rag_indexer_batch_trigger()

    return AnalyseCodeUseCase(
        task_repository=task_repository,
        agent=agent,
        content_template=content_template,
        notification_service=notification_service,
        rag_index_status=rag_index_status,
        rag_indexer_trigger=rag_indexer_trigger,
        rag_indexing_timeout_seconds=rag_indexing_timeout_seconds,
    )


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

"""Scan triage through the agent application and an isolated DynamoDB client."""

import json
import logging
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from dynamodb_json import json_util as dynamo_json

import main as entrypoint
from code_analysis.application.analyse_code_use_case import (
    AnalyseCodeUseCase,
    exit_code_for_task,
)
from code_analysis.domain.ports.ia_agent import AgentResponse
from code_analysis.infra.adapters.dynamo_task_repository import DynamoTaskRepository
from code_analysis.infra.adapters.langgraph.nodes.merge_findings_node import (
    MergeFindingsNode,
)

RAW_ERROR = "private-job-123 https://internal.example/path secret-token"


def row(status="IN_PROGRESS", result=None):
    return {
        "scan_id": "scan-1",
        "status": status,
        "source": "github",
        "branch": "main",
        "args": {"github_repo_name": "team/repo", "github_commit_sha": "abc"},
        "scaned_files": 7,
        "job_id": "private-agent-job",
        "created_at": "2026-01-01T00:00:00",
        "updated_at": "2026-01-01T00:00:00",
        "scan_result": {} if result is None else result,
    }


class IsolatedDynamo:
    """Apply this adapter's small update-expression subset, without an AWS call."""

    def __init__(self, item):
        self.item = deepcopy(item)
        self.reads = []
        self.writes = []
        self.write_error = None

    def get_item(self, **request):
        self.reads.append(request)
        if self.item is None:
            return {}
        return {"Item": json.loads(dynamo_json.dumps(self.item))}

    def update_item(self, **request):
        self.writes.append(request)
        if self.write_error is not None:
            raise self.write_error
        condition = request.get("ConditionExpression")
        if condition:
            names = request["ExpressionAttributeNames"]
            values = request["ExpressionAttributeValues"]
            assert names["#status"] == "status"
            status = self.item and self.item.get("status")
            if condition == (
                "attribute_exists(#scan_id) AND #status IN (:pending, :in_progress)"
            ):
                assert names["#scan_id"] == "scan_id"
                assert values[":pending"] == {"S": "PENDING"}
                assert values[":in_progress"] == {"S": "IN_PROGRESS"}
                allowed = status in ("PENDING", "IN_PROGRESS")
            else:
                assert condition == (
                    "#status IN (:retry_failed, :status) "
                    "AND #scan_result = :scan_result"
                )
                assert names["#scan_result"] == "scan_result"
                assert values[":retry_failed"] == {"S": "FAILED"}
                assert values[":status"] == {"S": "IN_PROGRESS"}
                allowed = status in ("FAILED", "IN_PROGRESS") and self.item.get(
                    "scan_result"
                ) == dynamo_json.loads(values[":scan_result"])
            if not allowed:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"
                )
        if self.item is None:
            self.item = {"scan_id": request["Key"]["scan_id"]["S"]}
        for assignment in request["UpdateExpression"][4:].split(", "):
            name, value = assignment.split(" = ")
            self.item[request["ExpressionAttributeNames"][name]] = dynamo_json.loads(
                request["ExpressionAttributeValues"][value]
            )
        return {}


@pytest.fixture
def scan(monkeypatch):
    monkeypatch.delenv("AWS_BATCH_JOB_ID", raising=False)
    monkeypatch.delenv("AWS_BATCH_JOB_ATTEMPT", raising=False)
    db = IsolatedDynamo(row())
    case = AnalyseCodeUseCase(
        task_repository=DynamoTaskRepository(db, "test-table"),
        agent=AsyncMock(),
        content_template="{args}",
        notification_service=Mock(),
        rag_index_status=Mock(),
        rag_indexer_trigger=Mock(),
        rag_indexing_timeout_seconds=10,
    )
    case.notification_service.send_notifications.return_value = {}
    case.agent.invoke.return_value = AgentResponse(
        content='{"status":"COMPLETED","scaned_files":1,"issues":[]}', metadata={}
    )
    return case, db


def event(caplog):
    events = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.getMessage().startswith('{"event": "scan_failure"')
    ]
    assert len(events) == 1
    return events[0]


def diagnostic(stage, code, error):
    return {
        "status": "FAILED", "failure_stage": stage, "failure_code": code,
        "error": error,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "stage", "code", "error"),
    [
        (
            {"mcp_error": RAW_ERROR}, "retrieval", "RETRIEVAL_FAILED",
            "No se pudieron obtener los archivos para el análisis.",
        ),
        (
            {"scaned_files": 0}, "retrieval", "NO_FILES_SCANNED",
            "No se analizaron archivos.",
        ),
        (
            {"provider_error": RAW_ERROR}, "analysis", "PROVIDER_UNAVAILABLE",
            "Proveedor LLM no disponible.",
        ),
        (
            {"issues": [object(), object()]}, "analysis", "MERGE_FAILED",
            "No se pudieron consolidar los resultados del análisis.",
        ),
    ],
)
async def test_technical_graph_result_is_safe_and_nonzero(
    scan, state, stage, code, error, caplog, capsys
):
    case, db = scan
    state = {"scaned_files": 3, "expert_errors": [RAW_ERROR], **state}
    result = MergeFindingsNode()(state)["final_output"]
    case.agent.invoke.return_value = AgentResponse(
        content=json.dumps(result), metadata={}
    )
    task = await case.execute("scan-1")
    assert exit_code_for_task(task) == 1
    assert db.item["status"] == "FAILED"
    assert db.item["scan_result"] == diagnostic(stage, code, error)
    assert db.item["scaned_files"] == 7
    assert db.item["job_id"] == "private-agent-job"
    assert case.notification_service.send_notifications.call_count == 0
    assert event(caplog) == {
        "event": "scan_failure", "scan_id": "scan-1", "stage": stage,
        "code": code, "persistence": "persisted", "batch_job_id": None,
        "batch_attempt": None,
    }
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "code", "message"),
    [
        (
            TimeoutError, "RAG_INDEX_TIMEOUT",
            "Se agotó el tiempo de espera para preparar el índice de análisis.",
        ),
        (
            RuntimeError, "RAG_INDEX_FAILED",
            "No se pudo preparar el índice de análisis.",
        ),
    ],
)
async def test_index_failure_preserves_exception_and_records_attempt(
    scan, outcome, code, message, monkeypatch, caplog, capsys
):
    case, db = scan
    monkeypatch.setenv("AWS_BATCH_JOB_ID", "agent-job-2")
    monkeypatch.setenv("AWS_BATCH_JOB_ATTEMPT", "2")
    original = outcome(RAW_ERROR)
    case._ensure_rag_index = AsyncMock(side_effect=original)
    with pytest.raises(outcome) as raised:
        await case.execute("scan-1")
    assert raised.value is original
    assert db.item["scan_result"] == diagnostic("indexing", code, message)
    assert db.item["scaned_files"] == 7
    case.agent.invoke.assert_not_called()
    case.notification_service.send_notifications.assert_not_called()
    assert event(caplog) == {
        "event": "scan_failure", "scan_id": "scan-1", "stage": "indexing",
        "code": code, "persistence": "persisted", "batch_job_id": "agent-job-2",
        "batch_attempt": "2",
    }
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_status", [None, "COMPLETED", "FAILED", "ERROR"])
async def test_diagnostic_write_never_upserts_or_overwrites_terminal_row(
    scan, concurrent_status, caplog
):
    case, db = scan
    concurrent = None
    if concurrent_status:
        concurrent = row(concurrent_status, {"issues_count": 12})

    async def fail_after_concurrent_change(*_):
        db.item = deepcopy(concurrent)
        raise RuntimeError(RAW_ERROR)

    case._ensure_rag_index = fail_after_concurrent_change
    with pytest.raises(RuntimeError, match=RAW_ERROR):
        await case.execute("scan-1")
    assert db.item == concurrent
    assert len(db.writes) == 2
    assert event(caplog)["persistence"] == "skipped"


@pytest.mark.asyncio
async def test_persistence_error_does_not_mask_original(scan, caplog):
    case, db = scan

    async def fail_index(*_):
        db.write_error = ClientError(
            {"Error": {"Code": "AccessDeniedException"}}, "UpdateItem"
        )
        raise TimeoutError(RAW_ERROR)

    case._ensure_rag_index = fail_index
    with pytest.raises(TimeoutError, match=RAW_ERROR):
        await case.execute("scan-1")
    assert db.item["status"] == "IN_PROGRESS"
    assert db.item["scan_result"] == {}
    assert db.item["scaned_files"] == 7
    assert event(caplog)["persistence"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "result", "exit_code"), [
    ("COMPLETED", {"error": "No files scanned"}, 0),
    ("FAILED", {"issues_count": 1}, 0), ("FAILED", {"error": ""}, 0),
    ("FAILED", {"error": "fixed diagnostic", "failure_code": "UNKNOWN"}, 1),
    ("ERROR", {}, 1),
])
async def test_retry_leaves_terminal_result_untouched(scan, status, result, exit_code):
    case, db = scan
    db.item = row(status, result)
    original = deepcopy(db.item)
    assert exit_code_for_task(await case.execute("scan-1")) == exit_code
    assert db.item == original
    assert db.reads == [{
        "TableName": "test-table", "Key": {"scan_id": {"S": "scan-1"}},
        "ConsistentRead": True,
    }]
    assert db.writes == []
    case.agent.invoke.assert_not_called()
    case.notification_service.send_notifications.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "stage", "code"), [
    ("input", "task", "TASK_INPUT_INVALID"),
    ("agent", "analysis", "ANALYSIS_FAILED"),
    ("legacy-error", "analysis", "ANALYSIS_FAILED"),
    ("response", "result", "RESULT_INVALID"),
    ("report", "notification", "NOTIFICATION_FAILED"),
])
async def test_other_agent_controlled_failures(scan, failure, stage, code, caplog):
    case, db = scan
    if failure == "input":
        del db.item["branch"]
    elif failure == "agent":
        case.agent.invoke.side_effect = RuntimeError(RAW_ERROR)
    elif failure == "legacy-error":
        case.agent.invoke.return_value.content = json.dumps({
            "status": "FAILED", "scaned_files": 0, "issues": [], "error": RAW_ERROR,
            "failure_code": "not-allowed", "coverage": {"errors": [RAW_ERROR]},
        })
    elif failure == "response":
        case.agent.invoke.return_value.content = RAW_ERROR
    else:
        case.notification_service.send_notifications.side_effect = RuntimeError(
            RAW_ERROR
        )
    if failure == "legacy-error":
        assert exit_code_for_task(await case.execute("scan-1")) == 1
    else:
        with pytest.raises((ValueError, RuntimeError)):
            await case.execute("scan-1")
    assert db.item["status"] == "FAILED"
    result = db.item["scan_result"]
    assert result == diagnostic(stage, code, result["error"])
    assert RAW_ERROR not in result["error"]
    assert db.item["scaned_files"] == 7
    assert event(caplog)["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("has_table", [True, False])
async def test_startup_failure_records_diagnostic_when_task_table_known(
    scan, has_table, monkeypatch, caplog
):
    _, db = scan
    db.item["status"] = "PENDING"
    original = deepcopy(db.item)
    monkeypatch.setenv("TITVO_SCAN_TASK_ID", "scan-1")
    if has_table:
        monkeypatch.setenv("TITVO_DYNAMO_TASK_TABLE_NAME", "test-table")
    else:
        monkeypatch.delenv("TITVO_DYNAMO_TASK_TABLE_NAME", raising=False)
    monkeypatch.delenv("TITVO_DYNAMO_CONFIGURATION_TABLE_NAME", raising=False)
    monkeypatch.setattr(entrypoint, "log_runtime_identity", Mock())
    monkeypatch.setattr(entrypoint, "create_boto3_client", Mock(return_value=db))
    with pytest.raises(ValueError, match="_TABLE_NAME is not set"):
        await entrypoint.main()
    failure_event = event(caplog)
    assert failure_event["scan_id"] == "scan-1"
    if has_table:
        assert db.item["scan_result"] == diagnostic(
            "startup", "CONFIGURATION_FAILED", "No se pudo configurar el análisis."
        )
        assert failure_event["persistence"] == "persisted"
        assert db.item["status"] == "FAILED"
        assert db.item["updated_at"] != original["updated_at"]
        changed = {key for key in original if original[key] != db.item[key]}
        assert changed == {"status", "scan_result", "updated_at"}
        assert db.item.keys() == original.keys()
    else:
        assert db.item == original
        assert db.writes == []
        assert failure_event["code"] == "BOOTSTRAP_FAILED"
        assert failure_event["persistence"] == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_status", [None, "COMPLETED", "FAILED", "no-retry"])
async def test_batch_retries_persisted_diagnostic(
    scan, concurrent_status, monkeypatch, caplog, capsys
):
    case, db = scan
    monkeypatch.setenv("TITVO_SCAN_TASK_ID", "scan-1")
    monkeypatch.setenv("TITVO_DYNAMO_TASK_TABLE_NAME", "test-table")
    monkeypatch.setattr(entrypoint, "log_runtime_identity", Mock())
    monkeypatch.setattr(entrypoint, "create_boto3_client", Mock(return_value=db))
    monkeypatch.setattr(entrypoint, "_build_use_case", AsyncMock(return_value=case))
    recovery = case.agent.invoke.return_value
    case.agent.invoke.side_effect = [
        AgentResponse(
            content=json.dumps({"status": "FAILED", "error": RAW_ERROR}), metadata={}
        ),
        recovery,
    ]
    assert await entrypoint.main() == 1
    assert db.item["status"] == "FAILED"
    assert db.item["scaned_files"] == 7
    error = "No se pudo ejecutar el análisis."
    assert db.item["scan_result"] == diagnostic("analysis", "ANALYSIS_FAILED", error)
    assert event(caplog)["persistence"] == "persisted"
    case.notification_service.send_notifications.assert_not_called()

    if concurrent_status == "no-retry":
        expected = f"Task scan-1 ended with status FAILED: {error}. Exiting with code 1"
        assert (entrypoint.__name__, logging.ERROR, expected) in caplog.record_tuples
        assert RAW_ERROR not in caplog.text
        assert capsys.readouterr() == ("", "")
        return

    caplog.clear()
    if concurrent_status:
        concurrent = row(concurrent_status, {"issues_count": 12})
        update_item = db.update_item

        def concurrent_update(**request):
            db.item = deepcopy(concurrent)
            return update_item(**request)

        monkeypatch.setattr(db, "update_item", concurrent_update)
        with pytest.raises(ClientError, match="ConditionalCheckFailedException"):
            await entrypoint.main()
        assert db.item == concurrent
        assert case.agent.invoke.await_count == 1
        case.notification_service.send_notifications.assert_not_called()
        assert event(caplog)["persistence"] == "skipped"
    else:
        assert await entrypoint.main() == 0
        assert case.agent.invoke.await_count == 2
        assert db.item["status"] == "COMPLETED"
        assert db.item["scaned_files"] == 1
        assert "failure_code" not in db.item["scan_result"]
        completed = deepcopy(db.item)
        assert await entrypoint.main() == 0
        assert case.agent.invoke.await_count == 2
        assert db.item == completed
        case.notification_service.send_notifications.assert_called_once()
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_after_read", [False, True])
async def test_batch_retries_legacy_technical_failure(
    scan, changed_after_read, monkeypatch, capsys
):
    case, db = scan
    legacy_result = {
        "status": "FAILED", "error": "No files scanned", "scaned_files": 0,
        "issues_count": 0, "active_issues_count": 0, "accepted_issues_count": 0,
        "coverage": {"complete": False, "errors": [], "experts": {}},
    }
    db.item = row("FAILED", legacy_result)
    db.item["scaned_files"] = 0
    monkeypatch.setenv("TITVO_SCAN_TASK_ID", "scan-1")
    monkeypatch.setenv("TITVO_DYNAMO_TASK_TABLE_NAME", "test-table")
    monkeypatch.setattr(entrypoint, "log_runtime_identity", Mock())
    monkeypatch.setattr(entrypoint, "create_boto3_client", Mock(return_value=db))
    monkeypatch.setattr(entrypoint, "_build_use_case", AsyncMock(return_value=case))

    if changed_after_read:
        concurrent = deepcopy(db.item)
        concurrent["scan_result"]["error"] = "Newer provider failure"
        update_item = db.update_item

        def concurrent_update(**request):
            db.item = deepcopy(concurrent)
            return update_item(**request)

        monkeypatch.setattr(db, "update_item", concurrent_update)
        with pytest.raises(ClientError, match="ConditionalCheckFailedException"):
            await entrypoint.main()
        assert db.item == concurrent
        case.agent.invoke.assert_not_awaited()
        case.notification_service.send_notifications.assert_not_called()
    else:
        assert await entrypoint.main() == 0
        case.agent.invoke.assert_awaited_once()
        case.notification_service.send_notifications.assert_called_once()
        assert db.item["status"] == "COMPLETED"
        assert db.item["scaned_files"] == 1
        assert db.item["scan_result"] == {
            "status": "COMPLETED", "scaned_files": 1, "issues_count": 0,
            "active_issues_count": 0, "accepted_issues_count": 0,
        }
    assert dynamo_json.loads(
        db.writes[0]["ExpressionAttributeValues"][":scan_result"]
    ) == legacy_result
    assert capsys.readouterr() == ("", "")


@pytest.mark.asyncio
async def test_findings_only_failure_still_notifies_and_exits_zero(
    scan, caplog, capsys
):
    case, db = scan
    output = {"status": "FAILED", "scaned_files": 3, "issues": [{"severity": "HIGH"}]}
    case.agent.invoke.return_value = AgentResponse(
        content=json.dumps(output), metadata={}
    )
    case.notification_service.send_notifications.return_value = {"report_url": "report"}
    task = await case.execute("scan-1")
    assert exit_code_for_task(task) == 0
    assert db.item["scaned_files"] == 3
    assert db.item["scan_result"] == {
        "status": "FAILED", "scaned_files": 3, "issues_count": 1,
        "accepted_issues_count": 0, "active_issues_count": 1, "report_url": "report",
    }
    notified = case.notification_service.send_notifications.call_args.args[0]
    assert notified.issues == output["issues"]
    assert not any("scan_failure" in record.getMessage() for record in caplog.records)
    assert capsys.readouterr() == ("", "")

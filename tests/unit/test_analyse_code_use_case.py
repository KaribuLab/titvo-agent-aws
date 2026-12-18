"""Tests for AnalyseCodeUseCase scan mode and RAG freshness behavior."""

from unittest.mock import MagicMock

import pytest

from code_analysis.application.analyse_code_use_case import AnalyseCodeUseCase


class _Status:
    status = "SUCCEEDED"
    is_succeeded = True
    is_failed = False


def _make_use_case(rag_status, rag_trigger, timeout=1800):
    return AnalyseCodeUseCase(
        task_repository=MagicMock(),
        agent=MagicMock(),
        notification_service=MagicMock(),
        content_template="",
        rag_index_status=rag_status,
        rag_indexer_trigger=rag_trigger,
        rag_indexing_timeout_seconds=timeout,
    )


@pytest.mark.asyncio
async def test_commit_mode_uses_branch_index_only():
    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True
    rag_trigger = MagicMock()
    use_case = _make_use_case(rag_status, rag_trigger)

    await use_case._ensure_rag_index(
        "https://github.com/org/repo", "main", "abc123", "commit"
    )

    rag_status.is_indexed.assert_called_once_with("https://github.com/org/repo", "main")
    rag_status.is_commit_indexed.assert_not_called()
    rag_trigger.trigger_full.assert_not_called()
    rag_trigger.trigger_delta.assert_not_called()


@pytest.mark.asyncio
async def test_full_mode_skips_indexing_when_commit_is_fresh():
    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True
    rag_status.is_commit_indexed.return_value = True
    rag_trigger = MagicMock()
    use_case = _make_use_case(rag_status, rag_trigger)

    await use_case._ensure_rag_index(
        "https://github.com/org/repo", "main", "abc123", "full"
    )

    rag_status.is_commit_indexed.assert_called_once_with(
        "https://github.com/org/repo", "main", "abc123"
    )
    rag_trigger.trigger_delta.assert_not_called()


@pytest.mark.asyncio
async def test_full_mode_waits_for_delta_when_commit_is_stale(monkeypatch):
    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(
        "code_analysis.application.analyse_code_use_case.asyncio.sleep", _no_sleep
    )

    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True
    rag_status.is_commit_indexed.return_value = False
    rag_trigger = MagicMock()
    rag_trigger.trigger_delta.return_value = "delta-job-1"
    rag_trigger.get_job_status.return_value = _Status()
    use_case = _make_use_case(rag_status, rag_trigger)

    await use_case._ensure_rag_index(
        "https://github.com/org/repo", "main", "abc123", "full"
    )

    rag_trigger.trigger_delta.assert_called_once_with(
        "https://github.com/org/repo", "main", "abc123"
    )
    rag_trigger.get_job_status.assert_called_once_with("delta-job-1")


# --- ResultDto tolerance (scan-completeness) ---------------------------------


def test_result_dto_accepts_error_and_incomplete_from_final_output():
    from code_analysis.domain.dto.result_dto import ResultDto

    final_output = {
        "status": "FAILED",
        "scaned_files": 0,
        "issues": [],
        "error": "No files in commit",
    }
    dto = ResultDto(
        **{**final_output, "source": "github", "args": {}, "commit_hash": "abc"}
    )
    assert dto.error == "No files in commit"
    assert dto.incomplete is None

    incomplete = {"failed_batches": [], "files_not_fully_analyzed": ["a.ts"]}
    dto = ResultDto(
        status="WARNING",
        scaned_files=3,
        issues=[],
        source="github",
        args={},
        commit_hash="abc",
        incomplete=incomplete,
    )
    assert dto.incomplete == incomplete


@pytest.mark.asyncio
async def test_execute_persists_incomplete_in_task_result(monkeypatch):
    import json as _json
    from unittest.mock import AsyncMock

    from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus

    incomplete = {
        "failed_batches": [
            {"expert": "owasp_api", "batch_index": 1, "paths": ["a.ts"]}
        ],
        "files_not_fully_analyzed": ["a.ts"],
        "message": "Análisis incompleto",
    }
    agent_output = {
        "status": "WARNING",
        "scaned_files": 3,
        "issues": [],
        "incomplete": incomplete,
    }

    task = MagicMock(spec=Task)
    task.branch = "main"
    task.repository_url = "https://github.com/org/repo"
    task.commit_hash = "abc123"
    task.args = {"scan_mode": "commit"}
    task.status = TaskStatus.PENDING
    task.source = TaskSource.GITHUB

    task_repository = MagicMock()
    task_repository.get_task.return_value = task
    task_repository.update_task.side_effect = lambda t: t

    agent = MagicMock()
    agent.invoke = AsyncMock(
        return_value=MagicMock(content=_json.dumps(agent_output), metadata={})
    )
    notification_service = MagicMock()
    notification_service.send_notifications.return_value = {"report_url": "u"}
    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True
    rag_status.is_commit_indexed.return_value = True

    use_case = AnalyseCodeUseCase(
        task_repository=task_repository,
        agent=agent,
        notification_service=notification_service,
        content_template="{repository_url}{commit_hash}{branch}{rag_context}{args}{files_content}",
        rag_index_status=rag_status,
        rag_indexer_trigger=MagicMock(),
        rag_indexing_timeout_seconds=1800,
    )

    await use_case.execute("task-1")

    sent_dto = notification_service.send_notifications.call_args.args[0]
    assert sent_dto.incomplete == incomplete
    stored = task.mark_completed.call_args.args[0]
    assert stored["incomplete"] == incomplete
    assert stored["report_url"] == "u"


@pytest.mark.asyncio
async def test_execute_mcp_error_marks_task_failed_instead_of_crashing():
    import json as _json
    from unittest.mock import AsyncMock

    from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus
    from code_analysis.domain.entities.task_failure import TaskFailure

    task = MagicMock(spec=Task)
    task.status = TaskStatus.PENDING
    task.scaned_files = 0
    task.branch = "main"
    task.repository_url = "https://github.com/org/repo"
    task.commit_hash = "abc123"
    task.args = {}
    task.source = TaskSource.GITHUB
    task_repository = MagicMock()
    task_repository.get_task.return_value = task
    task_repository.update_task.side_effect = lambda t: t

    agent = MagicMock()
    agent.invoke = AsyncMock(
        return_value=MagicMock(
            content=_json.dumps(
                {
                    "status": "FAILED",
                    "scaned_files": 0,
                    "issues": [],
                    "error": "No files in commit",
                    "failure_code": "RETRIEVAL_FAILED",
                }
            ),
            metadata={},
        )
    )
    notification_service = MagicMock()
    notification_service.send_notifications.return_value = {}
    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True

    use_case = AnalyseCodeUseCase(
        task_repository=task_repository,
        agent=agent,
        notification_service=notification_service,
        content_template="",
        rag_index_status=rag_status,
        rag_indexer_trigger=MagicMock(),
        rag_indexing_timeout_seconds=1800,
    )

    await use_case.execute("task-1")

    task.mark_failed.assert_called_once()
    assert task.mark_failed.call_args.args == (TaskFailure.RETRIEVAL_FAILED.result(), 0)
    task_repository.record_failure.assert_called_once_with(
        "task-1", TaskFailure.RETRIEVAL_FAILED
    )
    notification_service.send_notifications.assert_not_called()


@pytest.mark.asyncio
async def test_cli_triggers_cli_rag_and_skips_git_paths(monkeypatch):
    """CLI scans submit the CLI indexer job and never use branch/delta Git paths."""
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(
        "code_analysis.application.analyse_code_use_case.asyncio.sleep", _no_sleep
    )

    rag_status = MagicMock()
    rag_status.is_cli_indexed.return_value = True
    rag_trigger = MagicMock()
    rag_trigger.trigger_cli.return_value = "cli-job-1"
    rag_trigger.get_job_status.return_value = _Status()
    use_case = _make_use_case(rag_status, rag_trigger, timeout=1800)
    use_case.content_template = "{rag_context}"
    task = Task(
        id="cli",
        result={},
        args={
            "repository_url": "https://example.org/project",
            "commit_hash": "snapshot",
            "scan_mode": "full",
            "batch_id": "batch-42",
        },
        hint_id="project",
        scaned_files=0,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        status=TaskStatus.PENDING,
        source=TaskSource.CLI,
        branch="working-tree",
    )
    use_case.task_repository.get_task.return_value = task
    use_case.task_repository.update_task.side_effect = lambda t: t
    use_case.agent.invoke = AsyncMock(
        return_value=SimpleNamespace(
            content='{"status":"COMPLETED","scaned_files":1,"issues":[],"coverage":{"complete":true}}'
        )
    )
    use_case.notification_service.send_notifications.return_value = {}
    await use_case.execute("cli")
    rag_trigger.trigger_cli.assert_called_once_with(
        "https://example.org/project", "batch-42"
    )
    rag_trigger.get_job_status.assert_called_once_with("cli-job-1")
    rag_status.is_indexed.assert_not_called()
    rag_trigger.trigger_full.assert_not_called()
    rag_trigger.trigger_delta.assert_not_called()
    prompt = use_case.agent.invoke.await_args.args[0].content
    assert "focus_files" in prompt
    assert "cli/latest/" in prompt
    assert "RAG disabled" not in prompt
    assert task.result["coverage"]["complete"]


@pytest.mark.asyncio
async def test_cli_prompt_without_index_omits_branch_rag(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(
        "code_analysis.application.analyse_code_use_case.asyncio.sleep", _no_sleep
    )

    rag_status = MagicMock()
    rag_status.is_cli_indexed.return_value = False
    rag_trigger = MagicMock()
    rag_trigger.trigger_cli.return_value = "cli-job"
    rag_trigger.get_job_status.return_value = _Status()
    use_case = _make_use_case(rag_status, rag_trigger)
    use_case.content_template = "{rag_context}"
    task = Task(
        id="cli",
        result={},
        args={
            "repository_url": "https://example.org/project",
            "commit_hash": "snapshot",
            "batch_id": "b1",
            "scan_mode": "full",
        },
        hint_id="project",
        scaned_files=0,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        status=TaskStatus.PENDING,
        source=TaskSource.CLI,
        branch="working-tree",
    )
    use_case.task_repository.get_task.return_value = task
    use_case.task_repository.update_task.side_effect = lambda t: t
    use_case.agent.invoke = AsyncMock(
        return_value=SimpleNamespace(
            content='{"status":"COMPLETED","scaned_files":0,"issues":[]}'
        )
    )
    use_case.notification_service.send_notifications.return_value = {}
    await use_case.execute("cli")
    prompt = use_case.agent.invoke.await_args.args[0].content
    assert "focus_files" in prompt
    assert "no CLI repository RAG index" in prompt
    assert "branches/" not in prompt


def _task_with(status, result):
    from datetime import datetime

    from code_analysis.domain.entities.task_entity import Task, TaskSource

    return Task(
        id="task-1",
        result=result,
        args={},
        hint_id="hint",
        scaned_files=0,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        status=status,
        source=TaskSource.CLI,
    )


def test_exit_code_is_one_for_failed_with_infrastructure_error():
    from code_analysis.application.analyse_code_use_case import exit_code_for_task
    from code_analysis.domain.entities.task_entity import TaskStatus

    task = _task_with(TaskStatus.FAILED, {"error": "Proveedor LLM no disponible: 429"})

    assert exit_code_for_task(task) == 1


def test_exit_code_is_one_for_error_status():
    from code_analysis.application.analyse_code_use_case import exit_code_for_task
    from code_analysis.domain.entities.task_entity import TaskStatus

    assert exit_code_for_task(_task_with(TaskStatus.ERROR, {})) == 1


@pytest.mark.parametrize(
    "status, result",
    [
        ("FAILED", {"issues_count": 2}),
        ("COMPLETED", {"issues_count": 0}),
    ],
)
def test_exit_code_is_zero_when_scan_ran(status, result):
    from code_analysis.application.analyse_code_use_case import exit_code_for_task
    from code_analysis.domain.entities.task_entity import TaskStatus

    assert exit_code_for_task(_task_with(TaskStatus(status), result)) == 0


@pytest.mark.asyncio
async def test_failed_with_error_logs_cause(caplog):
    import json as _json
    from unittest.mock import AsyncMock, MagicMock

    from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus

    task = MagicMock(spec=Task)
    task.status = TaskStatus.PENDING
    task.scaned_files = 0
    task.branch = "main"
    task.repository_url = "https://github.com/org/repo"
    task.commit_hash = "abc123"
    task.args = {}
    task.source = TaskSource.GITHUB
    task_repository = MagicMock()
    task_repository.get_task.return_value = task
    task_repository.update_task.side_effect = lambda t: t

    agent = MagicMock()
    agent.invoke = AsyncMock(
        return_value=MagicMock(
            content=_json.dumps(
                {
                    "status": "FAILED",
                    "scaned_files": 2,
                    "issues": [],
                    "error": (
                        "Proveedor LLM no disponible: 429 credit_balance_exhausted"
                    ),
                    "incomplete": {
                        "failed_batches": [],
                        "files_not_fully_analyzed": ["README.md"],
                        "message": "Análisis incompleto: 5 de 5 lotes fallaron",
                    },
                    "coverage": {
                        "complete": False,
                        "errors": ["owasp_web: batch 1 failed: Error code: 429"],
                    },
                }
            ),
            metadata={},
        )
    )
    notification_service = MagicMock()
    notification_service.send_notifications.return_value = {}
    rag_status = MagicMock()
    rag_status.is_indexed.return_value = True

    use_case = AnalyseCodeUseCase(
        task_repository=task_repository,
        agent=agent,
        notification_service=notification_service,
        content_template="",
        rag_index_status=rag_status,
        rag_indexer_trigger=MagicMock(),
        rag_indexing_timeout_seconds=1800,
    )

    with caplog.at_level("WARNING"):
        await use_case.execute("task-1")

    task.mark_failed.assert_called_once()
    assert "infrastructure error" in caplog.text
    assert "No se pudo ejecutar el análisis." in caplog.text
    assert "429 credit_balance_exhausted" not in caplog.text
    assert "5 de 5 lotes fallaron" not in caplog.text
    assert "owasp_web: batch 1 failed" not in caplog.text

import json
import logging
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError
from dynamodb_json import json_util as dynamo_json

from code_analysis.domain.entities.task_entity import Task, TaskSource, TaskStatus
from code_analysis.domain.entities.task_failure import TaskFailure
from code_analysis.domain.ports.task_repository import ITaskRepository

LOGGER = logging.getLogger(__name__)


class DynamoTaskRepository(ITaskRepository):
    def __init__(self, dynamo_client: Any, table_name: str):
        self.dynamo_client = dynamo_client
        self.table_name = table_name

    def get_task(self, task_id: str) -> Task:
        response = self.dynamo_client.get_item(
            TableName=self.table_name,
            Key={"scan_id": {"S": task_id}},
            ConsistentRead=True,
        )
        item = dynamo_json.loads(response["Item"])
        created_at = item["created_at"]
        updated_at = item["updated_at"]
        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at)
        LOGGER.debug("Item: %s", item)
        return Task(
            id=item.get("scan_id", ""),
            result=item.get("scan_result", {}),
            args=item.get("args", {}),
            hint_id=item.get("repository_id", ""),
            scaned_files=item.get("scaned_files", 0),
            created_at=created_at,
            updated_at=updated_at,
            status=TaskStatus(item.get("status", TaskStatus.PENDING.value)),
            source=TaskSource(item.get("source", TaskSource.GITHUB.value)),
            branch=item.get("branch"),
        )

    def update_task(self, task: Task) -> Task:
        LOGGER.debug("Updating task: %s", task)
        update_expression = (
            "set #scan_result = :scan_result, "
            "#args = :args, "
            "#hint_id = :hint_id, "
            "#scaned_files = :scaned_files, "
            "#created_at = :created_at, "
            "#updated_at = :updated_at, "
            "#status = :status, "
            "#source = :source"
        )
        expression_attribute_names = {
            "#scan_result": "scan_result",
            "#args": "args",
            "#hint_id": "hint_id",
            "#scaned_files": "scaned_files",
            "#created_at": "created_at",
            "#updated_at": "updated_at",
            "#status": "status",
            "#source": "source",
        }

        created_at = task.created_at
        updated_at = task.updated_at

        if isinstance(created_at, str):
            created_at = datetime.fromisoformat(created_at)
        if isinstance(updated_at, str):
            updated_at = datetime.fromisoformat(updated_at)

        LOGGER.debug("Created at: %s", created_at)
        LOGGER.debug("Updated at: %s", updated_at)
        LOGGER.debug("Result: %s", task.result)
        LOGGER.debug("Args: %s", task.args)
        LOGGER.debug("Hint id: %s", task.hint_id)
        LOGGER.debug("Scaned files: %s", task.scaned_files)
        LOGGER.debug("Status: %s", task.status)
        LOGGER.debug("Source: %s", task.source)
        scan_result = dynamo_json.dumps(task.result)
        scan_args = dynamo_json.dumps(task.args)
        expression_attribute_values = {
            ":scan_result": {"M": json.loads(scan_result)},
            ":args": {"M": json.loads(scan_args)},
            ":hint_id": {"S": task.hint_id},
            ":scaned_files": {"N": str(task.scaned_files)},
            ":created_at": {"S": created_at.isoformat()},
            ":updated_at": {"S": updated_at.isoformat()},
            ":status": {"S": task.status.value},
            ":source": {"S": task.source.value},
        }
        LOGGER.debug("Update expression: %s", update_expression)
        LOGGER.debug("Expression attribute names: %s", expression_attribute_names)
        LOGGER.debug("Expression attribute values: %s", expression_attribute_values)
        condition = {}
        if task.status == TaskStatus.IN_PROGRESS and task.has_retryable_failure_result:
            # Reopen only the failure result that was read, not a newer terminal result.
            condition["ConditionExpression"] = (
                "#status IN (:retry_failed, :status) AND #scan_result = :scan_result"
            )
            expression_attribute_values[":retry_failed"] = {
                "S": TaskStatus.FAILED.value
            }
        self.dynamo_client.update_item(
            TableName=self.table_name,
            Key={"scan_id": {"S": task.id}},
            UpdateExpression=update_expression,
            ExpressionAttributeNames=expression_attribute_names,
            ExpressionAttributeValues=expression_attribute_values,
            **condition,
        )
        return task

    def record_failure(self, task_id: str, failure: TaskFailure) -> bool:
        try:
            self.dynamo_client.update_item(
                TableName=self.table_name,
                Key={"scan_id": {"S": task_id}},
                ConditionExpression=(
                    "attribute_exists(#scan_id) AND #status IN (:pending, :in_progress)"
                ),
                UpdateExpression=(
                    "set #scan_result = :scan_result, #updated_at = :updated_at, "
                    "#status = :failed"
                ),
                ExpressionAttributeNames={
                    "#scan_id": "scan_id",
                    "#scan_result": "scan_result",
                    "#updated_at": "updated_at",
                    "#status": "status",
                },
                ExpressionAttributeValues={
                    ":scan_result": {
                        "M": json.loads(dynamo_json.dumps(failure.result()))
                    },
                    ":updated_at": {"S": datetime.now().isoformat()},
                    ":pending": {"S": TaskStatus.PENDING.value},
                    ":in_progress": {"S": TaskStatus.IN_PROGRESS.value},
                    ":failed": {"S": TaskStatus.FAILED.value},
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise
        return True

from abc import ABC, abstractmethod

from code_analysis.domain.entities.task_entity import Task
from code_analysis.domain.entities.task_failure import TaskFailure


class ITaskRepository(ABC):
    @abstractmethod
    def get_task(self, task_id: str) -> Task:
        pass

    @abstractmethod
    def update_task(self, task: Task) -> Task:
        pass

    @abstractmethod
    def record_failure(self, task_id: str, failure: TaskFailure) -> bool:
        """Write a fixed diagnostic only to an existing, nonterminal task."""

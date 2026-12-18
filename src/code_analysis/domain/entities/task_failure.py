"""Fixed caller-visible diagnostics for technical scan failures."""

from enum import Enum


class TaskFailure(Enum):
    BOOTSTRAP_FAILED = ("startup", "No se pudo iniciar el análisis.")
    CONFIGURATION_FAILED = ("startup", "No se pudo configurar el análisis.")
    TASK_READ_FAILED = ("task", "No se pudo leer la tarea de análisis.")
    TASK_INPUT_INVALID = (
        "task", "La tarea no tiene los datos requeridos para el análisis."
    )
    TASK_START_FAILED = ("persistence", "No se pudo iniciar el registro del análisis.")
    RAG_INDEX_TIMEOUT = (
        "indexing", "Se agotó el tiempo de espera para preparar el índice de análisis."
    )
    RAG_INDEX_FAILED = ("indexing", "No se pudo preparar el índice de análisis.")
    RETRIEVAL_FAILED = (
        "retrieval", "No se pudieron obtener los archivos para el análisis."
    )
    NO_FILES_SCANNED = ("retrieval", "No se analizaron archivos.")
    PROVIDER_UNAVAILABLE = ("analysis", "Proveedor LLM no disponible.")
    MERGE_FAILED = (
        "analysis", "No se pudieron consolidar los resultados del análisis."
    )
    ANALYSIS_FAILED = ("analysis", "No se pudo ejecutar el análisis.")
    RESULT_INVALID = ("result", "No se pudo interpretar el resultado del análisis.")
    NOTIFICATION_FAILED = (
        "notification", "No se pudo publicar el resultado del análisis."
    )
    RESULT_WRITE_FAILED = (
        "persistence", "No se pudo guardar el resultado del análisis."
    )

    def result(self) -> dict[str, str]:
        stage, message = self.value
        return {
            "status": "FAILED",
            "failure_stage": stage,
            "failure_code": self.name,
            "error": message,
        }

    @classmethod
    def from_analysis(cls, code: object) -> "TaskFailure":
        """Only the graph's declared codes can refine the generic failure."""
        for failure in (
            cls.RETRIEVAL_FAILED, cls.NO_FILES_SCANNED,
            cls.PROVIDER_UNAVAILABLE, cls.MERGE_FAILED,
        ):
            if failure.name == code:
                return failure
        return cls.ANALYSIS_FAILED

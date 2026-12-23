# Diagnóstico de escaneos fallidos

Pide el **ID del escaneo** y, si es posible, la hora aproximada. No pidas tokens,
identificadores internos de AWS ni el contenido del repositorio.

1. Abre el detalle del escaneo. `result.error` contiene un mensaje seguro;
   `result.failure_stage` y `result.failure_code`, cuando estén disponibles,
   identifican la etapa y el tipo de fallo. Un `FAILED` por hallazgos no lleva
   este diagnóstico: consulta su reporte. Un resultado técnico no registra
   cobertura ni afirma que se analizaron cero archivos; no uses los contadores
   de la fila como evidencia de cobertura de ese intento. `incomplete` conserva
   su significado en los resultados normales con cobertura parcial.
2. En los logs de operador del agente, busca `"event": "scan_failure"` junto
   con `"scan_id": "<ID del escaneo>"`. El mensaje JSON incluye `stage`, `code`
   y `persistence`: `persisted` indica que el agente guardó el diagnóstico;
   `skipped`, que la fila ya no existía o ya no estaba activa; `failed`, que
   falló la escritura; `unavailable`, que no había ID o repositorio de tareas.
   `batch_job_id` y `batch_attempt`, si existen, son **solo para operadores**.
   Úsalos para distinguir intentos y consultar los logs de esa ejecución (p. ej.
   para conocer el motivo exacto devuelto por el proveedor o el indexador).
3. Si el registro es anterior a este diagnóstico, está vacío o no se pudo
   guardar, busca por el ID del escaneo en la identidad de ejecución (`task_id`)
   o en los logs del disparador. Si el agente nunca arrancó, usa la asociación
   del escaneo con el job de Batch en el registro interno y revisa el estado y los
   logs de sus intentos. No compartas mensajes crudos del proveedor, URLs internas,
   identificadores de AWS ni otros datos de operador con el solicitante.

## Reintentos y límite de la garantía

Batch puede volver a ejecutar el mismo ID si la fila sigue activa o quedó en
`FAILED` con un diagnóstico técnico del agente. Esto incluye registros antiguos
con un `result.error` no vacío y sin `failure_stage` ni `failure_code`. El fallo
técnico sigue saliendo con código distinto de cero; un intento recuperado guarda
su resultado normal.
No se reabre un escaneo completado ni un `FAILED` por hallazgos. El análisis no
se reanuda: vuelve a empezar. Para solicitar un análisis nuevo, usa un nuevo ID.

La escritura del diagnóstico es condicional y no recrea filas ni sobrescribe
resultados terminales. No protege frente a otros escritores sin condición. El
poller de estado puede haber leído una fila activa antes de que el agente la
termine y, al observar Batch `FAILED`, reemplazarla con esa copia vieja. Si un
evento indica `persisted` pero el resultado ya no contiene el diagnóstico, usa
los logs como referencia de ese intento. Un evento no garantiza que la fila
conserve ese valor ni reemplaza la verificación de cobertura.

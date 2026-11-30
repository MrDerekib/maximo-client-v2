# SAT interno de Almacén

## Recorrido validado

Validado el 30/11/2026 en Edge headless con un usuario de Almacén y una OT en WAPPR.
La operación real terminó en ISSUE; Maximo creó una OT de taller distinta y añadió una
entrada «Confirmar y enviar a SAT Interno» al historial. No se repitió la operación real.

1. Abrir la OT y comprobar número, activo, número de serie, planta y estado WAPPR.
2. Consultar el historial para obtener el número previo de entradas de la acción exacta.
3. Pulsar Enrutar. En `inputwf-dialog_inner`, elegir «Confirmar y enviar a SAT Interno».
   Las otras opciones observadas fueron Confirmar recepción, Rechazar recepción y SAT externo.
4. Pulsar Aceptar una vez. Se abre «SAT Interno», `ENVIAR_SAT-dialog_inner`.
5. Abrir la lupa de «Laboratorio reparación». El identificador de la lupa se obtiene del
   atributo `li` del campo; no se usan identificadores dinámicos `mxNNN` fijos.
6. En `lookup_VALUELIST-dialog_inner`, leer el catálogo completo y elegir el código exacto.
   La tabla tiene una celda oculta anterior a Valor: no se interpreta la primera celda como código.
7. Comprobar que la lupa se cerró y el campo contiene el laboratorio solicitado.
8. Introducir los detalles opcionales en el editor enriquecido nativo; comprobar el texto.
9. Persistir que se va a confirmar y pulsar OK una sola vez.
10. Esperar `msgbox-dialog_inner`. La confirmación nativa debe incluir el código
    **BMXZZ7123I** y «Se ha generado la OT [número] para el Taller».
11. Capturar y guardar el número de la nueva OT antes de pulsar el Aceptar informativo.
12. Consultar de nuevo: misma identidad, estado ISSUE y nueva entrada de la acción SAT interno
    en el historial. ISSUE por sí solo no distingue un envío SAT interno de otras operaciones.

No hubo un diálogo adicional de elección entre el paso de Enrutar y el formulario SAT Interno
en el caso observado. Si Maximo muestra una variante desconocida, se detiene para revisión.

## Laboratorios observados

| Código | Descripción de Maximo |
| --- | --- |
| LAB-ARA | Laboratorio de Aranjuez (SITE) |
| LAB-BAD | Laboratorio de Badalona (SITE) |
| LAB-BIL | Laboratorio de Bilbao (SITE) |
| LAB-JAE | Laboratorio Jaen |
| LAB-MMAD | Laboratorio de Metro Madrid |
| LAB-RMAD | Laboratorio Renfe Madrid (SITE) |
| LAB-VLC | Laboratorio de Valencia (SITE) |

La UI ofrece estos siete destinos sin selección implícita. En cada ejecución se valida
el destino contra la lista real de Maximo, recorriendo sus páginas. Un destino ausente
o una lista incompleta impiden confirmar el formulario SAT.

## Resultado y lotes

El mismo proceso sirve para una o varias OTs. El laboratorio se selecciona para el lote;
los detalles se introducen por OT y se revisan antes del envío. Cada OT tiene su registro,
identidad, historial previo, confirmación y resultado independientes. Un fallo no convierte
las OTs completadas en pendientes ni provoca su reenvío.

`WarehouseResult` incluye `generated_sat_ot` y `sat_laboratory`, ambos cadenas vacías
en acciones que no generan una OT SAT. Se conservan al serializar el resultado y al
recuperar un intento. No se usa el número de OT original como sustituto de la nueva OT.

La relación se guarda en la tabla local `internal_sat_orders`, con OT original, OT de taller,
laboratorio, intento y fecha. El guardado se confirma junto con el Seguimiento en una misma
transacción; si falla, se conserva la recuperación pendiente. Una sincronización XLS posterior
no borra esa relación ni la mezcla con la avería o las descripciones recuperadas de Maximo.
La migración recupera también vínculos de informes locales anteriores que ya consten como
verificados, sin cambiar el Seguimiento actual de esas OTs.

En el listado, un icono de enlace en Seguimiento distingue estos datos locales de la información
ampliada. Doble clic o «Ver OT de SAT interno vinculada» abre el detalle seleccionable y copiable.
La ventana del proceso permite abrir Información del resultado con doble clic o menú contextual,
incluidos textos largos; ofrece copiar el resultado o únicamente el número de la OT SAT.
La OT de taller pertenece al laboratorio de destino y puede quedar fuera del acceso de LAB-BAD.
Por ello el visor permite consultar y copiar el número, sin ofrecer abrir su ficha en Maximo.

Ante un timeout después de una posible confirmación **final**, la recuperación solo consulta.
Si ya se capturó la OT nueva, la conserva y puede verificar estado e historial sin reenviar.
Si la respuesta se perdió antes de poder capturar el número, una operación nueva de este
flujo no se declara verificada automáticamente solo por encontrar ISSUE: requiere revisar
en Maximo la OT de taller generada. No se intenta crear otra para obtener un número.

## Revisar y reintentar

La ventana de Almacén y el historial ofrecen la misma acción. Después de una interrupción,
el aviso identifica las OTs afectadas, el paso y el motivo. El botón comprueba primero el
resultado real. Una tarea ya completada no se vuelve a enviar; si solo falta guardar el
estado local, no se abre una nueva sesión de Maximo.

Para nuevos intentos se guarda localmente la solicitud revisada: acción, texto por OT y
laboratorio. La recuperación usa estos datos originales. Los registros antiguos que no
contienen esa solicitud siguen permitiendo consultar el resultado, pero no reanudar envíos.

Es posible retomar una recepción o salida antes de intentar su Aceptar final. Para SAT,
el primer Aceptar de Enrutar abre el formulario; el OK del formulario es la confirmación
final. Se puede volver a abrir ese formulario desde una sesión nueva únicamente si el OK
no llegó a intentarse y se mantienen la identidad, el estado inicial y el historial previo.
Se comprueba la selección exacta, se repone el laboratorio y el texto y se confirma una vez.
Si cambió el historial, el estado o el equipo, se detiene para revisión. Un timeout del OK
jamás autoriza a repetirlo a ciegas, aunque siga apareciendo el estado inicial.

En lotes mixtos, la recuperación mantiene las filas ya completadas y continúa solo los
intentos pendientes y las filas que no llegaron a procesarse. El reintento automático al
terminar un envío continúa siendo de solo consulta: reanudar requiere la acción explícita
del usuario. Tras un resultado satisfactorio se ocultan los botones que ya no son aplicables.

## Verificación de implementación

- Caso real: recorrido nativo, laboratorio LAB-ARA, mensaje de creación y estado final ISSUE.
- Pruebas locales: selector nativo con paginación, detalles, mensaje esperado y errores inesperados.
- Pruebas de transporte: una OT y lotes, asociación de cada OT nueva a su origen, persistencia
  antes del acuse informativo y recuperación tras pérdida de respuesta sin duplicar envíos.
- Pruebas UI: laboratorio obligatorio, detalles por OT, confirmación del destino y resultado visible.

Las pruebas locales usan datos ficticios y no envían operaciones a Maximo. El lote completo
desde la UI de MD no se ha ejecutado sobre nuevas OTs reales en esta validación.

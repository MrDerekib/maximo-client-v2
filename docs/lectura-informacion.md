# Información de OT

En **Configuración → Datos y sincronización** se elige una sola modalidad de lectura.
Al terminar la actualización del listado, MD prepara una cola de OT sin duplicados. La
acción **Maximo → Completar información de OT** da prioridad a un lote de esa misma cola.

## Qué significa «Activo»

«Activo» es la **observación autoritativa más reciente** entre dos fuentes:

- el **listado** (presencia o ausencia; `Ultima_vez_visto` es la última vez que la OT
  apareció en él y no cambia de significado), y
- la **lectura directa de la ficha** (`Ultima_comprobacion_estado`: Actualizar datos desde
  Maximo, lectura automática, operaciones de almacén o un aporte de otro cliente).

| Valor | Etiqueta | Significado |
|---|---|---|
| 1 | ✓ Activo en Maximo | La última observación indica que la OT sigue abierta. Puede estar **fuera de tu listado** si la confirmó una lectura directa. |
| 0 | × No activo en Maximo | CLOSE o CAN, o salió del listado sin que ninguna lectura haya comprobado que siga abierta. |
| NULL | ? Estado desconocido | Nunca comprobada (p. ej. llegó del histórico compartido). Una lectura fallida no cambia esto. |

Reglas de resolución al leer la ficha (filas con Activo NULL, 0 o 1):

- **CLOSE o CAN** → `Activo = 0`. La fecha del cambio de estado (`changed_at`) se guarda como
  `Inactivo_desde`, de modo que el plazo de «ocultar» cuenta desde el cambio real. Si Maximo no
  la facilita, se usa la fecha de detección. Una OT ya inactiva conserva su `Inactivo_desde`
  salvo que llegue una fecha real del cambio: releer no reinicia el plazo ni la hace reaparecer.
  Si la OT cerrada nunca se vio en el listado de este cliente (`Ultima_vez_visto` vacía) y la
  fecha del cambio es utilizable, `Ultima_vez_visto` toma esa fecha: es el último instante en que
  la OT seguía en el listado de Maximo. Se guarda como el listado la escribe (hora local, segundos,
  sin desfase), nunca más tarde que la comprobación, nunca sustituye un valor existente y no se
  rellena sin fecha de cambio. No cambia la gracia (sigue contando desde `Inactivo_desde`), ni
  las OT verificadas fuera del listado, ni la desactivación por ausencia; si el listado ve la OT
  después, manda como hasta ahora.
- **Cualquier otro estado** → `Activo = 1` y `Inactivo_desde = NULL`, aunque la OT no venga por
  el listado.
- **Lectura sin estado** (vacío o fallo): `Activo` no cambia y solo se marca el intento
  (`Ultimo_intento_estado`).
- Una lectura más antigua que la última comprobación o que el último listado no sobrescribe nada.

### Invariantes (comprobados con pruebas T0 sintéticas)

1. **Sin oscilación.** Una OT cuyo estado en Maximo no cambia no alterna `Activo` entre ciclos
   consecutivos de listado + conciliación.
2. **La ausencia del listado no revierte una verificación.** `update_database_from_df` solo
   desactiva por ausencia si la OT no es una OT abierta verificada por lectura *después* de su
   última aparición en el listado. Una OT que se vio en el listado y luego sale sigue
   desactivándose; una OT con estado CLOSE/CAN se desactiva siempre. La ausencia nunca pone
   `Activo = 1`. Consecuencia conocida: una OT abierta verificada fuera del listado que se
   cierra después no se desactiva por ausencia (nunca estuvo en el listado); sigue activa hasta
   su siguiente lectura (hasta 24 horas) o hasta que otra fuente la cierre. Un listado observado *antes* de una lectura que cerró la
   OT demuestra que estuvo listada, pero no la reabre.
3. **La presencia en el listado** sigue poniendo `Activo = 1`, borrando `shared_history_imports`
   y `Inactivo_desde` (salvo el caso de listado anterior a un cierre verificado).
4. **OT ausente y nunca verificada** (sin lectura directa): comportamiento anterior; pasa a
   `Activo = 0` con la fecha de detección. Solo una fila con `Activo = 1` puede estar
   «verificada»: una fila NULL nunca pasó por una lectura de la ficha, aunque tenga una
   comprobación de estado importada, y se clasifica como siempre. Las OT del histórico
   compartido siguen sin clasificar hasta que se lean.

**Migración única `last_seen_from_change_v1`.** Al arrancar, las OT con `Activo = 0`, Seguimiento
CLOSE o CAN, `Ultima_vez_visto` vacía, `Inactivo_desde` y `Fecha_cambio_estado` informadas reciben
`Ultima_vez_visto = Fecha_cambio_estado` (misma hora local, a segundos). No toca el resto. Se
excluyen las filas sin `Inactivo_desde` (cerradas sin lectura directa): para ellas la visibilidad
usa `Ultima_vez_visto` como respaldo y rellenarla las haría reaparecer durante la gracia.

Efectos: la visibilidad y la gracia de **ocultar** se calculan con `Inactivo_desde` (o la última
aparición si no hay fecha). Los filtros no cambian. «? Estado desconocido» solo aparece en OT
nunca comprobadas. En el catálogo compartido solo las OT desconocidas adoptan un estado
compartido, como hasta ahora: una OT ya resuelta por lectura o listado no cambia por un aporte
más reciente de otro cliente hasta que se relea (decisión pendiente para los cierres).

## Qué entra en la cola

- **Desactivada** omite la lectura automática y la cola prioritaria.
- **Estado** comprueba:
  - **todas las OT con Activo NULL**, sea cual sea su Seguimiento (SAT EXT, SAT INT, RETENIDO,
    vacío…);
  - las OT que salieron del listado (Activo 0) en PDTE CONFIRMAR, EN TALLER, APPR, INPRG,
    DAR SALIDA o ISSUE;
  - las OT **verificadas fuera del listado** (Activo 1 con una lectura posterior a su última
    aparición): nada más avisará de que se cierren, así que se vuelven a leer tras la misma
    ventana de 24 horas.
  Las OT en CLOSE o CAN dejan de entrar.
- **Completa** aprovecha la visita a cada OT pendiente para completar las descripciones que
  faltan. Incluye también las OT activas con avería o descripción detallada pendientes. El
  listado XLS sigue aportando el estado de las activas.

Las instalaciones nuevas y las configuraciones anteriores a 1.8 empiezan en **Completa** para
que todos los equipos aporten datos a la carpeta compartida, incluso si antes solo se revisaban
estados o se habían desactivado todas las lecturas. MD respeta la modalidad guardada en 1.8.
La migración mantiene el cálculo del lote y el intervalo de 24 horas.

El contador «OT pendientes» incluye OT ocultas y todas las anteriores. En **Completa**, la cola
atiende primero las OT activas con descripciones pendientes. Después van las OT cuyo estado toca
comprobar. Dentro de cada grupo (descripciones de activas; estado) el orden es:

1. los intentos más antiguos primero (lo nunca intentado va delante);
2. con el mismo intento, presencia desconocida (Activo NULL), luego fuera del listado (Activo 0)
   y por último activas;
3. con todo igual, **la OT más reciente primero**: los números de OT crecen con el tiempo y se
   comparan como números (la 1000 va antes que la 999, sin suponer una longitud fija); un
   identificador no numérico se ordena después de los numéricos y, entre ellos, de mayor a menor
   texto.

El orden solo decide quién va antes: no cambia la ventana de 24 horas, el tamaño del lote ni la
frecuencia. Un intento más antiguo sigue pasando delante de una OT más reciente. Cada OT consume
como máximo una consulta a Maximo por lote.

**Ritmo.** El lote es de 5 y el intervalo automático por defecto, de 10 minutos. Con 534 OT de
presencia desconocida, sin fallos ni aciertos de caché: 107 ejecuciones (⌈534/5⌉), unas
17,8 horas. Cada OT se visita una sola vez dentro de la ventana de 24 horas. Las que resulten abiertas y
fuera del listado vuelven a la cola 24 horas después de su última lectura. Dato informativo: si
las 534 siguieran abiertas fuera del listado, en régimen estable la cola las releería a razón de
una vuelta completa (107 ejecuciones, unas 17,8 horas de cada 24 a intervalos de 10 minutos), de
modo que ocuparía la mayor parte del día. La caché compartida reduce las consultas.

Se esperan 24 horas desde la última comprobación del estado o un intento fallido (tanto de la
lectura automática como de la manual). Un fallo de identidad, una OT no encontrada o un estado
vacío dejan intacta la última observación válida y `Activo`. La avería y el detalle se marcan por
separado. Una lectura correcta, aunque esté vacía, evita volver a pedir ese campo
automáticamente. Los fallos de lectura de un campo conservan los resultados de los demás.
Cancelar la tarea conserva lo que ya se guardó.

## Una visita por OT

MD abre la OT una sola vez, comprueba su número y lee los campos pendientes en la misma ficha.
La descripción detallada se abre al final. Para añadir un campo en el futuro se amplía la
selección de campos en la cola, su lector de ficha abierta y su persistencia en SQLite y
caché. La navegación, el lote y la reserva se comparten.

La lectura de **Fecha de estado** desde `mx74-tb` es una hipótesis pendiente de validar en
Maximo Dev mediante T1 antes de depender de ella. MD prefiere la marca de tiempo de Dojo
(`dojovalue` de 13 dígitos en milisegundos). En su ausencia interpreta el texto de `title`,
`prekeyvalue` o `value` como fecha y hora locales. Ignora fechas anteriores a 1970,
futuras o que el equipo no pueda convertir, sin descartar el estado.
Se conserva en `Fecha_cambio_estado` en hora local. `Ultima_comprobacion_estado` indica cuándo
MD observó el estado y controla la espera de 24 horas. Si falta la fecha se conserva la de
ese mismo estado. Un cambio de estado sin fecha deja la fecha en blanco.

**Actualizar datos desde Maximo** en el menú contextual fuerza la lectura directa de estado,
fecha del cambio de estado, avería y detalle de las OT seleccionadas, incluso si ya estaban leídas
o eran no activas, y **resuelve si siguen activas**. Funciona también con la lectura automática
desactivada. La selección se fija al solicitar la acción. Una lectura manual nunca modifica la OT
en Maximo.

Al terminar, la barra de estado resume el resultado de cada OT (hasta tres y «y N más»), por
ejemplo «OT 123: CLOSE desde 02/12 09:30 → No activa», «OT 456: ISSUE → Activa en Maximo (fuera
de tu listado)» o «OT 789: no se pudo comprobar el estado; se conserva APPR». «Fuera de tu
listado» significa que la OT no figura en el último listado importado. El tooltip de la columna de
presencia indica la **Última comprobación** (`Ultima_comprobacion_estado`) o «nunca».

## Caché y aportes compartidos

MD aprovecha los aciertos de caché incluso después de agotar el lote de consultas a Maximo.
En un fallo de caché se toma una reserva para la visita, con los dos bloqueos que reconocen
los clientes anteriores. Se vuelve a comprobar la caché bajo la reserva y se verifica la
identidad de la OT antes de leer. La publicación comparte identificador de consulta y mantiene
los archivos de `estados` y `averias`, con reemplazo atómico por archivo. El dato opcional
`changed_at` expresa la fecha del cambio en UTC. `observed_at` determina la vigencia.

Cada conciliación correcta guarda en la base local la observación, su fecha y el resultado de
`Activo`. El estado y `changed_at` se publican como hasta ahora (mismo formato de aportes y de
`cambios-estado`, compatible con clientes antiguos): no se añade ningún campo. Si hay una carpeta
compartida se actualiza el aporte de la OT, también cuando el dato se ha reutilizado de la caché.
Sin carpeta configurada, la observación queda pendiente hasta que se habilite la sincronización.
Una publicación iniciada para un repositorio concreto solo se reintenta en ese repositorio o su respaldo.

Si la OT solo figuraba en el catálogo base se crea su aporte sin modificar la versión publicada.
Al incorporar una versión se compara la fecha del seguimiento de la base con la del aporte antes
de clasificar CLOSE o CAN. Gana la más reciente para la misma identidad. En empate se conserva
la base. Después, solo se sustituye el estado de una OT desconocida si la observación es posterior
a la última comprobación y a la última aparición local. La fecha de publicación del archivo no cuenta.

Los clientes toman el bloqueo de la ruta y el del archivo antes de leer, fusionar y reemplazar
el aporte de forma atómica. Si el archivo está ocupado, MD reintenta en otra sincronización del
historial sin volver a consultar Maximo. Si otro cliente ya guardó una observación igual o más
reciente, conserva ese estado.

Si la identidad, el destino o la observación local ya no coinciden, o el aporte tiene un formato
incompatible, MD descarta el evento de publicación tras tres intentos y registra un aviso.
Se conservan tanto la OT local como el aporte existente. Un bloqueo o un fallo de acceso
a la carpeta deja la publicación pendiente sin consumir esos intentos.

## Carpetas compartidas caídas: principal, respaldo y modo directo

Ninguna de las dos carpetas es un punto único de fallo. La **principal** configurada es siempre la
carpeta activa mientras responda; el respaldo solo se usa si la principal no responde.

| Disponibles | Carpeta activa | Registro `ruta.json` y bloqueos (`coordinacion`) |
| --- | --- | --- |
| Principal y respaldo | Principal (o el respaldo si quedó activo tras una caída, hasta restaurar) | En ambas: los bloqueos se toman en las dos, el registro vigente es el más reciente |
| Solo la principal | Principal | En la principal |
| Solo el respaldo | Respaldo | En el respaldo |
| Ninguna | Ninguna: modo directo | — |

- Todos los clientes aplican la misma regla a partir de lo que cada uno ve responder, por lo que
  clientes con la misma visibilidad eligen la misma carpeta (véanse las limitaciones); una carpeta
  caída nunca se recrea. Cada instancia sondea la disponibilidad de cada carpeta como mucho cada
  5 s (`AVAILABILITY_SECONDS`) y vuelve a sondear al fallar un bloqueo, para no acumular esperas de red
  con un servidor SMB inalcanzable.
- El arranque con el respaldo (o la principal) caído no falla si responde la otra. Solo si no
  responde ninguna MD trabaja en local.
- El registro mantiene las claves `primary`, `backup`, `active`, `switched_at` y `replicated_at`
  del formato 1.7.x. Añade `route_at` y, mientras dura un periodo con una sola carpeta,
  `degraded`; los clientes 1.7.x las ignoran. El formato de los archivos compartidos
  (`averias`, `estados`, `cambios-estado`, `catalogo`, `listado`) no cambia.
- **Sincronización al volver**: con las dos carpetas disponibles, `maintain` fusiona en ambos
  sentidos (primero respaldo → principal, luego principal → respaldo). Gana la observación más
  reciente de cada registro y, en un empate exacto, el contenido mayor, para que ambas converjan.
  No se borra nada y repetir la operación no cambia nada. Una observación con fecha más de 60 s en
  el futuro no gana ninguna fusión y una marca de ruta futura no silencia el mantenimiento. Cada
  sentido va en su propio intento: si uno falla se hace igualmente el otro, se registra un aviso y
  la ruta solo vuelve a la principal (y se retira `degraded`) cuando ambos terminan bien. Tras una
  caída se hace en el siguiente minuto; después se vuelve a la principal.
- **Registro**: una carpeta caída produce **una** línea de aviso sin traceback («Carpeta
  compartida de respaldo no disponible; se trabaja con la principal»), no una por ciclo.

**Ninguna carpeta disponible (modo directo).** `read_workorder_information` no aplaza el lote:
lee de Maximo con el presupuesto normal (límite de visitas, sin reservas compartidas), guarda el
resultado en la base local y anota las lecturas pendientes (`shared_history_state`, claves
`informacion:<OT>:<campo>`) solo de las OT con identidad local (número de serie, LAB-BAD) que se
han verificado contra la ficha de Maximo y de los campos realmente leídos; una ficha que no coincide
se descarta como en el modo compartido. Los estados siguen la cola de
publicaciones existente (`shared_state_outbox` y eventos `reconcile:`). Si una carpeta cae a mitad
del lote, se sigue con la que responda o, si no hay ninguna, de forma directa. Si el listado no
puede obtenerse de la compartida se descarga de Maximo. Si la coordinación está solo ocupada
(otro cliente sincronizando) el lote sí se aplaza, porque la carpeta existe.

**Al volver alguna carpeta** (se comprueba en cada sincronización): los estados pendientes se
publican con la cola ya existente y las lecturas locales (estado, avería, detalle) se publican
bajo la reserva de la OT con su fecha de lectura original, fusionando sobre el JSON crudo del
registro compartido: no se reescribe un registro con otra identidad (se descarta la lectura con un
aviso), solo gana un campo con observación más reciente y una fecha futura no gana. Se descartan
las lecturas que no pueden compartirse (sin número de serie o fuera de LAB-BAD). El marcador solo
se retira si no cambió mientras se publicaba. Repetir el volcado no duplica ni cambia nada. Si cae
otra vez la carpeta, lo pendiente se conserva. Si la ruta cambia justo al publicar una lectura ya
hecha, esta se encola y el registro lo indica («Ruta compartida cambiada…») en lugar de
«reservada por otro cliente».

Limitaciones:

- **Visibilidad parcial**: un cliente que ve solo una carpeta mientras otro ve ambas puede escribir
  brevemente en una carpeta distinta (los bloqueos se toman en todas las `coordinacion` que cada
  uno ve, así que se excluyen en la que comparten); la fusión posterior lo reconcilia.
- **Flota mixta 1.7.x**: un cliente 1.7.x sigue exigiendo el respaldo y su bloqueo `ruta.lock`
  vive allí, por lo que se excluye con los clientes nuevos mientras el respaldo responda; con el
  respaldo caído, el 1.7.x sigue sin poder trabajar. No es necesario actualizar todos a la vez,
  pero el beneficio completo requiere la versión nueva en todos los equipos.
- **Cerrojos huérfanos**: los bloqueos son del sistema (no por fecha); si un cliente cae con un
  bloqueo en una carpeta SMB, el servidor lo libera al cerrar la sesión, pero puede tardar. Mientras
  tanto el resto recibe «ocupado» y reintenta en el siguiente ciclo sin leer Maximo en directo.
- La comparación de registros iguales usa tamaño y fecha del archivo, como antes.

## «Actualizar datos desde Maximo»: el mismo flujo que la tarea de fondo

La acción manual (menú contextual sobre una o varias OT) es **la misma tubería** que la tarea de
fondo (`read_workorder_information`), con dos diferencias: lee siempre los tres campos de las OT
elegidas (estado y su fecha de cambio, avería y detalle, con resolución de `Activo`,
`Inactivo_desde` y `Ultima_comprobacion_estado`) sin límite de lote ni edad mínima, y **nunca sirve
desde la caché compartida**: siempre visita Maximo. La prioridad es MANUAL. Todo lo demás es común:

| Situación | Qué hace la lectura manual | Resultado por OT |
| --- | --- | --- |
| Carpeta disponible y OT con serie | Reserva la OT, verifica la identidad contra la ficha, guarda en local, publica `estados`/`averias` fusionando sobre el registro compartido (gana la observación más reciente) y el aporte de la OT | ficha compartida actualizada; «en parte» si algún campo ya tenía una lectura más reciente; «no se publica» si todos la tenían o si la ficha compartida es de otra identidad (aviso, sin encolar: nunca se reescribe) |
| Otro cliente tiene reservada la OT | Lee igualmente (lo ha pedido el usuario), guarda en local y deja la publicación en cola; no pierde el resultado | reservada por otro cliente: leída y guardada en local, se publicará después |
| Ninguna carpeta (o coordinación ocupada) | Lectura directa, guardado local y publicación en cola (`informacion:*` y cola de estados) | publicación en cola |
| La carpeta cambia o cae durante el lote | Se sigue la carpeta que responde; si no hay ninguna, modo directo. La lectura ya hecha se encola; si el fallo ocurre antes de leer, la misma OT se reintenta una vez al final del lote. Solo cuentan los fallos de la carpeta compartida: un error del navegador o de red de Maximo se propaga como siempre | publicación en cola |
| OT sin número de serie | Se lee y se guarda en local; nunca se comparte | guardada en local |
| La ficha de Maximo no coincide con la OT local | Se descarta la lectura (como en el modo compartido) | no se pudo leer |

La barra de estado resume por OT el resultado del estado y lo que ocurrió con la ficha compartida
(«· ficha compartida actualizada», «· publicación en cola», «· reservada por otro cliente…»).
La decisión de leer aunque la OT esté reservada es de la lectura manual; la de fondo respeta la
reserva y la deja para otro ciclo.

### Fecha de cambio de estado (`mx74-tb`)

`maximo_client.parse_status_change_time` es la parte pura que normaliza los atributos del campo a
ISO UTC: `dojovalue` con 13 dígitos (milisegundos desde la época, absolutos) y, si no, `title`,
`prekeyvalue` o `value` con `dd/mm/aa[aa] HH:MM[:SS]` (separadores `/`, `.` o `-`). **Suposición**:
la hora mostrada es la local de este equipo (la zona del usuario de Maximo), por lo que se interpreta
con `astimezone()`. Se ignoran fechas anteriores a 2000 o futuras (misma regla que `shared_history.usable`, así que nunca se publica un `changed_at` futuro). Sin fecha
válida se conserva el comportamiento anterior: la fecha de cambio es la de detección. El escenario T1
`wo_status_date` (`tools/md_t1_runner.py`) permite comprobar en MD Dev qué atributos expone el campo,
con solo su forma, antigüedad y `offset_hours` (horas enteras entre `dojovalue` y `value` leído como hora local de este equipo; 0 = misma zona, `n/a` si no se puede), nunca valores.

## Columna «Última vez visto»: comprobación fuera del listado

`Ultima_vez_visto` sigue significando solo «última vez que la OT apareció en el listado de este
cliente»: no se escribe nada en ella por una lectura directa, porque `_VERIFIED_OUTSIDE_LISTING`
(la cola de comprobaciones) y la desactivación por ausencia dependen de ese significado. Lo que
cambia es **solo la presentación**: cuando no hay fecha de listado que enseñar pero MD sabe cuándo
leyó la ficha, la celda muestra esa lectura (`Ultima_comprobacion_estado`).

La celda muestra la comprobación cuando (`db.CHECKED_OUTSIDE_LISTING`, que reutiliza
`_VERIFIED_OUTSIDE_LISTING` en vez de duplicarla):

- (a) `Ultima_vez_visto` es NULL y hay `Ultima_comprobacion_estado`; o
- (b) `Activo = 1` y la comprobación es posterior a `Ultima_vez_visto`.

Con `Activo = 0` y `Ultima_vez_visto` informada se conserva el valor del listado; si ambas fechas
son NULL la celda queda vacía. El formato es el de la columna (`dd/mm/aaaa HH:MM`, hora local). La
celda va en **cursiva**, con el color atenuado `muted` del tema (con contraste mínimo 4,5:1 sobre
las superficies, en los temas claro y oscuro y con los perfiles de legibilidad) y el tooltip
«Comprobada en Maximo, fuera del listado». Al cambiar de tema se reaplica sin reconstruir la tabla.

**Ordenación y filtros.** La columna se ordena por el texto que muestra (el mismo criterio que
antes de este cambio), de modo que lo que se ve y el orden coinciden; no hay filtros por esta
columna. No se modifican datos, cola, esquema ni tiempos. Limitación heredada: al ser texto
`dd/mm/aaaa`, el orden entre años distintos no es cronológico; se deja como estaba.

## Qué se aplica en la carpeta compartida (regla de aprovechamiento colectivo)

Regla: lo que un cliente averigua de más que la ficha compartida se aplica allí, sin pisar lecturas
más recientes. Comprobado con pruebas T0 (`tests/test_shared_enrichment.py`, carpetas temporales):

1. **Comprobación directa fuera del listado** (manual y de fondo): deja en `datos/.../estados`, en
   el aporte (`catalogo/aportes`) y en el evento `cambios-estado` la observación de estado más
   reciente, aunque el texto no cambie. Un segundo cliente la incorpora: con la OT desconocida
   (Activo NULL) por `sync_contributions`, y con la OT ya conocida (Activo 0/1) por `sync_states`,
   que actualiza `Seguimiento` y `Ultima_comprobacion_estado` sin tocar `Activo` ni
   `Ultima_vez_visto`. Con ello el cliente receptor puede mostrar la celda (a) o (b).
2. **Avería y detalle**: una lectura añade a la ficha compartida lo que no tenía y conserva una
   lectura compartida más reciente (`_merge_information`: solo gana la observación más nueva y se
   respeta la identidad); el cliente adopta la lectura más reciente.

### Información solo local que no llega nunca a la carpeta (análisis, no implementado)

Nada publica hoy lo que solo existe en la base local salvo una nueva lectura de esa OT:

- Lecturas hechas antes de habilitar la carpeta o antes de MD-INFO-03, o con la carpeta caída sin
  publicación encolada: no hay marca `informacion:*`, así que `flush_information` no las ve.
- `sync_contributions` publica el aporte de una OT **una sola vez** (`if not path.exists()`) y solo
  si no está en el catálogo base ni tiene aporte: lo que se lea después, o una OT que ya tenía
  aporte, no se republica. Además el aporte no alimenta `datos/averias` ni `datos/estados`, que son
  lo que consulta la lectura de fondo de los demás clientes (`seed_readings` no tiene llamadores).
- El estado entra en la bandeja `cambios-estado` solo si hay ruta compartida configurada en el
  momento de la lectura (`queue_state` sale sin ruta).
- OT sin número de serie o fuera de LAB-BAD nunca se comparten, por diseño.

**Barrido acotado local → compartida (propuesta).** Una función `sweep_local(cache, limit)` que
recorra las OT de LAB-BAD con serie y alguna lectura local (`Ultima_lectura_averia`,
`Ultima_lectura_detallada`, `Ultima_comprobacion_estado`), reconstruya los campos con
`_local_information` y los publique con `_merge_information` bajo `cache.reserve`. Requisitos:
idempotencia (marca por OT con la fecha local más reciente ya barrida, en `shared_history_state`),
«más reciente gana» y descarte de fechas futuras (ya cubiertos por `_merge_information`/`flush_information`),
identidad y serie verificadas (`local_identity`), y lotes pequeños por ciclo (p. ej. 20–50 OT) con
cursor persistente. Coste de E/S: por OT, 1–2 lecturas de JSON pequeños y, solo si hay diferencia,
1–2 escrituras atómicas; con unos miles de OT y lotes de 50 por ciclo de sincronización el barrido
completo se reparte en horas sin carga apreciable; una vez hecho solo tocan las marcas locales.
Alcance estimado: una función de ~60–80 líneas en `shared_history.py`, su llamada en el ciclo de
`ui_qt` junto a `sync_states` y unas 8–10 pruebas T0 (identidad distinta, más reciente en la
carpeta, carpeta caída, lote y cursor, idempotencia); del orden de medio día a un día de trabajo.

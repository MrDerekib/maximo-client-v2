# Selección del parte de reparación por rol

Validación del 30/11/2026. Con Almacén, el selector «Informes y programaciones» mostró
7 informes repartidos en dos páginas: 1–5 y 6–7. «Parte de reparación» estaba en la
segunda página, en la etiqueta de fila global R:5. El recorrido anterior solo buscaba R:1.
El número de fila y los identificadores mxNNN no identifican de forma estable el informe.

El nuevo selector (`browser_extension/report_selector.js`) se ejecuta en el contexto nativo
de Maximo y busca el nombre normalizado exacto. Vuelve al principio si el diálogo abre en
otra página, recorre la lista completa y solo selecciona una coincidencia única. Antes de
seleccionar se comprueba de nuevo que la página no cambió. No depende del nombre del rol.

Cada paso verifica la OT de origen. El coordinador comprueba además el trabajo de impresión,
la pestaña y la variante activa. No opera detrás de otro diálogo. Los cambios de página
se envían una vez y se espera su respuesta: un timeout no repite el clic a ciegas. Se detiene
si faltan controles de paginación, cambian los rangos o el catálogo, falta el informe o hay
varias coincidencias. El recorrido está limitado a 40 páginas y las esperas están acotadas.

MD inicia el mismo flujo de la extensión para imprimir y guardar PDF. Ambas salidas pasan
por este selector; Boixeres vuelve a ejecutarlo para cada copia, aunque el diálogo conserve
la segunda página al reabrirse. Los parámetros, la validación de la OT en BIRT, la unión de
las dos variantes PDF y las opciones del parte mantienen su recorrido existente.

## Evidencia

- En una sesión real headless con Almacén y la OT cerrada 4455362 se reprodujeron las dos
  páginas y el selector nuevo abrió «Página de solicitud» desde la segunda página.
- Pruebas de navegador sin conexión: DOM nativo, índices de fila variables, ambas ubicaciones,
  reapertura en segunda página, informe ausente o duplicado, otra OT y diálogo superpuesto.
- Pruebas de extensión: impresión HTML y PDF con ambos catálogos, respuestas tardías, timeout
  sin repetir navegación, cambios de trabajo, Boixeres y sus dos variantes, limpieza y unión PDF.

La prueba real confirmó la selección y apertura de la solicitud. No certifica aquí una salida
física de impresora ni un nuevo PDF generado de extremo a extremo; esas salidas se cubrieron
con pruebas locales. La generación real no se completó tras la interrupción del trabajo.

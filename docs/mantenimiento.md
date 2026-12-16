# Mantenimiento local al arrancar

La instancia principal inicia un hilo tras mostrar la ventana. En Windows solicita
prioridad de fondo para CPU y E/S (THREAD_MODE_BACKGROUND_BEGIN). Si Windows
rechaza ese modo, intenta reducir solo la prioridad de CPU. Al cerrar, se señala
la parada entre archivos y categorías y se espera al hilo hasta 300 ms.
El barrido solo admite la raíz local de la variante en ejecución, en una unidad
fija de Windows. Rechaza enlaces, junctions y otros puntos de reanálisis.
Si un ancestro de APP_ROOT es una junction, se omite todo el barrido y se registra
un aviso. No accede a los destinos compartidos ni termina procesos.

La función _checked repite la inspección de los ancestros y la resolución de
rutas antes de borrar cada elemento. El coste aumenta con el número de archivos
y la profundidad del árbol. Esta comprobación reduce el riesgo de que se haya
sustituido un directorio desde la inspección inicial.

| Elemento dentro de la raíz de la aplicación | Política |
| --- | --- |
| Perfiles de Edge de la aplicación | Más de 24 h y sin dueño activo. Se reconoce el prefijo y un UUID hexadecimal de 32 caracteres. |
| Directorios maximo-download- con UUID y archivos .crdownload en cache/downloads | Más de 24 h. Estos directorios se protegen por edad, sin marcador de dueño propio. |
| Temporales de informes en logs/diagnosticos-compartidos/informes | Más de 24 h, solo con el formato fecha-UUID.tmp. |
| Directorios .app-staging- con UUID | Más de 24 h, sin instalación gestionada en curso. |
| Copias app-previous-v | Se conserva sin caducidad la versión numérica más alta. En empate se prefiere la última modificación. Se protegen las copias en uso y se aplaza la poda si falta el ejecutable instalado o el de la copia más reciente. |
| cache/updates/qt-release | Se retira si el ejecutable instalado alcanza la versión descargada o si han pasado más de siete días desde la última modificación del árbol. |
| logs/update-installer.log | Al iniciar el aplicador, si alcanza 1 MiB, se rota y se mantienen dos copias. Puede superar ese tamaño durante la aplicación. |

Los plazos usan la modificación del elemento, salvo el cálculo sobre todo el árbol
del paquete. Los límites se ajustan en maintenance.py (TEMP_AGE, RELEASE_AGE y
la selección de copias en distributions) y update_installer.py (LOG_LIMIT y
LOG_COPIES). La retención de exportaciones tras el listado sigue siendo independiente.

El marcador .md-owner guarda el PID y el instante de creación del proceso.
Un perfil antiguo sin marcador se considera huérfano. Un marcador ilegible o
un proceso inaccesible se conservan por precaución. Un mutex por raíz coordina
el instalador, la preparación de la descarga y el barrido. El instalador y la
descarga esperan hasta 15 segundos por intento. El barrido no espera y libera
el mutex entre el paquete y las distribuciones gestionadas. La descarga queda
protegida durante la sesión que la preparó. El aplicador externo queda protegido
por apply-update.cmd y apply-update.owner, incluso dentro de files. Si un script
carece de marcador se protege el paquete hasta que el script supere siete días
desde su modificación. Después se aplican los criterios normales del paquete.
Un paquete protegido no impide revisar las copias anteriores ni los directorios
de instalación temporal, que el aplicador externo no utiliza. Para paquetes
sin .md-version se intenta leer la versión del único ejecutable del paquete.

maintenance.sweep_stale(dry_run=True) calcula candidatos sin borrarlos. Cada
categoría registra elementos completos y bytes lógicos de archivos. Un bloqueo
aplaza el borrado hasta otro arranque. Si el bloqueo aparece a mitad del borrado,
pueden quedar restos y contabilizarse bytes sin un elemento completo. La línea
de registro incluye el número de errores y el resumen, sin rutas ni identificadores.
No guardar archivos personales en las carpetas temporales gestionadas, ya que el
borrado de una carpeta incluye todo su contenido.

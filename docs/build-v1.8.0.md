# Maximo Desktop 1.8.0

## Compilación

La compilación y la publicación del ZIP las realiza el mantenedor. El código se integra en
`main` mediante una Pull Request desde `dev` y se prepara un borrador de release `v1.8.0`
al que se adjunta el paquete. No publicar el borrador sin el ZIP completo y la comprobación
del ejecutable.

Desde la carpeta `maximo-client-ui`, con `main` actualizado tras el merge:

```powershell
.\build_app.ps1
```

Paquete esperado:

`release/MaximoDesktop-1.8.0/MaximoDesktop-v1.8.0-windows.zip`

Si ya existe la carpeta de esa versión, repetir con `-Force`.

## Resumen mostrado al actualizar

Se obtiene del bloque `### Resumen` de 1.8.0 en `CHANGELOG.md`.

## Publicación

1. Adjuntar el ZIP al borrador de release `v1.8.0` en GitHub y publicarlo. El SHA-256 del ZIP
   debe figurar en la release, porque el actualizador lo comprueba.
2. El canal de la carpeta compartida lo publica automáticamente un cliente con la clave de
   publicación (`smb-release-publisher.dat`) después de descargar el ZIP desde GitHub. Escribe
   `MaximoDesktop-v1.8.0-<sha256>.zip` y `latest.json` firmado en:
   - `\\11DESCZC5087DQJ\MD-Compartido\actualizaciones\`
   - `\\11DESCZC5087DQM\Laboratorio Badalona\Indra\MD-Compartido\actualizaciones\`

   Copiar el ZIP a mano en esas carpetas no sirve: sin el manifiesto firmado, los clientes lo
   ignoran.

## Comprobación del paquete

1. Abrir el ejecutable y comprobar que indica 1.8.0 y conserva datos y preferencias.
2. Configuración → Datos y sincronización: comprobar «Información de OT» (un solo ajuste y un
   lote) y la opción de ocultar OT que ya no están en Maximo; con una configuración 1.7.x, la
   migración conserva el comportamiento equivalente.
3. Menú de una OT cerrada → «Actualizar datos desde Maximo»: queda inactiva, con su fecha de
   cierre, y completa la descripción.
4. Una OT activa fuera del listado muestra la fecha de comprobación en cursiva en «Última vez
   visto».
5. Con las carpetas reales: desconectar la principal y comprobar que se usa el respaldo; con
   ninguna disponible, comprobar que la actualización manual lee de Maximo y que al volver una
   carpeta se publican los resultados.

## Validaciones previas

- Pruebas locales (Qt offscreen, datos sintéticos) de ocultación, conciliación, información de
  OT, carpetas compartidas, cola y presentación.
- Diagnóstico T1 de solo lectura en MD Dev: el campo de fecha de cambio de estado (`mx74-tb`)
  expone milisegundos y texto `dd/mm/aa hh:mm:ss` en hora local del equipo.
- Pendiente de ejecutable: el comportamiento con las carpetas compartidas reales y con una OT
  cerrada real.

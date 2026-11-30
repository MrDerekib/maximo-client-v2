# Maximo Desktop 1.6.0

## Compilación

La compilación y la publicación del ZIP las realiza el mantenedor. El código de esta versión
se integra en `main` y se prepara un borrador de release `v1.6.0` para adjuntar el paquete.
No publicar el borrador sin el ZIP completo y la comprobación del ejecutable.

Desde la carpeta habitual `maximo-client-ui`:

```powershell
.\build_app.ps1
```

Paquete esperado:

`release/MaximoDesktop-1.6.0/MaximoDesktop-v1.6.0-windows.zip`

El script incluye los recursos de interfaz y extensión, entre ellos el nuevo selector paginado
de partes y el icono de OT SAT vinculada. No requiere instalar dependencias adicionales de UI.

## Resumen mostrado al actualizar

Se obtiene del bloque `### Resumen` de 1.6.0 en `CHANGELOG.md`. Distingue Almacén, los partes
compartidos con Técnico y los cambios de interfaz para todos los roles. Si se actualiza desde
una versión anterior a 1.5.0, se acumulan los resúmenes intermedios aún no vistos.

## Comprobación del paquete

1. Abrir el ejecutable y comprobar que indica 1.6.0 y conserva datos y preferencias.
2. Comprobar selección visible en Claro y progreso legible en SynthWave.
3. En Almacén, abrir la revisión de SAT interno con una OT y con varias. No ejecutar envíos
   reales como prueba sin disponer de OTs autorizadas para ello.
4. Revisar una operación pendiente: el aviso identifica paso y motivo y ofrece una única acción
   «Revisar y reintentar». Las OTs completadas se mantienen fuera del reenvío.
5. Abrir un vínculo SAT en Seguimiento y comprobar «Copiar OT SAT». No se ofrece abrir la OT
   de taller en Maximo porque puede pertenecer a otro laboratorio sin acceso desde LAB-BAD.
6. Probar impresión y PDF de una OT apta con Almacén, cuyo parte está en la segunda página.
   Repetir con Técnico cuando se disponga de sus credenciales. En Boixeres, revisar ambas copias.

## Validaciones previas

- Envío real de SAT interno: identidad, laboratorio, OT generada, estado ISSUE e historial.
- Selección real de «Parte de reparación» en la segunda página de Almacén y apertura de su
  Página de solicitud. La salida física y generación PDF completa con este rol quedan para
  la comprobación del ejecutable; no se simulan como si fueran una validación real terminada.
- Pruebas locales de recuperación, lotes, persistencia, temas, impresión/PDF y Boixeres.

Los detalles técnicos están en `docs/almacen-sat-interno.md` y `docs/seleccion-parte-reparacion.md`.
El prototipo de Outlook y las capturas privadas de validaciones quedan fuera de esta release.

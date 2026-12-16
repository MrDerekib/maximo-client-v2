# Pruebas: tiempos y cómo ejecutarlas

## Qué hacía lenta la batería

1. **Ventanas sin destruir.** Las pruebas Qt cierran sus ventanas con `deleteLater()` y
   `processEvents()`, pero fuera de un bucle de eventos eso **no ejecuta el borrado diferido**:
   cada ventana de cada prueba seguía viva (6 479 widgets tras `test_filters`). Cada cambio de hoja
   de estilos global (`QApplication.setStyleSheet`) vuelve a pulir **todos** los widgets vivos, así
   que el coste de cada cambio de tema crecía con las pruebas ya ejecutadas en el proceso (una sola
   prueba pasó de ~1 s a más de 30 s) y combinar módulos degradaba de forma cuadrática. Ese es el
   «bloqueo» al juntar `test_appearance`, `test_filters` y `test_theme_surfaces`.
   *Corrección:* `tests/__init__.py` destruye, al terminar cada prueba, las ventanas de nivel
   superior que esa prueba creó (`sendPostedEvents(None, DeferredDelete)`); las creadas en
   `setUpClass` o antes no se tocan.
2. **El cambio de tema es caro por naturaleza** (código de producción, no modificado): una llamada
   a `apply_application_theme` tarda ~1 s con una ventana principal (hasta ~2 s con muchos diálogos
   abiertos). Perfilado: ~60 % es el repolish de Qt y ~40 % son los filtros de eventos de Python
   instalados en la aplicación (`workorder_selection.eventFilter`, `ThemeControlPolisher`,
   `native_titlebar`), invocados ~55 000 veces por cambio de tema. Afecta también al usuario al
   cambiar de tema; se informa aparte.
3. **fsync por confirmación** en las bases temporales de `test_presence_resolution` (534 altas y
   534 lecturas con un commit cada una): bases de prueba con `synchronous=OFF` y alta en bloque.

## Reparto de la cobertura de temas

- `test_appearance`: la matriz completa tema × perfil (40) se comprueba **sin** repolish
  (`QApplication.setStyleSheet` parcheado: sin consulta, mismas celdas, misma selección, perfil,
  tema y altura de fila). Una prueba aparte aplica la hoja real en 5 combinaciones representativas.
- `test_theme_surfaces`: los 10 temas con la hoja real y todas las superficies abiertas, rotando los
  tres perfiles (los perfiles no dependen del tema; su paleta se prueba en `test_appearance`).

## Recomendaciones de ejecución

- Un módulo por proceso con `timeout` del shell; para varios módulos Qt, pocos por tanda (los tres
  más pesados juntos tardan ~65 s tras la corrección; antes no terminaban en 30 min).
- Medir con `python -m unittest --durations 10 tests.<modulo>`.
- Una prueba Qt nueva que cree ventanas no necesita limpieza propia; si mantiene una ventana entre
  pruebas, créala en `setUpClass`.
- Evitar `apply_application_theme` en bucles: es el coste dominante de cualquier prueba de UI.

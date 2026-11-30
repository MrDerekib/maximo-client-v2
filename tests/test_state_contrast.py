"""Visible state distinction across theme palettes and native rendered widgets."""
import tests
from unittest import TestCase
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication,QTableWidget,QTableWidgetItem,QWidget,QVBoxLayout
from appearance import THEME_PALETTES,PROFILES,effective_palette,contrast_ratio
from themed_progress import ThemedProgressBar,ThemedProgressDialog
from workorder_selection import WorkorderSelection
import ui_qt as qt


class StateContrastTests(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app=QApplication.instance() or QApplication([])

    def tearDown(self):
        qt.apply_application_theme(self.app,'light')
        self.app.processEvents()

    def test_state_colors_remain_distinct_and_text_readable_for_every_theme_and_profile(self):
        for theme,base in THEME_PALETTES.items():
            for profile in PROFILES:
                with self.subTest(theme=theme,profile=profile):
                    colors=effective_palette(base,profile)
                    for background in ('surface','subtle'):
                        self.assertGreaterEqual(contrast_ratio(colors['selection'],colors[background]),2)
                    self.assertGreaterEqual(contrast_ratio(colors['selection_text'],colors['selection']),4.5)
                    self.assertGreaterEqual(contrast_ratio(colors['progress_fill'],colors['control']),3)
                    self.assertGreaterEqual(contrast_ratio(colors['progress_text'],colors['progress_fill']),4.5)

    def test_rendered_progress_changes_from_empty_to_half_to_full_with_readable_text(self):
        for theme in ('light','synthwave84'):
            qt.apply_application_theme(self.app,theme)
            bar=ThemedProgressBar();bar.resize(420,30);bar.setRange(0,100)
            try:
                bar.show()
                for value in (0,50,100):
                    bar.setValue(value);self.app.processEvents()
                    image=bar.grab().toImage()
                    fill=image.pixelColor(20,7).name()
                    empty=image.pixelColor(image.width()-20,7).name()
                    self.assertEqual(fill,qt.ACTIVE_COLORS['control' if value==0 else 'progress_fill'])
                    self.assertEqual(empty,qt.ACTIVE_COLORS['progress_fill' if value==100 else 'control'])
                    expected=qt.ACTIVE_COLORS['progress_text' if value==100 else 'text']
                    if value!=50:
                        rendered={image.pixelColor(x,y).name() for x in range(150,270) for y in range(5,25)}
                        self.assertIn(expected,rendered)
                self.assertEqual(bar.alignment(),Qt.AlignCenter)
            finally:
                bar.close();bar.deleteLater();self.app.processEvents()

    def test_marked_rows_use_distinct_fill_and_keep_marks_after_theme_change(self):
        root=QWidget();layout=QVBoxLayout(root);table=QTableWidget(3,2)
        table.setAlternatingRowColors(True);table.setColumnWidth(0,180);table.setColumnWidth(1,300)
        for row in range(3):
            table.setItem(row,0,QTableWidgetItem('Activo'))
            table.setItem(row,1,QTableWidgetItem(f'DEMO-{row}'))
        selector=WorkorderSelection(table,root);selector.set_enabled(True)
        layout.addWidget(table);root.resize(600,220);root.show();self.app.processEvents()
        selector._set_rows({0})
        try:
            for theme in ('light','synthwave84'):
                qt.apply_application_theme(self.app,theme);self.app.processEvents()
                image=table.viewport().grab().toImage()
                first=table.visualRect(table.model().index(0,1))
                second=table.visualRect(table.model().index(1,1))
                selected=image.pixelColor(first.right()-12,first.center().y()).name()
                normal=image.pixelColor(second.right()-12,second.center().y()).name()
                self.assertEqual(selected,qt.ACTIVE_COLORS['selection'])
                self.assertGreaterEqual(contrast_ratio(selected,normal),2)
                self.assertEqual(selector.selected_rows(),[0])
        finally:
            root.close();root.deleteLater();self.app.processEvents()

    def test_download_dialog_keeps_its_range_and_uses_readable_bar(self):
        dialog=ThemedProgressDialog('Descargando','Cancelar',0,100)
        try:
            dialog.setValue(50)
            bar=dialog.findChild(ThemedProgressBar)
            self.assertIsNotNone(bar)
            self.assertEqual((bar.minimum(),bar.maximum(),bar.value()),(0,100,50))
        finally:
            dialog.deleteLater();self.app.processEvents()

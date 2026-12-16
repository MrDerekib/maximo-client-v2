import tests
from dataclasses import asdict
from unittest import TestCase
from unittest.mock import patch,Mock
from PySide6.QtGui import QIcon
from PySide6.QtTest import QTest
from appearance import (custom_legibility,default_custom_legibility,normalize_custom_legibility,
    effective_palette,THEME_PALETTES,contrast_ratio)
from config import AppConfig
from tests import test_filters as fixtures
import ui_qt as qt

class CustomLegibilityTests(TestCase):
    def test_config_compatibility_validation_and_round_trip(self):
        self.assertEqual(AppConfig().legibility_profile,"normal")
        self.assertEqual(AppConfig().legibility_custom,default_custom_legibility())
        for invalid in (None,[],"bad"):
            self.assertEqual(AppConfig(legibility_custom=invalid).legibility_custom,default_custom_legibility())
        self.assertEqual(normalize_custom_legibility({"text_size":99,"weight":"700","contrast":"yes"}),
            dict(default_custom_legibility(),text_size=20))
        self.assertEqual(normalize_custom_legibility({"text_size":1})["text_size"],12)
        options={"text_size":17,"weight":700,"contrast":True,"borders":False}
        cfg=AppConfig(legibility_profile="custom",legibility_custom=options)
        self.assertEqual(AppConfig(**asdict(cfg)).legibility_custom,options)

    def test_text_and_borders_are_independent_in_all_themes(self):
        for theme,base in THEME_PALETTES.items():
            normal=effective_palette(base,"normal")
            for text in (False,True):
                for borders in (False,True):
                    with self.subTest(theme=theme,text=text,borders=borders):
                        spec=custom_legibility({"text_size":15,"weight":400,"contrast":text,"borders":borders})
                        colors=effective_palette(base,spec)
                        self.assertEqual(spec.weight,400)
                        if not text:self.assertEqual(colors["text"],normal["text"])
                        if not borders:self.assertEqual(colors["border"],normal["border"])
                        for bg in ("canvas","surface","subtle","control","header"):
                            self.assertGreaterEqual(contrast_ratio(colors["text"],colors[bg]),7 if text else 4.5)
                            if borders:self.assertGreaterEqual(contrast_ratio(colors["border"],colors[bg]),3)

    def test_custom_preview_keeps_cells_marks_and_saves_restores_options(self):
        f=fixtures.FilterTests("runTest");f.setUp();self.addCleanup(f.doCleanups)
        with f.qt_window() as (w,_):
            cells=[w.table.item(i,1) for i in range(w.table.rowCount())]
            w._workorder_selector._toggle_row(w.table.model().index(0,0),qt.Qt.NoModifier)
            marks=w._workorder_selector.selected_rows()
            with patch("ui_qt.show_activity_dialog",return_value=Mock()),patch.object(w,"refresh_table") as refresh,patch("ui_qt.fetch_data") as fetch:
                w.legibility_combo.setCurrentIndex(w.legibility_combo.findData("custom"))
                self.assertFalse(w.custom_legibility_controls.isHidden())
                w.custom_text_size.setValue(17)
                w.custom_text_weight.setCurrentIndex(w.custom_text_weight.findData(400))
                w.custom_borders.setChecked(True)
                QTest.qWait(300)
                self.assertEqual(w.table.font().pixelSize(),17)
                self.assertEqual(qt.ACTIVE_LEGIBILITY.weight,400)
                self.assertTrue(qt.ACTIVE_LEGIBILITY.borders)
                self.assertFalse(qt.ACTIVE_LEGIBILITY.contrast)
                self.assertEqual(w._workorder_selector.selected_rows(),marks)
                self.assertEqual([w.table.item(i,1) for i in range(w.table.rowCount())],cells)
                fetch.assert_not_called();refresh.assert_not_called()
                options=w._custom_legibility_options()
                with patch("ui_qt.save_config"):self.assertTrue(w.save_settings(show_feedback=False))
                self.assertEqual(w.cfg.legibility_custom,options)
                w.legibility_combo.setCurrentIndex(w.legibility_combo.findData("normal"))
                self.assertTrue(w.custom_legibility_controls.isHidden())
                w.legibility_combo.setCurrentIndex(w.legibility_combo.findData("custom"))
                self.assertEqual(w._custom_legibility_options(),options)
                w.custom_text_size.setValue(20);w.custom_text_weight.setCurrentIndex(w.custom_text_weight.findData(700))
                w._load_config()
                self.assertEqual(w._custom_legibility_options(),options)
                self.assertEqual(w.table.font().pixelSize(),17)
                self.assertFalse(w.settings_dirty())
        with f.qt_window(AppConfig(legibility_profile="custom",legibility_custom=options)) as (w,_):
            self.assertEqual(w.table.font().pixelSize(),17)
            self.assertEqual(w._custom_legibility_options(),options)

    def test_burst_restarts_preview_and_save_flushes_last_value(self):
        f = fixtures.FilterTests("runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.qt_window(AppConfig(legibility_profile="custom")) as (w, _), \
                patch.object(qt, "show_activity_dialog"), \
                patch.object(qt, "apply_application_theme", wraps=qt.apply_application_theme) as apply:
            w.custom_text_size.setValue(16)
            QTest.qWait(120)
            w.custom_text_size.setValue(17)
            w.custom_borders.toggle()
            QTest.qWait(110)
            apply.assert_not_called()
            QTest.qWait(180)
            apply.assert_called_once()
            self.assertEqual(apply.call_args.args[-1], w._custom_legibility_options())
            w.custom_text_size.setValue(18)
            self.assertTrue(w.save_settings(show_feedback=False))
            self.assertEqual(w.table.font().pixelSize(), 18)
            self.assertFalse(w._preview_timer.isActive())
            self.assertEqual(apply.call_count, 2)
            w.custom_text_size.setValue(19)
            w._load_config()
            self.assertFalse(w._preview_timer.isActive())
            self.assertEqual(w.custom_text_size.value(), 18)

    def test_preview_uses_latest_controls_after_activity_processes_events(self):
        f = fixtures.FilterTests("runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.qt_window(AppConfig(theme="light")) as (w, _):
            def change_controls(*args, **kwargs):
                w._set_combo_value(w.theme_combo, "dark")
                w._set_combo_value(w.legibility_combo, "custom")
                w._set_combo_value(w.font_combo, "system")
                w.custom_text_size.setValue(19)
                return Mock()

            with patch.object(qt, "show_activity_dialog", side_effect=change_controls) as activity, \
                    patch.object(qt, "apply_application_theme", wraps=qt.apply_application_theme) as apply:
                w.preview_theme()
                activity.assert_called_once()
                apply.assert_called_once()
                self.assertEqual(qt.ACTIVE_THEME, "dark")
                self.assertEqual(qt.ACTIVE_PROFILE, "custom")
                self.assertEqual(qt.ACTIVE_FONT_PREFERENCE, w.font_combo.currentData())
                self.assertEqual(qt.ACTIVE_CUSTOM_LEGIBILITY["text_size"], 19)
                self.assertFalse(w._preview_timer.isActive())
                self.assertTrue(w.save_settings(show_feedback=False))
                self.assertEqual(w.cfg.theme, qt.ACTIVE_THEME)

    def test_discard_on_exit_stops_pending_preview(self):
        f = fixtures.FilterTests("runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.qt_window(AppConfig(legibility_profile="custom")) as (w, _), \
                patch.object(qt, "QMessageBox") as box, patch.object(w, "_save_window_state"), \
                patch.object(w, "_priority_coordinator", Mock(), create=True), \
                patch.object(qt.threading, "Thread"), patch.object(qt, "show_activity_dialog") as activity:
            save, discard, cancel = Mock(), Mock(), Mock()
            box.return_value.addButton.side_effect = [save, discard, cancel]
            box.return_value.clickedButton.return_value = discard
            w.custom_borders.toggle()
            self.assertTrue(w._preview_timer.isActive())
            w.closeEvent(Mock())
            self.assertTrue(w._closing)
            self.assertFalse(w._preview_timer.isActive())
            w.preview_theme()
            activity.assert_not_called()

    def test_failed_apply_invalidates_preview_even_when_palette_is_unchanged(self):
        f = fixtures.FilterTests("runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.qt_window(AppConfig(theme="light")) as (w, _), \
                patch.object(qt, "show_activity_dialog") as activity:
            app = qt.QApplication.instance()
            w.preview_theme()
            palette = app.palette()
            with patch.object(app._md_titlebar_styler, "refresh", side_effect=RuntimeError("after QSS")):
                with self.assertRaisesRegex(RuntimeError, "after QSS"):
                    qt.apply_application_theme(app, "light", custom_options={"text_size": 20})
            self.assertEqual(app.palette(), palette)
            self.assertEqual(qt.ACTIVE_CUSTOM_LEGIBILITY["text_size"], 20)
            w.preview_theme()
            self.assertEqual(activity.call_count, 2)
            self.assertEqual(qt.ACTIVE_CUSTOM_LEGIBILITY, w._custom_legibility_options())

    def test_preview_skips_only_successful_unchanged_application(self):
        f = fixtures.FilterTests("runTest")
        f.setUp()
        self.addCleanup(f.doCleanups)
        with f.qt_window() as (w, _), patch.object(qt, "show_activity_dialog") as activity:
            app = qt.QApplication.instance()
            w.preview_theme()
            w.preview_theme()
            activity.assert_called_once()
            palette = app.palette()
            palette.setColor(qt.QPalette.Window, qt.QColor("#123456"))
            app.setPalette(palette)
            w.preview_theme()
            self.assertEqual(activity.call_count, 2)
            qt.apply_application_theme(app, "dark" if qt.ACTIVE_THEME == "light" else "light")
            w.preview_theme()
            self.assertEqual(activity.call_count, 3)

    def test_sidebar_icon_disabled_mode_keeps_same_ink_without_enabling_delete(self):
        f=fixtures.FilterTests("runTest");f.setUp();self.addCleanup(f.doCleanups)
        with f.qt_window() as (w,_):
            self.assertFalse(w.delete_profile_button.isEnabled())
            for button in (w.save_profile_button,w.delete_profile_button):
                icon=button.icon()
                self.assertEqual(icon.pixmap(20,QIcon.Normal).toImage(),icon.pixmap(20,QIcon.Disabled).toImage())

"""Mantenimiento T0, exclusivamente sobre árboles sintéticos."""
import tests
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import local_guard
import maintenance as m
import update_installer
from tests.test_support import temporary_directory


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(temporary_directory()))
        self.root = self.temp / m.APP_FOLDER_NAME
        self.enterContext(patch.object(m, "APP_ROOT", self.root))
        if os.name == "nt":
            self.drive = self.enterContext(patch.object(m.ctypes.windll.kernel32, "GetDriveTypeW", return_value=3))
        self.now = time.time()
        self.profiles = self.root / "cache/edge-profiles"
        self.downloads = self.root / "cache/downloads"
        self.reports = self.root / "logs/diagnosticos-compartidos/informes"
        self.release = self.root / "cache/updates/qt-release"
        self.installed = self.root / "app" / m.EXE

    def age(self, path, days=2):
        os.utime(path, (self.now - days * m.DAY,) * 2)
        return path

    def file(self, path, days=2):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"abc")
        return self.age(path, days)

    def folder(self, path, days=2):
        self.file(path / "nested/file", days)
        self.age(path / "nested", days)
        return self.age(path, days)

    def test_retention_and_summary(self):
        old = [self.folder(self.profiles / ("maximo-" + name + "-" + "a"*32))
               for name in ("edge", "ot", "information", "update", "warehouse", "t1")]
        report = "2001-02-03-" + "f"*32 + ".tmp"
        old += [self.folder(self.downloads / ("maximo-download-" + "b"*32)),
                self.file(self.downloads / "x.crdownload"), self.file(self.reports / report)]
        kept = [self.folder(self.profiles / ("maximo-edge-" + "b"*32), 1),
                self.folder(self.profiles / "maximo-edge-other"),
                self.folder(self.downloads / ("maximo-download-" + "c"*32), 0),
                self.file(self.downloads / "y.crdownload", 0), self.file(self.reports / "other.tmp"),
                self.file(self.reports / report.replace("f", "b"), 0)]
        planned = m.sweep_stale(self.now, dry_run=True)
        self.assertTrue(all(path.exists() for path in old))
        self.assertEqual(planned["profiles"], {"count": 6, "bytes": 18})
        self.assertEqual(planned["downloads"], {"count": 2, "bytes": 6})
        self.assertEqual(planned["reports"], {"count": 1, "bytes": 3})
        self.assertEqual(m.sweep_stale(self.now), planned)
        self.assertFalse(any(path.exists() for path in old))
        self.assertTrue(all(path.exists() for path in kept))
        self.assertFalse(any(sum(item.values()) for item in m.sweep_stale(self.now).values()))

    @unittest.skipUnless(os.name == "nt", "Unidades de Windows")
    def test_unc_and_non_fixed_drive_rejected_before_filesystem_access(self):
        unc = Path(r"\\synthetic.invalid\share") / m.APP_FOLDER_NAME
        with patch.object(Path, "lstat", side_effect=AssertionError):
            with self.assertRaisesRegex(ValueError, "Raíz local"):
                m._checked(unc, unc)
            self.drive.assert_not_called()
            self.drive.return_value = 2
            with self.assertRaisesRegex(ValueError, "unidad local fija"):
                m._checked(self.root, self.root)
            self.drive.assert_called_once_with(self.root.anchor)

    def test_ancestor_junction_logs_once(self):
        self.root.mkdir()
        original = m._is_link
        with patch.object(m, "_is_link", side_effect=lambda p: p == self.temp or original(p)), \
                self.assertLogs(level="WARNING") as logs:
            m.sweep_stale(self.now)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("junction", logs.output[0])

    def test_real_owner_and_cleanup(self):
        import maximo_client as client
        with patch.object(client, "EDGE_PROFILE_DIR", self.profiles):
            profile = Path(client.create_edge_profile("maximo-ot-"))
        self.assertTrue(local_guard.owner_alive(profile / local_guard.OWNER))
        self.age(profile)
        m.sweep_stale(self.now)
        self.assertTrue(profile.exists())
        self.assertTrue(client.cleanup_edge_profile(profile))
        self.assertFalse(profile.exists())

    def test_reused_dead_unknown_and_invalid_owner(self):
        for i, value in enumerate((None, 42, PermissionError(), 123)):
            profile = self.folder(self.profiles / ("maximo-edge-" + str(i)*32))
            (profile / local_guard.OWNER).write_text("123 123" if i != 3 else "bad")
            self.age(profile)
            with patch.object(local_guard, "_process_start", return_value=value,
                              side_effect=value if i == 2 else None):
                m.sweep_stale(self.now)
            self.assertEqual(profile.exists(), i >= 2)

    def test_links_at_root_child_and_inside(self):
        profile = self.folder(self.profiles / ("maximo-edge-" + "e"*32))
        original = m._is_link
        for link in (self.root, self.root / "cache", profile, profile / "nested"):
            with patch.object(m, "_is_link", side_effect=lambda p: p == link or original(p)):
                m.sweep_stale(self.now)
            self.assertTrue((profile / "nested/file").exists())
        outside = self.file(self.temp / "outside")
        with self.assertRaises(ValueError):
            m._checked(outside, self.root)
        for root in ("", "relative", self.root.anchor, self.temp):
            with patch.object(m, "APP_ROOT", root):
                self.assertFalse(any(v["count"] for v in m.sweep_stale(self.now).values()))
        self.assertTrue(outside.exists())

    @unittest.skipUnless(os.name == "nt", "Junction de Windows")
    def test_real_junction(self):
        import _winapi
        target = self.folder(self.temp / "outside")
        self.profiles.mkdir(parents=True)
        link = self.profiles / ("maximo-edge-" + "e"*32)
        _winapi.CreateJunction(str(target), str(link))
        try:
            self.assertTrue(m._is_link(link))
            m.sweep_stale(self.now + 3*m.DAY)
            self.assertTrue((target / "nested/file").exists() and link.exists())
        finally:
            link.rmdir()

    @unittest.skipUnless(os.name == "nt", "Bloqueo de Windows")
    def test_locked_profile_is_preserved_whole(self):
        profile = self.folder(self.profiles / ("maximo-ot-" + "c"*32))
        locked = self.file(profile / "z")
        self.age(profile)
        with locked.open("rb"):
            m.sweep_stale(self.now)
            self.assertTrue((profile / "nested/file").exists())
            self.assertTrue(locked.exists())
        self.assertEqual(m.sweep_stale(self.now)["profiles"]["count"], 1)

    def test_locked_file_and_category_error(self):
        locked = self.file(self.downloads / "locked.crdownload")
        other = self.file(self.downloads / "other.crdownload")
        original = Path.unlink
        def unlink(path):
            if path == locked:
                raise PermissionError
            original(path)
        with patch.object(Path, "unlink", unlink), patch.object(m, "PROFILE", None):
            self.profiles.mkdir()
            (self.profiles / "entry").touch()
            self.assertEqual(m.sweep_stale(self.now)["downloads"], {"count": 1, "bytes": 3})
        self.assertTrue(locked.exists())
        self.assertFalse(other.exists())
        self.assertEqual(m.sweep_stale(self.now)["downloads"]["count"], 1)

    def test_versions_stage_rollback_and_in_use(self):
        old = self.folder(self.root / "app-previous-v1.9.9")
        newest = self.folder(self.root / "app-previous-v1.10.0-deadbeef")
        used = self.folder(self.root / "app-previous-v1.8.0")
        running = self.file(used / m.EXE)
        stale = self.folder(self.root / (".app-staging-" + "c"*32))
        recent = self.folder(self.root / (".app-staging-" + "d"*32), 0)
        with patch.object(m, "installation_guard", side_effect=OSError):
            m.sweep_stale(self.now)
        self.assertTrue(stale.exists())
        self.assertEqual(m.sweep_stale(self.now)["staging"]["count"], 1)
        self.assertTrue(old.exists())
        self.file(self.installed)
        self.assertEqual(m.sweep_stale(self.now)["previous"]["count"], 0)
        self.file(newest / m.EXE)
        with patch.object(m.sys, "executable", str(running)):
            plan = m.sweep_stale(self.now, dry_run=True)
            self.assertEqual(plan["previous"], {"count": 1, "bytes": 3})
            self.assertTrue(old.exists())
            self.assertEqual(m.sweep_stale(self.now), plan)
        self.assertFalse(old.exists())
        self.assertTrue(all(p.exists() for p in (newest, recent, running, used / "nested/file")))

    def test_release_version_and_age(self):
        self.file(self.installed)
        self.folder(self.release)
        tag = self.release / ".md-version"
        with patch("managed_install_qt.executable_file_version", return_value=(1, 8, 0, 0)):
            tag.write_text("v1.9.0")
            m.sweep_stale(self.now)
            self.assertTrue(tag.exists())
            tag.write_text("v1.8.0")
            plan = m.sweep_stale(self.now, dry_run=True)
            self.assertEqual(plan["release"]["count"], 1)
            self.assertTrue(tag.exists())
            self.assertEqual(m.sweep_stale(self.now), plan)
        self.folder(self.release, 8)
        self.assertEqual(m.sweep_stale(self.now)["release"]["count"], 1)

    def test_legacy_script_has_grace_period_independent_of_distributions(self):
        stale = self.folder(self.root / (".app-staging-" + "c"*32))
        script = self.file(self.release / "files/apply-update.cmd", 6)
        self.age(script.parent, 10)
        self.age(self.release, 10)
        self.file(self.installed)
        tag = self.release / ".md-version"
        tag.write_text("v1.7.0")
        with patch("managed_install_qt.executable_file_version", return_value=(1, 8, 0, 0)):
            m.sweep_stale(self.now)
            self.assertTrue(script.exists())
            self.assertFalse(stale.exists())
            m.sweep_stale(self.now + 2*m.DAY)
            self.assertFalse(script.exists())

    def test_live_download_protects_package(self):
        self.folder(self.release)
        local_guard.mark_owner(self.release)
        m.sweep_stale(self.now + 12*m.DAY)
        self.assertTrue(self.release.exists())

    def test_applicator_owner_protects_only_while_alive(self):
        source = self.folder(self.release / "files/package")
        self.file(self.installed)
        with patch.object(update_installer, "LOG_DIR", self.temp), \
                patch.object(update_installer.subprocess, "Popen") as launch:
            launch.return_value.pid = os.getpid()
            update_installer.start_update(self.installed, source)
        script = source.parent / "apply-update.cmd"
        self.assertTrue(script.exists())
        self.assertTrue(local_guard.owner_alive(script.with_suffix(".owner")))
        m.sweep_stale(self.now + 12*m.DAY)
        self.assertTrue(script.exists())
        with patch.object(local_guard, "_process_start", return_value=None):
            self.assertEqual(m.sweep_stale(self.now + 12*m.DAY)["release"]["count"], 1)

    def test_installer_rotation(self):
        log = self.temp / "update-installer.log"
        with patch.object(update_installer, "LOG_LIMIT", 3):
            for value in ("aaa", "bbb", "ccc"):
                log.write_text(value)
                update_installer._rotate_log(log)
        self.assertEqual((self.temp / (log.name + ".1")).read_text(), "ccc")
        self.assertEqual((self.temp / (log.name + ".2")).read_text(), "bbb")
        self.assertFalse((self.temp / (log.name + ".3")).exists())

    @unittest.skipUnless(os.name == "nt", "Mutex de instalación de Windows")
    def test_concurrent_install_skips_staging(self):
        stage = self.folder(self.root / (".app-staging-" + "a"*32))
        with local_guard.installation_guard():
            worker = threading.Thread(target=m.sweep_stale, args=(self.now,))
            worker.start()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertTrue(stage.exists())
        self.assertEqual(m.sweep_stale(self.now)["staging"]["count"], 1)

    def test_background(self):
        entered, finish, done = threading.Event(), threading.Event(), threading.Event()

        def sweep(*, stop):
            entered.set()
            finish.wait(3)
            done.set()
        with patch.object(m, "sweep_stale", sweep):
            shutdown = m.start_sweep()
            self.assertTrue(entered.wait(2))
            self.assertFalse(done.is_set())
            finish.set()
            self.assertTrue(done.wait(2))
            shutdown()

    def test_stop_during_remove_skips_other_entries_and_categories(self):
        stop = threading.Event()
        files = [self.file(self.downloads / f"{n}.crdownload") for n in range(2)]
        report = self.file(self.reports / ("2001-02-03-" + "f"*32 + ".tmp"))
        original = Path.unlink

        def unlink(path):
            original(path)
            stop.set()

        with patch.object(Path, "unlink", unlink), patch.object(m.logging, "info") as log:
            m.sweep_stale(self.now, stop=stop)
            log.assert_not_called()
        self.assertEqual(sum(p.exists() for p in files), 1)
        self.assertTrue(report.exists())

    def test_shutdown_signals_worker_and_joins_even_if_priority_fails(self):
        entered, finished = threading.Event(), threading.Event()

        def run(*, stop):
            entered.set()
            if stop.wait(3):
                finished.set()

        with patch.object(m, "_background_priority", side_effect=OSError), patch.object(m, "sweep_stale", run):
            shutdown = m.start_sweep()
            self.assertTrue(entered.wait(2))
            shutdown()
            self.assertTrue(finished.is_set())

    def test_main_starts_only_after_show_for_primary_and_stops(self):
        with patch.object(m.logging, "basicConfig"), patch.object(m.logging.Logger, "addHandler"):
            import ui_qt as ui
        names = ("QApplication", "load_config", "apply_application_theme", "show_activity_dialog",
                 "redirect_to_managed_install", "LocalOpenBridge", "initialize_shared_cache_defaults",
                 "MaximoDesktopWindow", "register_protocol_handler", "distributed_executable", "start_sweep")
        mocks = {name: MagicMock() for name in names}
        mocks["redirect_to_managed_install"].return_value = False
        events = []
        mocks["MaximoDesktopWindow"].return_value.show.side_effect = lambda: events.append("show")
        mocks["start_sweep"].side_effect = lambda: events.append("start") or (lambda: events.append("stop"))
        mocks["QApplication"].return_value.exec.side_effect = lambda: events.append("exec") or 0
        with patch.multiple(ui, **mocks):
            mocks["LocalOpenBridge"].return_value.is_primary = False
            self.assertEqual(ui.main(), 0)
            mocks["start_sweep"].assert_not_called()
            mocks["LocalOpenBridge"].return_value.is_primary = True
            self.assertEqual(ui.main(), 0)
        mocks["start_sweep"].assert_called_once_with()
        self.assertEqual(events, ["show", "start", "exec", "stop"])

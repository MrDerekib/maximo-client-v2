import tests
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import unittest
from unittest.mock import patch
import zipfile

from shared_diagnostics import DiagnosticLogHandler, Diagnostics, read_clients
from tests.test_support import temporary_directory


class SharedDiagnosticsTests(unittest.TestCase):
    def make_diagnostics(self, root):
        diagnostics = Diagnostics(root / "local", root / "config")
        diagnostics.active = True
        return diagnostics

    def test_errors_are_grouped_and_share_only_allowlisted_context(self):
        with temporary_directory() as folder:
            root = Path(folder)
            diagnostics = self.make_diagnostics(root)
            record = {
                "event": "ot_error", "action": "receive_sat_internal", "ot": "1234567",
                "step": "Confirmar acción", "error_type": "TimeoutException", "attempt": 1,
                "message": "BMXZZ7123I password=secret; avería privada", "context": {"cookie": "sensitive"},
            }
            diagnostics.journal(record)
            diagnostics.journal(dict(record, ot="7654321", attempt=2))
            raw = next((root / "local/errores").glob("*.json")).read_text(encoding="utf-8")
            report = json.loads(raw)
            self.assertEqual(report["count"], 2)
            self.assertEqual(report["event"]["ot"], "7654321")
            self.assertEqual(report["event"]["codes"], ["BMXZZ7123I"])
            self.assertEqual(report["event"]["step"], "Confirmar acción")
            for secret in ("secret", "privada", "sensitive", "password", "cookie"):
                self.assertNotIn(secret, raw)

            with patch("shared_diagnostics.diagnostics", diagnostics):
                handler = DiagnosticLogHandler()
                handler.handle(logging.LogRecord(
                    "root", logging.ERROR, "updater.py", 10, "contraseña sensible", (), None, "run_update"))
            raw_reports = [p.read_text(encoding="utf-8") for p in (root / "local/errores").glob("*.json")]
            self.assertEqual(len(raw_reports), 2)
            self.assertTrue(all("contraseña sensible" not in text for text in raw_reports))

    def test_reports_are_kept_locally_and_published_once_each_root_recovers(self):
        with temporary_directory() as folder:
            root = Path(folder)
            diagnostics = self.make_diagnostics(root)
            primary, backup = root / "primary", root / "backup"
            backup.mkdir()
            image = root / "nombre-personal.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"test")
            report = diagnostics.report("Fallo al confirmar la OT", [image], (primary, backup))
            yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            self.assertEqual(diagnostics.publish((primary, backup), {
                "cache": "Respaldo activo", "last_update": yesterday,
            }), [primary])
            primary.mkdir()
            self.assertEqual(diagnostics.publish((primary, backup), {
                "cache": "Principal activa", "last_update": None,
            }), [])
            rows, locations, accessible = read_clients((primary, backup))
            self.assertTrue(accessible)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["cache"], "Principal activa")
            self.assertEqual(rows[0]["last_update"], yesterday)
            for share in primary, backup:
                upload = next((share / "diagnosticos/md-v1").glob(f"*/informes/*{report}.zip"))
                with zipfile.ZipFile(upload) as archive:
                    self.assertEqual(archive.namelist(), ["descripcion.txt", "captura-1.png"])
                    self.assertIn(b"Fallo al confirmar", archive.read("descripcion.txt"))
            another = root / "another"
            another.mkdir()
            diagnostics.publish((another,))
            self.assertFalse(list(another.glob("diagnosticos/md-v1/*/informes/*.zip")))
            with patch("shared_diagnostics._write_copy") as copy:
                diagnostics.publish((primary, backup))
                copy.assert_not_called()

    def test_retention_removes_old_local_and_published_activity(self):
        with temporary_directory() as folder:
            root = Path(folder)
            share = root / "share"
            share.mkdir()
            diagnostics = self.make_diagnostics(root)
            now = datetime.now(timezone.utc)
            with patch("shared_diagnostics._now", return_value=now - timedelta(days=31)):
                diagnostics.observe({"event": "list_failed", "reason": "timeout"}, error=True)
                diagnostics.publish((share,), {"cache": "Principal activa"})
            diagnostics.publish((share,), {"cache": "Principal activa"})
            self.assertEqual(len(list((root / "local" / "actividad").glob("*.json"))), 1)
            self.assertFalse(list((root / "local" / "errores").glob("*.json")))
            self.assertFalse(list(share.glob("diagnosticos/md-v1/*/errores/*.json")))


if __name__ == "__main__":
    unittest.main()

import tests
from base64 import b64encode
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
import os
import zipfile

from release_signing import generate_keys
from shared_cache import atomic_json, exclusive
from shared_release import publish_release, read_shared_release
from tests.test_support import temporary_directory
from ui_qt import MaximoDesktopWindow
from update_checker import LatestRelease, download_release_asset


@skipUnless(os.name == "nt", "Usa la firma nativa de Windows")
class SharedReleaseTests(TestCase):
    def setUp(self):
        context = temporary_directory()
        self.root = Path(context.__enter__())
        self.addCleanup(context.__exit__, None, None, None)
        self.primary = self.root / "principal"
        self.backup = self.root / "respaldo"
        for root in self.primary, self.backup:
            (root / "actualizaciones").mkdir(parents=True)
        self.roots = self.primary, self.backup
        self.key = self.root / "private.dat"
        self.key.touch()
        self.asset = self.root / "original.zip"
        with zipfile.ZipFile(self.asset, "w") as archive:
            archive.writestr("MaximoDesktop/MaximoDesktop.exe", b"fixture")
        url = "https://github.com/MrDerekib/maximo-client-v2/releases"
        self.release = LatestRelease(
            "v9.1.0", url + "/tag/v9.1.0", "", url + "/download/v9.1.0/app.zip",
            "sha256:" + sha256(self.asset.read_bytes()).hexdigest(), "Notas", self.asset.stat().st_size,
        )
        public, private = generate_keys()
        for patcher in (
            patch("shared_release.TRUSTED_RELEASE_KEYS", (b64encode(public).decode(),)),
            patch("shared_release.load_private", return_value=private),
            patch("shared_release.UPDATE_CACHE_DIR", self.root / "cache"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def publish(self):
        with patch("shared_release.fetch_release_archive", side_effect=lambda release, dest, **kw: dest.write_bytes(self.asset.read_bytes())) as fetch:
            return publish_release(self.release, self.roots, key_path=self.key), fetch.call_count

    def test_only_one_publisher_and_resync_without_downloading_again(self):
        lock = self.backup / "actualizaciones" / "publicar.lock"
        with exclusive(lock):
            self.assertEqual(self.publish(), ((), 0))
        self.assertEqual(self.publish()[1], 1)
        backup = self.backup / "actualizaciones"
        cached = read_shared_release((self.backup,))
        (backup / "latest.json").unlink()
        cached.smb_path.unlink()
        self.assertEqual(self.publish(), ((backup,), 0))
        self.assertEqual(read_shared_release((self.backup,)).asset_digest, self.release.asset_digest)

    def test_bad_manifest_and_tampered_zip_are_rejected(self):
        self.publish()
        import json
        latest_pointer = self.primary / "actualizaciones" / "latest.json"
        envelope = json.loads(latest_pointer.read_text(encoding="utf-8"))
        envelope["release"]["notes"] = "Contenido alterado"
        atomic_json(latest_pointer, envelope)
        with self.assertLogs(level="WARNING"):
            alternate = read_shared_release(self.roots)
        self.assertEqual(alternate.smb_path.parent, self.backup / "actualizaciones")
        original = alternate.smb_path.read_bytes()
        alternate.smb_path.write_bytes(bytes((original[0] ^ 1,)) + original[1:])
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            download_release_asset(alternate, self.root / "install")

    def test_github_failure_offers_verified_smb_and_copies_locally(self):
        self.publish()
        cfg = SimpleNamespace(shared_cache_root=str(self.primary), shared_cache_backup=str(self.backup))
        window = SimpleNamespace(cfg=cfg)
        with patch("ui_qt.fetch_latest_release", side_effect=OSError("TLS")), patch("ui_qt.time.sleep"), self.assertLogs(level="WARNING"):
            shared = MaximoDesktopWindow._fetch_latest_release_with_retry(window)
        self.assertEqual(shared.tag, self.release.tag)
        alternative = read_shared_release(self.roots, expected=shared, exclude=shared.smb_path)
        self.assertEqual(alternative.smb_path.parent, self.backup / "actualizaciones")
        extracted = download_release_asset(shared, self.root / "install")
        self.assertTrue((extracted / "MaximoDesktop.exe").is_file())

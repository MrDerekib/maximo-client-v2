"""Windows release mirror with a pinned publisher and independent SMB copies."""
from base64 import b64decode, b64encode
from contextlib import contextmanager, ExitStack
from dataclasses import replace
from datetime import datetime
import hashlib
import json
import logging
from pathlib import Path
import re
from urllib.parse import urlsplit

from app_paths import CONFIG_DIR, UPDATE_CACHE_DIR, create_unique_directory
from release_signing import load_private, sign, verifies
from release_trust import TRUSTED_RELEASE_KEYS
from shared_cache import CacheBusy, atomic_json, exclusive
from shared_replica import _write_copy
from update_checker import LatestRelease, fetch_release_archive, is_newer

CHANNEL = "actualizaciones"
PUBLISHER_KEY = CONFIG_DIR / "smb-release-publisher.dat"
_TAG = re.compile(r"v\d+\.\d+\.\d+(?:\.\d+)?")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_REPO = "/MrDerekib/maximo-client-v2/releases"
_MAX_SIZE = 2 * 1024**3


def _canonical(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _zip_name(payload):
    return f"MaximoDesktop-{payload['tag']}-{payload['digest'][7:]}.zip"


def _official_url(url, suffix):
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "github.com"
            and parsed.path.startswith(f"{_REPO}/{suffix}")
            and not parsed.query and not parsed.fragment)


def _payload(release):
    if (not _TAG.fullmatch(release.tag) or not _DIGEST.fullmatch(release.asset_digest)
            or not 0 < release.asset_size <= _MAX_SIZE
            or not _official_url(release.asset_url, f"download/{release.tag}/")
            or not urlsplit(release.asset_url).path.lower().endswith(".zip")
            or release.html_url != f"https://github.com{_REPO}/tag/{release.tag}"):
        raise ValueError("La release de GitHub no contiene un ZIP oficial verificable.")
    return {"schema": 1, "tag": release.tag, "size": release.asset_size,
            "digest": release.asset_digest, "url": release.asset_url,
            "page": release.html_url, "notes": release.notes[:100_000]}


def _verify(envelope):
    payload = envelope["release"]
    signature = b64decode(envelope["signature"], validate=True)
    data = _canonical(payload)
    if not any(verifies(b64decode(key), data, signature) for key in TRUSTED_RELEASE_KEYS):
        raise ValueError("Actualización SMB sin una firma autorizada.")
    if payload["schema"] != 1:
        raise ValueError("Versión de manifiesto SMB desconocida.")
    release = LatestRelease(
        payload["tag"], payload["page"], datetime.now().isoformat(timespec="minutes"),
        asset_url=payload["url"], asset_digest=payload["digest"], notes=payload["notes"],
        asset_size=payload["size"],
    )
    if _payload(release) != payload:
        raise ValueError("Manifiesto de actualización SMB inválido.")
    return release


def _read(channel):
    with (channel / "latest.json").open("rb") as stream:
        content = stream.read(700_001)
    if len(content) > 700_000:
        raise ValueError("Manifiesto de actualización SMB demasiado grande.")
    envelope = json.loads(content)
    release = _verify(envelope)
    archive = channel / _zip_name(envelope["release"])
    if archive.stat().st_size != release.asset_size:
        raise ValueError("El ZIP compartido no tiene el tamaño esperado.")
    return replace(release, smb_path=archive), envelope


def _candidate(channel):
    try:
        return _read(channel)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        logging.warning("No se pudo validar la actualización en %s", channel, exc_info=True)
        return None


def read_shared_release(roots, *, expected=None, exclude=None):
    latest = None
    for root in roots:
        if not root:
            continue
        result = _candidate(Path(root) / CHANNEL)
        if result is None:
            continue
        release, _ = result
        if release.smb_path == exclude:
            continue
        if expected and (release.tag, release.asset_digest) != (expected.tag, expected.asset_digest):
            continue
        if latest is None or is_newer(release.tag, latest.tag):
            latest = release
    return latest


@contextmanager
def _publication_turn(channels):
    for channel in reversed(channels):
        with ExitStack() as stack:
            try:
                stack.enter_context(exclusive(channel / "publicar.lock"))
            except OSError:
                if channel == channels[0]:
                    raise
                continue
            yield
            return
    raise CacheBusy("No hay una carpeta para reservar el turno de publicación.")


def publish_release(release, roots, *, key_path=PUBLISHER_KEY, cancel_event=None):
    """Reuse a previously verified ZIP and restore whichever mirror was offline."""
    if not key_path.is_file():
        return ()
    payload = _payload(release)
    private = load_private(key_path)
    envelope = {"release": payload, "signature": b64encode(sign(private, _canonical(payload))).decode("ascii")}
    _verify(envelope)
    channels = [parent / CHANNEL for parent in dict.fromkeys(Path(root) for root in roots if root)]
    if not channels:
        return ()
    try:
        with _publication_turn(channels):
            return _publish_locked(release, payload, envelope, channels, cancel_event)
    except CacheBusy:
        return ()


def _publish_locked(release, payload, envelope, channels, cancel_event):
    available = [channel for channel in channels if channel.is_dir()]
    if not available:
        return ()
    sources = []
    pending = []
    for channel in available:
        result = _candidate(channel)
        if result:
            current, current_envelope = result
            if is_newer(current.tag, release.tag):
                continue
            if current_envelope["release"] == payload:
                sources.append(current.smb_path)
                continue
        pending.append(channel)
    if not pending:
        return ()
    # This local cache is private to the publishing installation.
    cache = UPDATE_CACHE_DIR / "smb-publication"
    cache.mkdir(parents=True, exist_ok=True)
    stored = cache / _zip_name(payload)
    valid_source = None
    for candidate in sources:
        try:
            if _digest(candidate) == payload["digest"][7:]:
                valid_source = candidate
                break
        except OSError:
            continue
    if valid_source is None:
        if (not stored.exists() or stored.stat().st_size != release.asset_size
                or _digest(stored) != payload["digest"][7:]):
            directory = create_unique_directory(cache, "descarga-")
            download = directory / "release.zip"
            try:
                fetch_release_archive(release, download, cancel_event=cancel_event)
                download.replace(stored)
            finally:
                download.unlink(missing_ok=True)
                directory.rmdir()
        valid_source = stored
    published = []
    for channel in pending:
        if cancel_event is not None and cancel_event.is_set():
            break
        archive = channel / _zip_name(payload)
        try:
            _write_copy(valid_source, archive)
            if _digest(archive) != payload["digest"][7:]:
                raise ValueError("Checksum incorrecto después de copiar la release.")
            atomic_json(channel / "latest.json", envelope)
            published.append(channel)
        except (OSError, ValueError):
            logging.warning("No se pudo publicar la release en %s", channel, exc_info=True)
    if published:
        for older in cache.glob("MaximoDesktop-*.zip"):
            if older != stored:
                older.unlink(missing_ok=True)
    return tuple(published)

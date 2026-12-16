# update_checker.py
from __future__ import annotations

import json
import hashlib
import re
import shutil
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from local_guard import installation_guard, mark_owner

LATEST_URL = "https://api.github.com/repos/MrDerekib/maximo-client-v2/releases/latest"


class UpdateDownloadCancelled(RuntimeError):
    """La descarga fue cancelada por el usuario."""

@dataclass
class LatestRelease:
    tag: str
    html_url: str
    checked_at: str  # ISO string
    asset_url: str = ""
    asset_digest: str = ""
    notes: str = ""
    asset_size: int = 0
    smb_path: Path | None = None



def _parse_version(v: str) -> tuple[int, int, int, int]:
    """
    Extrae la primera versión estilo X.Y, X.Y.Z o X.Y.Z.R de un tag tipo:
    'v0.8.3', 'v.0.8.3', 'release-0.8.3', '0.8.3', etc.
    """
    v = (v or "").strip()

    # Busca un patrón de versión dentro del string
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?", v)
    if not m:
        return (0, 0, 0, 0)

    major = int(m.group(1))
    minor = int(m.group(2))
    patch = int(m.group(3) or 0)
    revision = int(m.group(4) or 0)
    return (major, minor, patch, revision)


def is_newer(remote_tag: str, local_version: str) -> bool:
    return _parse_version(remote_tag) > _parse_version(local_version)

def fetch_latest_release(timeout_sec: int = 5) -> LatestRelease:
    req = urllib.request.Request(
        LATEST_URL,
        headers={"User-Agent": "maximo-client-v2"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    tag = (data.get("tag_name") or "").strip()
    html_url = (data.get("html_url") or "").strip()
    assets = data.get("assets") or []
    zip_asset = next((asset for asset in assets if str(asset.get("name", "")).lower().endswith(".zip")), {})
    checked_at = datetime.now().isoformat(timespec="minutes")
    return LatestRelease(tag=tag, html_url=html_url, checked_at=checked_at,
                         asset_url=str(zip_asset.get("browser_download_url") or ""),
                         asset_digest=str(zip_asset.get("digest") or ""),
                         asset_size=int(zip_asset.get("size") or 0),
                         notes=data['body'][:100_000] if isinstance(data.get('body'), str) else '')


def download_release_asset(release: LatestRelease, destination: Path, timeout_sec: int = 30,
                           progress=None, status=None, cancel_event=None) -> Path:
    """Descarga y extrae el ZIP de una release dentro de la caché local."""
    if not release.asset_url and release.smb_path is None:
        raise RuntimeError("La release no incluye un paquete ZIP para Windows.")
    destination = Path(destination)
    with installation_guard(wait=True):
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        mark_owner(destination)
    archive = destination / "update.zip"
    fetch_release_archive(release, archive, timeout_sec=timeout_sec, progress=progress,
                          status=status, cancel_event=cancel_event)
    if status:
        status("Validando el contenido del paquete…")
    if cancel_event and cancel_event.is_set():
        raise UpdateDownloadCancelled("Descarga cancelada.")
    extracted = destination / "files"
    extracted.mkdir()
    with zipfile.ZipFile(archive) as package:
        for item in package.infolist():
            path = Path(item.filename)
            if path.is_absolute() or ".." in path.parts:
                raise RuntimeError("El paquete de actualización contiene una ruta no válida.")
        package.extractall(extracted)
    executables = list(extracted.rglob("MaximoDesktop.exe"))
    if len(executables) != 1:
        raise RuntimeError("El paquete no contiene una instalación válida de Maximo Desktop.")
    (destination / ".md-version").write_text(release.tag, encoding="utf-8")
    return executables[0].parent



def fetch_release_archive(release: LatestRelease, archive: Path, timeout_sec: int = 30,
                          progress=None, status=None, cancel_event=None):
    """Copy the archive as a stream and validate its length and SHA-256."""
    if cancel_event and cancel_event.is_set():
        raise UpdateDownloadCancelled("Descarga cancelada.")
    if release.smb_path is not None:
        incoming = release.smb_path.open("rb")
    else:
        request = urllib.request.Request(release.asset_url, headers={"User-Agent": "MaximoDesktop"}, method="GET")
        incoming = urllib.request.urlopen(request, timeout=timeout_sec)
    digest = hashlib.sha256()
    with incoming as response, archive.open("wb") as output:
        total = release.asset_size or int(getattr(response, "headers", {}).get("Content-Length") or 0)
        downloaded = 0
        while True:
            if cancel_event and cancel_event.is_set():
                raise UpdateDownloadCancelled("Descarga cancelada.")
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            downloaded += len(chunk)
            if release.asset_size and downloaded > release.asset_size:
                raise RuntimeError("El tamaño del paquete excede el publicado.")
            output.write(chunk)
            digest.update(chunk)
            if progress:
                progress(downloaded, total)
    if release.asset_size and downloaded != release.asset_size:
        raise RuntimeError("El tamaño del paquete no coincide con el publicado.")
    if status:
        status("Verificando la integridad SHA-256…")
    if cancel_event and cancel_event.is_set():
        raise UpdateDownloadCancelled("Descarga cancelada.")
    expected = (release.asset_digest or "").strip().lower()
    if not expected:
        raise RuntimeError("GitHub no ha publicado un SHA-256 para el paquete.")
    if expected.startswith("sha256:"):
        expected = expected[7:]
    actual = digest.hexdigest().lower()
    if actual != expected:
        raise RuntimeError("El SHA-256 del paquete no coincide con el publicado por GitHub.")


def format_version_tag(tag: str) -> str:
    """
    Devuelve 'vX.Y.Z', conservando '.R' cuando el tag incluye una revisión.
    Acepta '0.8.3', 'v0.8.3', 'v.0.8.3', 'release-0.8.3', etc.
    """
    tag = (tag or "").strip()
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?(?:\.(\d+))?", tag)
    if not m:
        return tag  # fallback: lo devolvemos tal cual
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    revision = f".{int(m.group(4))}" if m.group(4) is not None else ""
    return f"v{major}.{minor}.{patch}{revision}"

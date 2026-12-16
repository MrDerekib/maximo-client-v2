"""Retención de exportaciones y temporales locales de Maximo Desktop."""
import ctypes
import logging
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time

from app_paths import APP_ROOT, APP_FOLDER_NAME
from local_guard import OWNER, installation_guard, owner_alive

EXPORT_NAME = re.compile(r"(?:\d{8}(?:-[0-9a-f]{32})?|maximo-export-[0-9a-f]{32})\.xls", re.I)
DAY = 24 * 60 * 60


def _is_link(path):
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _direct_child(path, root):
    """Nunca seguir enlaces ni aceptar una ruta fuera de la carpeta prevista."""
    return not _is_link(path) and path.resolve().parent == root.resolve()


def cleanup_exports(folder, keep=5, now=None):
    """Conserva los cinco más recientes y todos los del último día."""
    now = time.time() if now is None else now
    root = Path(folder)
    removed = 0
    freed = 0
    try:
        if not root.exists() or _is_link(root):
            return 0, 0
        candidates = []
        for path in root.iterdir():
            if EXPORT_NAME.fullmatch(path.name) and _direct_child(path, root) and path.is_file():
                candidates.append((path.stat().st_mtime, path))
        candidates.sort(reverse=True)
        for modified, path in candidates[max(1, keep):]:
            if now - modified < DAY:
                continue
            try:
                if not _direct_child(path, root):
                    continue
                size = path.stat().st_size
                path.unlink()
                removed += 1
                freed += size
            except OSError:
                logging.warning("No se pudo limpiar la exportación %s", path, exc_info=True)
    except OSError:
        logging.warning("No se pudieron revisar las exportaciones", exc_info=True)
    logging.info("Limpieza de exportaciones: %d archivos, %.2f MiB", removed, freed / 1024**2)
    return removed, freed


TEMP_AGE = DAY
RELEASE_AGE = 7 * DAY
PROFILE = re.compile(r"maximo-(?:edge|ot|update|warehouse|t1|information)-[0-9a-f]{32}")
DOWNLOAD = re.compile(r"maximo-download-[0-9a-f]{32}")
REPORT = re.compile(r"\d{4}-\d{2}-\d{2}-[0-9a-f]{32}\.tmp")
STAGE = re.compile(r"\.app-staging-[0-9a-f]{32}")
PREVIOUS = re.compile(r"app-previous-v(\d+\.\d+\.\d+(?:\.\d+)?)(?:-[0-9a-f]{8})?")
EXE = "MaximoDesktop.exe"


def _checked(path, root):
    """Comprueba cada componente antes de resolver, incluso los ancestros de APP_ROOT."""
    if not root.is_absolute() or root.name != APP_FOLDER_NAME or root.drive.startswith("\\"):
        raise ValueError("Raíz local no válida")
    if os.name == "nt" and ctypes.windll.kernel32.GetDriveTypeW(root.anchor) != 3:
        raise ValueError("Se requiere una unidad local fija")
    if ".." in path.parts or not path.is_relative_to(root):
        raise ValueError("Ruta no local")
    for part in (*reversed(path.parents), path):
        if _is_link(part):
            raise OSError("Enlace o punto de reanálisis")
    if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
        raise OSError("Fuera de la raíz")
    return path.lstat()


class _Stopped(Exception):
    pass


def _tree(path, checkpoint):
    """Preinspección completa sin atravesar enlaces. Orden de borrado de hojas a raíz."""
    checkpoint()
    if _is_link(path):
        raise OSError("Enlace dentro del temporal")
    info = path.lstat()
    if stat.S_ISDIR(info.st_mode):
        for child in path.iterdir():
            yield from _tree(child, checkpoint)
    elif not stat.S_ISREG(info.st_mode):
        raise OSError("Tipo de archivo inesperado")
    yield path, info


def _owned(folder, root, name=OWNER, *, missing=False):
    marker = folder / name
    try:
        info = _checked(marker, root)
    except FileNotFoundError:
        return missing
    return not stat.S_ISREG(info.st_mode) or info.st_size > 128 or owner_alive(marker)


def _check_unlocked(entries, checkpoint):
    """Comprobar el acceso DELETE antes de quitar el primer archivo del árbol."""
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = ctypes.c_void_p
    for path, info in entries:
        checkpoint()
        if not stat.S_ISREG(info.st_mode):
            continue
        # DELETE, compartir lectura/escritura/borrado, OPEN_EXISTING, OPEN_REPARSE_POINT.
        handle = kernel.CreateFileW(str(path), 0x10000, 7, None, 3, 0x200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        kernel.CloseHandle(ctypes.c_void_p(handle))


def _in_use(entries):
    for path, info in entries:
        if path.name.lower() != EXE.lower() or not stat.S_ISREG(info.st_mode):
            continue
        if path in (Path(sys.executable), Path(sys.argv[0])):
            return True
    return False


class _Sweep:
    def __init__(self, now, dry_run, stop):
        self.stop = stop
        self.root = Path(APP_ROOT)
        self.now = now
        self.dry_run = dry_run
        self.summary = {key: {"count": 0, "bytes": 0} for key in
                        ("profiles", "downloads", "reports", "previous", "staging", "release")}
        self.errors = 0

    def checkpoint(self):
        if self.stop.is_set() or sys.is_finalizing():
            raise _Stopped

    def remove(self, category, path, entries=None):
        self.checkpoint()
        try:
            _checked(path, self.root)
            entries = entries if entries is not None else list(_tree(path, self.checkpoint))
            if category in ("previous", "staging", "release") and _in_use(entries):
                return
            _check_unlocked(entries, self.checkpoint)
            totals = self.summary[category]
            for item, info in entries:
                self.checkpoint()
                directory = stat.S_ISDIR(info.st_mode)
                if not self.dry_run:
                    # Revalidar también los ancestros si cambian durante el barrido.
                    current = _checked(item, self.root)
                    if not os.path.samestat(info, current):
                        raise OSError("Temporal sustituido")
                    self.checkpoint()
                    if directory:
                        item.rmdir()
                    else:
                        item.unlink()
                if not directory:
                    totals["bytes"] += info.st_size
            totals["count"] += 1
        except OSError:
            self.errors += 1

    def temporaries(self, category, relative, pattern):
        folder = self.root / relative
        _checked(folder, self.root)
        for path in folder.iterdir():
            self.checkpoint()
            partial = category == "downloads" and path.suffix.lower() == ".crdownload"
            if not partial and not pattern.fullmatch(path.name):
                continue
            try:
                info = _checked(path, self.root)
                if self.now - info.st_mtime <= TEMP_AGE:
                    continue
                if partial or category == "reports":
                    if not stat.S_ISREG(info.st_mode):
                        continue
                elif not stat.S_ISDIR(info.st_mode) or _owned(path, self.root):
                    continue
                self.remove(category, path)
            except OSError:
                self.errors += 1

    def release(self):
        """El aplicador externo solo usa el paquete y la instalación activa."""
        folder = self.root / "cache/updates/qt-release"
        if not stat.S_ISDIR(_checked(folder, self.root).st_mode) or _owned(folder, self.root):
            return
        entries = list(_tree(folder, self.checkpoint))
        for script, info in entries:
            self.checkpoint()
            if script.name.lower() == "apply-update.cmd":
                marker = script.with_suffix(".owner")
                recent = self.now - info.st_mtime <= RELEASE_AGE
                if _owned(marker.parent, self.root, marker.name, missing=recent):
                    return
        self.clean_package(folder, entries)

    def clean_package(self, folder, entries):
        from managed_install_qt import executable_file_version
        from update_checker import _parse_version

        expired = self.now - max(info.st_mtime for _, info in entries) > RELEASE_AGE
        if not expired:
            executable = self.root / "app" / EXE
            _checked(executable, self.root)
            installed = executable_file_version(executable)
            tag = folder / ".md-version"
            version = None
            if tag in (p for p, _ in entries) and tag.lstat().st_size <= 128:
                version = _parse_version(tag.read_text(encoding="utf-8"))
            else:
                packages = [p for p, _ in entries if p.name.lower() == EXE.lower()]
                if len(packages) == 1:
                    version = executable_file_version(packages[0])
            if not installed or not version or not any(version) or installed < version:
                return
        self.remove("release", folder, entries)

    def distributions(self):
        from update_checker import _parse_version

        _checked(self.root, self.root)
        copies = []
        for path in self.root.iterdir():
            self.checkpoint()
            match = PREVIOUS.fullmatch(path.name)
            if not match and not STAGE.fullmatch(path.name):
                continue
            try:
                info = _checked(path, self.root)
                if not stat.S_ISDIR(info.st_mode):
                    continue
                if match:
                    copies.append((_parse_version(match[1]), info.st_mtime_ns, path))
                elif self.now - info.st_mtime > TEMP_AGE:
                    self.remove("staging", path)
            except OSError:
                self.errors += 1
        if len(copies) > 1:
            # Una sustitución interrumpida puede haber dejado solo copias anteriores.
            copies.sort(reverse=True)
            for folder in (self.root / "app", copies[0][2]):
                if not stat.S_ISREG(_checked(folder / EXE, self.root).st_mode):
                    return
            for _, _, path in copies[1:]:
                self.remove("previous", path)


def sweep_stale(now=None, dry_run=False, *, stop=None):
    """Resumen por categoría. En simulación se cuentan los candidatos sin borrarlos."""
    stop = stop or threading.Event()
    sweep = _Sweep(time.time() if now is None else now, dry_run, stop)
    try:
        sweep.checkpoint()
        _checked(sweep.root, sweep.root)
    except _Stopped:
        return sweep.summary
    except (OSError, ValueError):
        if not stop.is_set() and not sys.is_finalizing():
            logging.warning("Mantenimiento local omitido: raíz inaccesible, unidad no fija "
                            "o enlace/junction en la raíz o sus ancestros.")
        return sweep.summary

    for category, relative, pattern in (
        ("profiles", "cache/edge-profiles", PROFILE),
        ("downloads", "cache/downloads", DOWNLOAD),
        ("reports", "logs/diagnosticos-compartidos/informes", REPORT),
    ):
        try:
            sweep.checkpoint()
            sweep.temporaries(category, relative, pattern)
        except _Stopped:
            return sweep.summary
        except FileNotFoundError:
            pass
        except Exception:
            sweep.errors += 1
    # Ceder el mutex entre el paquete y las distribuciones. Un paquete retenido
    # o dañado no impide revisar las copias de la instalación gestionada.
    for operation in (sweep.release, sweep.distributions):
        try:
            sweep.checkpoint()
            with installation_guard():
                operation()
        except _Stopped:
            return sweep.summary
        except FileNotFoundError:
            pass
        except Exception:
            sweep.errors += 1
    if not stop.is_set() and not sys.is_finalizing():
        logging.info("Mantenimiento local simulación=%s errores=%d %s", dry_run, sweep.errors, sweep.summary)
    return sweep.summary


def _background_priority():
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32")
        kernel.GetCurrentThread.restype = ctypes.c_void_p
        thread = ctypes.c_void_p(kernel.GetCurrentThread())
        if not kernel.SetThreadPriority(thread, 0x10000):  # THREAD_MODE_BACKGROUND_BEGIN
            kernel.SetThreadPriority(thread, -2)  # THREAD_PRIORITY_LOWEST


def start_sweep():
    """Arranca una vez desde main y devuelve el cierre acotado del hilo."""
    stop = threading.Event()

    def run():
        try:
            try:
                _background_priority()
            except Exception:
                pass  # El mantenimiento también funciona sin prioridad especial.
            sweep_stale(stop=stop)
        except Exception:
            if not stop.is_set() and not sys.is_finalizing():
                logging.warning("No se pudo completar el mantenimiento local.")

    worker = threading.Thread(target=run, daemon=True, name="local-maintenance")

    def shutdown():
        stop.set()
        if worker.is_alive():
            worker.join(timeout=0.3)

    try:
        worker.start()
    except RuntimeError:
        logging.warning("No se pudo iniciar el mantenimiento local.")
    return shutdown

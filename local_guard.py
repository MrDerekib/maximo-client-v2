"""Coordinación local entre la instalación, la descarga y el mantenimiento."""
from contextlib import contextmanager
import ctypes
from hashlib import sha256
import os
from pathlib import Path
import threading
import time

from app_paths import APP_ROOT

OWNER = ".md-owner"
_local_lock = threading.Lock()


@contextmanager
def installation_guard(*, wait=False, progress=None):
    """Exclusión entre procesos Windows. El SO libera el mutex tras un cierre forzado."""
    if os.name != "nt":
        if not _local_lock.acquire(timeout=15 if wait else 0):
            raise OSError("Otra operación de instalación está en curso.")
        try:
            yield
        finally:
            _local_lock.release()
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = ctypes.c_void_p
    key = sha256(str(APP_ROOT).casefold().encode("utf-8")).hexdigest()
    name = "Global\\MaximoDesktop.Installation." + key
    handle = ctypes.c_void_p(kernel.CreateMutexW(None, False, name))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # El barrido cede de inmediato. El instalador mantiene viva la ventana de inicio.
        deadline = time.monotonic() + 15
        result = kernel.WaitForSingleObject(handle, 0)
        while wait and result == 0x102:  # WAIT_TIMEOUT
            if progress:
                progress("Esperando a que termine el mantenimiento local…")
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                break
            result = kernel.WaitForSingleObject(handle, min(150, remaining))
        if result not in (0, 0x80):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise OSError("Otra operación de instalación está en curso.")
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def _process_start(pid):
    """FILETIME de creación, None si ya terminó. Los errores de acceso se propagan."""
    if os.name != "nt":
        try:
            return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
        except FileNotFoundError:
            return None
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    process = ctypes.c_void_p(kernel.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
    if not process:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: PID inexistente
            return None
        raise ctypes.WinError(error)
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(process, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return None if times[1].value else times[0].value
    finally:
        kernel.CloseHandle(process)


def mark_owner(folder, *, pid=None, name=OWNER):
    pid = os.getpid() if pid is None else pid
    started = _process_start(pid)
    if started is None:
        raise OSError("No se pudo identificar el proceso actual.")
    with (folder / name).open("x", encoding="ascii") as marker:
        marker.write(f"{pid} {started}")


def owner_alive(marker):
    """Ante datos dudosos se conserva la carpeta."""
    try:
        pid, started = map(int, marker.read_text(encoding="ascii").split())
        if not 0 < pid <= 0xffffffff or started <= 0:
            return True
        return _process_start(pid) == started
    except (ValueError, OSError):
        return True

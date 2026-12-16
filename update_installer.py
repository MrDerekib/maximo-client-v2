"""Aplica una actualización descargada tras cerrar Maximo Desktop."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from app_paths import LOG_DIR
from local_guard import mark_owner

LOG_LIMIT = 1024 * 1024
LOG_COPIES = 2


def _rotate_log(path):
    try:
        if path.stat().st_size >= LOG_LIMIT:
            for index in range(LOG_COPIES, 0, -1):
                source = path if index == 1 else path.with_name(f"{path.name}.{index - 1}")
                if source.exists():
                    source.replace(path.with_name(f"{path.name}.{index}"))
    except FileNotFoundError:
        pass
    except OSError:
        logging.warning("No se pudo rotar el registro del instalador.")


def distributed_executable() -> Path | None:
    """Distingue el ejecutable instalado del script Python de desarrollo."""
    try:
        candidate = Path(sys.argv[0]).resolve()
    except OSError:
        return None
    return candidate if candidate.name.lower() == "maximodesktop.exe" and candidate.is_file() else None


def start_update(installed_executable: Path, source_dir: Path) -> None:
    """Lanza un script externo: espera el cierre, copia y reinicia la app."""
    executable = Path(installed_executable).resolve()
    source = Path(source_dir).resolve()
    script = source.parent / "apply-update.cmd"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / "update-installer.log"
    _rotate_log(log_path)
    script.write_text(
        "@echo off\r\nsetlocal EnableExtensions\r\n"
        f"set \"PID_TO_WAIT={os.getpid()}\"\r\n"
        f"set \"TARGET={executable.parent}\"\r\nset \"SOURCE={source}\"\r\n"
        f"set \"LOG={log_path}\"\r\n"
        "call :log \"Inicio del aplicador de actualización.\"\r\n"
        ":wait_for_app\r\n"
        "tasklist /FI \"PID eq %PID_TO_WAIT%\" /NH | find \"%PID_TO_WAIT%\" >nul\r\n"
        "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait_for_app)\r\n"
        "call :log \"Cerrada la aplicación. Copiando archivos nuevos.\"\r\n"
        "xcopy \"%SOURCE%\\*\" \"%TARGET%\\\" /E /I /Y /Q >> \"%LOG%\" 2>&1\r\n"
        "if errorlevel 1 goto :failed\r\n"
        "call :log \"Archivos copiados. Iniciando Maximo Desktop.\"\r\n"
        f"start \"\" \"%TARGET%\\{executable.name}\"\r\n"
        "if errorlevel 1 goto :failed\r\n"
        "call :log \"Actualización aplicada correctamente.\"\r\n"
        "del \"%~f0\"\r\nexit /b 0\r\n"
        ":failed\r\n"
        "call :log \"ERROR: no se pudo completar la actualización.\"\r\n"
        "exit /b 1\r\n"
        ":log\r\n"
        ">> \"%LOG%\" echo [%date% %time%] %~1\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Si el aplicador falla, su script puede quedar en disco. Sin marcador
    # fiable se conserva el paquete, igual que con aplicadores antiguos.
    marker = script.with_suffix(".owner")
    marker.unlink(missing_ok=True)
    process = subprocess.Popen(["cmd.exe", "/c", str(script)], close_fds=True, creationflags=flags)
    try:
        mark_owner(script.parent, pid=process.pid, name=marker.name)
    except OSError:
        logging.warning("No se pudo identificar al aplicador de actualización.")

"""Diagnostic summaries and durable reports shared by MD clients."""
from collections import deque
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from threading import RLock
import zipfile
from uuid import uuid4

from app_paths import CONFIG_DIR, LOG_DIR
from shared_cache import atomic_json, client_identity
from shared_replica import _write_copy
import version

HEARTBEAT_SECONDS = 300
FLUSH_SECONDS = 60
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_PER_DAY = 100
_ID = re.compile(r"[a-f0-9]{32}")
_WORD = re.compile(r"[a-zA-Z0-9_.-]{1,100}")
_CODES = re.compile(r"\bBMX[A-Z0-9]{4,16}\b")
_STEP = re.compile(r"[\w /·–-]{1,80}")
_CAUSES = (
    ("Tiempo agotado", re.compile(r"timeout|timed out|tiempo agotado", re.I)),
    ("Pestaña cerrada", re.compile(r"tab crashed|no such window|invalid session id", re.I)),
    ("Certificado TLS", re.compile(r"certificat|certificate_verify_failed", re.I)),
    ("Conexión interrumpida", re.compile(r"connection reset|connection refused|err_connection|networkerror", re.I)),
    ("Permiso denegado", re.compile(r"permission denied|access denied|acceso denegado", re.I)),
)
_JOURNAL_ERRORS = {"repair_error", "ot_error", "recheck_pending", "local_sync_failed"}
_JOURNAL_ACTIVITY = {
    "repair_started", "repair_verified", "ot_started", "step_changed", "final_state_verified",
    "recheck_started", "recheck_verified", "preparation_retry", "warehouse_resume_reviewed",
}
_MODULES = {
    "updater", "shared_updater", "shared_workflow", "shared_replica", "login_guard",
    "ui_qt", "warehouse_diagnostics", "warehouse_ui", "warehouse_transport",
    "technician_repair", "technician_repair_ui", "technician_sat_ui", "maximo_client",
    "report_stamp", "update_checker",
}


def _now():
    return datetime.now(timezone.utc)


def _word(value):
    return value if isinstance(value, str) and _WORD.fullmatch(value) else ""


def _codes(text):
    return sorted(set(_CODES.findall(str(text)[:24000])))[:10]


def _cause(text):
    sample = str(text)[:24000]
    return next((label for label, pattern in _CAUSES if pattern.search(sample)), "")


def _read(path):
    if path.stat().st_size > 256_000:
        raise ValueError("Diagnóstico demasiado grande")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Diagnóstico no válido")
    return data


def _destination_key(root):
    return sha256(str(Path(root)).casefold().encode("utf-8")).hexdigest()


def _replace_zip(path, description, images):
    staged = path.with_suffix(".tmp")
    try:
        remaining = MAX_ATTACHMENT_BYTES
        with zipfile.ZipFile(staged, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("descripcion.txt", description)
            for index, image in enumerate(images, 1):
                with Path(image).open("rb") as stream:
                    contents = stream.read(remaining + 1)
                if len(contents) > remaining:
                    raise ValueError("Las capturas superan 10 MB en total.")
                remaining -= len(contents)
                if contents.startswith(b"\x89PNG\r\n\x1a\n"):
                    ext = "png"
                elif contents.startswith(b"\xff\xd8\xff"):
                    ext = "jpg"
                else:
                    raise ValueError("Selecciona capturas en formato PNG o JPEG.")
                archive.writestr(f"captura-{index}.{ext}", contents)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


class Diagnostics:
    def __init__(self, base=LOG_DIR / "diagnosticos-compartidos", identity_dir=CONFIG_DIR):
        self.base = Path(base)
        self.identity_dir = identity_dir
        self.lock = RLock()
        self.network_lock = RLock()
        self.active = False
        self.recent = deque(maxlen=80)
        self.sent = {}
        self.reading_errors = 0

    def observe(self, event, *, error=False):
        if not self.active:
            return
        with self.lock:
            stamp = _now()
            entry = {"at": stamp.isoformat(), **event}
            self.recent.append(entry)
            if error:
                try:
                    self._save_error(entry, stamp)
                except (OSError, ValueError, TypeError):
                    self.reading_errors += 1

    def _save_error(self, entry, stamp):
        # Aggregate repeated failures per day, independently of individual OTs.
        key = {name: value for name, value in entry.items() if name not in ("at", "ot", "attempt")}
        fingerprint = sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()[:20]
        day = stamp.date().isoformat()
        folder = self.base / "errores"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{day}-{fingerprint}.json"
        try:
            previous = _read(path)
        except FileNotFoundError:
            if len(list(folder.glob(f"{day}-*.json"))) >= MAX_PER_DAY:
                return
            previous = {}
        atomic_json(path, {
            "schema": 1, "version": version.APP_VERSION, "first_at": previous.get("first_at", entry["at"]),
            "last_at": entry["at"], "count": previous.get("count", 0) + 1,
            "event": entry, "context": list(self.recent)[-20:],
        })

    def journal(self, record):
        event = record.get("event")
        if event not in _JOURNAL_ERRORS and event not in _JOURNAL_ACTIVITY:
            return
        ot = str(record.get("ot") or "")
        step = record.get("phase") or record.get("step") or ""
        self.observe({
            "event": event, "action": _word(record.get("action")),
            "ot": ot if ot.isascii() and ot.isdigit() and len(ot) <= 16 else "",
            "step": step if isinstance(step, str) and _STEP.fullmatch(step) else "",
            "reason": _word(record.get("error_type")),
            "cause": _cause(f'{record.get("error_type", "")} {record.get("message", "")}'),
            "codes": _codes(record.get("message", "")),
            "attempt": record.get("attempt") if isinstance(record.get("attempt"), int) else None,
            "confirmation_sent": record.get("confirmation_attempted") is True,
            "route_attempted": record.get("route_attempted") is True,
            "state": _word(record.get("actual_state") or record.get("state")),
        }, error=event in _JOURNAL_ERRORS)

    def report(self, description, images, roots):
        description = description.strip()
        if not description or len(description) > 4000 or len(images) > 5:
            raise ValueError("Escribe entre 1 y 4.000 caracteres y adjunta hasta cinco capturas.")
        destinations = sorted({_destination_key(root) for root in roots if root})
        if not destinations:
            raise ValueError("Configura una carpeta SMB antes de enviar el informe.")
        report_id = uuid4().hex
        with self.lock:
            folder = self.base / "informes"
            folder.mkdir(parents=True, exist_ok=True)
            basename = f"{_now().date().isoformat()}-{report_id}"
            attachment = folder / (basename + ".zip")
            _replace_zip(attachment, description, images)
            try:
                atomic_json(folder / (basename + ".json"), {
                    "schema": 1, "version": version.APP_VERSION, "at": _now().isoformat(),
                    "id": report_id, "attachments": len(images), "bundle": attachment.name,
                    "destinations": destinations,
                    "context": list(self.recent)[-20:],
                })
            except OSError:
                attachment.unlink(missing_ok=True)
                raise
        return report_id

    def _files(self, category, days):
        folder = self.base / category
        cutoff = _now().date() - timedelta(days=days - 1)
        for path in folder.glob("*.json"):
            try:
                if datetime.fromisoformat(path.name[:10]).date() >= cutoff:
                    yield path
                    continue
                path.unlink(missing_ok=True)
                if category == "informes":
                    path.with_suffix(".zip").unlink(missing_ok=True)
            except (OSError, ValueError):
                continue

    def save_status(self, snapshot):
        identity = client_identity(self.identity_dir)
        stamp = _now().isoformat()
        with self.lock:
            self.base.mkdir(parents=True, exist_ok=True)
            status_path = self.base / "estado.json"
            if snapshot.get("last_update") is None:
                try:
                    snapshot = {**snapshot, "last_update": _read(status_path).get("last_update")}
                except (OSError, ValueError):
                    pass
            atomic_json(status_path, {
                "schema": 1, "at": stamp, "version": version.APP_VERSION,
                "client": identity["client_id"], "user": identity["user"], "computer": identity["computer"],
                **snapshot, "local_write_errors": self.reading_errors,
            })
            folder = self.base / "actividad"
            folder.mkdir(exist_ok=True)
            path = folder / f"{stamp[:10]}.json"
            try:
                previous = _read(path)["events"]
            except (FileNotFoundError, ValueError, KeyError):
                previous = []
            recent = {json.dumps(item, sort_keys=True): item for item in [*previous, *self.recent]}
            atomic_json(path, {"events": list(recent.values())[-120:]})
        return identity["client_id"]

    def publish(self, roots, snapshot=None):
        """Keep local records until expiry and catch each reachable destination up."""
        with self.network_lock:
            identity = (self.save_status(snapshot) if snapshot is not None
                        else client_identity(self.identity_dir)["client_id"])
            local_status = self.base / "estado.json"
            with self.lock:
                collections = {name: list(self._files(name, days)) for name, days in (
                    ("actividad", 7), ("errores", 30), ("informes", 30))}
            pending = []
            for root in dict.fromkeys(Path(path) for path in roots if path):
                try:
                    if not root.is_dir():
                        raise OSError("Carpeta no disponible")
                    destination = root / "diagnosticos" / "md-v1" / identity
                    if local_status.is_file():
                        self._sync_file(local_status, destination / local_status.name)
                    for category, paths in collections.items():
                        folder = destination / category
                        for path in paths:
                            if category == "informes":
                                try:
                                    if _destination_key(root) not in _read(path).get("destinations", ()):
                                        continue
                                except (OSError, ValueError, TypeError):
                                    continue
                                attachment = path.with_suffix(".zip")
                                self._sync_file(attachment, folder / attachment.name)
                            self._sync_file(path, folder / path.name)
                        if snapshot is not None:
                            self._expire(folder, 7 if category == "actividad" else 30)
                except OSError:
                    self.sent = {path: value for path, value in self.sent.items() if not path.is_relative_to(root)}
                    pending.append(root)
            if len(self.sent) > 12000:
                self.sent.clear()
            return pending

    def _sync_file(self, source, target):
        stat = source.stat()
        signature = stat.st_mtime_ns, stat.st_size
        if self.sent.get(target) == signature:
            return
        # A previous execution may already have published this exact revision.
        try:
            existing = target.stat()
            current = (existing.st_mtime_ns, existing.st_size) == signature
        except FileNotFoundError:
            current = False
        if not current:
            _write_copy(source, target)
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.sent[target] = signature

    @staticmethod
    def _expire(folder, days):
        cutoff = _now().date() - timedelta(days=days - 1)
        for path in folder.glob("*"):
            if path.suffix not in (".json", ".zip"):
                continue
            try:
                if datetime.fromisoformat(path.name[:10]).date() < cutoff:
                    path.unlink(missing_ok=True)
            except (OSError, ValueError):
                continue


class DiagnosticLogHandler(logging.Handler):
    def emit(self, record):
        if not diagnostics.active or record.module not in _MODULES or record.levelno < logging.WARNING:
            return
        # Excerpts contain technical breadcrumbs. Arbitrary log messages and locals stay on the PC.
        exception = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
        frames = []
        trace = record.exc_info[2] if record.exc_info else None
        while trace is not None:
            code = trace.tb_frame.f_code
            frames.append(f"{Path(code.co_filename).name}:{trace.tb_lineno}:{code.co_name}")
            trace = trace.tb_next
        message = record.getMessage()
        diagnostics.observe({
            "event": "log", "level": record.levelname, "module": record.module,
            "function": record.funcName, "line": record.lineno, "reason": exception,
            "codes": _codes(message), "cause": _cause(f"{exception} {message}"), "frames": frames[-8:],
        }, error=record.levelno >= logging.ERROR)


def read_clients(roots):
    clients = {}
    folders = {}
    accessible = False
    for root in dict.fromkeys(Path(path) for path in roots if path):
        try:
            if not root.is_dir():
                continue
            accessible = True
            candidates = list((root / "diagnosticos" / "md-v1").glob("*"))
        except OSError:
            continue
        for folder in candidates:
            if not _ID.fullmatch(folder.name):
                continue
            try:
                state = _read(folder / "estado.json")
                stamp = datetime.fromisoformat(state["at"])
                if state["client"] != folder.name or stamp.tzinfo is None:
                    continue
                if _now() - stamp > timedelta(days=7):
                    continue
                if folder.name not in clients or stamp > datetime.fromisoformat(clients[folder.name]["at"]):
                    clients[folder.name] = state
                    folders[folder.name] = folder
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return (sorted(clients.values(), key=lambda row: (str(row.get("computer")), str(row.get("user")))),
            folders, accessible)


diagnostics = Diagnostics()

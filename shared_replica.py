"""Single active SMB repository with periodic replication and guarded writes."""
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
from uuid import uuid4

from shared_cache import CacheBusy, CacheUnavailable, atomic_json, exclusive, parse_time, utc_now

REPLICA_SECONDS = 900
RECOVERY_SECONDS = 60


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _available(root):
    try:
        return root.is_dir()
    except OSError:
        return False


def _write_copy(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + "." + uuid4().hex + ".tmp")
    try:
        shutil.copyfile(source, temporary)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def _record_metadata(folder):
    records = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                try:
                    metadata = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                records[entry.name] = (metadata.st_size, metadata.st_mtime_ns)
    return records


def _merge_records(source, destination, relative, mode):
    folder = source / relative
    if not folder.is_dir():
        return
    target = destination / relative
    target.mkdir(parents=True, exist_ok=True)
    # Windows provides file metadata during directory enumeration, avoiding
    # a separate round trip for each unchanged record on the SMB shares.
    source_files = _record_metadata(folder)
    target_files = _record_metadata(target)
    for name, metadata in source_files.items():
        if target_files.get(name) == metadata:
            continue
        path, output = folder / name, target / name
        try:
            incoming, existing = _read(path), _read(output)
            if not isinstance(incoming, dict) or incoming == existing:
                continue
            if existing is None:
                _write_copy(path, output)
                shutil.copystat(path, output)
            elif mode == "cache":
                if incoming["identity"] != existing["identity"]:
                    logging.warning("Identidad discrepante en réplica SMB: %s", path.name)
                    continue
                fields = dict(existing["fields"])
                for key, field in incoming["fields"].items():
                    if key not in fields or parse_time(field["observed_at"]) > parse_time(fields[key]["observed_at"]):
                        fields[key] = field
                if fields != existing["fields"]:
                    latest = max((existing["observed_at"], incoming["observed_at"]), key=parse_time)
                    atomic_json(output, dict(existing, fields=fields, observed_at=latest))
            elif mode == "state" and incoming["serial"] == existing["serial"]:
                if parse_time(incoming["observed_at"]) > parse_time(existing["observed_at"]):
                    _write_copy(path, output)
                    shutil.copystat(path, output)
            elif mode == "history":
                from shared_history import merge_contribution
                combined = merge_contribution(existing, incoming)
                if combined != existing:
                    atomic_json(output, combined)
        except (ValueError, KeyError, TypeError):
            logging.warning("Registro omitido en réplica SMB por formato inválido: %s", path.name)


def replicate(source, destination):
    """Copy the data namespaces. Publish a catalogue pointer only after its verified blob."""
    from shared_history import read_catalogue
    src_pointer = _read(source / "catalogo/actual.json")
    dst_pointer = _read(destination / "catalogo/actual.json")
    if src_pointer and src_pointer != dst_pointer:
        catalogue = read_catalogue(source)
        current = read_catalogue(destination) if dst_pointer else None
        if current is None or parse_time(catalogue["created_at"]) > parse_time(current["created_at"]):
            generation = catalogue["generation"]
            relative = Path("catalogo/versiones") / generation / "catalogo.json"
            _write_copy(source / relative, destination / relative)
            atomic_json(destination / "catalogo/actual.json", src_pointer)

    src_listing = _read(source / "listado/actual.json")
    dst_listing = _read(destination / "listado/actual.json")
    if src_listing and (not dst_listing or parse_time(src_listing["observed_at"]) > parse_time(dst_listing["observed_at"])):
        from shared_workflow import SCOPE, _validate_rows
        if src_listing.get("scope") != SCOPE or src_listing.get("schema") != 1:
            raise ValueError("Listado de ámbito incompatible en la réplica.")
        _validate_rows(src_listing["rows"])
        (destination / "listado").mkdir(exist_ok=True)
        atomic_json(destination / "listado/actual.json", src_listing)

    for relative, mode in (
        ("datos/maximo-indra/LAB-BAD/averias", "cache"),
        ("datos/maximo-indra/LAB-BAD/estados", "cache"),
        ("cambios-estado", "state"),
        ("catalogo/aportes", "history"),
    ):
        _merge_records(source, destination, relative, mode)


class SharedRoute:
    """The backup hosts the route record so every participating PC elects the same root."""

    def __init__(self, primary, backup):
        self.primary = Path(primary)
        self.backup = Path(backup)
        if self.primary == self.backup:
            raise CacheUnavailable("La carpeta de respaldo debe ser distinta de la principal.")
        if not _available(self.backup):
            raise CacheUnavailable("Respaldo inaccesible; no se puede coordinar el turno compartido.")
        self.control = self.backup / "coordinacion"
        self.control.mkdir(exist_ok=True)
        self.pointer = self.control / "ruta.json"

    def _state(self):
        state = _read(self.pointer)
        if state is None:
            return dict(primary=str(self.primary), backup=str(self.backup), active="primary")
        if (Path(state["primary"]), Path(state["backup"])) != (self.primary, self.backup):
            raise CacheUnavailable("El respaldo ya está coordinando otra carpeta principal.")
        if state["active"] not in ("primary", "backup"):
            raise CacheUnavailable("Destino activo inválido.")
        return state

    def _root(self, state):
        return self.primary if state["active"] == "primary" else self.backup

    def resolve(self):
        state = self._state()
        if self.pointer.exists() and (state["active"] == "backup" or _available(self.primary)):
            return self._root(state)
        with exclusive(self.control / "ruta.lock"):
            state = self._state()
            if state["active"] == "primary" and not _available(self.primary):
                state.update(active="backup", switched_at=utc_now())
                logging.warning("Caché SMB: respaldo activo.")
            atomic_json(self.pointer, state)
            return self._root(state)

    @contextmanager
    def write(self, root):
        with exclusive(self.control / "ruta.lock"):
            if self._root(self._state()) != root:
                raise CacheBusy("La carpeta activa ha cambiado; se retomará en el siguiente ciclo.")
            yield

    def maintain(self, on_sync=None):
        state = self._state()
        now = datetime.now(timezone.utc)
        field = "switched_at" if state["active"] == "backup" else "replicated_at"
        wait = RECOVERY_SECONDS if field == "switched_at" else REPLICA_SECONDS
        if state.get(field) and (now - parse_time(state[field])).total_seconds() < wait:
            return
        if not _available(self.primary):
            return
        with exclusive(self.control / "ruta.lock"):
            state = self._state()
            if state.get(field) and (now - parse_time(state[field])).total_seconds() < wait:
                return
            if on_sync is not None:
                on_sync(True)
            try:
                if state["active"] == "backup":
                    replicate(self.backup, self.primary)
                replicate(self.primary, self.backup)
                switched = state["active"] == "backup"
                state.update(active="primary", replicated_at=utc_now())
                atomic_json(self.pointer, state)
                if switched:
                    logging.info("Caché SMB: principal restaurada y cambios del respaldo incorporados.")
            finally:
                if on_sync is not None:
                    on_sync(False)


def routed_write(cache):
    route = getattr(cache, "route", None)
    return route.write(cache.root) if route else nullcontext()

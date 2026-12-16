"""Single active SMB repository with periodic replication and guarded writes.

Either folder may be offline: the one that answers is the active root (see SharedRoute)."""
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import time
from uuid import uuid4

from shared_cache import CacheBusy, CacheUnavailable, atomic_json, exclusive, parse_time, utc_now

REPLICA_SECONDS = 900
RECOVERY_SECONDS = 60
AVAILABILITY_SECONDS = 5   # One probe per folder serves every step of a short operation.
FUTURE_SKEW_SECONDS = 60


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


def _bounded(value):
    """A time further in the future than clock skew explains cannot win anything."""
    moment = parse_time(value)
    if (moment - datetime.now(timezone.utc)).total_seconds() > FUTURE_SKEW_SECONDS:
        return datetime.min.replace(tzinfo=timezone.utc)
    return moment


def _newer(incoming, existing):
    """Newest observation wins; an exact tie is broken by content so both folders converge."""
    first, second = _bounded(incoming["observed_at"]), _bounded(existing["observed_at"])
    if first != second:
        return first > second
    encode = lambda value: json.dumps(value, sort_keys=True, ensure_ascii=False)
    return encode(incoming) > encode(existing)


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
                    if key not in fields or _newer(field, fields[key]):
                        fields[key] = field
                if fields != existing["fields"]:
                    latest = max((existing["observed_at"], incoming["observed_at"]), key=_bounded)
                    atomic_json(output, dict(existing, fields=fields, observed_at=latest))
            elif mode == "state" and incoming["serial"] == existing["serial"]:
                if _newer(incoming, existing):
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
    if src_listing and (not dst_listing or _bounded(src_listing["observed_at"]) > _bounded(dst_listing["observed_at"])):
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


# Folders already announced as unavailable: one warning line per outage, not per cycle.
_announced = set()


def _announce(key, down, message):
    if down:
        if key not in _announced:
            _announced.add(key)
            logging.warning(message)
    elif key in _announced:
        _announced.discard(key)
        logging.info("Carpeta compartida disponible de nuevo; se reanuda la coordinación.")


def _stamp(state):
    values = [_bounded(state[key]) for key in ("route_at", "switched_at", "replicated_at") if state.get(key)]
    return max(values, default=datetime.min.replace(tzinfo=timezone.utc))


class SharedRoute:
    """Neither folder is a single point of failure; the configured primary is main when it answers.

    * Only one folder answers: it is the active root; coordination (``coordinacion``: route
      record, write lock, reservations) lives there. ``degraded`` marks the period.
    * Both answer: coordination is held in BOTH folders (locks are taken in each, so clients
      that briefly disagree on availability still exclude each other; v1.7 clients keep using
      the backup copy). The route record is the newest of both. The primary is active unless
      it was unavailable; ``maintain`` then merges both directions (newest observation wins,
      nothing is deleted, idempotent) and returns to the primary."""

    def __init__(self, primary, backup):
        self.primary = Path(primary)
        self.backup = Path(backup)
        if self.primary == self.backup:
            raise CacheUnavailable("La carpeta de respaldo debe ser distinta de la principal.")
        self._probed = None
        self._ready = set()
        self._view()

    def _availability(self, fresh=False):
        now = time.monotonic()
        if not fresh and self._probed and now - self._probed[0] < AVAILABILITY_SECONDS:
            return self._probed[1], self._probed[2]
        primary, backup = _available(self.primary), _available(self.backup)
        self._probed = (now, primary, backup)
        if primary and backup:
            for key in ("primary", "backup", "both"):
                _announce(key, False, "")
        elif primary or backup:
            _announce("both", False, "")
            _announce("primary", not primary,
                      "Carpeta compartida principal no disponible; se trabaja con la de respaldo.")
            _announce("backup", not backup,
                      "Carpeta compartida de respaldo no disponible; se trabaja con la principal.")
        else:
            _announce("both", True, "Carpetas compartidas principal y de respaldo no disponibles; se trabaja en local.")
        return primary, backup

    def _view(self, fresh=False):
        primary, backup = self._availability(fresh)
        if not (primary or backup):
            raise CacheUnavailable("Ninguna carpeta compartida está disponible.")
        return primary, backup

    def _controls(self, primary_ok, backup_ok):
        controls = []
        for folder, online in ((self.backup, backup_ok), (self.primary, primary_ok)):
            if online:
                control = folder / "coordinacion"
                if control not in self._ready:
                    try:
                        if not control.is_dir():
                            control.mkdir(exist_ok=True)
                    except OSError as error:
                        raise CacheUnavailable("La carpeta de coordinación no está disponible.") from error
                    self._ready.add(control)
                controls.append(control)
        return controls

    @property
    def control(self):
        return self._controls(*self._view())[0]

    @property
    def pointer(self):
        return self.control / "ruta.json"

    @contextmanager
    def _hold(self, relative):
        """Lock ``relative`` in every online coordination folder; re-elect if one drops meanwhile."""
        for attempt in (0, 1):
            stack = ExitStack()
            try:
                primary_ok, backup_ok = self._view(fresh=bool(attempt))
                controls = self._controls(primary_ok, backup_ok)
                for control in controls:
                    path = control / relative
                    path.parent.mkdir(parents=True, exist_ok=True)
                    stack.enter_context(exclusive(path))
                break
            except (OSError, CacheUnavailable) as error:
                stack.close()
                self._probed = None
                self._ready.clear()
                if attempt:
                    raise CacheUnavailable("No se pudo coordinar la escritura compartida.") from error
            except BaseException:
                stack.close()
                raise
        with stack:
            yield primary_ok, backup_ok, controls

    def locked(self, relative):
        """Cross-client lock under ``coordinacion`` (e.g. reservations, list download)."""
        @contextmanager
        def hold():
            with self._hold(relative):
                yield
        return hold()

    def _stored(self, folder, strict):
        state = _read(folder / "coordinacion" / "ruta.json")
        if state is None:
            return None
        if (Path(state["primary"]), Path(state["backup"])) != (self.primary, self.backup):
            if strict:
                raise CacheUnavailable("El respaldo ya está coordinando otra carpeta principal.")
            return None  # A stale record on the primary from another pairing.
        if state["active"] not in ("primary", "backup"):
            if strict:
                raise CacheUnavailable("Destino activo inválido.")
            return None
        return state

    def _plan(self, primary_ok, backup_ok):
        """Deterministic election from what answers now: (state, must_be_persisted)."""
        stored = {}
        if backup_ok:
            stored["backup"] = self._stored(self.backup, True)
        if primary_ok:
            stored["primary"] = self._stored(self.primary, False)
        found = [state for state in stored.values() if state]
        state = dict(max(found, key=_stamp)) if found else dict(
            primary=str(self.primary), backup=str(self.backup), active="primary")
        if primary_ok and backup_ok:
            return state, any(value != state for value in stored.values())
        wanted = "primary" if primary_ok else "backup"
        if state["active"] == wanted and state.get("degraded") and all(stored.values()):
            return state, False
        now = utc_now()
        if state["active"] != wanted and wanted == "backup":
            state["switched_at"] = now
        state.update(active=wanted, degraded=True, route_at=now)
        return state, True

    def _root(self, state):
        return self.primary if state["active"] == "primary" else self.backup

    @staticmethod
    def _persist(state, controls):
        for control in controls:
            atomic_json(control / "ruta.json", state)

    def resolve(self):
        primary_ok, backup_ok = self._view()
        state, dirty = self._plan(primary_ok, backup_ok)
        if not dirty:
            return self._root(state)
        with self._hold("ruta.lock") as (primary_ok, backup_ok, controls):
            state, dirty = self._plan(primary_ok, backup_ok)
            if dirty:
                self._persist(state, controls)
            return self._root(state)

    @contextmanager
    def write(self, root):
        with self._hold("ruta.lock") as (primary_ok, backup_ok, controls):
            state, dirty = self._plan(primary_ok, backup_ok)
            if dirty:
                self._persist(state, controls)
            if self._root(state) != root:
                raise CacheBusy("La carpeta activa ha cambiado; se retomará en el siguiente ciclo.")
            yield

    def maintain(self, on_sync=None):
        primary_ok, backup_ok = self._availability()
        if not (primary_ok and backup_ok):
            return
        state, _ = self._plan(True, True)
        field = ("switched_at" if state["active"] == "backup"
                 else "route_at" if state.get("degraded") else "replicated_at")
        wait = REPLICA_SECONDS if field == "replicated_at" else RECOVERY_SECONDS

        def recent(current):
            if not current.get(field):
                return False
            elapsed = (datetime.now(timezone.utc) - parse_time(current[field])).total_seconds()
            return -FUTURE_SKEW_SECONDS <= elapsed < wait  # A far-future stamp must not mute maintenance

        if recent(state):
            return
        with self._hold("ruta.lock") as (primary_ok, backup_ok, controls):
            if not (primary_ok and backup_ok):
                return
            state, _ = self._plan(True, True)
            if recent(state):
                return
            if on_sync is not None:
                on_sync(True)
            try:
                # After a period with one folder either side may hold records the other lacks:
                # merge both ways; the newest observation wins. A failing leg never prevents
                # the other one; the route only returns to the primary when both succeeded.
                failures = []
                for source, destination in ((self.backup, self.primary), (self.primary, self.backup)):
                    try:
                        replicate(source, destination)
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        failures.append(error)
                        logging.warning("Réplica SMB incompleta (%s → %s): %s",
                                        "respaldo" if source == self.backup else "principal",
                                        "principal" if source == self.backup else "respaldo", error)
                if failures:
                    raise failures[0]
                converged = state["active"] == "backup" or state.get("degraded")
                state.pop("degraded", None)
                state.update(active="primary", replicated_at=utc_now(), route_at=utc_now())
                self._persist(state, controls)
                if converged:
                    logging.info("Caché SMB: carpetas sincronizadas en ambos sentidos.")
            finally:
                if on_sync is not None:
                    on_sync(False)


def routed_write(cache):
    route = getattr(cache, "route", None)
    return route.write(cache.root) if route else nullcontext()

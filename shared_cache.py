"""MVP SMB cache. JSON results; OS-held reservations, never timestamp locks.

Only trusted peers with the same LAB-BAD data scope may use this repository.
No credentials, browser profiles, or SQLite files are written to the share.
"""
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
import errno
import getpass
import json
import logging
import os
import socket

SCHEMA = 1
MAX_BYTES = 2 * 1024 * 1024
SESSION_ID = uuid4().hex


class CacheBusy(RuntimeError):
    pass


class CacheUnavailable(RuntimeError):
    pass


def shared_root(key="shared_cache_root"):
    from app_paths import CONFIG_PATH
    from config import validate_shared_cache_root
    try:
        config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return validate_shared_cache_root(config.get(key)) or None
    except (OSError, ValueError, AttributeError):
        return None


def enabled():
    return bool(shared_root())


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds')


def parse_time(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('Fecha compartida sin zona horaria')
    return result


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + '.' + uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive(path):
    """Lock one byte until close (Windows/SMB). Never delete a lock file."""
    with Path(path).open('a+b') as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b'0')
            stream.flush()
        stream.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise CacheBusy('Consulta reservada por otro cliente') from exc
                raise
        else:
            import fcntl
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise CacheBusy('Consulta reservada por otro cliente') from exc
        try:
            yield stream
        finally:
            try:
                stream.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_UN)
            except OSError:
                # The share dropped while held; closing the handle releases the lock anyway.
                logging.debug('No se pudo liberar un bloqueo de una carpeta compartida desconectada')


def client_identity(local_directory):
    directory = Path(local_directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / 'shared-cache-client.json'
    with exclusive(directory / 'shared-cache-client.lock'):
        if path.exists():
            client_id = json.loads(path.read_text(encoding='utf-8'))['client_id']
        else:
            client_id = uuid4().hex
            atomic_json(path, {'client_id': client_id})
    return dict(client_id=client_id, session_id=SESSION_ID,
                user=getpass.getuser(), domain=os.environ.get('USERDOMAIN', ''),
                computer=socket.gethostname())


class SharedCache:
    def __init__(self, root, local_directory):
        self.root = Path(root)
        self.route = None
        # Fail closed: never create the root on a typo/offline network location.
        if not self.root.is_dir():
            raise CacheUnavailable('La carpeta compartida no está disponible')
        self.client = client_identity(local_directory)
        manifest = self.root / 'repositorio.json'
        try:
            data = json.loads(manifest.read_text(encoding='utf-8'))
        except FileNotFoundError:
            with exclusive(self.root / 'repositorio.lock'):
                if not manifest.exists():
                    atomic_json(manifest, dict(schema=SCHEMA, scope='maximo-indra/LAB-BAD',
                        repository_id=uuid4().hex, created_at=utc_now()))
                data = json.loads(manifest.read_text(encoding='utf-8'))
        if data.get('schema') != SCHEMA or data.get('scope') != 'maximo-indra/LAB-BAD':
            raise CacheUnavailable('Formato o ámbito del repositorio incompatible')
        for kind in ('averias', 'estados'):
            for base in ('datos', 'reservas'):
                (self.root / base / 'maximo-indra' / 'LAB-BAD' / kind).mkdir(parents=True, exist_ok=True)

    def path(self, base, kind, ot, suffix):
        if kind not in ('averias', 'estados') or not str(ot).isascii() or not str(ot).isdigit():
            raise ValueError('Clave de caché no válida')
        return self.root / base / 'maximo-indra' / 'LAB-BAD' / kind / (str(ot) + suffix)

    @contextmanager
    def reserve(self, kind, ot):
        # One reservation per visit. Hold both legacy locks in a fixed order
        # when reading both categories so older clients also see a busy OT.
        kinds = (kind,) if isinstance(kind, str) else tuple(sorted(set(kind)))
        with ExitStack() as stack:
            for category in kinds:
                path = self.path('reservas', category, ot, '.lock')
                if self.route:
                    # Held in every online coordination folder, so a client that sees only one
                    # folder still excludes the others.
                    stack.enter_context(self.route.locked(Path('reservas') / category / path.name))
                else:
                    stack.enter_context(exclusive(path))
            if self.route:
                path = self.route.control / 'reservas' / kinds[-1] / path.name
            atomic_json(path.with_suffix('.json'), dict(self.client, ot=str(ot), started_at=utc_now()))
            logging.info('Caché compartida: reserva %s %s', kinds, ot)
            yield

    def read(self, kind, ot, identity, max_age=None):
        path = self.path('datos', kind, ot, '.json')
        try:
            if path.stat().st_size > MAX_BYTES:
                raise ValueError('Resultado demasiado grande')
            result = json.loads(path.read_text(encoding='utf-8'))
            if (not isinstance(result, dict) or result.get('schema') != SCHEMA or result.get('ot') != str(ot)
                    or result.get('identity') != identity or result.get('kind') != kind):
                return None
            age = (datetime.now(timezone.utc) - parse_time(result['observed_at'])).total_seconds()
            if age < -60 or (max_age is not None and age > max_age):
                return None
            fields = result['fields']
            if not isinstance(fields, dict):
                return None
            for field in fields.values():
                if (not isinstance(field, dict) or field.get('checked') is not True
                        or not isinstance(field.get('text'), str)):
                    return None
                field_age = (datetime.now(timezone.utc) - parse_time(field['observed_at'])).total_seconds()
                if field_age < -60 or (max_age is not None and field_age > max_age):
                    return None
                if 'html' in field and not isinstance(field['html'], str):
                    return None
            return result
        except FileNotFoundError:
            return None
        except (ValueError, KeyError, TypeError):
            logging.warning('Caché compartida: resultado inválido descartado %s %s', kind, ot)
            return None

    def publish(self, kind, ot, identity, fields):
        """Caller holds reservation across read/query/publish. Only successes enter fields."""
        self.publish_information(ot, identity, {kind: fields})

    def publish_information(self, ot, identity, categories):
        """One routed publication and consultation ID, one atomic file per legacy category."""
        from shared_replica import routed_write
        consultation_id = uuid4().hex
        observed_at = utc_now()
        with routed_write(self):
            for kind, fields in categories.items():
                if fields:
                    result = dict(schema=SCHEMA, kind=kind, ot=str(ot), identity=identity,
                                  observed_at=observed_at, consultation_id=consultation_id,
                                  producer=self.client, fields=fields)
                    atomic_json(self.path('datos', kind, ot, '.json'), result)
        logging.info('Caché compartida: información publicada para OT %s', ot)

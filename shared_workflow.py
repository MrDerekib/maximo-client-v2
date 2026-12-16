"""Shared MVP list snapshots and verified state changes."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import logging
import time

from shared_cache import CacheBusy, atomic_json, enabled, exclusive, parse_time, shared_root, utc_now


LIST_TTL_SECONDS = 600
SCOPE = 'maximo-indra/LAB-BAD'
_seen_events = {}


def _read(path):
    try:
        with path.open('rb') as stream:
            data = stream.read(8 * 1024 * 1024 + 1)
        if len(data) > 8 * 1024 * 1024:
            raise ValueError('Archivo compartido demasiado grande')
        return json.loads(data)
    except FileNotFoundError:
        return None


def _validate_rows(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError('Listado compartido vacío')
    keys = set()
    for row in rows:
        if (not isinstance(row, list) or len(row) != 8
                or not all(isinstance(value, str) for value in row)
                or not row[0].isascii() or not row[0].isdigit()
                or row[0] in keys or row[7] != 'LAB-BAD'):
            raise ValueError('Listado fuera del ámbito LAB-BAD o con filas inválidas')
        keys.add(row[0])


def _fresh_snapshot(folder):
    payload = _read(folder / 'actual.json')
    if payload is None:
        return None
    if payload['schema'] != 1 or payload['scope'] != SCOPE:
        raise ValueError('Ámbito de listado compartido incorrecto')
    age = (datetime.now(timezone.utc) - parse_time(payload['observed_at'])).total_seconds()
    if not -30 <= age < LIST_TTL_SECONDS:
        return None
    _validate_rows(payload['rows'])
    return payload


@contextmanager
def list_turn(cache, checkpoint, waiting):
    folder = cache.root / 'listado'
    folder.mkdir(exist_ok=True)
    deadline = time.monotonic() + 180
    while True:
        checkpoint()
        payload = _fresh_snapshot(folder)
        if payload is not None:
            yield folder, payload
            return
        route = getattr(cache, 'route', None)
        lock = route.locked('descarga.lock') if route else exclusive(folder / 'descarga.lock')
        try:
            lock.__enter__()
        except CacheBusy:
            if time.monotonic() >= deadline:
                raise RuntimeError('Otro cliente sigue descargando el listado compartido.')
            waiting()
            time.sleep(0.5)
            continue
        try:
            yield folder, _fresh_snapshot(folder)
        finally:
            try:
                lock.__exit__(None, None, None)
            except OSError as error:
                logging.warning('No se pudo liberar la reserva de descarga en la compartida: %s', error)
        return


def publish_list(folder, df, observed_at, *, cache=None):
    rows = [[str(value if value is not None else '').strip() for value in row]
            for row in df.itertuples(index=False, name=None)]
    _validate_rows(rows)
    payload = dict(schema=1, scope=SCOPE, observed_at=observed_at, rows=rows)
    from shared_replica import routed_write
    with routed_write(cache):
        atomic_json(folder / 'actual.json', payload)
    logging.info('Listado compartido publicado: %d OTs', len(rows))
    return payload


def queue_state(conn, ot, status, checked_at, *, changed_at=None):
    root = shared_root()
    if not root or not status or not ot.isascii() or not ot.isdigit():
        return
    from shared_history import serial
    row = conn.execute('SELECT Nº_de_serie, Planta FROM maximo WHERE OT=?', (ot,)).fetchone()
    if row and row[1] == 'LAB-BAD' and serial(row[0]):
        observed = datetime.fromisoformat(checked_at).astimezone(timezone.utc).isoformat()
        event = dict(schema=1, scope=SCOPE, ot=ot, serial=serial(row[0]),
                     status=status, observed_at=observed)
        if changed_at:
            event['changed_at'] = changed_at
        conn.execute('INSERT OR REPLACE INTO shared_state_outbox VALUES (?,?,?)',
                     (root.casefold(), ot, json.dumps(event, ensure_ascii=False)))


def sync_states(cache=None):
    if not enabled():
        return 0
    import db
    from shared_history import flush_information, serial
    from shared_updater import open_cache
    cache = cache or open_cache()
    from shared_replica import routed_write
    queue_root = str(cache.route.primary if getattr(cache, 'route', None) else cache.root).casefold()
    folder = cache.root / 'cambios-estado'
    folder.mkdir(exist_ok=True)
    changed = 0
    with closing(db.get_connection()) as conn:
        # A legacy queue without an SMB path can be delivered once a share is configured.
        for destination, ot, encoded in conn.execute(
                "SELECT destination,ot,payload FROM shared_state_outbox WHERE destination IN (?, '')",
                (queue_root,)).fetchall():
            try:
                with routed_write(cache), exclusive(folder / (ot + '.lock')):
                    path = folder / (ot + '.json')
                    event = json.loads(encoded)
                    current = _read(path)
                    if current is None or parse_time(current['observed_at']) < parse_time(event['observed_at']):
                        atomic_json(path, event)
                    with conn:
                        conn.execute('DELETE FROM shared_state_outbox WHERE destination=? AND ot=? AND payload=?',
                                     (destination, ot, encoded))
            except CacheBusy:
                continue
        for path in folder.glob('*.json'):
            try:
                stat = path.stat()
                signature = stat.st_mtime_ns, stat.st_size
                if _seen_events.get(path) == signature:
                    continue
                event = _read(path)
                if event is None:
                    continue
                ot = event['ot']
                observed = parse_time(event['observed_at'])
                age = (datetime.now(timezone.utc) - observed).total_seconds()
                if (event['schema'] != 1 or event['scope'] != SCOPE or ot != path.stem
                        or not isinstance(event['status'], str) or not event['status'].strip()
                        or age < -30):
                    continue
                row = conn.execute('SELECT Nº_de_serie,Planta FROM maximo WHERE OT=?', (ot,)).fetchone()
                if not row:
                    continue
                if row[1] == 'LAB-BAD' and serial(row[0]) == event['serial']:
                    checked_at = observed.astimezone().replace(tzinfo=None).isoformat(timespec='microseconds')
                    with conn:
                        cursor = conn.execute(
                            """UPDATE maximo SET Seguimiento=?, Ultima_comprobacion_estado=?
                               WHERE OT=? AND COALESCE(Ultima_comprobacion_estado,'') < ?
                               AND COALESCE(Ultima_vez_visto,'') <= ?""",
                            (event['status'], checked_at, ot, checked_at, checked_at))
                        if cursor.rowcount:
                            db.save_status_change_time(conn, ot, event.get('changed_at'))
                        changed += cursor.rowcount
                _seen_events[path] = signature
            except (OSError, ValueError, TypeError, KeyError):
                logging.warning('Cambio de estado compartido inválido: %s', path.name)
    flush_information(cache)
    if changed:
        logging.info('Estados confirmados recibidos desde la compartida: %d', changed)
    return changed

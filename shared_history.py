"""Historical catalogue: offline union, dated evidence and conservative local import."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from shared_cache import atomic_json, exclusive, parse_time, utc_now
from detailed_description import sanitize_detail_html
from search_filters import normalize_filter_value

BASE = ('Descripción','Nº_de_serie','Fecha','Cliente','Tipo_de_trabajo','Seguimiento','Planta','Ultima_vez_visto')
READS = {'fault':('Descripcion_averia','Ultima_lectura_averia'),
         'detail':('Descripcion_detallada_texto','Ultima_lectura_detallada')}


def serial(value):
    return str(value or '').replace('\u00a0',' ').replace('\u202f',' ').strip()


def stamp(value):
    """Existing SQLite observation times are local wall time, not publication time."""
    if not value: return None
    try:
        moment=datetime.fromisoformat(str(value))
        if moment.tzinfo is None: moment=moment.astimezone()
        return moment.astimezone(timezone.utc).isoformat()
    except (ValueError,TypeError): return None


def usable(value):
    if not value: return ''
    try:
        moment=parse_time(value)
        if not datetime(1970, 1, 1, tzinfo=timezone.utc) <= moment <= datetime.now(timezone.utc): return ''
        return moment.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError, OSError): return ''


def consolidate(sources, *, only_ots=None):
    grouped=defaultdict(list); extras=defaultdict(list)
    for source in sources:
        with closing(sqlite3.connect(Path(source['snapshot']).as_uri()+'?mode=ro',uri=True)) as conn:
            conn.row_factory=sqlite3.Row
            for record in conn.execute('SELECT * FROM maximo'):
                row=dict(record); ot=str(row.get('OT','')).strip()
                if not re.fullmatch(r'[0-9]+',ot) or str(row.get('Planta','')).strip().upper()!='LAB-BAD': continue
                if only_ots is None or ot in only_ots:
                    grouped[ot].append((source['id'],row))
            tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name,key in [('internal_sat_orders','source_ot'),('report_discard_evidence','ot')]:
                if name in tables:
                    for record in conn.execute('SELECT * FROM '+name):
                        row=dict(record)
                        extras[str(row[key])].append({'table':name,'record':row,'source':source['id']})
    return _consolidate_records(grouped, extras)


def _consolidate_records(grouped, extras):
    output=[]; conflicts=[]
    for ot,variants in sorted(grouped.items()):
        identities={serial(row.get('Nº_de_serie')) for _,row in variants if serial(row.get('Nº_de_serie'))}
        if len(identities)>1:
            conflicts.append({'ot':ot,'kind':'identity','serials':sorted(identities)})
            continue
        fields={}
        for column in BASE:
            options=[]
            for source,row in variants:
                value=row.get(column)
                if value is None or value=='': continue
                observed=stamp(row.get('Ultima_vez_visto'))
                if column=='Seguimiento':
                    observed=max(filter(None,[observed,stamp(row.get('Ultima_comprobacion_estado'))]),default=None)
                item = dict(value=value, observed_at=observed, source=source)
                if column == 'Seguimiento' and row.get('Fecha_cambio_estado'):
                    item['changed_at'] = stamp(row['Fecha_cambio_estado'])
                options.append(item)
            if options:
                options.sort(key=lambda x:(usable(x['observed_at']),x['source']),reverse=True)
                fields[column]=options[0]
                alternatives=[]
                for option in options[1:]:
                    if option['value']!=options[0]['value'] and option not in alternatives: alternatives.append(option)
                if alternatives:
                    fields[column]['alternatives']=alternatives
                    conflicts.append({'ot':ot,'kind':'different_values','field':column})
        readings={}
        for kind,(column,date_column) in READS.items():
            options=[]
            for source,row in variants:
                text=str(row.get(column) or '')
                observed=stamp(row.get(date_column))
                if not text and not observed: continue
                item=dict(text=text,observed_at=observed,source=source,checked=bool(usable(observed)))
                if kind=='detail': item['html']=sanitize_detail_html(str(row.get('Descripcion_detallada_html') or ''))
                options.append(item)
            if options:
                options.sort(key=lambda x:(x['checked'],usable(x['observed_at']),x['source']),reverse=True)
                readings[kind]=options[0]
                alternatives=[x for x in options[1:] if x['text']!=options[0]['text']]
                if alternatives: readings[kind]['alternatives']=alternatives
        output.append(dict(ot=ot,identity={'serial':next(iter(identities),''),'site':'LAB-BAD'},
                           fields=fields,readings=readings,supplementary=extras[ot],
                           provenance=sorted({s for s,_ in variants})))
    return output,conflicts


def publish_catalogue(root,records,summary):
    folder=Path(root)/'catalogo'
    folder.mkdir(exist_ok=True)
    generation=uuid4().hex
    with exclusive(folder/'publicacion.lock'):
        current=folder/'actual.json'
        if current.exists():
            old=read_catalogue(root)
            existing={r['ot']:r for r in old['records']}
            # Never silently remove OTs previously contributed by other clients.
            existing.update({r['ot']:r for r in records})
            records=list(existing.values())
        target=folder/'versiones'/generation
        (target/'ots').mkdir(parents=True)
        for record in records: atomic_json(target/'ots'/(record['ot']+'.json'),record)
        payload=dict(schema=1,generation=generation,scope='maximo-indra/LAB-BAD',
                     created_at=utc_now(),records=records,summary=summary)
        atomic_json(target/'catalogo.json',payload)
        blob=(target/'catalogo.json').read_bytes()
        atomic_json(current,dict(schema=1,generation=generation,count=len(records),sha256=hashlib.sha256(blob).hexdigest()))
    return generation


def read_catalogue(root):
    folder=Path(root)/'catalogo'
    pointer=json.loads((folder/'actual.json').read_text(encoding='utf-8'))
    generation=pointer['generation']
    if pointer.get('schema')!=1 or not re.fullmatch(r'[a-f0-9]{32}',generation): raise ValueError('Catálogo incompatible')
    path=folder/'versiones'/generation/'catalogo.json'
    with path.open('rb') as stream: blob=stream.read(32*1024*1024+1)
    if len(blob)>32*1024*1024 or hashlib.sha256(blob).hexdigest()!=pointer['sha256']: raise ValueError('Catálogo incompleto o demasiado grande')
    result=json.loads(blob)
    if result.get('schema')!=1 or result.get('scope')!='maximo-indra/LAB-BAD' or result.get('generation')!=generation: raise ValueError('Ámbito de catálogo inválido')
    return result


def seed_readings(cache, records):
    """Only dated successful reads. No unverified status from old DB snapshots."""
    counts={'published':0,'busy':0}
    from shared_cache import CacheBusy
    for record in records:
        if not record['identity']['serial']: continue
        incoming={k:v for k,v in record['readings'].items() if v['checked'] and usable(v['observed_at'])}
        if not incoming: continue
        try:
            with cache.reserve('averias',record['ot']):
                current=cache.read('averias',record['ot'],record['identity'])
                fields=dict((current or {}).get('fields',{})); changed=False
                for kind,value in incoming.items():
                    old=fields.get(kind)
                    if old and usable(old['observed_at'])>=usable(value['observed_at']): continue
                    fields[kind]={k:v for k,v in value.items() if k!='alternatives'}
                    changed=True
                if changed:
                    cache.publish('averias',record['ot'],record['identity'],fields)
                    counts['published']+=1
        except CacheBusy: counts['busy']+=1
    return counts


def import_catalogue(conn, payload, *, remember_generation=True):
    """Only unknown rows can adopt a newer shared status. Keep its actual observation time."""
    import db
    revision=payload['generation']; inserted=filled=conflicts=0; imported=[]
    conn.row_factory=sqlite3.Row
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")  # Keep the recency check and update atomic.
        for record in payload['records']:
            ot=record['ot']; identity=record['identity']
            if not re.fullmatch(r'[0-9]+',ot) or identity.get('site')!='LAB-BAD': raise ValueError('OT inválida en catálogo')
            values={k:v['value'] for k,v in record['fields'].items() if k in BASE}
            if serial(values.get('Nº_de_serie'))!=identity['serial'] or values.get('Planta')!='LAB-BAD': raise ValueError('Identidad de catálogo contradictoria')
            local=conn.execute('SELECT * FROM maximo WHERE OT=?',(ot,)).fetchone()
            if local and ((local['Nº_de_serie'] and serial(local['Nº_de_serie'])!=identity['serial']) or (local['Planta'] and local['Planta']!='LAB-BAD')):
                conflicts+=1; continue
            imported.append(ot)
            tracking = normalize_filter_value(values.pop('Seguimiento', ''))
            status_field = record['fields'].get('Seguimiento', {})
            observed = usable(status_field.get('observed_at'))
            checked_at = parse_time(observed).astimezone().replace(tzinfo=None).isoformat() if observed else None
            if local is None:
                if tracking:
                    values.update(Seguimiento=tracking, Ultima_comprobacion_estado=checked_at)
                columns=['OT',*values,'Activo']
                conn.execute('INSERT INTO maximo ('+','.join('"'+c+'"' for c in columns)+') VALUES ('+','.join('?' for _ in columns)+')',[ot,*values.values(),None])
                conn.execute('INSERT INTO shared_history_imports(ot,revision) VALUES (?,?)',(ot,revision))
                if tracking:
                    db.save_status_change_time(conn, ot, status_field.get('changed_at'))
                inserted+=1
                local=conn.execute('SELECT * FROM maximo WHERE OT=?',(ot,)).fetchone()
            else:
                latest = max(stamp(local['Ultima_comprobacion_estado']) or '',
                             stamp(local['Ultima_vez_visto']) or '')
                if local['Activo'] is None and tracking and (
                        observed > latest or (not local['Seguimiento'] and not latest)):
                    conn.execute('UPDATE maximo SET Seguimiento=?, Ultima_comprobacion_estado=? WHERE OT=?',
                                 (tracking, checked_at, ot))
                    db.save_status_change_time(conn, ot, status_field.get('changed_at'))
                    filled += 1
                for field,value in values.items():
                    if not local[field] and value:
                        conn.execute('UPDATE maximo SET "'+field+'"=? WHERE OT=?',(value,ot));filled+=1
            for kind,(column,date_column) in READS.items():
                incoming=record['readings'].get(kind)
                if not incoming: continue
                checked=incoming.get('checked') is True and bool(usable(incoming.get('observed_at')))
                local_stamp=stamp(local[date_column])
                if local_stamp and (not checked or usable(local_stamp)>=usable(incoming['observed_at'])): continue
                if not checked and local[column]: continue
                date=(parse_time(incoming['observed_at']).astimezone().replace(tzinfo=None).isoformat(timespec='seconds') if checked else None)
                if kind=='fault':
                    conn.execute('UPDATE maximo SET Descripcion_averia=?,Ultima_lectura_averia=? WHERE OT=?',(incoming['text'],date,ot))
                else:
                    conn.execute('UPDATE maximo SET Descripcion_detallada_texto=?,Descripcion_detallada_html=?,Ultima_lectura_detallada=? WHERE OT=?',
                                 (incoming['text'],sanitize_detail_html(incoming.get('html','')),date,ot))
                filled+=1
            for item in record.get('supplementary',[]):
                # Preserve the historical evidence, without turning it into an operational authorization.
                encoded=json.dumps(item,ensure_ascii=False,sort_keys=True)
                conn.execute('INSERT OR IGNORE INTO shared_history_evidence(ot,digest,payload) VALUES (?,?,?)',
                             (ot,hashlib.sha256(encoded.encode()).hexdigest(),encoded))
        # CLOSE/CAN leave Maximo's list at once: history in those states is known inactive, not unknown.
        db.deactivate_closed_unknown(conn,imported)
        if remember_generation:
            conn.execute('INSERT OR REPLACE INTO shared_history_state(key,value) VALUES (?,?)',('generation',revision))
    return {'inserted':inserted,'fields':filled,'conflicts':conflicts,'generation':revision}


def sync_local(root=None):
    from shared_cache import shared_root
    location = root or shared_root()
    if not location: return {'inserted':0,'fields':0}
    import db
    root=Path(location)
    try:
        pointer=json.loads((root/'catalogo/actual.json').read_text(encoding='utf-8'))
        with closing(db.get_connection()) as conn:
            previous=conn.execute("SELECT value FROM shared_history_state WHERE key='generation'").fetchone()
            if previous and previous[0]==pointer.get('generation'): return {'inserted':0,'fields':0}
        payload=read_catalogue(root)
        # Decide before CLOSE/CAN can make the baseline row permanently inactive.
        # Only inspect matching contributions when the baseline generation changes.
        from shared_workflow import _read
        by_ot = {r['ot']: r for r in payload['records']}
        for path in (root / 'catalogo' / 'aportes').glob('*.json'):
            base = by_ot.get(path.stem)
            if base is None:
                continue
            try:
                item = _read(path)
                if item and _valid_contribution(item, path.stem):
                    fields = merge_contribution(base, item)['fields']
                    if 'Seguimiento' in fields:
                        base['fields']['Seguimiento'] = fields['Seguimiento']
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logging.warning("Aporte histórico no válido para OT %s", path.stem)
        with closing(db.get_connection()) as conn: result=import_catalogue(conn,payload)
        logging.info('Histórico compartido: %d OTs incorporadas, %d campos, %d discrepancias de identidad',result['inserted'],result['fields'],result['conflicts'])
        return result
    except FileNotFoundError:
        return {'inserted':0,'fields':0}
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        logging.warning('Histórico compartido no disponible; se mantienen los datos locales',exc_info=True)
        return {'inserted':0,'fields':0}

def merge_contribution(existing, incoming):
    """Keep the original identity and newer dated evidence when replicas diverge."""
    if existing['ot'] != incoming['ot'] or existing['identity'] != incoming['identity']:
        logging.warning("Identidad histórica discrepante para OT %s", existing['ot'])
        return existing

    def merged_values(key):
        merged = dict(existing[key])
        for name, new in incoming[key].items():
            old = merged.get(name)
            recency = lambda value: (bool(value.get('checked')), usable(value.get('observed_at')))
            if old is None or recency(new) > recency(old):
                merged[name] = new
        return merged

    evidence = list(existing.get("supplementary", []))
    evidence.extend(item for item in incoming.get("supplementary", []) if item not in evidence)
    return dict(existing, fields=merged_values("fields"), readings=merged_values("readings"),
                supplementary=evidence, provenance=sorted(set(existing.get("provenance", [])) | set(incoming.get("provenance", []))))


def _valid_contribution(record, ot):
    return (record.get("ot") == ot and record["identity"]["site"] == "LAB-BAD"
            and serial(record["fields"]["Nº_de_serie"]["value"]) == record["identity"]["serial"]
            and record["fields"]["Planta"]["value"] == "LAB-BAD")


def contribution_root(cache):
    return str(cache.route.primary if getattr(cache, 'route', None) else cache.root).casefold()


def queue_reconciliation(conn, ot, status, checked_at, destination):
    """A direct read has no SMB destination until the user enables sharing."""
    if not re.fullmatch(r'[0-9]+', ot):
        return
    row = conn.execute('SELECT Nº_de_serie, Planta FROM maximo WHERE OT=?', (ot,)).fetchone()
    if not row or not serial(row[0]) or row[1] != 'LAB-BAD':
        return
    event = dict(ot=ot, serial=serial(row[0]), status=status, observed_at=stamp(checked_at),
                 destination=destination)
    conn.execute("INSERT OR REPLACE INTO shared_history_state VALUES (?,?)",
                 (f"reconcile:{ot}:{destination}", json.dumps(event, ensure_ascii=False)))


MAX_CONTRIBUTION_CONFLICTS = 3


def _publish_reconciliation(conn, cache, key, event):
    from shared_replica import routed_write
    from shared_workflow import _read

    number = event['ot']
    destination = event['destination']
    if (not re.fullmatch(r'[0-9]+', number) or key != f"reconcile:{number}:{destination}"
            or destination not in ('', contribution_root(cache))):
        raise ValueError('Evento o destino incompatible')
    row = conn.execute('SELECT * FROM maximo WHERE OT=?', (number,)).fetchone()
    if (not row or row['Planta'] != 'LAB-BAD' or not event['serial']
            or serial(row['Nº_de_serie']) != event['serial']
            or not event['status'] or row['Seguimiento'] != event['status']
            or not event['observed_at'] or stamp(row['Ultima_comprobacion_estado']) != event['observed_at']
            or (stamp(row['Ultima_vez_visto']) or '') > event['observed_at']):
        raise ValueError('La observación ya no coincide con la fila local')

    source = cache.client['client_id']
    identity = dict(serial=event['serial'], site='LAB-BAD')
    status = dict(value=event['status'], observed_at=event['observed_at'], source=source)
    if row['Fecha_cambio_estado']:
        status['changed_at'] = stamp(row['Fecha_cambio_estado'])
    folder = cache.root / 'catalogo' / 'aportes'
    path = folder / (number + '.json')
    with routed_write(cache):
        folder.mkdir(parents=True, exist_ok=True)
        with exclusive(path.with_suffix('.lock')):
            existing = _read(path)
            if existing is None:
                # A first contribution must remain a full, independently readable
                # record. Use only this row, never scan the database per OT.
                records, _ = _consolidate_records({number: [(source, dict(row))]}, {number: []})
                records[0]['fields']['Seguimiento'] = status
                atomic_json(path, records[0])
            else:
                if not _valid_contribution(existing, number) or existing['identity'] != identity:
                    raise ValueError('Aporte incompatible')
                record = dict(ot=number, identity=identity, fields={'Seguimiento': status}, readings={},
                              supplementary=[], provenance=[source])
                combined = merge_contribution(existing, record)
                if combined != existing:
                    atomic_json(path, combined)


def flush_reconciliations(cache, ot=None):
    """Retry transient SMB failures. Retire persistent conflicts without deleting any OT."""
    import db
    from shared_cache import CacheBusy, CacheUnavailable

    with closing(db.get_connection()) as conn:
        conn.row_factory = sqlite3.Row
        pending = conn.execute("SELECT key,value FROM shared_history_state WHERE key GLOB ?",
                               ('reconcile:*' if ot is None else f'reconcile:{ot}:*',)).fetchall()
        for key, encoded in pending:
            event = None
            discarded = False
            try:
                event = json.loads(encoded)
                _publish_reconciliation(conn, cache, key, event)
            except CacheBusy:
                continue
            except (CacheUnavailable, OSError):
                # An unavailable share says nothing about the event's validity.
                if not event.get('io_warning'):
                    event['io_warning'] = True
                    with conn:
                        updated = conn.execute('UPDATE shared_history_state SET value=? WHERE key=? AND value=?',
                                               (json.dumps(event, ensure_ascii=False), key, encoded))
                    if updated.rowcount:
                        logging.warning("Publicación histórica aplazada para OT %s", event['ot'])
                continue
            except (ValueError, TypeError, KeyError, AttributeError):
                # Malformed JSON cannot be retried. Other conflicts may be transient
                # (e.g. a previous destination during a configuration change).
                failures = event.get('conflicts', 0) if isinstance(event, dict) else None
                if type(failures) is int and 0 <= failures < MAX_CONTRIBUTION_CONFLICTS - 1:
                    event['conflicts'] = failures + 1
                    with conn:
                        conn.execute('UPDATE shared_history_state SET value=? WHERE key=? AND value=?',
                                     (json.dumps(event, ensure_ascii=False), key, encoded))
                    continue
                discarded = True

            # A concurrent reconciliation may already have replaced this event.
            with conn:
                removed = conn.execute('DELETE FROM shared_history_state WHERE key=? AND value=?', (key, encoded))
            if discarded and removed.rowcount:
                logging.warning("Aporte pendiente descartado por incompatibilidad para OT %s", key.split(':', 2)[1])


INFORMATION_FIELDS = ('status', 'fault', 'detail')


def queue_information(ot, names):
    """Remember reads saved locally while no shared folder answered (idempotent per OT and field)."""
    import db
    ot = str(ot).strip()
    if not re.fullmatch(r'[0-9]+', ot):
        return
    with closing(db.get_connection()) as conn, conn:
        for name in names:
            if name in INFORMATION_FIELDS:
                conn.execute("INSERT OR REPLACE INTO shared_history_state VALUES (?,?)",
                             (f"informacion:{ot}:{name}", utc_now()))


def _local_information(conn, ot, names):
    """Rebuild shared fields from the local row; the stored read time is the observation time."""
    row = conn.execute("""SELECT Seguimiento, Ultima_comprobacion_estado, Fecha_cambio_estado,
                          Descripcion_averia, Ultima_lectura_averia, Descripcion_detallada_texto,
                          Descripcion_detallada_html, Ultima_lectura_detallada
                          FROM maximo WHERE OT=?""", (ot,)).fetchone()
    fields = {}
    if not row:
        return fields
    if 'status' in names and (row[0] or '').strip() and stamp(row[1]):
        fields['status'] = dict(checked=True, text=row[0], observed_at=stamp(row[1]))
        if usable(stamp(row[2])):     # Never publish a future or implausible change date.
            fields['status']['changed_at'] = usable(stamp(row[2]))
    if 'fault' in names and row[4] and stamp(row[4]):
        fields['fault'] = dict(checked=True, text=row[3] or '', observed_at=stamp(row[4]))
    if 'detail' in names and row[7] and stamp(row[7]):
        fields['detail'] = dict(checked=True, text=row[5] or '', html=row[6] or '', observed_at=stamp(row[7]))
    return fields


def _merge_information(cache, ot, identity, fields):
    """Merge onto the raw shared records (like the replica does); returns the records to publish.

    Never rewrites a record whose identity differs, and a field only replaces an existing one
    when its observation is newer (a far-future clock never wins). ``None`` means incompatible."""
    from shared_cache import SCHEMA, MAX_BYTES
    from shared_replica import _bounded
    from shared_updater import CATEGORIES

    dirty = {}
    for category in {CATEGORIES[name] for name in fields}:
        path = cache.path('datos', category, ot, '.json')
        current = {}
        try:
            if path.stat().st_size > MAX_BYTES:
                raise ValueError('Resultado demasiado grande')
            record = json.loads(path.read_text(encoding='utf-8'))
            if (not isinstance(record, dict) or record.get('schema') != SCHEMA or record.get('ot') != str(ot)
                    or record.get('kind') != category or record.get('identity') != identity
                    or not isinstance(record.get('fields'), dict)):
                return None
            current = record['fields']
        except FileNotFoundError:
            pass
        except ValueError:
            pass   # Unreadable content has nothing worth preserving.
        merged = dict(current)
        for name, field in fields.items():
            if CATEGORIES[name] != category:
                continue
            existing = merged.get(name)
            try:
                newer = (not isinstance(existing, dict)
                         or _bounded(field['observed_at']) > _bounded(existing['observed_at']))
            except (KeyError, TypeError, ValueError):
                newer = True
            if newer:
                merged[name] = field
        if merged != current:
            dirty[category] = merged
    return dirty


def flush_information(cache):
    """Publish reads made while no folder answered. Never overwrites a newer observation."""
    import db
    from shared_cache import CacheBusy, CacheUnavailable
    from shared_updater import local_identity

    with closing(db.get_connection()) as conn:
        pending = {}
        for key, value in conn.execute("SELECT key,value FROM shared_history_state WHERE key GLOB 'informacion:*'").fetchall():
            _, ot, name = key.split(':', 2)
            pending.setdefault(ot, {})[name] = (key, value)
        for ot, markers in pending.items():
            try:
                identity = local_identity(ot)
            except (ValueError, sqlite3.Error):
                identity = None   # Without serial or outside LAB-BAD it can never be shared.
            try:
                if identity is not None:
                    fields = _local_information(conn, ot, set(markers))
                    now = datetime.now(timezone.utc)
                    fields = {name: field for name, field in fields.items()
                              if (parse_time(field['observed_at']) - now).total_seconds() <= 60}
                    with cache.reserve(('averias', 'estados'), ot):
                        dirty = _merge_information(cache, ot, identity, fields)
                        if dirty is None:
                            logging.warning("Lectura pendiente descartada: la identidad compartida de la OT %s difiere", ot)
                        elif dirty:
                            cache.publish_information(ot, identity, dirty)
                with conn:
                    conn.executemany("DELETE FROM shared_history_state WHERE key=? AND value=?",
                                     list(markers.values()))
            except CacheBusy:
                continue
            except (CacheUnavailable, OSError):
                logging.info("Publicación de lecturas locales aplazada: carpeta compartida no disponible")
                return


def sync_contributions(cache):
    """One file per OT; duplicates never require rebuilding the baseline catalogue."""
    import db
    from config import load_config
    from shared_cache import CacheBusy
    from shared_replica import routed_write
    from shared_workflow import _read

    folder = cache.root / "catalogo" / "aportes"
    folder.mkdir(parents=True, exist_ok=True)
    flush_reconciliations(cache)
    pointer = _read(cache.root / "catalogo" / "actual.json")
    base_ots = {record['ot'] for record in read_catalogue(cache.root)['records']} if pointer else set()
    contributions = {p.stem: p for p in folder.glob("*.json") if re.fullmatch(r"[0-9]+", p.stem)}
    incoming, imported = [], []
    with closing(db.get_connection()) as conn:
        old = dict(conn.execute("SELECT key,value FROM shared_history_state WHERE key LIKE 'aporte:%'"))
        local = {ot for (ot,) in conn.execute(
            """SELECT OT FROM maximo WHERE Planta='LAB-BAD' AND NOT EXISTS
               (SELECT 1 FROM shared_history_imports WHERE ot=maximo.OT)""")}
        for ot, path in contributions.items():
            try:
                stat = path.stat()
                signature = f"{cache.root}:{stat.st_mtime_ns}:{stat.st_size}"
                key = f"aporte:{ot}"
                if old.get(key) == signature:
                    continue
                record = _read(path)
                if record and _valid_contribution(record, ot):
                    incoming.append(record)
                    imported.append((key, signature))
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                logging.warning("Aporte histórico no válido para OT %s", ot)
        result = import_catalogue(conn, {"generation": "aportes", "records": incoming},
                                  remember_generation=False)
        with conn:
            conn.executemany("INSERT OR REPLACE INTO shared_history_state VALUES (?,?)", imported)

    missing = local - base_ots - contributions.keys()
    published = 0
    if missing:
        source = {"id": cache.client["client_id"], "snapshot": str(Path(load_config().db_path).resolve())}
        records, _ = consolidate([source], only_ots=missing)
        for record in records:
            if not record["identity"]["serial"]:
                continue
            path = folder / (record["ot"] + ".json")
            try:
                with routed_write(cache), exclusive(path.with_suffix(".lock")):
                    if not path.exists():
                        atomic_json(path, record)
                        published += 1
            except CacheBusy:
                continue
    if published or result["inserted"]:
        logging.info("Histórico SMB: %d OTs aportadas, %d OTs incorporadas.", published, result["inserted"])
    return result

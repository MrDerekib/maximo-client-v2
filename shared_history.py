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
        return moment.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (ValueError,TypeError): return None


def usable(value):
    if not value: return ''
    try:
        moment=parse_time(value)
        if moment > datetime.now(timezone.utc): return ''
        return moment.astimezone(timezone.utc).isoformat()
    except (ValueError,TypeError): return ''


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
                options.append(dict(value=value,observed_at=observed,source=source))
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
    """Caller initialized DB schema. Existing local identity/status wins over history."""
    revision=payload['generation']; inserted=filled=conflicts=0
    conn.row_factory=sqlite3.Row
    with conn:
        for record in payload['records']:
            ot=record['ot']; identity=record['identity']
            if not re.fullmatch(r'[0-9]+',ot) or identity.get('site')!='LAB-BAD': raise ValueError('OT inválida en catálogo')
            values={k:v['value'] for k,v in record['fields'].items() if k in BASE}
            if serial(values.get('Nº_de_serie'))!=identity['serial'] or values.get('Planta')!='LAB-BAD': raise ValueError('Identidad de catálogo contradictoria')
            local=conn.execute('SELECT * FROM maximo WHERE OT=?',(ot,)).fetchone()
            if local and ((local['Nº_de_serie'] and serial(local['Nº_de_serie'])!=identity['serial']) or (local['Planta'] and local['Planta']!='LAB-BAD')):
                conflicts+=1; continue
            if local is None:
                columns=['OT',*values,'Activo']
                conn.execute('INSERT INTO maximo ('+','.join('"'+c+'"' for c in columns)+') VALUES ('+','.join('?' for _ in columns)+')',[ot,*values.values(),None])
                conn.execute('INSERT INTO shared_history_imports(ot,revision) VALUES (?,?)',(ot,revision))
                inserted+=1
                local=conn.execute('SELECT * FROM maximo WHERE OT=?',(ot,)).fetchone()
            else:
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
                supplementary=evidence, provenance=sorted(set(existing["provenance"]) | set(incoming["provenance"])))


def sync_contributions(cache):
    """One file per OT; duplicates never require rebuilding the baseline catalogue."""
    import db
    from config import load_config
    from shared_cache import CacheBusy
    from shared_replica import routed_write
    from shared_workflow import _read

    folder = cache.root / "catalogo" / "aportes"
    folder.mkdir(parents=True, exist_ok=True)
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
                if (record and record.get("ot") == ot and record["identity"]["site"] == "LAB-BAD"
                        and serial(record["fields"]["Nº_de_serie"]["value"]) == record["identity"]["serial"]
                        and record["fields"]["Planta"]["value"] == "LAB-BAD"):
                    incoming.append(record)
                    imported.append((key, signature))
            except (FileNotFoundError, ValueError, TypeError, KeyError):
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

"""Shared reservation and cache for the work order information reader."""
from contextlib import closing, contextmanager
import logging

import db
from app_paths import CONFIG_DIR
from shared_cache import SharedCache, CacheUnavailable, parse_time, shared_root, utc_now


def open_cache(root=None):
    from config import load_config
    from urllib.parse import urlparse
    if urlparse(load_config().maximo_url).hostname != 'eam.indraweb.net':
        raise CacheUnavailable('Esta prueba solo admite el Maximo corporativo de Indra')
    if root:
        return SharedCache(root, CONFIG_DIR)
    primary = shared_root()
    if not primary:
        raise CacheUnavailable('La caché de red no está configurada')
    backup = shared_root("shared_cache_backup")
    if backup:
        from shared_replica import SharedRoute
        route = SharedRoute(primary, backup)
        cache = SharedCache(route.resolve(), CONFIG_DIR)
        cache.route = route
        return cache
    return SharedCache(primary, CONFIG_DIR)


def local_identity(ot):
    with closing(db.get_connection()) as connection:
        row = connection.execute('SELECT Nº_de_serie, Planta FROM maximo WHERE OT=?', (ot,)).fetchone()
    if not row or str(row[1] or '').strip().upper() != 'LAB-BAD' or not row[0]:
        raise ValueError('OT sin número de serie o fuera del ámbito LAB-BAD')
    return {'serial': normalize_serial(row[0]), 'site': 'LAB-BAD'}


def normalize_serial(value):
    # Same whitespace policy as warehouse.serials_match; preserve internal spaces/case.
    return str(value).translate(str.maketrans({'\u00a0': ' ', '\u202f': ' '})).strip()


def verify_identity(driver, ot, expected):
    from selenium.webdriver.common.by import By
    if (driver.find_element(By.ID, 'mx45-tb').get_attribute('value') or '').strip() != str(ot):
        raise ValueError('La ficha no corresponde a la OT solicitada')
    values = driver.execute_script(r"""
        const norm=t=>String(t||'').normalize('NFKD').replace(/[\u0300-\u036f]/g,'')
            .replace(/\s+/g,' ').replace(/^[ *:]+|[ *:]+$/g,'').toLowerCase();
        return ['Nº de serie','Planta'].map(name=>{
            const label=[...document.querySelectorAll('label[for]')].find(e=>
                e.getClientRects().length && norm(e.textContent)===norm(name));
            return label ? document.getElementById(label.htmlFor)?.value : null;
        });
    """)
    if (not values or len(values) != 2 or values[0] is None
            or normalize_serial(values[0]) != expected['serial']
            or str(values[1] or '').strip().upper() != expected['site']):
        raise ValueError('La identidad/planta de Maximo no coincide con el registro local')


def local_time(value):
    return parse_time(value).astimezone().replace(tzinfo=None).isoformat(timespec='seconds')


def checked(text, **extra):
    return dict(checked=True, text=text, observed_at=utc_now(), **extra)


CATEGORIES = {'status': 'estados', 'fault': 'averias', 'detail': 'averias'}


def cached_ots(cache, preset):
    """After exhausting the batch, avoid hundreds of separate SMB misses."""
    categories = ('estados', 'averias') if preset == 'full' else ('estados',)
    return {path.stem for kind in categories
            for path in cache.path('datos', kind, '0', '.json').parent.glob('*.json')}


@contextmanager
def cached_information(cache, item, identity, can_query, force=False, report=None):
    """Read both legacy categories together. Only reserve on a cache miss.

    `force` (manual refresh) never serves from the cache: it always reserves the OT and yields
    nothing, then publishes what the visit read merged onto the raw shared record (the newest
    observation of each field wins). `report`, when given, receives what really happened:
    `published` (fields written) and, when nothing could be written, `skipped` = 'identity'
    (the shared record belongs to another identity) or 'newer' (every field already had a
    newer shared observation)."""
    from shared_history import stamp
    categories = {CATEGORIES[k] for k in item.fields}
    if force:
        with cache.reserve(('averias', 'estados'), item.ot):
            fields = {}
            try:
                yield fields, True
            finally:
                if fields:
                    from shared_history import _merge_information
                    dirty = _merge_information(cache, item.ot, identity, fields)
                    if report is not None:
                        report['published'] = (set() if dirty is None else
                                               {name for name, field in fields.items()
                                                if dirty.get(CATEGORIES[name], {}).get(name) == field})
                        if dirty is None:
                            report['skipped'] = 'identity'
                        elif not report['published']:
                            report['skipped'] = 'newer'
                    if dirty is None:
                        logging.warning('La ficha compartida de la OT %s tiene otra identidad; no se publica', item.ot)
                    elif dirty:
                        cache.publish_information(item.ot, identity, dirty)
        return

    def read():
        fields = {}
        for category in categories:
            age = 24 * 3600 if category == 'estados' else None
            record = cache.read(category, item.ot, identity, max_age=age)
            for name, value in (record or {}).get('fields', {}).items():
                if CATEGORIES.get(name) == category:
                    fields[name] = value
        if 'status' in fields:
            field = fields['status']
            with closing(db.get_connection()) as conn:
                row = conn.execute('SELECT Ultima_comprobacion_estado, Ultima_vez_visto FROM maximo WHERE OT=?',
                                   (item.ot,)).fetchone()
            observed = stamp(field['observed_at'])
            if not field['text'].strip() or not row or any(observed < (stamp(value) or '') for value in row):
                del fields['status']
        return fields

    fields = read()
    if not can_query or all(k in fields for k in item.fields):
        yield fields, False
        return
    # Even if two clients disagree about presence, they cannot open the same OT.
    with cache.reserve(('averias', 'estados'), item.ot):
        fields = read()
        before = set(fields)
        try:
            yield fields, True
        finally:
            # Merge partial results, preserving e.g. a previous checked empty fault.
            dirty = {CATEGORIES[k] for k in fields.keys() - before}
            if dirty:
                cache.publish_information(item.ot, identity, {
                    category: {k: v for k, v in fields.items() if CATEGORIES[k] == category}
                    for category in dirty
                })

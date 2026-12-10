"""Read-only shared enrichment/reconciliation. Browser creation is lazy on misses."""
from contextlib import closing, contextmanager
from datetime import datetime
from itertools import zip_longest
import logging

import db
from app_paths import CONFIG_DIR
from shared_cache import SharedCache, CacheBusy, CacheUnavailable, parse_time, shared_root, utc_now
from login_guard import MaximoConnectionError, MaximoConnectionPaused, connection_health, monitor_read, network_error
from task_priorities import coordinator, JobCancelled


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


class Browser:
    def __init__(self):
        self.driver = self.profile = None

    @monitor_read()
    def get(self):
        import updater
        if self.driver is None:
            self.driver, self.profile = updater._new_background_browser('maximo-cache-')
            self.driver.set_page_load_timeout(20)
        return self.driver

    def close(self):
        import updater
        driver, profile = self.driver, self.profile
        self.driver = self.profile = None
        updater._close_background_browser(driver, profile)


def checked(text, **extra):
    return dict(checked=True, text=text, observed_at=utc_now(), **extra)


def _can_query_maximo(limit, queried):
    return (limit is None or queried < limit) and connection_health.snapshot() is None


@contextmanager
def _cached_fields(cache, category, ot, identity, missing, can_query, *, max_age=None):
    """Reuse an atomic cache read. Reserve only the work that may contact Maximo."""
    def read():
        record = cache.read(category, ot, identity, max_age=max_age)
        return dict((record or {}).get("fields", {}))

    fields = read()
    if not can_query or not missing(fields):
        yield fields, False
        return
    with cache.reserve(category, ot):
        yield read(), True


def reconcile(limit, minimum_age_hours, progress):
    import updater
    candidates = db.inactive_tracking_candidates(None, minimum_age_hours)
    browser = Browser()
    changed = 0
    queried = 0
    try:
        if not candidates:
            return 0
        cache = open_cache()
        for index, (ot, previous) in enumerate(candidates, 1):
            coordinator.checkpoint('Conciliación · caché compartida', ot, index-1, len(candidates), on_pause=browser.close)
            try:
                identity = local_identity(ot)
                def missing_status(fields):
                    field = fields.get("status")
                    if not field or not field["text"].strip():
                        return True
                    with closing(db.get_connection()) as connection:
                        row = connection.execute(
                            "SELECT Ultima_comprobacion_estado FROM maximo WHERE OT=?", (ot,)
                        ).fetchone()
                    return bool(row and row[0] and local_time(field["observed_at"]) < row[0])

                can_query = _can_query_maximo(limit, queried)
                with _cached_fields(cache, "estados", ot, identity, missing_status,
                                    can_query, max_age=24*3600) as (fields, reserved):
                    if missing_status(fields):
                        if not reserved:
                            continue
                        queried += 1
                        driver = browser.get()
                        status = updater.read_workorder_status(driver, ot)
                        verify_identity(driver, ot, identity)
                        if not status.strip():
                            raise ValueError('Maximo devolvió un estado vacío')
                        field = checked(status)
                        # Persist locally even if publication subsequently fails.
                        applied = db.apply_reconciled_status(ot, status, checked_at=local_time(field['observed_at']))
                        if applied and status != previous:
                            changed += 1
                        cache.publish('estados', ot, identity, {'status': field})
                    else:
                        field = fields["status"]
                        logging.info('Caché compartida: reutilizado estado OT %s', ot)
                        if db.apply_reconciled_status(ot, field['text'], checked_at=local_time(field['observed_at'])) and field['text'] != previous:
                            changed += 1
            except (JobCancelled, MaximoConnectionError):
                raise
            except MaximoConnectionPaused:
                continue
            except CacheBusy:
                logging.info('Caché compartida: OT %s reservada; se aplaza sin consultar Maximo', ot)
            except OSError:
                logging.warning('Caché compartida inaccesible; conciliación aplazada', exc_info=True)
                break
            except Exception as exc:
                if (failure := network_error(exc)) is not None:
                    raise failure from exc
                logging.warning('Caché compartida: no se pudo conciliar OT %s', ot, exc_info=True)
            finally:
                if progress:
                    progress(index, len(candidates), str(ot))
    except (OSError, CacheBusy, CacheUnavailable, ValueError):
        logging.warning('Conciliación aplazada: repositorio compartido no disponible', exc_info=True)
    finally:
        browser.close()
    return changed


def enrich(limit, minimum_age_hours, include_fault, include_detail, cancel_event, progress):
    import updater
    faults = db.fault_description_candidates(None, minimum_age_hours) if include_fault else []
    details = db.detailed_description_candidates(None, minimum_age_hours) if include_detail else []
    candidates = list(dict.fromkeys(ot for pair in zip_longest(faults, details) for ot in pair if ot is not None))
    fault_set, detail_set = set(faults), set(details)
    browser = Browser()
    completed = 0
    queried = 0
    reset_view = False
    try:
        if not candidates:
            return 0
        cache = open_cache()
        for index, ot in enumerate(candidates, 1):
            if cancel_event is not None and cancel_event.is_set():
                break
            coordinator.checkpoint('Información ampliada · caché compartida', ot, index-1, len(candidates), on_pause=browser.close)
            try:
                identity = local_identity(ot)
                needed = (['fault'] if ot in fault_set else []) + (['detail'] if ot in detail_set else [])
                can_query = _can_query_maximo(limit, queried)
                with _cached_fields(cache, "averias", ot, identity,
                                    lambda fields: any(kind not in fields for kind in needed),
                                    can_query) as (fields, reserved):
                    loaded = False
                    dirty = False
                    attempted = False
                    for kind in needed:
                        if cancel_event is not None and cancel_event.is_set():
                            break
                        field = fields.get(kind)
                        if field is None:
                            if not reserved:
                                continue
                            if not attempted:
                                queried += 1
                                attempted = True
                            try:
                                driver = browser.get()
                                if reset_view:
                                    driver.refresh()
                                    updater.open_workorders_app(driver, headless=True)
                                    reset_view = False
                                if kind == 'fault':
                                    text = updater.read_workorder_fault_description(driver, ot, cancel_event=cancel_event)
                                    loaded = True
                                    verify_identity(driver, ot, identity)
                                    field = checked(text)
                                else:
                                    # Load/verify the identity before opening the long-description dialog.
                                    if not loaded:
                                        updater.read_workorder_status(driver, ot, cancel_event=cancel_event)
                                        loaded = True
                                    verify_identity(driver, ot, identity)
                                    try:
                                        text, html = updater.read_workorder_detailed_description(driver, ot, already_loaded=True, cancel_event=cancel_event)
                                        field = checked(text, html=html)
                                    finally:
                                        reset_view = True
                                fields[kind] = field
                                dirty = True
                            except (JobCancelled, MaximoConnectionError):
                                raise
                            except MaximoConnectionPaused:
                                continue
                            except Exception as exc:
                                if (failure := network_error(exc)) is not None:
                                    raise failure from exc
                                if cancel_event is not None and cancel_event.is_set():
                                    break
                                (db.mark_fault_description_attempt if kind == 'fault' else db.mark_detailed_description_attempt)(ot)
                                logging.warning('Caché compartida: lectura %s OT %s fallida', kind, ot, exc_info=True)
                                # Fresh session for later candidates after an uncertain UI state.
                                browser.close()
                                loaded = reset_view = False
                                continue
                        else:
                            logging.info('Caché compartida: reutilizado %s OT %s', kind, ot)
                        if kind == 'fault':
                            completed += bool(db.apply_fault_description(ot, field['text'], read_at=local_time(field['observed_at'])))
                        else:
                            from detailed_description import sanitize_detail_html
                            html = field.get('html', '')
                            completed += bool(db.apply_detailed_description(ot, field['text'], sanitize_detail_html(html), read_at=local_time(field['observed_at'])))
                    if dirty:
                        cache.publish('averias', ot, identity, fields)
            except (JobCancelled, MaximoConnectionError):
                raise
            except MaximoConnectionPaused:
                continue
            except CacheBusy:
                logging.info('Caché compartida: OT %s reservada; se aplaza sin consultar Maximo', ot)
            except OSError:
                logging.warning('Caché compartida inaccesible; información ampliada aplazada', exc_info=True)
                break
            except Exception as exc:
                if (failure := network_error(exc)) is not None:
                    raise failure from exc
                logging.warning('Caché compartida: OT %s aplazada', ot, exc_info=True)
            finally:
                if progress:
                    progress(index, len(candidates), str(ot))
    except (OSError, CacheBusy, CacheUnavailable, ValueError):
        logging.warning('Información ampliada aplazada: repositorio compartido no disponible', exc_info=True)
    finally:
        browser.close()
    return completed

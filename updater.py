from login_guard import MaximoConnectionError, MaximoConnectionPaused, check_login_access, monitor_read, network_error
from task_priorities import coordinator, scheduled, AUTOMATIC, MANUAL, JobCancelled, ReadYield
from selenium.common.exceptions import WebDriverException
# updater.py
from maximo_client import (
    setup_driver,
    create_edge_profile,
    cleanup_edge_profile,
    login,
    open_workorders_app,
    open_information_record,
    read_workorder_status,
    read_status_change_time,
    read_workorder_fault_description,
    read_workorder_detailed_description,
    apply_filter,
    download_file,
    ExportDownloadTimeout,
    move_downloaded_file,
    process_html_table,
)
from db import (
    InformationRequest, information_candidates, apply_fault_description, apply_observed_status,
    apply_reconciled_status, mark_fault_description_attempt, mark_reconciliation_attempt,
    update_database_from_df, apply_detailed_description, mark_detailed_description_attempt,
)
from config import load_config
from maintenance import cleanup_exports
from pathlib import Path
from app_paths import create_unique_directory
import logging
from contextlib import ExitStack, contextmanager, nullcontext
from login_guard import connection_health
from shared_cache import CacheBusy, CacheUnavailable, parse_time
import shared_updater
import shutil
import sqlite3
import time

INFORMATION_LIMIT = 5
INFORMATION_HOURS = 24


def _timed(label, operation, *args, **kwargs):
    started = time.monotonic()
    try:
        return operation(*args, **kwargs)
    finally:
        logging.info("Etapa %s: %.2fs", label, time.monotonic() - started)


def _update_progress(callback, phase):
    if callback is not None:
        callback(0, 0, phase)  # Export duration/size are unknown; no invented percentage.


def _download_export_once(headless, download_root, attempt, progress_callback=None):
    """Use a fresh Edge profile for each read-only export attempt."""
    profile_dir = create_edge_profile("maximo-update-")
    driver = None
    download_dir = None
    try:
        download_dir = str(create_unique_directory(download_root, "maximo-download-"))
        logging.info("Descarga XLS: intento %d/2; perfil %s", attempt, profile_dir)
        _update_progress(progress_callback, f"Abriendo Edge (intento {attempt}/2)")
        driver = _timed("abrir Edge", setup_driver, headless=headless,
                        profile_dir=profile_dir, download_dir=download_dir)
        _update_progress(progress_callback, "Iniciando sesión en Maximo")
        _timed("login", login, driver, headless=headless)
        _update_progress(progress_callback, "Abriendo listado de OTs")
        _timed("abrir listado", open_workorders_app, driver, headless=headless)
        _update_progress(progress_callback, "Esperando exportación y descarga del listado")
        downloaded = _timed("descargar XLS", download_file, driver, download_dir)
        _update_progress(progress_callback, "Preparando archivo descargado")
        return move_downloaded_file(downloaded)
    finally:
        try:
            if driver is not None:
                try:driver.quit()
                except WebDriverException:
                    # A dead tab/session may also fail to quit. Keep the original
                    # export failure available to the bounded recovery below.
                    logging.warning("Descarga XLS: Edge no respondió al cerrar la sesión.",exc_info=True)
        finally:
            cleanup_edge_profile(profile_dir)
            if download_dir is not None:
                shutil.rmtree(download_dir, ignore_errors=True)
            logging.info("Descarga XLS: intento %d/2 cerrado y limpiado.", attempt)


@monitor_read(probe=True)
def _download_listing(headless, progress_callback, shared=False):
    from shared_cache import utc_now
    started = time.monotonic()
    try:
        download_root = Path(load_config().download_dir).resolve()
        download_root.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                if not shared:
                    coordinator.checkpoint('Descargando listado')
                observed_at = utc_now()
                with coordinator.interruptible_read():
                    for attempt in (1, 2):
                        try:
                            file_path = _download_export_once(headless, download_root, attempt, progress_callback)
                            break
                        except WebDriverException as exc:
                            crashed='tab crashed' in str(getattr(exc,'msg','')).lower()
                            if not crashed and not isinstance(exc,ExportDownloadTimeout):raise
                            if attempt==2:
                                if crashed:
                                    raise RuntimeError('Edge volvió a fallar al cargar el listado tras el reintento. '
                                        'La actualización se detuvo antes de guardar datos.') from exc
                                raise
                            if crashed:
                                logging.warning('Descarga XLS: pestaña de Edge caída en intento %d/2; '
                                    'se reintentará una vez con una sesión nueva.',attempt,exc_info=True)
                                _update_progress(progress_callback,'La pestaña de Edge falló; reintentando con una sesión nueva')
                            else:
                                logging.warning('La descarga XLS falló; se reintentará con una sesión nueva de Edge.')
            except ReadYield:
                if shared:
                    raise
                coordinator.checkpoint('Descarga aplazada por acción prioritaria')
                continue
            if not shared and coordinator.checkpoint('Procesando listado'):
                Path(file_path).unlink(missing_ok=True)
                continue
            _update_progress(progress_callback, 'Procesando listado descargado')
            df = _timed('procesar XLS', process_html_table, file_path)
            if not shared and coordinator.checkpoint('Guardando listado'):
                Path(file_path).unlink(missing_ok=True)
                continue
            cleanup_exports(Path(file_path).parent)
            return df, observed_at
    finally:
        logging.info("Preparación del listado: %.2fs", time.monotonic() - started)


def _listing_for_update(headless, progress_callback):
    from shared_cache import CacheBusy, CacheUnavailable, enabled
    if not enabled():
        df, _ = _download_listing(headless, progress_callback)
        return df, None

    from contextlib import ExitStack
    import pandas as pd
    from shared_updater import local_time, open_cache
    from shared_workflow import list_turn, publish_list

    while True:
        try:
            with ExitStack() as stack:
                try:
                    cache = open_cache()
                    folder, snapshot = stack.enter_context(list_turn(
                        cache, lambda: coordinator.checkpoint('Esperando listado compartido'),
                        lambda: _update_progress(progress_callback, 'Otro cliente está descargando el listado'),
                    ))
                except (OSError, CacheUnavailable, ValueError, KeyError, TypeError) as error:
                    logging.warning('Carpeta compartida no disponible; se descargará desde Maximo: %s', error)
                    break
                if snapshot is not None:
                    logging.info('Listado reutilizado desde la compartida')
                    _update_progress(progress_callback, 'Usando el listado de la carpeta compartida')
                    return pd.DataFrame(snapshot['rows']), local_time(snapshot['observed_at'])

                df, observed_at = _download_listing(headless, progress_callback, shared=True)
                try:
                    publish_list(folder, df, observed_at, cache=cache)
                except (CacheBusy, CacheUnavailable, OSError, ValueError) as error:
                    logging.warning('No se pudo publicar el listado; se aplicará la descarga local: %s', error)
                return df, local_time(observed_at)
        except ReadYield:
            coordinator.checkpoint('Descarga aplazada por acción prioritaria')

    _update_progress(progress_callback, 'Carpeta compartida inaccesible · descargando desde Maximo')
    df, observed_at = _download_listing(headless, progress_callback)
    return df, local_time(observed_at)


@scheduled("Actualizar listado de Maximo", MANUAL)
def run_update(headless=True, progress_callback=None):
    started = time.monotonic()
    try:
        df, observed_at = _listing_for_update(headless, progress_callback)
        _update_progress(progress_callback, 'Guardando cambios en la base de datos')
        if observed_at is None:
            result = update_database_from_df(df)
        else:
            result = update_database_from_df(df, shared_observation=observed_at)
        logging.info("Actualización de base de datos completada.")
        _update_progress(progress_callback, 'Finalizando actualización')
        return result
    finally:
        logging.info("Actualización total: %.2fs", time.monotonic() - started)


def _mark_failed(item, names):
    for name in names:
        if name == "status":
            # A failed read never changes Activo, but it does consume the 24 h attempt window.
            mark_reconciliation_attempt(item.ot)
        elif name == "fault":
            mark_fault_description_attempt(item.ot)
        elif name == "detail":
            mark_detailed_description_attempt(item.ot)


def _save_information(item, name, field, manual, cache):
    """Use the original observation time for both local and shared results."""
    from shared_history import contribution_root
    from detailed_description import sanitize_detail_html

    observed = parse_time(field['observed_at']).astimezone().replace(tzinfo=None).isoformat()
    if name == 'status':
        if manual:
            return apply_observed_status(item.ot, field['text'], observed, changed_at=field.get('changed_at'),
                                         contribution_root=contribution_root(cache) if cache else '')
        # A stored read counts even when the text is unchanged: it may have resolved Activo.
        return apply_reconciled_status(item.ot, field['text'], observed, changed_at=field.get('changed_at'),
                                       contribution_root=contribution_root(cache) if cache else '')

    options = {'read_at': observed}
    if manual:
        options['force'] = True
    if name == 'fault':
        return apply_fault_description(item.ot, field['text'], **options)
    if name == 'detail':
        return apply_detailed_description(item.ot, field['text'], sanitize_detail_html(field.get('html', '')), **options)
    raise ValueError(f'Campo de OT desconocido: {name}')


def _read_loaded_field(driver, ot, name, cancel_event):
    """Readers share one verified form. Keep the modal detail editor last."""
    options = dict(already_loaded=True, cancel_event=cancel_event)
    if name == 'status':
        status = read_workorder_status(driver, ot, **options)
        if not (status or '').strip():
            raise ValueError('Maximo devolvió un estado vacío')
        field = shared_updater.checked(status)
        changed_at = read_status_change_time(driver)
        if changed_at:
            field['changed_at'] = changed_at
        return field
    if name == 'fault':
        return shared_updater.checked(read_workorder_fault_description(driver, ot, **options))
    if name == 'detail':
        text, html = read_workorder_detailed_description(driver, ot, **options)
        return shared_updater.checked(text, html=html)
    raise ValueError(f'Campo de OT desconocido: {name}')


class _RepeatedDetailFailure(RuntimeError):
    """Stop the batch after repeated failures of the modal detail editor."""


class _InformationSession:
    """One lazy browser for the batch, retired only between orders on priority changes."""
    def __init__(self, manual, cancel_event, cache):
        self.manual = manual
        self.cancel_event = cancel_event
        self.cache = cache
        self.driver = self.profile = None
        self.reset_view = False
        self.detail_failures = self.queried = 0

    def close(self):
        driver, profile = self.driver, self.profile
        self.driver = self.profile = None
        self.reset_view = False
        if driver is not None or profile is not None:
            _close_background_browser(driver, profile)

    def cancelled(self):
        return self.cancel_event is not None and self.cancel_event.is_set()

    def failure(self, item, names, error):
        if isinstance(error, (MaximoConnectionError, MaximoConnectionPaused, JobCancelled, ReadYield)):
            raise error
        if (failure := network_error(error)) is not None:
            raise failure from error
        if isinstance(error, WebDriverException):
            check_login_access(self.driver)
        if not self.cancelled():
            _mark_failed(item, names)
            logging.warning("No se pudo leer %s de la OT %s: %s", ', '.join(names), item.ot, error)

    @monitor_read()
    def visit(self, item, missing, fields, identity):
        # A failed browser setup or reset also consumes this order's slot.
        self.queried += 1
        if self.driver is None:
            self.driver, self.profile = _new_background_browser('maximo-information-')
            self.driver.set_page_load_timeout(20)
        elif self.reset_view:
            # Dojo keeps a stale editor even after closing the detail dialog.
            self.driver.refresh()
            open_workorders_app(self.driver, headless=True)
            self.reset_view = False
        try:
            open_information_record(self.driver, item.ot, self.cancel_event)
            if identity:
                shared_updater.verify_identity(self.driver, item.ot, identity)
        except Exception as exc:
            self.failure(item, missing, exc)
            return 0

        completed = 0
        for name in missing:
            if self.cancelled():
                break
            if name == 'detail':
                self.reset_view = True
            try:
                field = _read_loaded_field(self.driver, item.ot, name, self.cancel_event)
            except Exception as exc:
                self.failure(item, (name,), exc)
                if name == 'detail' and not self.cancelled():
                    self.detail_failures += 1
                    if self.detail_failures >= 3:
                        raise _RepeatedDetailFailure(
                            "La lectura detallada se detuvo tras 3 fallos consecutivos. "
                            "Las OT restantes siguen pendientes para otro intento.") from exc
                continue
            if name == 'detail':
                self.detail_failures = 0
            # Commit each successful field before honouring a late cancellation.
            fields[name] = field
            completed += _save_information(item, name, field, self.manual, self.cache)
        return completed


def _queue_unpublished(item, fields):
    """Verified results are in the local database; publish them once a shared folder is back."""
    from shared_history import queue_information
    try:
        queue_information(item.ot, [name for name in item.fields if name in fields])
    except sqlite3.Error:
        logging.warning("No se pudo anotar la publicación pendiente de la OT %s", item.ot, exc_info=True)


@contextmanager
def _information_turn(cache, item, identity, can_query, manual, report=None):
    """Shared turn for one OT, yielding (fields, reserved, busy).

    A manual refresh always visits Maximo; if another client holds the reservation it still reads
    (the user asked for it), saves locally and leaves the publication queued (`busy`)."""
    with ExitStack() as stack:
        try:
            options = {'force': True, 'report': report} if manual else {}
            fields, reserved = stack.enter_context(
                shared_updater.cached_information(cache, item, identity, can_query, **options))
            busy = False
        except CacheBusy:
            if not manual:
                raise
            logging.info("OT %s reservada por otro cliente; se lee y se publicará después", item.ot)
            fields, reserved, busy = {}, True, True
        yield fields, reserved, busy


def _follow_route(cache):
    """After a busy publication, follow a route change instead of retrying a stale root."""
    route = getattr(cache, 'route', None)
    if route is None:
        return cache
    try:
        if route.resolve() == cache.root:
            return cache
        return shared_updater.open_cache()
    except (OSError, CacheBusy, CacheUnavailable, ValueError):
        return cache


@scheduled("Información de OT", AUTOMATIC)
def read_workorder_information(preset="status", limit=INFORMATION_LIMIT, minimum_age_hours=INFORMATION_HOURS,
                               cancel_event=None, force_ots=None, progress_callback=None, outcomes=None):
    """One queue, one Maximo budget and at most one visit per OT, including manual refresh.

    The manual refresh (`force_ots`) is the same pipeline with two differences: it reads the
    three fields of the selected OT regardless of age and budget, and it never serves them from the
    shared cache (it always visits Maximo). It still reserves, verifies the identity and publishes
    like the background task. `outcomes`, when given, receives per OT one of: publicada, parcial,
    más reciente, otra identidad (what the shared record really got), en cola, reservada, leída,
    sin leer."""
    from shared_cache import enabled
    manual = force_ots is not None
    shared = enabled()
    if manual:
        selected = dict.fromkeys(str(ot).strip() for ot in force_ots if str(ot).strip())
        items = [InformationRequest(ot, None, ('status', 'fault', 'detail')) for ot in selected]
    else:
        if preset not in ('status', 'full'):
            return 0
        limit = min(100, max(1, int(limit)))
        items = information_candidates(preset, None if shared else limit, minimum_age_hours)
    if not items or (cancel_event is not None and cancel_event.is_set()):
        return 0
    degraded = False
    try:
        cache = shared_updater.open_cache() if shared else None
    except CacheBusy:
        if not manual:
            logging.info("Información de OT aplazada: la coordinación compartida está ocupada")
            return 0
        logging.info("Lectura manual en modo directo: la coordinación compartida está ocupada")
        cache, shared, degraded = None, False, True
    except (OSError, CacheUnavailable, ValueError) as error:
        # No shared folder at all: read straight from Maximo with the normal batch size and
        # keep the local results queued for publication when a folder returns.
        logging.info("Modo directo: sin carpeta compartida (%s)", error)
        cache, shared, degraded = None, False, True
        if not manual:
            items = items[:limit]

    session = _InformationSession(manual, cancel_event, cache)
    completed = 0
    cached = None
    budgeted = (shared or degraded) and not manual
    retried = set()

    def outcome(item, value):
        if outcomes is not None:
            outcomes[item.ot] = value

    try:
        for index, item in enumerate(items, 1):
            if session.cancelled():
                break
            can_query = not budgeted or (session.queried < limit and connection_health.snapshot() is None)
            if not can_query:
                if not shared:
                    break  # Direct mode has no shared results to serve once the budget is spent.
                if cached is None:
                    cached = shared_updater.cached_ots(cache, preset)
                if item.ot not in cached:
                    continue
            coordinator.checkpoint('Información de OT', item.ot, index-1, len(items), on_pause=session.close)
            if session.cancelled():
                break
            fields, identity, busy, visiting = {}, None, False, False
            published = {}
            outcome(item, "sin leer")
            try:
                if shared or degraded:
                    # Verified against the form like a shared read. Without serial the background
                    # task skips the OT; a manual or direct read still happens but is never shared.
                    try:
                        identity = shared_updater.local_identity(item.ot)
                    except ValueError as exc:
                        if shared and not manual:
                            session.failure(item, item.fields, exc)
                            continue
                        identity = None
                sharing = shared and identity is not None
                turn = (_information_turn(cache, item, identity, can_query, manual, published)
                        if sharing else nullcontext(({}, True, False)))
                with turn as (fields, reserved, busy):
                    missing = []
                    for name in item.fields:
                        if name in fields:
                            completed += _save_information(item, name, fields[name], manual, cache)
                        else:
                            missing.append(name)
                    if missing and reserved and not session.cancelled():
                        visiting = True      # Browser and Maximo errors are not shared-folder errors.
                        completed += session.visit(item, missing, fields, identity)
                        visiting = False
                    if cache and 'status' in item.fields and 'status' in fields:
                        # A first contribution can include both descriptions from this visit.
                        from shared_history import flush_reconciliations
                        flush_reconciliations(cache, item.ot)
                read = any(name in fields for name in item.fields)
                queued = bool(identity) and (degraded or busy) and read
                if queued:
                    _queue_unpublished(item, fields)
                if not read:
                    outcome(item, "sin leer")
                elif busy:
                    outcome(item, "reservada")
                elif queued:
                    outcome(item, "en cola")
                elif not sharing:
                    outcome(item, "leída")
                elif published.get('skipped') == 'identity':
                    outcome(item, "otra identidad")
                elif published.get('skipped') == 'newer':
                    outcome(item, "más reciente")
                elif manual and published.get('published', set()) < {n for n in item.fields if n in fields}:
                    outcome(item, "parcial")
                else:
                    outcome(item, "publicada")
            except CacheBusy:
                if shared and identity and any(name in fields for name in item.fields):
                    # The read is done; only its publication met a route change.
                    logging.info("Ruta compartida cambiada; la lectura de la OT %s queda pendiente de publicar", item.ot)
                    _queue_unpublished(item, fields)
                    outcome(item, "en cola")
                else:
                    logging.info("OT %s reservada por otro cliente", item.ot)
                if shared:
                    cache = session.cache = _follow_route(cache)
            except MaximoConnectionPaused:
                if not budgeted:
                    raise
            except (MaximoConnectionError, JobCancelled, ReadYield, _RepeatedDetailFailure):
                raise
            except (CacheUnavailable, OSError) as error:
                if not shared or (visiting and not isinstance(error, CacheUnavailable)):
                    raise   # Only shared-folder failures are handled here, not browser/Maximo ones.
                # A folder dropped mid-batch. Keep this read for publication, then follow the
                # surviving folder, or continue directly from Maximo when none answers.
                if identity and any(name in fields for name in item.fields):
                    _queue_unpublished(item, fields)
                    outcome(item, "en cola")
                try:
                    cache = session.cache = shared_updater.open_cache()
                    cached = None
                    logging.info("Carpeta compartida cambiada durante el lote: %s", error)
                except (OSError, CacheBusy, CacheUnavailable, ValueError):
                    logging.info("Modo directo: ninguna carpeta compartida responde (%s)", error)
                    cache = session.cache = None
                    shared, degraded, budgeted = False, True, not manual
                if manual and not any(name in fields for name in item.fields) and item.ot not in retried:
                    # Nothing was read yet: do the same OT again against the surviving folder or directly.
                    retried.add(item.ot)
                    items.append(item)
            except Exception as exc:
                if (failure := network_error(exc)) is not None:
                    raise failure from exc
                logging.warning("No se pudo completar la información de la OT %s", item.ot, exc_info=True)
            finally:
                if progress_callback:
                    progress_callback(index, len(items), item.ot)
    finally:
        session.close()
    return completed


def _close_background_browser(driver, profile):
    try:
        if driver is not None: driver.quit()
    finally:
        if profile is not None:
            cleanup_edge_profile(profile)


def _new_background_browser(prefix):
    profile = create_edge_profile(prefix)
    driver = None
    try:
        driver = setup_driver(headless=True, profile_dir=profile)
        login(driver, headless=True)
        open_workorders_app(driver, headless=True)
        return driver, profile
    except Exception:
        _close_background_browser(driver, profile)
        raise

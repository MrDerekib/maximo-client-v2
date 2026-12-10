from login_guard import MaximoConnectionError, check_login_access, monitor_read, network_error
from task_priorities import coordinator, scheduled, AUTOMATIC, MANUAL, ReadYield
from selenium.common.exceptions import WebDriverException
# updater.py
from maximo_client import (
    setup_driver,
    create_edge_profile,
    cleanup_edge_profile,
    login,
    open_workorders_app,
    read_workorder_status,
    read_workorder_fault_description,
    read_workorder_detailed_description,
    apply_filter,
    download_file,
    ExportDownloadTimeout,
    move_downloaded_file,
    process_html_table,
)
from db import (
    apply_fault_description, apply_observed_status, apply_reconciled_status, fault_description_candidates,
    mark_fault_description_attempt, inactive_tracking_candidates, update_database_from_df,
    detailed_description_candidates, apply_detailed_description, mark_detailed_description_attempt,
)
from config import load_config
from maintenance import cleanup_exports
from pathlib import Path
from app_paths import create_unique_directory
import logging
from itertools import zip_longest
import shutil
import time

INACTIVE_RECONCILIATION_LIMIT = 5
INACTIVE_RECONCILIATION_HOURS = 24
FAULT_DESCRIPTION_LIMIT = 5
FAULT_DESCRIPTION_HOURS = 24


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
                except (CacheBusy, OSError, ValueError) as error:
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


@scheduled("Conciliación de OTs", AUTOMATIC)
def reconcile_inactive_tracking(limit=INACTIVE_RECONCILIATION_LIMIT,
                                minimum_age_hours=INACTIVE_RECONCILIATION_HOURS,
                                progress_callback=None):
    """Contrasta en Maximo OT históricas con seguimiento que requiere revisión."""
    from shared_cache import enabled
    if enabled():
        from shared_updater import reconcile
        return _observe_shared_read(reconcile, limit, minimum_age_hours, progress_callback)
    return _reconcile_direct(limit, minimum_age_hours, progress_callback)


@monitor_read()
def _reconcile_direct(limit, minimum_age_hours, progress_callback):
    candidates = inactive_tracking_candidates(limit, minimum_age_hours)
    if not candidates:
        logging.info("Conciliación de OT inactivas: no hay candidatas pendientes.")
        return 0

    profile_dir = create_edge_profile("maximo-reconcile-")
    driver = None
    changed = 0
    try:
        logging.info("Conciliación de OT inactivas: revisando hasta %d OT.", len(candidates))
        driver = setup_driver(headless=True, profile_dir=profile_dir)
        login(driver, headless=True)
        open_workorders_app(driver, headless=True)
        def retire_browser():
            nonlocal driver, profile_dir
            old_driver, old_profile = driver, profile_dir
            driver, profile_dir = None, None
            _close_background_browser(old_driver, old_profile)
        for position, (ot, previous_status) in enumerate(candidates, start=1):
            if coordinator.checkpoint('Conciliación', ot, position-1, len(candidates),
                    on_pause=retire_browser):
                driver, profile_dir = _new_background_browser('maximo-reconcile-')
            try:
                status = read_workorder_status(driver, ot)
                if apply_reconciled_status(ot, status):
                    if status and status != previous_status:
                        changed += 1
                        logging.info(
                            "OT inactiva %s: seguimiento %s -> %s",
                            ot, previous_status, status,
                        )
                    elif status:
                        logging.info(
                            "OT inactiva %s: estado confirmado sin cambios (%s)",
                            ot, status,
                        )
                    else:
                        logging.warning(
                            "OT inactiva %s: Maximo no devolvió un estado; se reintentará en 24 h.",
                            ot,
                        )
            except Exception as exc:
                if isinstance(exc, MaximoConnectionError):
                    raise
                if (failure := network_error(exc)) is not None:
                    raise failure from exc
                if isinstance(exc, WebDriverException):
                    check_login_access(driver)
                logging.warning("No se pudo conciliar la OT inactiva %s: %s", ot, exc)
            finally:
                if progress_callback is not None:
                    progress_callback(position, len(candidates), str(ot))
    finally:
        try:
            if driver is not None:
                driver.quit()
        finally:
            if profile_dir is not None:
                cleanup_edge_profile(profile_dir)
    logging.info("Conciliación de OT inactivas completada: %d seguimientos actualizados.", changed)
    return changed


@scheduled("Información ampliada", AUTOMATIC)
def enrich_fault_descriptions(limit=FAULT_DESCRIPTION_LIMIT,
                              minimum_age_hours=FAULT_DESCRIPTION_HOURS,
                              include_fault=True, include_detail=False, cancel_event=None,
                              force_ots=None, progress_callback=None):
    """Read optional fault and full details in the same Maximo session/OT visit."""
    from shared_cache import enabled
    if enabled() and force_ots is None:
        from shared_updater import enrich
        return _observe_shared_read(enrich, limit, minimum_age_hours, include_fault,
                                    include_detail, cancel_event, progress_callback)
    return _enrich_direct(limit, minimum_age_hours, include_fault, include_detail,
                          cancel_event, force_ots, progress_callback)


def _observe_shared_read(function, *args):
    from login_guard import connection_health
    try:
        return function(*args)
    except MaximoConnectionError as error:
        if connection_health.snapshot() is None:
            connection_health.failed(error)
        raise


@monitor_read()
def _enrich_direct(limit, minimum_age_hours, include_fault, include_detail,
                   cancel_event, force_ots, progress_callback):
    forced = force_ots is not None
    if forced:
        # Explicit selection only: never reset read timestamps or scan all rows.
        faults = list(dict.fromkeys(str(ot).strip() for ot in force_ots if str(ot).strip()))
        details = list(faults)
    else:
        faults = (fault_description_candidates(limit=None, minimum_age_hours=minimum_age_hours)
                  if include_fault else [])
        details = (detailed_description_candidates(limit=None, minimum_age_hours=minimum_age_hours)
                   if include_detail else [])
    candidates = list(dict.fromkeys(
        ot for pair in zip_longest(faults, details) for ot in pair if ot is not None
    ))
    if limit is not None:
        candidates = candidates[:limit]
    if not candidates:
        logging.info("Información ampliada: no hay OT activas pendientes.")
        return 0

    fault_set, detail_set = set(faults), set(details)
    profile_dir = create_edge_profile("maximo-fault-")
    driver = None
    completed = 0
    try:
        logging.info("Información ampliada: revisando hasta %d OT.", len(candidates))
        driver = setup_driver(headless=True, profile_dir=profile_dir)
        login(driver, headless=True)
        open_workorders_app(driver, headless=True)
        # A stuck refresh must not block cancellation or app shutdown indefinitely.
        driver.set_page_load_timeout(20)
        reset_view = False
        detail_failures = 0
        def retire_browser():
            nonlocal driver, profile_dir
            old_driver, old_profile = driver, profile_dir
            driver, profile_dir = None, None
            _close_background_browser(old_driver, old_profile)
        for position, ot in enumerate(candidates, start=1):
            if cancel_event is not None and cancel_event.is_set():
                break
            if coordinator.checkpoint('Información ampliada', ot, position-1, len(candidates),
                    on_pause=retire_browser):
                if cancel_event is not None and cancel_event.is_set():
                    break
                driver, profile_dir = _new_background_browser('maximo-fault-')
                driver.set_page_load_timeout(20)
                reset_view = False
            if reset_view:
                # Maximo leaves the Dojo long-description widget in a stale
                # state after closing it. Refresh before the next OT so the
                # editor and Cancel button belong to the new record.
                driver.refresh()
                open_workorders_app(driver, headless=True)
                reset_view = False
            loaded = False
            if ot in fault_set:
                try:
                    description = read_workorder_fault_description(driver, ot, cancel_event=cancel_event)
                    loaded = True
                    if apply_fault_description(ot, description, **({"force": True} if forced else {})):
                        completed += 1
                except Exception as exc:
                    if isinstance(exc, MaximoConnectionError):
                        raise
                    if (failure := network_error(exc)) is not None:
                        raise failure from exc
                    if isinstance(exc, WebDriverException):
                        check_login_access(driver)
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    mark_fault_description_attempt(ot)
                    logging.warning("No se pudo leer la avería de la OT %s: %s", ot, exc)
            if cancel_event is not None and cancel_event.is_set():
                break
            if forced:
                try:
                    status = read_workorder_status(driver, ot, already_loaded=loaded, cancel_event=cancel_event)
                    loaded = True
                    if apply_observed_status(ot, status):
                        completed += 1
                        logging.info('Actualización manual OT %s: seguimiento leído en Maximo=%s', ot, status)
                    else:
                        logging.warning('Actualización manual OT %s: estado vacío o registro ausente; se conserva el seguimiento anterior', ot)
                except Exception as exc:
                    if isinstance(exc, MaximoConnectionError):
                        raise
                    if (failure := network_error(exc)) is not None:
                        raise failure from exc
                    if isinstance(exc, WebDriverException):
                        check_login_access(driver)
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    logging.warning('No se pudo leer el seguimiento de la OT %s; se conserva el anterior: %s', ot, exc)
            if cancel_event is not None and cancel_event.is_set():
                break
            if ot in detail_set:
                try:
                    text, safe_html = read_workorder_detailed_description(
                        driver, ot, already_loaded=loaded, cancel_event=cancel_event,
                    )
                    # A complete read is committed before honoring a late cancel.
                    if apply_detailed_description(ot, text, safe_html, **({"force": True} if forced else {})):
                        completed += 1
                    detail_failures = 0
                    if cancel_event is not None and cancel_event.is_set():
                        break
                except Exception as exc:
                    if isinstance(exc, MaximoConnectionError):
                        raise
                    if (failure := network_error(exc)) is not None:
                        raise failure from exc
                    if isinstance(exc, WebDriverException):
                        check_login_access(driver)
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    mark_detailed_description_attempt(ot)
                    detail_failures += 1
                    logging.warning("No se pudo leer la descripción detallada de la OT %s: %s", ot, exc)
                    if detail_failures >= 3:
                        raise RuntimeError(
                            "La lectura detallada se detuvo tras 3 fallos consecutivos. "
                            "Las OT restantes siguen pendientes para otro intento."
                        ) from exc
                finally:
                    reset_view = True
            if progress_callback is not None:
                progress_callback(position, len(candidates), str(ot))
    finally:
        try:
            if driver is not None:
                driver.quit()
        finally:
            if profile_dir is not None:
                cleanup_edge_profile(profile_dir)
    logging.info("Información ampliada completada: %d campos leídos.", completed)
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

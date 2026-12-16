# db.py
import sqlite3
import logging
import json
import re
import time
from datetime import datetime, timedelta
from contextlib import closing
from functools import lru_cache
from pathlib import Path
from uuid import uuid4
from typing import List, Tuple, Optional, NamedTuple
from config import load_config
from app_paths import BACKUP_DIR, LOG_DIR
from search_filters import normalize_filter_value


def get_connection():
    cfg = load_config()
    return sqlite3.connect(cfg.db_path)


def init_db():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS maximo (
            OT TEXT PRIMARY KEY,
            Descripción TEXT,
            Nº_de_serie TEXT,
            Fecha TEXT,
            Cliente TEXT,
            Tipo_de_trabajo TEXT,
            Seguimiento TEXT,
            Planta TEXT
        )
    """)
    conn.commit()
    try:
        _normalize_stored_categories(conn)
        _migrate_sync_status(conn)
        _migrate_closed_unknown_inactive(conn)
        _migrate_reconciliation_status(conn)
        _migrate_status_change_time(conn)
        _migrate_last_seen_from_change(conn)
        _migrate_fault_descriptions(conn)
        _migrate_detailed_descriptions(conn)
        _migrate_priorities(conn)
        _migrate_internal_sat_orders(conn)
        _migrate_shared_state_outbox(conn)
        conn.execute('CREATE TABLE IF NOT EXISTS shared_history_imports (ot TEXT PRIMARY KEY, revision TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS shared_history_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        conn.execute('CREATE TABLE IF NOT EXISTS shared_history_evidence (ot TEXT NOT NULL, digest TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        conn.commit()
    finally:
        conn.close()



def _migrate_shared_state_outbox(conn):
    """Preserve unsent events from the MVP schema, which had no destination."""
    def columns():
        return {row[1] for row in conn.execute("PRAGMA table_info(shared_state_outbox)")}

    create_table = """CREATE TABLE IF NOT EXISTS shared_state_outbox (
        destination TEXT NOT NULL, ot TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(destination, ot)
    )"""
    if "destination" in columns():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = columns()
        if existing == {"ot", "payload"}:
            from shared_cache import shared_root
            destination = (shared_root() or "").casefold()
            conn.execute("ALTER TABLE shared_state_outbox RENAME TO shared_state_outbox_legacy")
            conn.execute(create_table)
            conn.execute("""INSERT INTO shared_state_outbox (destination, ot, payload)
                            SELECT ?, ot, payload FROM shared_state_outbox_legacy""", (destination,))
            conn.execute("DROP TABLE shared_state_outbox_legacy")
        elif not existing:
            conn.execute(create_table)
        elif "destination" not in existing:
            raise sqlite3.DatabaseError("Esquema de cola SMB no reconocido.")



def _normalize_stored_categories(conn):
    """Migración única, con backup previo y actualización atómica de tres campos."""
    migration = "normalize_categories_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
            conn.commit()
            return
        changes = []
        for ot, *values in conn.execute("SELECT OT, Cliente, Tipo_de_trabajo, Seguimiento FROM maximo"):
            normalized = [normalize_filter_value(value) if value is not None else None for value in values]
            if normalized != values:
                changes.append((*normalized, ot))
        if changes:
            database = Path(conn.execute("PRAGMA database_list").fetchone()[2]).resolve()
            folder = BACKUP_DIR
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / f"{database.stem}-before-normalization-{uuid4().hex}.db"
            # Otra conexión de lectura puede copiar el estado confirmado mientras
            # BEGIN IMMEDIATE impide que otro escritor cambie los datos originales.
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as source, \
                 closing(sqlite3.connect(backup)) as destination:
                source.backup(destination)
            logging.info("Copia previa a normalización: %s", backup)
            conn.executemany("UPDATE maximo SET Cliente=?, Tipo_de_trabajo=?, Seguimiento=? WHERE OT=?", changes)
        conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
        conn.commit()
        logging.info("Normalización de categorías: %d OT actualizadas", len(changes))
    except Exception:
        conn.rollback()
        raise


def _migrate_sync_status(conn):
    """Añade el estado de presencia sin clasificar datos heredados aún."""
    migration = "sync_status_v2"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    if "Activo" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Activo INTEGER")
    if "Ultima_vez_visto" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultima_vez_visto TEXT")
    if "Inactivo_desde" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Inactivo_desde TEXT")
    conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
    conn.commit()


# Maximo's list drops an OT as soon as it reaches CLOSE or CAN, so an OT with unknown
# presence (Activo NULL, e.g. shared history) in one of them is known not to be listed.
INACTIVE_ON_SIGHT_TRACKING = ("CLOSE", "CAN")


def is_inactive_on_sight_tracking(value) -> bool:
    """Compare case-insensitively after unifying NBSP and repeated spaces."""
    return normalize_filter_value(value if isinstance(value, str) else "").upper() in INACTIVE_ON_SIGHT_TRACKING


def deactivate_closed_unknown(conn, ots=None) -> int:
    """Activo NULL + CLOSE/CAN -> Activo 0, without any read of Maximo.

    Never touches Activo 1 (a listed OT stays listed until a complete import omits it) nor NULL
    rows in other states. Inactivo_desde stays NULL on purpose: visibility falls back to
    Ultima_vez_visto, so rows without a valid date hide at once and the others keep their
    original grace instead of reappearing as "inactive since now".
    """
    conn.create_function("CLOSED_ON_SIGHT", 1, is_inactive_on_sight_tracking, deterministic=True)
    query = "UPDATE maximo SET Activo = 0 WHERE Activo IS NULL AND CLOSED_ON_SIGHT(Seguimiento)"
    if ots is None:
        return conn.execute(query).rowcount
    ots = list(dict.fromkeys(ots))
    changed = 0
    for start in range(0, len(ots), 500):
        chunk = ots[start:start + 500]
        changed += conn.execute(f"{query} AND OT IN ({', '.join('?' for _ in chunk)})", chunk).rowcount
    return changed


def _migrate_closed_unknown_inactive(conn):
    """One-time pass: history rows imported before this rule never get another chance."""
    migration = "closed_unknown_inactive_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    conn.commit()
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
            conn.commit()
            return
        changed = deactivate_closed_unknown(conn)
        conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
        conn.commit()
        logging.info("BD: %d OT desconocidas en CLOSE/CAN marcadas como no activas.", changed)
    except Exception:
        conn.rollback()
        raise


def _migrate_reconciliation_status(conn):
    """Keep failed attempts separate from successful status observations."""
    migration = "inactive_reconciliation_v2"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    if "Ultima_comprobacion_estado" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultima_comprobacion_estado TEXT")
    if "Ultimo_intento_estado" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultimo_intento_estado TEXT")
    conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
    conn.commit()


def _migrate_status_change_time(conn):
    """An undated transition (e.g. XLS) cannot inherit the previous status date."""
    with conn:
        if 'Fecha_cambio_estado' not in {row[1] for row in conn.execute('PRAGMA table_info(maximo)')}:
            conn.execute('ALTER TABLE maximo ADD COLUMN Fecha_cambio_estado TEXT')
        conn.execute("""CREATE TRIGGER IF NOT EXISTS clear_previous_status_date
                        AFTER UPDATE OF Seguimiento ON maximo
                        WHEN OLD.Seguimiento IS NOT NEW.Seguimiento AND OLD.Fecha_cambio_estado IS NOT NULL
                        BEGIN UPDATE maximo SET Fecha_cambio_estado=NULL WHERE OT=NEW.OT; END""")


def _listing_time(value):
    """Ultima_vez_visto format (local wall time, seconds, no offset) of a naive or aware instant, or None."""
    try:
        moment = datetime.fromisoformat(str(value))
        if moment.tzinfo is not None:
            moment = moment.astimezone().replace(tzinfo=None)
        return moment.isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _migrate_last_seen_from_change(conn):
    """One-time pass: a closed OT read directly but never listed here is last seen when it closed.

    Only rows that keep their grace untouched are filled: Inactivo_desde (which counts the
    grace) must exist, otherwise the visibility would fall back to Ultima_vez_visto and a row
    hidden on purpose would reappear. Never overwrites an existing Ultima_vez_visto.
    """
    migration = "last_seen_from_change_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    conn.commit()
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
            conn.commit()
            return
        changed = 0
        rows = conn.execute("""SELECT OT, Seguimiento, Fecha_cambio_estado FROM maximo
                               WHERE Ultima_vez_visto IS NULL AND Activo = 0 AND Inactivo_desde IS NOT NULL
                                 AND Fecha_cambio_estado IS NOT NULL""").fetchall()
        for ot, tracking, changed_at in rows:
            seen = _listing_time(changed_at)
            if seen and is_inactive_on_sight_tracking(tracking):
                changed += conn.execute("UPDATE maximo SET Ultima_vez_visto = ? WHERE OT = ? AND Ultima_vez_visto IS NULL",
                                        (seen, ot)).rowcount
        conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
        conn.commit()
        logging.info("BD: %d OT cerradas sin listado con Ultima_vez_visto tomada de la fecha de cambio.", changed)
    except Exception:
        conn.rollback()
        raise


def save_status_change_time(conn, ot, changed_at):
    # The source supplies an instant with an explicit offset. SQLite uses local wall time.
    if changed_at:
        from shared_history import usable
        timestamp = usable(changed_at)
        if not timestamp:
            return
        try:
            local = datetime.fromisoformat(timestamp).astimezone().replace(tzinfo=None).isoformat()
        except (OverflowError, OSError, ValueError):
            # A platform-specific date limit must not roll back a valid status.
            return
        conn.execute('UPDATE maximo SET Fecha_cambio_estado=? WHERE OT=?', (local, ot))


def _migrate_fault_descriptions(conn):
    """Añade la información ampliada de avería sin alterar los datos base."""
    migration = "fault_descriptions_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    if "Descripcion_averia" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Descripcion_averia TEXT")
    if "Ultima_lectura_averia" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultima_lectura_averia TEXT")
    if "Ultimo_intento_averia" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultimo_intento_averia TEXT")
    conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
    conn.commit()


def _migrate_detailed_descriptions(conn):
    """Stores the full, optional long description separately from the fault."""
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    for name in ("Descripcion_detallada_texto", "Descripcion_detallada_html",
                 "Ultima_lectura_detallada", "Ultimo_intento_detallada"):
        if name not in columns:
            conn.execute(f"ALTER TABLE maximo ADD COLUMN {name} TEXT")
    conn.execute("INSERT OR IGNORE INTO client_migrations (name) VALUES ('detailed_descriptions_v1')")
    conn.commit()


def detailed_description_candidates(limit: int | None = 5,
                                    minimum_age_hours: int | None = 24) -> List[str]:
    """Active OTs never successfully read; failed attempts respect the cooldown."""
    conn = get_connection()
    try:
        base = "SELECT OT FROM maximo WHERE Activo = 1 AND Ultima_lectura_detallada IS NULL"
        query = base
        params = []
        if minimum_age_hours is not None:
            cutoff = (datetime.now() - timedelta(hours=minimum_age_hours)).isoformat(timespec="seconds")
            query += " AND (Ultimo_intento_detallada IS NULL OR Ultimo_intento_detallada < ?)"
            params.append(cutoff)
        order = " ORDER BY COALESCE(Ultimo_intento_detallada, ''), OT"
        query += order
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(query, params).fetchall()
        return [row[0] for row in rows]
    finally:
        conn.close()


def detailed_description_candidate_count(minimum_age_hours: int | None = 24) -> int:
    return len(detailed_description_candidates(limit=None, minimum_age_hours=minimum_age_hours))


def apply_detailed_description(ot: str, text: str, safe_html: str,
                               read_at: str | None = None, *, force: bool = False) -> bool:
    """An empty long description is a successful read, not a perpetual retry."""
    read_at = read_at or datetime.now().isoformat(timespec="seconds")
    text = (text or "").strip()
    conn = get_connection()
    try:
        guard = "" if force else " AND Ultima_lectura_detallada IS NULL"
        cur = conn.execute(
            f"""UPDATE maximo SET Descripcion_detallada_texto = ?, Descripcion_detallada_html = ?,
               Ultima_lectura_detallada = ?, Ultimo_intento_detallada = ?
               WHERE OT = ?{guard}""",
            (text, safe_html if text else "", read_at, read_at, ot),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def mark_detailed_description_attempt(ot: str, attempted_at: str | None = None) -> bool:
    attempted_at = attempted_at or datetime.now().isoformat(timespec="seconds")
    conn = get_connection()
    try:
        cur = conn.execute(
            """UPDATE maximo SET Ultimo_intento_detallada = ?
               WHERE OT = ? AND Ultima_lectura_detallada IS NULL""",
            (attempted_at, ot),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def get_fault_description(ot: str) -> str:
    """Return the cached fault without modifying its enrichment state."""
    try:
        with closing(get_connection()) as conn:
            row = conn.execute('SELECT Descripcion_averia FROM maximo WHERE OT = ?',
                               (str(ot).strip(),)).fetchone()
            return str(row[0] or '').strip() if row else ''
    except sqlite3.Error:
        logging.warning('OT %s: no se pudo consultar la avería local; se consultará Maximo.', ot)
        return ''


def fault_description_checked(ot: str) -> bool:
    """A successful empty local fault must not trigger an extra Maximo read."""
    try:
        with closing(get_connection()) as conn:
            row = conn.execute('SELECT Ultima_lectura_averia FROM maximo WHERE OT = ?',
                               (str(ot).strip(),)).fetchone()
            return bool(row and row[0] is not None)
    except sqlite3.Error:
        return False


def get_detailed_description(ot: str) -> tuple[str, str]:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT Descripcion_detallada_texto, Descripcion_detallada_html FROM maximo WHERE OT = ?",
            (str(ot).strip(),),
        ).fetchone()
        return (row[0] or "", row[1] or "") if row else ("", "")
    finally:
        conn.close()


def enrichment_candidate_count(include_fault: bool, include_detail: bool,
                               minimum_age_hours: int | None = 24) -> int:
    ots = set()
    if include_fault:
        ots.update(fault_description_candidates(limit=None, minimum_age_hours=minimum_age_hours))
    if include_detail:
        ots.update(detailed_description_candidates(limit=None, minimum_age_hours=minimum_age_hours))
    return len(ots)


def _migrate_priorities(conn):
    """Guarda las fotos locales de prioridades sin alterar las OT de Maximo."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS priority_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            effective_date TEXT NOT NULL,
            expires_on TEXT NOT NULL,
            source_report_date TEXT,
            source_files TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            is_current INTEGER NOT NULL DEFAULT 1
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS priority_items (
            snapshot_id INTEGER NOT NULL,
            OT TEXT NOT NULL,
            section TEXT,
            PRIMARY KEY (snapshot_id, OT),
            FOREIGN KEY (snapshot_id) REFERENCES priority_snapshots(id) ON DELETE CASCADE
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_priority_current ON priority_snapshots(project, is_current, expires_on)")
    conn.commit()


def replace_priority_snapshot(project: str, effective_date: str, expires_on: str,
                              source_report_date: str | None, source_files: list[str],
                              items: list[tuple[str, str | None]]) -> int:
    """Sustituye la foto vigente de un proyecto y conserva las anteriores."""
    imported_at = datetime.now().isoformat(timespec="seconds")
    # La clave de la tabla es OT: una misma OT no debe duplicarse aunque un
    # informe accidentalmente la incluya en dos líneas.
    normalized = {}
    for ot, section in items:
        ot = str(ot).strip()
        if ot:
            normalized.setdefault(ot, section)
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE priority_snapshots SET is_current = 0 WHERE project = ? AND is_current = 1", (project,))
        cur = conn.execute(
            """INSERT INTO priority_snapshots
               (project, effective_date, expires_on, source_report_date, source_files, imported_at, is_current)
               VALUES (?, ?, ?, ?, ?, ?, 1)""",
            (project, effective_date, expires_on, source_report_date, json.dumps(source_files, ensure_ascii=False), imported_at),
        )
        snapshot_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO priority_items (snapshot_id, OT, section) VALUES (?, ?, ?)",
            [(snapshot_id, ot, section) for ot, section in normalized.items()],
        )
        conn.commit()
        return snapshot_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def current_priority_snapshots(today: str | None = None) -> list[dict]:
    today = today or datetime.now().date().isoformat()
    conn = get_connection()
    try:
        rows = conn.execute(
            """SELECT id, project, effective_date, expires_on, source_report_date, source_files, imported_at
               FROM priority_snapshots WHERE is_current = 1 ORDER BY project"""
        ).fetchall()
        result = []
        for row in rows:
            files = json.loads(row[5])
            result.append({
                "id": row[0], "project": row[1], "effective_date": row[2], "expires_on": row[3],
                "source_report_date": row[4], "source_files": files, "imported_at": row[6],
                "is_current": row[2] <= today <= row[3],
                "item_count": conn.execute("SELECT COUNT(*) FROM priority_items WHERE snapshot_id = ?", (row[0],)).fetchone()[0],
            })
        return result
    finally:
        conn.close()


def current_priority_ots(today: str | None = None) -> set[str]:
    today = today or datetime.now().date().isoformat()
    conn = get_connection()
    try:
        return {row[0] for row in conn.execute(
            """SELECT DISTINCT i.OT FROM priority_items i
               JOIN priority_snapshots s ON s.id = i.snapshot_id
               WHERE s.is_current = 1 AND s.effective_date <= ? AND s.expires_on >= ?""",
            (today, today),
        )}
    finally:
        conn.close()


def update_priority_expiration(project: str, expires_on: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE priority_snapshots SET expires_on = ? WHERE project = ? AND is_current = 1",
            (expires_on, project),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def clear_current_priority_snapshot(project: str) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute("UPDATE priority_snapshots SET is_current = 0 WHERE project = ? AND is_current = 1", (project,))
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def _migrate_internal_sat_orders(conn):
    """Keep generated workshop orders outside Maximo's imported/fault fields."""
    if conn.execute("SELECT 1 FROM client_migrations WHERE name='internal_sat_orders_v1'").fetchone():
        return
    conn.execute("""CREATE TABLE IF NOT EXISTS internal_sat_orders (
        operation_id TEXT PRIMARY KEY,
        source_ot TEXT NOT NULL,
        generated_ot TEXT NOT NULL,
        laboratory TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        UNIQUE(source_ot, generated_ot)
    )""")
    conn.execute('CREATE INDEX IF NOT EXISTS internal_sat_orders_source ON internal_sat_orders(source_ot)')
    _restore_internal_sat_history(conn)
    conn.execute("INSERT OR IGNORE INTO client_migrations (name) VALUES ('internal_sat_orders_v1')")
    conn.commit()


def _valid_internal_sat_order(source, child, laboratory, operation):
    return (isinstance(child,str) and re.fullmatch(r'\d+',child) and child!=source
            and isinstance(laboratory,str) and re.fullmatch(r'LAB-[A-Z0-9]{1,4}',laboratory)
            and isinstance(operation,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}',operation))


def _restore_internal_sat_history(conn):
    """One-time import of already verified local results, without changing tracking."""
    reports=[]
    for path in (LOG_DIR / 'almacen-operaciones').glob('*-result.json'):
        try:
            reports.append((path.stat().st_mtime,path))
        except OSError:
            continue
    for stamp,path in sorted(reports,reverse=True)[:150]:
        try:
            if path.stat().st_size>8_000_000:
                continue
            data=json.loads(path.read_text(encoding='utf-8'))
            if data.get('action')!='receive_sat_internal' or data.get('simulation'):
                continue
            for result in data.get('results',[]):
                source=result['item']['ot']
                child=result.get('generated_sat_ot','');laboratory=result.get('sat_laboratory','')
                operation=result.get('operation_id','')
                if (result.get('status') not in ('success','already_done') or result.get('verified_status')!='ISSUE'
                        or not _valid_internal_sat_order(source,child,laboratory,operation)
                        or not conn.execute('SELECT 1 FROM maximo WHERE OT=?',(source,)).fetchone()):
                    continue
                conn.execute('INSERT OR IGNORE INTO internal_sat_orders VALUES (?,?,?,?,?)',
                             (operation,source,child,laboratory,datetime.fromtimestamp(stamp).isoformat(timespec='seconds')))
        except (OSError,ValueError,TypeError,KeyError,AttributeError):
            logging.debug('No se pudo recuperar el vínculo SAT de %s',path.name,exc_info=True)


def get_internal_sat_orders(ot=None):
    """Local creation evidence, newest first; no Maximo read or enrichment request."""
    with closing(get_connection()) as conn:
        query='SELECT source_ot,generated_ot,laboratory,operation_id,confirmed_at FROM internal_sat_orders'
        args=()
        if ot is not None:
            query+=' WHERE source_ot=?'
            args=(str(ot).strip(),)
        rows=conn.execute(query+' ORDER BY confirmed_at DESC,operation_id',args).fetchall()
    names=('source_ot','generated_ot','laboratory','operation_id','confirmed_at')
    return [dict(zip(names,row)) for row in rows]


def apply_warehouse_status(ot: str, status: str, checked_at: str | None = None, *,
                           generated_sat_ot='', sat_laboratory='', operation_id='', changed_at=None) -> bool:
    """Reflect a verified warehouse operation without marking a full sync or locking status."""
    from shared_cache import enabled
    checked_at = checked_at or datetime.now().isoformat(timespec="microseconds" if enabled() else "seconds")
    ot=str(ot).strip()
    status=normalize_filter_value(status)
    has_sat=bool(generated_sat_ot or sat_laboratory or operation_id)
    if has_sat and (not _valid_internal_sat_order(ot,generated_sat_ot,sat_laboratory,operation_id) or status!='SAT INT'):
        raise ValueError('Falta una confirmación válida de la OT y laboratorio de SAT interno.')
    with closing(get_connection()) as conn:
        with conn:
            cursor = conn.execute(
                "UPDATE maximo SET Seguimiento=?, Ultima_comprobacion_estado=? WHERE OT=?",
                (status, checked_at, ot),
            )
            if cursor.rowcount != 1:
                return False
            if is_inactive_on_sight_tracking(status):
                deactivate_closed_unknown(conn, [ot])
            save_status_change_time(conn, ot, changed_at)
            from shared_workflow import queue_state
            queue_state(conn, ot, status, checked_at, changed_at=changed_at)
            if has_sat:
                existing=conn.execute('SELECT source_ot,generated_ot,laboratory FROM internal_sat_orders WHERE operation_id=?',
                                      (operation_id,)).fetchone()
                if existing is not None and existing!=(ot,generated_sat_ot,sat_laboratory):
                    raise RuntimeError('La OT SAT guardada para este intento no coincide. No se sobrescribirá.')
                if existing is None:
                    conn.execute('INSERT INTO internal_sat_orders VALUES (?,?,?,?,?)',
                                 (operation_id,ot,generated_sat_ot,sat_laboratory,checked_at))
        return True


def apply_observed_status(ot: str, status: str, checked_at: str | None = None, *, changed_at=None,
                          contribution_root: str | None = None) -> bool:
    """Store a manual read of the form and resolve whether the OT is still active.

    The direct read overrides any older listing observation. A read without status
    changes nothing but the attempt mark.
    """
    from shared_cache import enabled
    status = normalize_filter_value(status)
    if not status:
        mark_reconciliation_attempt(ot)
        return False
    with closing(get_connection()) as conn, conn:
        if checked_at is None:
            # An unstamped read happens now. Never behind the stored check (clock skew, shared
            # timestamps): "a newer observation exists" must not fail an operation that is archived.
            now = datetime.now()
            moment = _not_before(now, conn.execute(
                "SELECT Ultima_comprobacion_estado FROM maximo WHERE OT = ?", (str(ot).strip(),)).fetchone())
            checked_at = moment.isoformat(timespec="microseconds" if enabled() or moment is not now else "seconds")
        if not record_status_observation(conn, str(ot).strip(), status, checked_at, changed_at, after_listing=False):
            return False
        from shared_workflow import queue_state
        queue_state(conn, str(ot).strip(), status, checked_at, changed_at=changed_at)
        if contribution_root is not None:
            # Same pending publication of the shared record as an automatic read ('' = no folder yet).
            from shared_history import queue_reconciliation
            queue_reconciliation(conn, str(ot).strip(), status, checked_at, contribution_root)
        return True


def _not_before(moment, row):
    """`moment`, or the stored check when that one is later (naive local time)."""
    try:
        previous = datetime.fromisoformat(row[0]) if row and row[0] else None
        if previous is not None and previous.tzinfo is not None:
            previous = previous.astimezone().replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError, OSError):
        previous = None
    return max(moment, previous) if previous is not None else moment


def _local_instant(value):
    """Aware local ISO text for a naive-local or offset-aware timestamp, or None."""
    try:
        return datetime.fromisoformat(str(value)).astimezone().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _register_observation_functions(conn):
    from shared_history import stamp
    conn.create_function("OBSERVED_UTC", 1, stamp, deterministic=True)
    conn.create_function("TERMINAL_STATUS", 1, is_inactive_on_sight_tracking, deterministic=True)


def record_status_observation(conn, ot, status, checked_at, changed_at, *, after_listing=True) -> bool:
    """Single place where a direct read of the OT form decides Activo.

    CLOSE/CAN -> Activo 0, grace counted from the real change (changed_at) or, without it, from
    the detection; a row that is already inactive keeps its start so the grace never restarts.
    Any other status -> Activo 1 even when the listing does not contain the OT.
    Rows whose newer observation (direct, or the listing when `after_listing`) already exists
    are left untouched.
    A closed OT with a usable change date that was never listed here (Ultima_vez_visto NULL) is
    last seen at that change (never later than the check): an existing value is never replaced and
    the grace keeps counting from Inactivo_desde.
    """
    from shared_history import stamp, usable
    _register_observation_functions(conn)
    terminal = is_inactive_on_sight_tracking(status)
    real_change = _local_instant(usable(changed_at)) if changed_at else None
    detected = _local_instant(checked_at) or datetime.now().astimezone().isoformat()
    newest = ("MAX(COALESCE(OBSERVED_UTC(Ultima_comprobacion_estado), ''), COALESCE(OBSERVED_UTC(Ultima_vez_visto), ''))"
              if after_listing else "COALESCE(OBSERVED_UTC(Ultima_comprobacion_estado), '')")
    cursor = conn.execute(
        f"""UPDATE maximo
            SET Seguimiento = ?, Ultima_comprobacion_estado = ?, Ultimo_intento_estado = NULL,
                Activo = ?,
                Inactivo_desde = CASE WHEN ? = 0 THEN NULL
                                      WHEN ? IS NOT NULL THEN ?
                                      WHEN Activo = 0 THEN Inactivo_desde
                                      ELSE ? END
            WHERE OT = ? AND {newest} <= ?""",
        (status, checked_at, 0 if terminal else 1, int(terminal), real_change, real_change, detected,
         ot, stamp(checked_at) or ''))
    if cursor.rowcount != 1:
        return False
    save_status_change_time(conn, ot, changed_at)
    if terminal and real_change:
        seen = _listing_time(min(real_change, detected, key=lambda text: datetime.fromisoformat(text)))
        if seen:
            conn.execute("UPDATE maximo SET Ultima_vez_visto = ? WHERE OT = ? AND Ultima_vez_visto IS NULL", (seen, ot))
    return True


def update_database_from_df(df, *, shared_observation=None):
    init_db()  # Incluye la migración antes de importar.
    conn = get_connection()
    cur = conn.cursor()

    new_entries = 0
    updated_entries = 0

    from shared_history import stamp
    seen_at = shared_observation or datetime.now().isoformat(timespec="seconds")
    try:
        _register_observation_functions(conn)
        conn.execute("BEGIN IMMEDIATE")
        if shared_observation:
            last = cur.execute("SELECT value FROM shared_history_state WHERE key='list_observation'").fetchone()
            if last and last[0] >= seen_at:
                return 0, 0
            cur.execute("INSERT OR REPLACE INTO shared_history_state VALUES ('list_observation',?)", (seen_at,))
        # Which observation is the latest listing: presence there is Ultima_vez_visto == this value.
        cur.execute("INSERT OR REPLACE INTO shared_history_state VALUES ('last_listing', ?)", (seen_at,))
        # Two imports may have the same timestamp. Use membership, not time, to detect absence.
        cur.execute("CREATE TEMP TABLE imported_ots (ot TEXT PRIMARY KEY)")
        for row in df.itertuples(index=False, name=None):
            ot = str(row[0]).replace('\u00a0', ' ').strip()
            cur.execute("INSERT OR IGNORE INTO imported_ots VALUES (?)", (ot,))
            # Only actual export presence promotes shared history into normal automatic work.
            cur.execute('DELETE FROM shared_history_imports WHERE ot=?', (ot,))
            cur.execute(
                "SELECT Descripción, Nº_de_serie, Fecha, Cliente, Tipo_de_trabajo, Seguimiento, Planta, Ultima_comprobacion_estado "
                "FROM maximo WHERE REPLACE(OT, ' ', ' ') = REPLACE(?, ' ', ' ')",
                (ot,),
            )
            existing = cur.fetchone()

            new_data = tuple("" if v is None else str(v).replace(' ', ' ').strip() for v in row[1:])
            new_data = tuple(normalize_filter_value(value) if index in (3, 4, 5) else value
                             for index, value in enumerate(new_data))

            if existing:
                # A direct check taken after this listing was observed keeps its status.
                newer_check = bool(existing[7]) and (stamp(existing[7]) or '') >= (stamp(seen_at) or '')
                if newer_check and (shared_observation or is_inactive_on_sight_tracking(existing[5])):
                    new_data = (*new_data[:5], existing[5], new_data[6])
                existing_data = tuple("" if v is None else str(v).replace(' ', ' ').strip() for v in existing[:7])
                if existing_data != new_data:
                    cur.execute(
                        """
                        UPDATE maximo SET
                            Descripción = ?, Nº_de_serie = ?, Fecha = ?, Cliente = ?,
                            Tipo_de_trabajo = ?, Seguimiento = ?, Planta = ?
                        WHERE OT = ?
                        """,
                        new_data + (ot,),
                    )
                    updated_entries += 1
                if newer_check and is_inactive_on_sight_tracking(existing[5]):
                    # A stale listing proves the OT was listed, not that it was reopened.
                    cur.execute("UPDATE maximo SET Ultima_vez_visto = ? WHERE OT = ?", (seen_at, ot))
                else:
                    cur.execute("UPDATE maximo SET Activo = 1, Ultima_vez_visto = ?, Inactivo_desde = NULL WHERE OT = ?",
                                (seen_at, ot))
            else:
                cur.execute(
                    """INSERT INTO maximo (
                        OT, Descripción, Nº_de_serie, Fecha, Cliente, Tipo_de_trabajo,
                        Seguimiento, Planta, Activo, Ultima_vez_visto
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
                    (ot,) + new_data + (seen_at,),
                )
                new_entries += 1

        # Solo una importación completa y correcta puede desactivar las OT ausentes.
        # Detection is local even when a shared listing was observed earlier.
        detected_at = datetime.now().astimezone().isoformat()
        # An OT verified on its form after it was last listed has not just left the listing:
        # it was never in it, so absence alone is no evidence against that verification.
        # Only Activo 1 can be verified: a NULL row never went through a read and is classified as always.
        cur.execute("""UPDATE maximo SET Activo = 0, Inactivo_desde = ?
                       WHERE (Activo IS NULL OR Activo = 1)
                         AND OT NOT IN (SELECT ot FROM imported_ots)
                         AND OT NOT IN (SELECT ot FROM shared_history_imports)
                         AND NOT (COALESCE(Activo, 0) = 1 AND NOT TERMINAL_STATUS(Seguimiento)
                                  AND Ultima_comprobacion_estado IS NOT NULL
                                  AND (Ultima_vez_visto IS NULL
                                       OR COALESCE(OBSERVED_UTC(Ultima_comprobacion_estado), '')
                                          > COALESCE(OBSERVED_UTC(Ultima_vez_visto), '')))""", (detected_at,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    logging.info(f"BD: nuevas entradas={new_entries}, actualizadas={updated_entries}")
    return new_entries, updated_entries


# Local start/repair transitions must never overwrite a later warehouse state.
_REPAIR_PREPARATION_TRACKING = ("PDTE CONFIRMAR", "EN TALLER", "APPR", "INPRG")
# ISSUE/DAR SALIDA are not terminal: after disappearing from the export they
# still need a read of Maximo, just like pending/in-progress historical OTs.
INACTIVE_RECONCILIATION_TRACKING = (*_REPAIR_PREPARATION_TRACKING, "DAR SALIDA", "ISSUE")


def _apply_repair_tracking(ot: str, tracking: str) -> bool:
    from shared_cache import enabled
    from shared_workflow import queue_state

    with closing(get_connection()) as connection, connection:
        placeholders = ", ".join("?" for _ in _REPAIR_PREPARATION_TRACKING)
        cursor = connection.execute(
            f"UPDATE maximo SET Seguimiento = ? WHERE OT = ? AND Seguimiento IN ({placeholders})",
            (tracking, ot, *_REPAIR_PREPARATION_TRACKING),
        )
        if cursor.rowcount == 1 and enabled():
            checked_at = datetime.now().isoformat(timespec="microseconds")
            connection.execute("UPDATE maximo SET Ultima_comprobacion_estado=? WHERE OT=?", (checked_at, ot))
            queue_state(connection, str(ot), tracking, checked_at)
        return cursor.rowcount == 1


def apply_started_workorder(ot: str) -> bool:
    """Reflect a confirmed start without overwriting a later local lifecycle state."""
    return _apply_repair_tracking(ot, "INPRG")


def apply_closed_repair(ot: str) -> bool:
    """Reflect a confirmed repair release without overwriting a later warehouse CLOSE."""
    return _apply_repair_tracking(ot, "ISSUE")


class InformationRequest(NamedTuple):
    ot: str
    previous: str | None
    fields: tuple[str, ...]


# Activo 1 whose latest authoritative observation is a direct read, not the listing: the OT is
# alive in Maximo but outside the listing, so only another read can notice that it closed.
_VERIFIED_OUTSIDE_LISTING = """(Activo = 1 AND Ultima_comprobacion_estado IS NOT NULL
        AND (Ultima_vez_visto IS NULL OR COALESCE(OBSERVED_UTC(Ultima_comprobacion_estado), '')
                                         > COALESCE(OBSERVED_UTC(Ultima_vez_visto), '')))"""
# Presentation only (the «Última vez visto» cell): the last direct check stands in for a listing
# sighting that does not exist. Nothing is ever stored in Ultima_vez_visto for this.
CHECKED_OUTSIDE_LISTING = f"""((Ultima_vez_visto IS NULL AND Ultima_comprobacion_estado IS NOT NULL)
        OR {_VERIFIED_OUTSIDE_LISTING})"""


def _information_query(preset, minimum_age_hours):
    """One row per OT in the queue; the preset only chooses the extra fields.

    Status checks: every OT with unknown presence (Activo NULL, whatever its Seguimiento), OT
    left out of the listing in a state that still needs a read (Activo 0) and OT verified outside
    the listing (they must be rechecked, nothing else will tell that they closed).
    Descriptions (full preset) accompany a due check and also cover active OT.
    """
    placeholders = ", ".join("?" for _ in INACTIVE_RECONCILIATION_TRACKING)
    cutoff = (datetime.now() - timedelta(hours=minimum_age_hours)).isoformat() if minimum_age_hours is not None else None
    query = f"""
        WITH candidates AS (
            SELECT OT, Seguimiento, Activo,
                MAX(COALESCE(Ultima_comprobacion_estado,''), COALESCE(Ultimo_intento_estado,'')) AS last_status,
                COALESCE(Ultimo_intento_averia,'') AS last_fault,
                COALESCE(Ultimo_intento_detallada,'') AS last_detail,
                Ultima_lectura_averia IS NULL AS missing_fault,
                Ultima_lectura_detallada IS NULL AS missing_detail,
                (Activo IS NULL OR (Activo = 0 AND Seguimiento IN ({placeholders}))
                    OR {_VERIFIED_OUTSIDE_LISTING}) AS checkable
            FROM maximo
        ), due AS (
            SELECT *, checkable AND (? IS NULL OR last_status < ?) AS status,
                ? AND missing_fault AND (? IS NULL OR last_fault < ?)
                    AND (Activo = 1 OR (checkable AND (? IS NULL OR last_status < ?))) AS fault,
                ? AND missing_detail AND (? IS NULL OR last_detail < ?)
                    AND (Activo = 1 OR (checkable AND (? IS NULL OR last_status < ?))) AS detail
            FROM candidates
        )
    """
    full = preset == "full"
    params = [*INACTIVE_RECONCILIATION_TRACKING, cutoff, cutoff,
              full, cutoff, cutoff, cutoff, cutoff,
              full, cutoff, cutoff, cutoff, cutoff]
    return query, params


def _information_connection():
    conn = get_connection()
    _register_observation_functions(conn)
    return conn


def information_candidates(preset, limit=None, minimum_age_hours=24) -> list[InformationRequest]:
    """Descriptions of active OT before status reviews; in each group the oldest attempts first,
    then unknown presence (NULL), inactive and active, and finally the most recent OT first
    (ids grow with time: compared as numbers, so 1000 comes before 999)."""
    if preset not in ("status", "full"):
        return []
    query, params = _information_query(preset, minimum_age_hours)
    query += """
        SELECT OT, Seguimiento, status, fault, detail FROM due WHERE status OR fault OR detail
        ORDER BY status ASC, CASE WHEN status THEN last_status
                      WHEN fault AND detail THEN MIN(last_fault, last_detail)
                      WHEN fault THEN last_fault ELSE last_detail END,
                 CASE WHEN Activo IS NULL THEN 0 WHEN Activo = 0 THEN 1 ELSE 2 END,
                 CAST(OT AS INTEGER) DESC, OT DESC
    """
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    with closing(_information_connection()) as conn:
        return [InformationRequest(ot, previous if status else None,
                                   tuple(k for k, due in zip(("status", "fault", "detail"), (status, fault, detail)) if due))
                for ot, previous, status, fault, detail in conn.execute(query, params)]


def information_counts(preset):
    """Preserve the two diagnostic counters without double-counting an OT."""
    if preset not in ("status", "full"):
        return 0, 0
    query, params = _information_query(preset, 24)
    with closing(_information_connection()) as conn:
        return conn.execute(query + """
            SELECT COUNT(*) FILTER (WHERE status), COUNT(*) FILTER (WHERE NOT status)
            FROM due WHERE status OR fault OR detail""", params).fetchone()


def inactive_tracking_candidates(limit: int | None = 5,
                                minimum_age_hours: int | None = 24) -> List[Tuple[str, str]]:
    return [(item.ot, item.previous) for item in information_candidates("status", limit, minimum_age_hours)]


def inactive_tracking_candidate_count(minimum_age_hours: int | None = 24) -> int:
    """Cuenta las OT que una conciliación tendría que revisar."""
    return len(inactive_tracking_candidates(limit=None, minimum_age_hours=minimum_age_hours))


def mark_reconciliation_attempt(ot: str) -> None:
    """Defer this OT without fabricating a successful observation or touching Activo."""
    with closing(get_connection()) as conn, conn:
        conn.execute("UPDATE maximo SET Ultimo_intento_estado = ? WHERE OT = ?",
                     (datetime.now().isoformat(), str(ot).strip()))


def apply_reconciled_status(ot: str, status: str, checked_at: str | None = None, *,
                            contribution_root: str = "", changed_at=None) -> bool:
    """Save a direct status read and pending publication together, even when offline.

    Resolves Activo for any row (NULL, 0 or 1): CLOSE/CAN is not active, anything else is,
    whether or not the listing contains the OT. A read without status only marks the attempt.
    """
    from shared_history import queue_reconciliation

    checked_at = checked_at or datetime.now().isoformat()
    status = normalize_filter_value(status)
    if not status:
        mark_reconciliation_attempt(ot)
        return False
    ot = str(ot).strip()
    with closing(get_connection()) as conn, conn:
        if not record_status_observation(conn, ot, status, checked_at, changed_at):
            return False
        queue_reconciliation(conn, ot, status, checked_at, contribution_root)
        return True


def fault_description_candidates(limit: int | None = 5,
                                 minimum_age_hours: int | None = 24) -> List[str]:
    """OT activas nunca leídas correctamente; los errores respetan la espera."""
    conn = get_connection()
    try:
        query = "SELECT OT FROM maximo WHERE Activo = 1 AND Ultima_lectura_averia IS NULL"
        params = []
        if minimum_age_hours is not None:
            cutoff = (datetime.now() - timedelta(hours=minimum_age_hours)).isoformat(timespec="seconds")
            query += " AND (Ultimo_intento_averia IS NULL OR Ultimo_intento_averia < ?)"
            params.append(cutoff)
        query += " ORDER BY COALESCE(Ultimo_intento_averia, ''), OT"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(query, params).fetchall()
        return [row[0] for row in rows]
    finally:
        conn.close()


def fault_description_candidate_count(minimum_age_hours: int | None = 24) -> int:
    return len(fault_description_candidates(limit=None, minimum_age_hours=minimum_age_hours))


def apply_fault_description(ot: str, description: str, read_at: str | None = None, *, force: bool = False) -> bool:
    """Guarda una lectura válida, incluso si Maximo informa una avería vacía."""
    read_at = read_at or datetime.now().isoformat(timespec="seconds")
    description = " ".join((description or "").split())
    conn = get_connection()
    try:
        guard = "" if force else " AND Ultima_lectura_averia IS NULL"
        cur = conn.execute(
            f"""UPDATE maximo SET Descripcion_averia = ?, Ultima_lectura_averia = ?, Ultimo_intento_averia = ?
               WHERE OT = ?{guard}""",
            (description, read_at, read_at, ot),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def mark_fault_description_attempt(ot: str, attempted_at: str | None = None) -> bool:
    """Evita que una OT que falla bloquee todos los lotes posteriores."""
    attempted_at = attempted_at or datetime.now().isoformat(timespec="seconds")
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE maximo SET Ultimo_intento_averia = ? WHERE OT = ? AND Ultima_lectura_averia IS NULL",
            (attempted_at, ot),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


# Legacy inactive rows lack a detection time. Keep their original last observation as a fallback.
_INACTIVE_START = "COALESCE(Inactivo_desde, Ultima_vez_visto)"


def _inactive_expiry(start, hours):
    """Detection uses an explicit offset. Legacy observations may be local time."""
    try:
        return datetime.fromisoformat(start).timestamp() + hours * 3600
    except (TypeError, ValueError, OverflowError, OSError):
        return None  # No usable observation to grant a grace period.


def _visibility_clause(conn, inactive_hours):
    # Unknown presence (e.g. shared history) is distinct from confirmed absence.
    if inactive_hours is None:
        return "1", ()
    if inactive_hours == 0:
        return "Activo IS NOT 0", ()
    # A complete import stamps many rows with the same observation time.
    @lru_cache(maxsize=256)
    def expiry(start):
        return _inactive_expiry(start, inactive_hours)

    conn.create_function("INACTIVE_EXPIRY", 1, expiry)
    return f"(Activo IS NOT 0 OR INACTIVE_EXPIRY({_INACTIVE_START}) >= ?)", (time.time(),)


def next_inactive_expiry(hours):
    """Schedule across the entire listing, including rows outside the current search."""
    if not hours:
        return None
    now = time.time()
    with closing(get_connection()) as conn:
        starts = conn.execute(f"SELECT DISTINCT {_INACTIVE_START} FROM maximo WHERE Activo = 0")
        deadlines = (_inactive_expiry(start, hours) for (start,) in starts)
        return min((end for end in deadlines if end is not None and end >= now), default=None)


def is_inactive_record(ot: str) -> bool:
    with closing(get_connection()) as conn:
        return conn.execute("SELECT 1 FROM maximo WHERE OT = ? AND Activo = 0", (ot,)).fetchone() is not None


OUTCOME_TEXT = {"publicada": "ficha compartida actualizada", "en cola": "publicación en cola",
                "parcial": "ficha compartida actualizada en parte: había lecturas más recientes",
                "más reciente": "no se publica: la ficha compartida ya tenía una lectura más reciente",
                "otra identidad": "no se publica: la ficha compartida es de otra identidad",
                "reservada": "reservada por otro cliente: leída y guardada en local, se publicará después",
                "leída": "guardada en local", "sin leer": "no se pudo leer"}


def status_read_results(ots, since, outcomes=None) -> list[str]:
    """One sentence per OT telling what the direct read decided; `since` marks this run's start.

    `outcomes` (OT -> key of OUTCOME_TEXT) appends what happened to the shared record."""
    from shared_history import stamp
    started = stamp(since) or ''
    messages = []
    with closing(get_connection()) as conn:
        last = conn.execute("SELECT value FROM shared_history_state WHERE key='last_listing'").fetchone()
        for ot in dict.fromkeys(str(ot).strip() for ot in ots):
            suffix = f" · {OUTCOME_TEXT[outcomes[ot]]}" if outcomes and outcomes.get(ot) in OUTCOME_TEXT else ""
            row = conn.execute("""SELECT Seguimiento, Activo, Ultima_comprobacion_estado, Fecha_cambio_estado,
                                         Inactivo_desde, Ultima_vez_visto FROM maximo WHERE OT = ?""", (ot,)).fetchone()
            if row is None:
                messages.append(f"OT {ot}: no está en la base local" + suffix)
                continue
            tracking, active, checked, changed, inactive_since, seen = row
            if not checked or (stamp(checked) or '') < started:
                messages.append(f"OT {ot}: no se pudo comprobar el estado; se conserva "
                                f"{tracking or 'el anterior'}" + suffix)
            elif active == 0:
                moment = changed or inactive_since
                try:
                    when = f" desde {datetime.fromisoformat(moment).strftime('%d/%m %H:%M')}" if moment else ""
                except (TypeError, ValueError):
                    when = ""
                messages.append(f"OT {ot}: {tracking}{when} → No activa" + suffix)
            else:
                outside = seen is None or (last is not None and seen != last[0])
                messages.append(f"OT {ot}: {tracking} → Activa en Maximo"
                                + (" (fuera de tu listado)" if outside else "") + suffix)
    return messages


def fetch_data(filter_text: str, search_by: str, client_filter: Optional[str], advanced=None,
               include_sync: bool = False, include_fault: bool = False, include_detail: bool = False,
               *, inactive_hours: int | None = None, include_check: bool = False,
               include_outside: bool = False) -> List[Tuple]:
    from search_filters import validate_filters
    advanced = validate_filters(advanced or {})
    if search_by not in ("OT", "Nº_de_serie", "Descripción"):
        raise ValueError("Campo de búsqueda no válido")

    # Commas separate alternatives; spaces keep the existing AND-token search.
    search_groups = list(dict.fromkeys(tuple(part.lower().split())
                                      for part in filter_text.split(',') if part.strip()))
    columns = "Activo, Ultima_vez_visto, OT, Descripción, Nº_de_serie, Fecha, Cliente, Tipo_de_trabajo, Seguimiento, Planta" \
        if include_sync else "OT, Descripción, Nº_de_serie, Fecha, Cliente, Tipo_de_trabajo, Seguimiento, Planta"
    if include_fault:
        columns += ", Descripcion_averia"
    if include_detail:
        columns += ", CASE WHEN COALESCE(Descripcion_detallada_texto, '') <> '' THEN 1 ELSE 0 END"
    if include_check:
        columns += ", Ultima_comprobacion_estado"
    if include_outside:   # last column: 1 when the cell should show the last direct check
        columns += f", CASE WHEN {CHECKED_OUTSIDE_LISTING} THEN 1 ELSE 0 END"
    query = "SELECT " + columns + " FROM maximo"
    params = []

    conditions = []
    if search_groups:
        conditions.append('(' + ' OR '.join(
            '(' + ' AND '.join(f'LOWER({search_by}) LIKE ?' for _ in words) + ')'
            for words in search_groups) + ')')
        params.extend(f'%{word}%' for words in search_groups for word in words)
    elif filter_text.strip():
        conditions.append('0')  # A list of commas must never select every OT.

    if client_filter and client_filter != "Todos" and not advanced.get("clients"):
        conditions.append("FILTER_VALUE(Cliente) = ?")
        params.append(normalize_filter_value(client_filter))

    for key, column in (("clients", "Cliente"), ("types", "Tipo_de_trabajo"), ("tracking", "Seguimiento")):
        values = advanced.get(key, [])
        if values:
            conditions.append(f"FILTER_VALUE({column}) IN ({','.join('?' for _ in values)})")
            params.extend(values)
    for word in advanced.get("equipment", "").split():
        conditions.append("LOWER(Descripción) LIKE ? ESCAPE '\\'")
        escaped = word.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        params.append(f"%{escaped}%")
    for key, operator in (("date_from", ">="), ("date_to", "<=")):
        if advanced.get(key):
            conditions.append(f"Fecha {operator} ?")
            params.append(advanced[key])

    with closing(get_connection()) as conn:
        conn.create_function("FILTER_VALUE", 1, normalize_filter_value)
        _register_observation_functions(conn)
        visibility, args = _visibility_clause(conn, inactive_hours)
        conditions.append(visibility)
        query += " WHERE " + " AND ".join(conditions)
        return conn.execute(query, [*params, *args]).fetchall()


def filter_choices(*, inactive_hours: int | None = None):
    conn = get_connection()
    try:
        conn.create_function("FILTER_VALUE", 1, normalize_filter_value)
        visibility, args = _visibility_clause(conn, inactive_hours)
        values = {key: [row[0] for row in conn.execute(
            f"SELECT DISTINCT FILTER_VALUE({column}) FROM maximo WHERE {visibility} ORDER BY 1", args
        )] for key, column in (("clients", "Cliente"), ("types", "Tipo_de_trabajo"), ("tracking", "Seguimiento"))}
        values["equipment"] = [row[0] for row in conn.execute(
            f"SELECT DISTINCT Descripción FROM maximo WHERE {visibility} AND Descripción IS NOT NULL AND Descripción <> '' ORDER BY 1", args
        )]
        return values
    finally:
        conn.close()

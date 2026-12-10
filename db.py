# db.py
import sqlite3
import logging
import json
import re
from datetime import datetime, timedelta
from contextlib import closing
from pathlib import Path
from uuid import uuid4
from typing import List, Tuple, Optional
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
        _migrate_reconciliation_status(conn)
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
    migration = "sync_status_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    if "Activo" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Activo INTEGER")
    if "Ultima_vez_visto" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultima_vez_visto TEXT")
    conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
    conn.commit()


def _migrate_reconciliation_status(conn):
    """Registra cuándo se comprobó una OT histórica por última vez."""
    migration = "inactive_reconciliation_v1"
    conn.execute("CREATE TABLE IF NOT EXISTS client_migrations (name TEXT PRIMARY KEY)")
    if conn.execute("SELECT 1 FROM client_migrations WHERE name = ?", (migration,)).fetchone():
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(maximo)")}
    if "Ultima_comprobacion_estado" not in columns:
        conn.execute("ALTER TABLE maximo ADD COLUMN Ultima_comprobacion_estado TEXT")
    conn.execute("INSERT INTO client_migrations (name) VALUES (?)", (migration,))
    conn.commit()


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
        guard = "" if force else " AND Activo = 1 AND Ultima_lectura_detallada IS NULL"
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
               WHERE OT = ? AND Activo = 1 AND Ultima_lectura_detallada IS NULL""",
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
                           generated_sat_ot='', sat_laboratory='', operation_id='') -> bool:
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
            from shared_workflow import queue_state
            queue_state(conn, ot, status, checked_at)
            if has_sat:
                existing=conn.execute('SELECT source_ot,generated_ot,laboratory FROM internal_sat_orders WHERE operation_id=?',
                                      (operation_id,)).fetchone()
                if existing is not None and existing!=(ot,generated_sat_ot,sat_laboratory):
                    raise RuntimeError('La OT SAT guardada para este intento no coincide. No se sobrescribirá.')
                if existing is None:
                    conn.execute('INSERT INTO internal_sat_orders VALUES (?,?,?,?,?)',
                                 (operation_id,ot,generated_sat_ot,sat_laboratory,checked_at))
        return True


def apply_observed_status(ot: str, status: str, checked_at: str | None = None) -> bool:
    """Store a successful explicit read; list membership remains owned by XLS sync."""
    status = normalize_filter_value(status)
    if not status:
        return False
    return apply_warehouse_status(ot, status, checked_at)


def update_database_from_df(df, *, shared_observation=None):
    init_db()  # Incluye la migración antes de importar.
    conn = get_connection()
    cur = conn.cursor()

    new_entries = 0
    updated_entries = 0

    seen_at = shared_observation or datetime.now().isoformat(timespec="seconds")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if shared_observation:
            last = cur.execute("SELECT value FROM shared_history_state WHERE key='list_observation'").fetchone()
            if last and last[0] >= seen_at:
                return 0, 0
            cur.execute("INSERT OR REPLACE INTO shared_history_state VALUES ('list_observation',?)", (seen_at,))
        for row in df.itertuples(index=False, name=None):
            ot = str(row[0]).replace('\u00a0', ' ').strip()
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
                if shared_observation and existing[7] and existing[7] >= seen_at:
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
                cur.execute("UPDATE maximo SET Activo = 1, Ultima_vez_visto = ? WHERE OT = ?", (seen_at, ot))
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
        cur.execute("UPDATE maximo SET Activo = 0 WHERE (Activo IS NULL OR Activo = 1 AND Ultima_vez_visto <> ?) AND OT NOT IN (SELECT ot FROM shared_history_imports)", (seen_at,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    logging.info(f"BD: nuevas entradas={new_entries}, actualizadas={updated_entries}")
    return new_entries, updated_entries



def delete_inactive_record(ot: str) -> bool:
    """Elimina solo una OT que ya no aparece en la última importación."""
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM maximo WHERE OT = ? AND Activo = 0", (ot,))
        conn.commit()
        deleted = cur.rowcount == 1
    finally:
        conn.close()
    if deleted:
        logging.info("BD: OT inactiva eliminada: %s", ot)
    return deleted


def inactive_record_count() -> int:
    """Cuenta los registros que ya no aparecieron en la última importación correcta."""
    conn = get_connection()
    try:
        return conn.execute("SELECT COUNT(*) FROM maximo WHERE Activo = 0").fetchone()[0]
    finally:
        conn.close()


def delete_all_inactive_records() -> int:
    """Elimina exclusivamente registros no activos de la base local."""
    conn = get_connection()
    try:
        cur = conn.execute("DELETE FROM maximo WHERE Activo = 0")
        conn.commit()
        deleted = cur.rowcount
    finally:
        conn.close()
    logging.info("BD: %d registros no activos eliminados.", deleted)
    return deleted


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


def inactive_tracking_candidates(limit: int | None = 5,
                                minimum_age_hours: int | None = 24) -> List[Tuple[str, str]]:
    """Devuelve OT históricas con seguimientos que deben contrastarse en Maximo."""
    conn = get_connection()
    try:
        placeholders = ", ".join("?" for _ in INACTIVE_RECONCILIATION_TRACKING)
        query = f"SELECT OT, Seguimiento FROM maximo WHERE Activo = 0 AND Seguimiento IN ({placeholders})"
        params = list(INACTIVE_RECONCILIATION_TRACKING)
        if minimum_age_hours is not None:
            cutoff = (datetime.now() - timedelta(hours=minimum_age_hours)).isoformat(timespec="seconds")
            query += " AND (Ultima_comprobacion_estado IS NULL OR Ultima_comprobacion_estado < ?)"
            params.append(cutoff)
        query += " ORDER BY COALESCE(Ultima_comprobacion_estado, ''), OT"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
        rows = conn.execute(query, params).fetchall()
        return rows
    finally:
        conn.close()


def inactive_tracking_candidate_count(minimum_age_hours: int | None = 24) -> int:
    """Cuenta las OT que una conciliación tendría que revisar."""
    return len(inactive_tracking_candidates(limit=None, minimum_age_hours=minimum_age_hours))


def apply_reconciled_status(ot: str, status: str, checked_at: str | None = None) -> bool:
    """Guarda el estado real solo si la OT sigue siendo histórica y es candidata."""
    checked_at = checked_at or datetime.now().isoformat(timespec="seconds")
    status = normalize_filter_value(status)
    conn = get_connection()
    try:
        placeholders = ", ".join("?" for _ in INACTIVE_RECONCILIATION_TRACKING)
        if status:
            cur = conn.execute(
                f"""UPDATE maximo
                   SET Seguimiento = ?, Ultima_comprobacion_estado = ?
                   WHERE OT = ? AND Activo = 0
                     AND Seguimiento IN ({placeholders})""",
                (status, checked_at, ot, *INACTIVE_RECONCILIATION_TRACKING),
            )
        else:
            cur = conn.execute(
                f"""UPDATE maximo SET Ultima_comprobacion_estado = ?
                   WHERE OT = ? AND Activo = 0
                     AND Seguimiento IN ({placeholders})""",
                (checked_at, ot, *INACTIVE_RECONCILIATION_TRACKING),
            )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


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
        guard = "" if force else " AND Activo = 1 AND Ultima_lectura_averia IS NULL"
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
            "UPDATE maximo SET Ultimo_intento_averia = ? WHERE OT = ? AND Activo = 1 AND Ultima_lectura_averia IS NULL",
            (attempted_at, ot),
        )
        conn.commit()
        return cur.rowcount == 1
    finally:
        conn.close()


def fetch_data(filter_text: str, search_by: str, client_filter: Optional[str], advanced=None,
               include_sync: bool = False, include_fault: bool = False, include_detail: bool = False) -> List[Tuple]:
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

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    conn = get_connection()
    cur = conn.cursor()
    conn.create_function("FILTER_VALUE", 1, normalize_filter_value)
    cur.execute(query, params)
    rows = cur.fetchall()
    conn.close()
    return rows


def filter_choices():
    conn = get_connection()
    try:
        conn.create_function("FILTER_VALUE", 1, normalize_filter_value)
        values = {key: [row[0] for row in conn.execute(
            f"SELECT DISTINCT FILTER_VALUE({column}) FROM maximo ORDER BY 1"
        )] for key, column in (("clients", "Cliente"), ("types", "Tipo_de_trabajo"), ("tracking", "Seguimiento"))}
        values["equipment"] = [row[0] for row in conn.execute(
            "SELECT DISTINCT Descripción FROM maximo WHERE Descripción IS NOT NULL AND Descripción <> '' ORDER BY 1"
        )]
        return values
    finally:
        conn.close()

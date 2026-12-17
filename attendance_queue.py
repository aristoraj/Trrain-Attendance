"""
SQLite / PostgreSQL attendance outbox with async Zoho sync.

Flow per verify request:
  1. Face matched → is_already_marked() check (in-memory O(1), then DB <1ms)
  2. enqueue() → write to DB instantly → return success to student
  3. Background worker drains PENDING rows → posts to Zoho → marks POSTED
  4. On Zoho failure: exponential backoff retry (5s, 15s, 45s, 135s, 405s)
  5. After 5 failed attempts: mark FAILED — visible at /admin/sync-status

Also manages the face_embeddings table:
  - Multi-source: 'enrollment' photo + up to 3 'verified_N' live captures per student
  - SQLite by default; PostgreSQL when DATABASE_URL env var is set
"""

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

_IST = ZoneInfo("Asia/Kolkata")

logger = logging.getLogger(__name__)

DB_PATH = os.environ.get(
    "ATTENDANCE_DB_PATH",
    os.path.join(os.path.dirname(__file__), "data", "attendance_queue.db"),
)
DATABASE_URL = os.environ.get("DATABASE_URL")   # Render managed PostgreSQL
MAX_ATTEMPTS = 5

from config import ENABLE_LIVE_PHOTO_PATCH
WORKER_POLL_INTERVAL = 2


# ── GPS helpers ───────────────────────────────────────────────────────────────

import math as _math

def haversine_metres(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return the great-circle distance in metres between two GPS points."""
    R = 6_371_000  # Earth radius in metres
    phi1, phi2 = _math.radians(lat1), _math.radians(lat2)
    dphi       = _math.radians(lat2 - lat1)
    dlambda    = _math.radians(lon2 - lon1)
    a = (_math.sin(dphi / 2) ** 2
         + _math.cos(phi1) * _math.cos(phi2) * _math.sin(dlambda / 2) ** 2)
    return R * 2 * _math.atan2(_math.sqrt(a), _math.sqrt(1 - a))

FAILED_RESURRECTION_INTERVAL = 600   # seconds between auto-retry sweeps of FAILED records


# ── Thin connection wrapper — uniform interface for sqlite3 and psycopg2 ──────

class _ConnWrapper:
    """
    Wraps a raw sqlite3 or psycopg2 connection so that conn.execute(sql, params)
    works identically for both backends.
    """

    def __init__(self, raw_conn, is_postgres: bool):
        self._raw = raw_conn
        self._pg = is_postgres
        self._cur = raw_conn.cursor() if is_postgres else None

    def execute(self, sql: str, params=()):
        if self._pg:
            self._cur.execute(sql, params if params else None)
            return self._cur
        else:
            return self._raw.execute(sql, params)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def close(self):
        if self._pg and self._cur:
            try:
                self._cur.close()
            except Exception:
                pass
        try:
            self._raw.close()
        except Exception:
            pass


class AttendanceQueue:
    """
    Thread-safe DB outbox + background Zoho sync worker.

    Supports SQLite (default, single instance) and PostgreSQL (multi-instance,
    set DATABASE_URL env var). The face_embeddings table stores multiple
    angle-variant embeddings per student for better accuracy.
    """

    def __init__(self, zoho_api, db_path: str = None):
        self._zoho = zoho_api
        self._lock = threading.Lock()

        self._is_postgres = bool(DATABASE_URL)
        self._db_path = db_path or DB_PATH
        # SQL placeholder: ? for SQLite, %s for PostgreSQL
        self._ph = "%s" if self._is_postgres else "?"

        # In-memory fast-path dedup {date_str: set_of_student_ids}
        self._global_marked: dict[str, set] = {}



        if self._is_postgres:
            logger.info("AttendanceQueue: using PostgreSQL (DATABASE_URL set).")
        else:
            logger.info(f"AttendanceQueue: using SQLite at {self._db_path}.")

        self._init_db()
        self._rebuild_dedup_from_db()

        self._drain_event = threading.Event()  # set by enqueue to wake drain immediately
        self._drain_lock  = threading.Lock()   # guards _worker restart

        self._worker = threading.Thread(target=self._drain_loop, daemon=True)
        self._worker.start()
        logger.info("AttendanceQueue ready — background sync worker started.")

    # ── DB helpers ────────────────────────────────────────────────────────────

    def _q(self, sql: str) -> str:
        """Convert ? placeholders to %s for PostgreSQL."""
        if self._is_postgres:
            return sql.replace("?", "%s")
        return sql

    @contextmanager
    def _db(self):
        if self._is_postgres:
            import psycopg2
            import psycopg2.extras
            # Render provides postgres:// URLs; psycopg2 needs postgresql://
            dsn = DATABASE_URL.replace("postgres://", "postgresql://", 1)
            raw = psycopg2.connect(dsn, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            import sqlite3
            raw = sqlite3.connect(self._db_path, check_same_thread=False, timeout=30)
            raw.row_factory = sqlite3.Row

        conn = _ConnWrapper(raw, self._is_postgres)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _set_wal_mode(self):
        """Enable WAL journal mode for safe concurrent writes (SQLite only)."""
        if self._is_postgres:
            return   # PostgreSQL handles concurrency natively
        import sqlite3
        for attempt in range(20):
            raw = None
            try:
                raw = sqlite3.connect(self._db_path, timeout=2)
                row = raw.execute("PRAGMA journal_mode=WAL").fetchone()
                raw.close()
                if row and row[0] == "wal":
                    return
                break
            except sqlite3.OperationalError:
                if raw:
                    try:
                        raw.close()
                    except Exception:
                        pass
                time.sleep(0.15 * (attempt + 1))
        else:
            logger.warning("Could not set WAL journal mode — falling back to default.")

    def _table_exists(self, conn, table_name: str) -> bool:
        if self._is_postgres:
            row = conn.execute(
                self._q("SELECT 1 FROM information_schema.tables WHERE table_name=?"),
                (table_name,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,)
            ).fetchone()
        return row is not None

    def _migrate_embeddings_schema(self, conn):
        """Migrate face_embeddings v1 (single PRIMARY KEY) → v2 (multi-source)."""
        # Use a savepoint on PostgreSQL so a migration error doesn't abort the
        # outer _init_db() transaction (InFailedSqlTransaction cascade).
        if self._is_postgres:
            conn.execute("SAVEPOINT migrate_embeddings")
        try:
            if not self._table_exists(conn, "face_embeddings"):
                if self._is_postgres:
                    conn.execute("RELEASE SAVEPOINT migrate_embeddings")
                return   # fresh install — no migration needed

            if self._is_postgres:
                row = conn.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='face_embeddings' AND column_name='source'"
                ).fetchone()
                has_source = row is not None
            else:
                info = conn.execute("PRAGMA table_info(face_embeddings)").fetchall()
                has_source = any(r["name"] == "source" for r in info)

            if has_source:
                if self._is_postgres:
                    conn.execute("RELEASE SAVEPOINT migrate_embeddings")
                return   # already v2 — nothing to do

            logger.info("Migrating face_embeddings to multi-source schema...")
            conn.execute("ALTER TABLE face_embeddings RENAME TO face_embeddings_v1")
            self._create_embeddings_table(conn)
            conn.execute(self._q(
                "INSERT INTO face_embeddings (student_id, source, embedding, updated_at) "
                "SELECT student_id, 'enrollment', embedding, updated_at FROM face_embeddings_v1"
            ))
            conn.execute("DROP TABLE face_embeddings_v1")
            if self._is_postgres:
                conn.execute("RELEASE SAVEPOINT migrate_embeddings")
            logger.info("face_embeddings migration complete.")
        except Exception as e:
            if self._is_postgres:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT migrate_embeddings")
                    conn.execute("RELEASE SAVEPOINT migrate_embeddings")
                except Exception:
                    pass
            logger.warning(f"face_embeddings migration skipped: {e}")

    def _create_student_cache_table(self, conn):
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS student_cache (
                id             {serial} PRIMARY KEY {autoincrement},
                student_id     TEXT NOT NULL,
                scope_key      TEXT NOT NULL,
                name           TEXT NOT NULL DEFAULT '',
                student_number TEXT NOT NULL DEFAULT '',
                has_embedding  BOOLEAN NOT NULL DEFAULT FALSE,
                updated_at     TEXT NOT NULL,
                UNIQUE(student_id, scope_key)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sc_scope "
            "ON student_cache(scope_key)"
        )
        # Migrate existing rows to add columns introduced over time
        for col, definition in [
            ("has_embedding",  "BOOLEAN NOT NULL DEFAULT FALSE"),
            ("batch_id",       "TEXT    NOT NULL DEFAULT ''"),
            ("meta_json",      "TEXT    NOT NULL DEFAULT '{}'"),
            ("centre_id",      "TEXT    NOT NULL DEFAULT ''"),
            ("trainee_status", "TEXT    NOT NULL DEFAULT ''"),
        ]:
            if self._is_postgres:
                conn.execute(f"SAVEPOINT add_{col}")
                try:
                    conn.execute(f"ALTER TABLE student_cache ADD COLUMN {col} {definition}")
                    conn.execute(f"RELEASE SAVEPOINT add_{col}")
                except Exception:
                    conn.execute(f"ROLLBACK TO SAVEPOINT add_{col}")
                    conn.execute(f"RELEASE SAVEPOINT add_{col}")
            else:
                try:
                    conn.execute(f"ALTER TABLE student_cache ADD COLUMN {col} {definition}")
                except Exception:
                    pass  # Already exists
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sc_batch "
            "ON student_cache(batch_id, scope_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_sc_centre "
            "ON student_cache(centre_id)"
        )
        # Backfill centre_id from meta_json for rows that were written before
        # the dedicated column existed (safe to run repeatedly — skips rows
        # that already have a value).
        # Wrapped in try/except: PostgreSQL's ::jsonb cast raises if any row
        # with centre_id='' contains non-JSON in meta_json (e.g. empty string).
        if self._is_postgres:
            conn.execute("SAVEPOINT backfill_cid_meta")
            try:
                conn.execute("""
                    UPDATE student_cache
                       SET centre_id = meta_json::jsonb->>'centre_id'
                     WHERE centre_id = ''
                       AND meta_json::jsonb->>'centre_id' IS NOT NULL
                       AND meta_json::jsonb->>'centre_id' != ''
                """)
                if self._is_postgres:
                    conn.execute("RELEASE SAVEPOINT backfill_cid_meta")
            except Exception as _e:
                if self._is_postgres:
                    conn.execute("ROLLBACK TO SAVEPOINT backfill_cid_meta")
                    conn.execute("RELEASE SAVEPOINT backfill_cid_meta")
                logger.warning(f"centre_id meta_json backfill skipped (invalid JSON rows): {_e}")
        else:
            conn.execute("""
                UPDATE student_cache
                   SET centre_id = json_extract(meta_json, '$.centre_id')
                 WHERE centre_id = ''
                   AND json_extract(meta_json, '$.centre_id') IS NOT NULL
                   AND json_extract(meta_json, '$.centre_id') != ''
            """)
        # Backfill centre_id from scope_key (format "C:<centre_id>") for rows
        # where meta_json also had no centre_id.  Runs on every startup and is
        # a no-op once all rows are populated (WHERE centre_id = '').
        if self._is_postgres:
            # Use %% to escape the LIKE wildcard — psycopg2 treats bare % as a param placeholder
            conn.execute("""
                UPDATE student_cache
                   SET centre_id = SUBSTRING(scope_key FROM 3)
                 WHERE centre_id = ''
                   AND scope_key LIKE 'C:%%'
            """)
        else:
            conn.execute("""
                UPDATE student_cache
                   SET centre_id = SUBSTR(scope_key, 3)
                 WHERE centre_id = ''
                   AND scope_key LIKE 'C:%'
            """)

    def _create_centre_meta_table(self, conn):
        """Store zone and GPS data per centre."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS centre_meta (
                centre_id   TEXT PRIMARY KEY,
                centre_name TEXT NOT NULL DEFAULT '',
                zone_id     TEXT NOT NULL DEFAULT '',
                zone_name   TEXT NOT NULL DEFAULT '',
                lat         REAL,
                lng         REAL,
                updated_at  TEXT NOT NULL
            )
        """)
        # Migrate: add columns that may be absent on existing databases
        for _col, _defn in [
            ("centre_name", "TEXT NOT NULL DEFAULT ''"),
            ("lat",         "REAL"),
            ("lng",         "REAL"),
        ]:
            if self._is_postgres:
                conn.execute(f"SAVEPOINT add_cm_{_col}")
                try:
                    conn.execute(f"ALTER TABLE centre_meta ADD COLUMN {_col} {_defn}")
                    conn.execute(f"RELEASE SAVEPOINT add_cm_{_col}")
                except Exception:
                    conn.execute(f"ROLLBACK TO SAVEPOINT add_cm_{_col}")
                    conn.execute(f"RELEASE SAVEPOINT add_cm_{_col}")
            else:
                try:
                    conn.execute(f"ALTER TABLE centre_meta ADD COLUMN {_col} {_defn}")
                except Exception:
                    pass

    def _create_webhook_sync_log_table(self, conn):
        """
        Tracks every feature-enable / feature-disable webhook call.
        Used for admin visibility and startup recovery of interrupted syncs.
        """
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS webhook_sync_log (
                id          {serial} PRIMARY KEY {autoincrement},
                event       TEXT NOT NULL,
                email       TEXT NOT NULL,
                centre_id   TEXT NOT NULL,
                scope_key   TEXT NOT NULL,
                env         TEXT NOT NULL DEFAULT '',
                status      TEXT NOT NULL DEFAULT 'pending',
                error_msg   TEXT,
                started_at  TEXT NOT NULL,
                finished_at TEXT
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wsl_centre "
            "ON webhook_sync_log(centre_id, env)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_wsl_status "
            "ON webhook_sync_log(status)"
        )

    def _create_checkin_state_table(self, conn):
        """
        Tracks per-student per-day check-in/check-out state.
        Purely additive — existing attendance_queue flow is unchanged.
        """
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS checkin_state (
                id             {serial} PRIMARY KEY {autoincrement},
                student_id     TEXT NOT NULL,
                date_str       TEXT NOT NULL,
                checkin_at     TEXT NOT NULL,
                is_checked_out INTEGER NOT NULL DEFAULT 0,
                checkout_at    TEXT,
                environment    TEXT NOT NULL DEFAULT '',
                zoho_record_id TEXT NOT NULL DEFAULT '',
                UNIQUE(student_id, date_str)
            )
        """)
        # Migration: add zoho_record_id to existing tables
        if self._is_postgres:
            try:
                conn.execute("SAVEPOINT add_cs_zoho_id")
                conn.execute("ALTER TABLE checkin_state ADD COLUMN zoho_record_id TEXT NOT NULL DEFAULT ''")
                conn.execute("RELEASE SAVEPOINT add_cs_zoho_id")
            except Exception:
                conn.execute("ROLLBACK TO SAVEPOINT add_cs_zoho_id")
                conn.execute("RELEASE SAVEPOINT add_cs_zoho_id")
        else:
            try:
                conn.execute("ALTER TABLE checkin_state ADD COLUMN zoho_record_id TEXT NOT NULL DEFAULT ''")
            except Exception:
                pass
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cs_student_date "
            "ON checkin_state(student_id, date_str)"
        )

    def get_checkin_status(self, student_id: str, date_str: str) -> dict:
        """
        Returns check-in state for a student on a given date.
        Return dict: {status: 'none'|'checked_in'|'checked_out', checkin_at?, checkout_at?}
        """
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT * FROM checkin_state WHERE student_id=? AND date_str=?"),
                (student_id, date_str),
            ).fetchone()
        if not row:
            # checkin_state not yet written — drain may still be pending (runs every 2s).
            # Check attendance_queue so a second scan routes to checkout, not "already marked".
            with self._db() as conn:
                qrow = conn.execute(
                    self._q(
                        "SELECT created_at FROM attendance_queue "
                        "WHERE student_id=? AND date_str=? "
                        "AND status IN ('PENDING','PROCESSING','POSTED','SDK_POSTED') "
                        "ORDER BY created_at ASC LIMIT 1"
                    ),
                    (student_id, date_str),
                ).fetchone()
            if qrow:
                return {"status": "checked_in", "checkin_at": qrow["created_at"], "zoho_record_id": ""}
            return {"status": "none"}
        zoho_record_id = row["zoho_record_id"] if "zoho_record_id" in row.keys() else ""
        if row["is_checked_out"]:
            return {
                "status":        "checked_out",
                "checkin_at":    row["checkin_at"],
                "checkout_at":   row["checkout_at"],
                "zoho_record_id": zoho_record_id,
            }
        return {"status": "checked_in", "checkin_at": row["checkin_at"], "zoho_record_id": zoho_record_id}

    def record_checkin(self, student_id: str, student_name: str,
                       date_str: str, environment: str = "",
                       zoho_record_id: str = "",
                       checkin_time_hhmm: str = "") -> bool:
        """
        Records a check-in. Returns True if inserted, False if already exists.
        checkin_time_hhmm ("HH:MM") is the actual scan time from the queue row.
        When provided it is used as checkin_at so the app summary matches Zoho.
        Falls back to now() when called from the SDK path (/api/record-checkin).
        """
        if checkin_time_hhmm:
            try:
                d = datetime.strptime(date_str, "%d-%b-%Y")
                h, m = checkin_time_hhmm.split(":")
                checkin_at = datetime(d.year, d.month, d.day, int(h), int(m), 0,
                                      tzinfo=_IST).isoformat()
            except Exception:
                checkin_at = datetime.now(_IST).isoformat()
        else:
            checkin_at = datetime.now(_IST).isoformat()
        try:
            with self._db() as conn:
                conn.execute(
                    self._q("""
                        INSERT INTO checkin_state (student_id, date_str, checkin_at, environment, zoho_record_id)
                        VALUES (?, ?, ?, ?, ?)
                    """),
                    (student_id, date_str, checkin_at, environment, zoho_record_id),
                )
            logger.info(f"Check-in recorded: {student_id} on {date_str} zoho_id='{zoho_record_id}'")
            return True
        except Exception as e:
            err_lower = str(e).lower()
            if "unique" not in err_lower and "duplicate key" not in err_lower and "duplicate" not in err_lower:
                logger.warning(
                    f"record_checkin: unexpected DB error for {student_id} on {date_str}: {e}"
                )
            return False  # UNIQUE constraint = already recorded (idempotent)

    def update_zoho_record_id(self, student_id: str, date_str: str, zoho_record_id: str) -> None:
        """Store the Zoho Creator record ID in checkin_state after server-side queue posts attendance."""
        if not zoho_record_id or zoho_record_id == "unknown":
            return
        with self._db() as conn:
            conn.execute(
                self._q("UPDATE checkin_state SET zoho_record_id=? WHERE student_id=? AND date_str=?"),
                (zoho_record_id, student_id, date_str),
            )
        logger.info(f"Stored Zoho record ID {zoho_record_id} for {student_id} on {date_str}")

    def record_checkout(self, student_id: str, date_str: str) -> bool:
        """
        Marks the student as checked out. Returns True if updated, False if already checked out.
        """
        now = datetime.now(_IST).isoformat()
        with self._db() as conn:
            cur = conn.execute(
                self._q("""
                    UPDATE checkin_state SET is_checked_out=1, checkout_at=?
                    WHERE student_id=? AND date_str=? AND is_checked_out=0
                """),
                (now, student_id, date_str),
            )
        return cur.rowcount > 0

    def undo_checkout(self, student_id: str, date_str: str) -> bool:
        """Reset a student's checkout for the day (clears is_checked_out + checkout_at)."""
        with self._db() as conn:
            cur = conn.execute(
                self._q("""
                    UPDATE checkin_state SET is_checked_out=0, checkout_at=NULL
                    WHERE student_id=? AND date_str=? AND is_checked_out=1
                """),
                (student_id, date_str),
            )
        return cur.rowcount > 0

    def _create_batch_status_table(self, conn):
        """
        Tracks the last-known status, start date, and end date of every batch
        that has been scanned for a given scope. Used to detect when a batch
        transitions out of Ongoing so its students can be removed automatically.
        """
        conn.execute("""
            CREATE TABLE IF NOT EXISTS batch_status (
                batch_id       TEXT NOT NULL,
                scope_key      TEXT NOT NULL,
                batch_name     TEXT NOT NULL DEFAULT '',
                status         TEXT NOT NULL DEFAULT 'Ongoing',
                start_date     TEXT NOT NULL DEFAULT '',
                end_date       TEXT NOT NULL DEFAULT '',
                exception_flag INTEGER NOT NULL DEFAULT 0,
                updated_at     TEXT NOT NULL,
                PRIMARY KEY (batch_id, scope_key)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_bs_scope "
            "ON batch_status(scope_key)"
        )
        # Migration: add exception_flag column to existing deployments
        if self._is_postgres:
            conn.execute("SAVEPOINT add_bs_exception")
            try:
                conn.execute("ALTER TABLE batch_status ADD COLUMN exception_flag INTEGER NOT NULL DEFAULT 0")
                conn.execute("RELEASE SAVEPOINT add_bs_exception")
            except Exception:
                conn.execute("ROLLBACK TO SAVEPOINT add_bs_exception")
                conn.execute("RELEASE SAVEPOINT add_bs_exception")
        else:
            try:
                conn.execute("ALTER TABLE batch_status ADD COLUMN exception_flag INTEGER NOT NULL DEFAULT 0")
            except Exception:
                pass

    def save_batch_statuses(self, scope_key: str, batches: list) -> None:
        """
        Persist the current list of Ongoing batches for a scope.
        Each item in `batches`: {id, name, status, start_date, end_date, exception_flag}
        """
        now = datetime.now().isoformat()
        with self._db() as conn:
            for b in batches:
                _flag = 1 if b.get("exception_flag") else 0
                if self._is_postgres:
                    conn.execute(self._q("""
                        INSERT INTO batch_status
                            (batch_id, scope_key, batch_name, status, start_date, end_date, exception_flag, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(batch_id, scope_key) DO UPDATE
                            SET batch_name=excluded.batch_name,
                                status=excluded.status,
                                start_date=excluded.start_date,
                                end_date=excluded.end_date,
                                exception_flag=excluded.exception_flag,
                                updated_at=excluded.updated_at
                    """), (b["id"], scope_key, b.get("name",""), b.get("status","Ongoing"),
                           b.get("start_date",""), b.get("end_date",""), _flag, now))
                else:
                    conn.execute(self._q("""
                        INSERT INTO batch_status
                            (batch_id, scope_key, batch_name, status, start_date, end_date, exception_flag, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(batch_id, scope_key) DO UPDATE
                            SET batch_name=excluded.batch_name,
                                status=excluded.status,
                                start_date=excluded.start_date,
                                end_date=excluded.end_date,
                                exception_flag=excluded.exception_flag,
                                updated_at=excluded.updated_at
                    """), (b["id"], scope_key, b.get("name",""), b.get("status","Ongoing"),
                           b.get("start_date",""), b.get("end_date",""), _flag, now))

    def get_known_batch_ids(self, scope_key: str) -> list[str]:
        """Return batch IDs previously recorded as Ongoing for this scope."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT batch_id FROM batch_status WHERE scope_key=?"),
                (scope_key,)
            ).fetchall()
        return [r["batch_id"] for r in rows]

    def get_known_batches_with_status(self, scope_key: str) -> dict:
        """Return {batch_id: status} for all batches tracked for this scope."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT batch_id, status FROM batch_status WHERE scope_key=?"),
                (scope_key,)
            ).fetchall()
        return {r["batch_id"]: r["status"] for r in rows}

    def get_exception_flag_for_student(self, student_id: str, scope_key: str = None) -> bool:
        """
        Return True if the batch for this student has the location exception flag set.
        Looks up student_cache.batch_id → batch_status.exception_flag.
        Returns False (no bypass) if anything is missing.
        """
        with self._db() as conn:
            if scope_key:
                row = conn.execute(self._q("""
                    SELECT bs.exception_flag
                    FROM student_cache sc
                    JOIN batch_status bs
                      ON bs.batch_id = sc.batch_id AND bs.scope_key = sc.scope_key
                    WHERE sc.student_id = ? AND sc.scope_key = ?
                    LIMIT 1
                """), (student_id, scope_key)).fetchone()
            else:
                row = conn.execute(self._q("""
                    SELECT bs.exception_flag
                    FROM student_cache sc
                    JOIN batch_status bs
                      ON bs.batch_id = sc.batch_id AND bs.scope_key = sc.scope_key
                    WHERE sc.student_id = ?
                    LIMIT 1
                """), (student_id,)).fetchone()
        return bool(row and row["exception_flag"])

    def get_exception_flag_for_trainer(self, trainer_id: str, scope_key: str = None) -> bool:
        """
        Return True if ANY batch for this trainer has the location exception flag set.
        Joins trainer_cache → batch_status on batch_id only (no scope_key join) because
        trainer_cache uses bare "C:<id>" scope keys while batch_status may carry an env
        prefix (e.g. "development:C:<id>") — the join on scope_key would always miss.
        update_exception_flag already sets the flag across all scopes for a batch_id.
        """
        with self._db() as conn:
            if scope_key:
                row = conn.execute(self._q("""
                    SELECT bs.exception_flag
                    FROM trainer_cache tc
                    JOIN batch_status bs ON bs.batch_id = tc.batch_id
                    WHERE tc.trainer_id = ? AND tc.scope_key = ?
                      AND bs.exception_flag = 1
                    LIMIT 1
                """), (trainer_id, scope_key)).fetchone()
            else:
                row = conn.execute(self._q("""
                    SELECT bs.exception_flag
                    FROM trainer_cache tc
                    JOIN batch_status bs ON bs.batch_id = tc.batch_id
                    WHERE tc.trainer_id = ?
                      AND bs.exception_flag = 1
                    LIMIT 1
                """), (trainer_id,)).fetchone()
        return bool(row)

    def update_exception_flag(self, batch_id: str, flag: int) -> int:
        """
        Set exception_flag for all batch_status rows with this batch_id (across all scopes).
        Called by the Zoho Creator webhook when the field changes in real time.
        Returns the number of rows updated.
        """
        now = datetime.now().isoformat()
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "UPDATE batch_status SET exception_flag=?, updated_at=? WHERE batch_id=?"
                ),
                (flag, now, batch_id),
            )
        return cur.rowcount

    def update_batch_status_field(self, batch_id: str, scope_key: str, status: str) -> None:
        """Update the status column of an existing batch_status row (e.g. Ongoing → Hold)."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE batch_status SET status=?, updated_at=? "
                    "WHERE batch_id=? AND scope_key=?"
                ),
                (status, now, batch_id, scope_key)
            )

    def remove_student_by_id(self, student_id: str) -> tuple:
        """
        Permanently remove a single student and all their embeddings from every scope.
        Used by the student-removed webhook when a trainee drops out.
        Returns (student_cache_rows_deleted, embeddings_deleted).
        """
        with self._db() as conn:
            cur = conn.execute(
                self._q("DELETE FROM face_embeddings WHERE student_id=?"),
                (student_id,)
            )
            removed_embeddings = cur.rowcount if hasattr(cur, "rowcount") else 0

            cur = conn.execute(
                self._q("DELETE FROM student_cache WHERE student_id=?"),
                (student_id,)
            )
            removed_students = cur.rowcount if hasattr(cur, "rowcount") else 0

        if removed_students or removed_embeddings:
            logger.info(
                f"Removed student {student_id}: "
                f"{removed_students} cache row(s), {removed_embeddings} embedding(s) deleted."
            )
        return removed_students, removed_embeddings

    def cleanup_old_records(self, days: int = 7) -> dict:
        """
        Weekly housekeeping: delete settled attendance_queue rows (POSTED/FAILED)
        and old checkin_state rows older than `days` days.
        Returns {"queue_deleted": int, "checkin_deleted": int}.
        """
        cutoff_dt   = (datetime.now() - timedelta(days=days)).isoformat()
        cutoff_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "DELETE FROM attendance_queue "
                    "WHERE status IN ('POSTED', 'FAILED') AND updated_at < ?"
                ),
                (cutoff_dt,),
            )
            queue_deleted = cur.rowcount if hasattr(cur, "rowcount") else 0
            cur = conn.execute(
                self._q("DELETE FROM checkin_state WHERE date_str < ?"),
                (cutoff_date,),
            )
            checkin_deleted = cur.rowcount if hasattr(cur, "rowcount") else 0
        photo_deleted = self.purge_old_checkin_photos(days=3)
        logger.info(
            f"[WeeklyCleanup] Deleted {queue_deleted} queue record(s), "
            f"{checkin_deleted} checkin_state record(s) older than {days} days, "
            f"{photo_deleted} checkin photo(s) older than 3 days."
        )
        return {"queue_deleted": queue_deleted, "checkin_deleted": checkin_deleted, "photo_deleted": photo_deleted}

    def purge_stale_production_students(self, valid_ids: set) -> dict:
        """
        Delete production student_cache rows whose student_id is NOT in valid_ids,
        then delete orphaned face_embeddings.
        Matches both old-style scope keys (C:id) and env-prefixed (production:C:id).
        Returns {"students": n, "embeddings": n}.
        """
        if not valid_ids:
            return {"students": 0, "embeddings": 0}
        with self._db() as conn:
            # Bind the LIKE pattern as a parameter — _ConnWrapper.execute() always
            # passes a params tuple through to psycopg2, which then tries to
            # %-substitute the query string. A literal '%C:%' inlined into the SQL
            # text collides with that and raises "tuple index out of range" before
            # ever reaching the DELETE below (this silently broke every run).
            # '%C:%' matches both 'C:id1,id2' and 'production:C:id1,id2'.
            rows = conn.execute(
                self._q("SELECT DISTINCT student_id FROM student_cache WHERE scope_key LIKE ?"),
                ('%C:%',),
            ).fetchall()
            stale_ids = [r["student_id"] for r in rows if r["student_id"] not in valid_ids]
            if not stale_ids:
                logger.info("[PurgeStale] No stale production students to remove.")
                return {"students": 0, "embeddings": 0}
            ph = ", ".join([self._ph] * len(stale_ids))
            # Delete by student_id only — we already filtered by scope_key in Python
            cur1 = conn.execute(
                self._q(f"DELETE FROM student_cache WHERE student_id IN ({ph})"),
                tuple(stale_ids),
            )
            removed_students = cur1.rowcount if hasattr(cur1, "rowcount") else len(stale_ids)
            cur2 = conn.execute(
                "DELETE FROM face_embeddings WHERE student_id NOT IN "
                "(SELECT DISTINCT student_id FROM student_cache)"
            )
            removed_emb = cur2.rowcount if hasattr(cur2, "rowcount") else 0
        logger.info(
            f"[PurgeStale] Removed {removed_students} stale student(s) "
            f"and {removed_emb} orphaned embedding(s) from production."
        )
        return {"students": removed_students, "embeddings": removed_emb}

    def remove_students_by_batch(self, batch_id: str, scope_key: str) -> tuple:
        """
        Permanently remove all student_cache rows AND face_embeddings for a batch
        that is no longer Ongoing. Returns (removed_students, removed_embeddings).

        Handles two storage styles:
          - New-style: batch_id column is set correctly.
          - Transition-style: batch_id column is '' but meta_json->>'batch_id' is set.
        Truly old-style rows (batch_id='', meta_json='{}') are handled separately by
        remove_orphaned_students_for_scope() when the last batch leaves a scope.
        """
        with self._db() as conn:
            # Collect student_ids from both storage styles
            rows = conn.execute(
                self._q("SELECT student_id FROM student_cache WHERE batch_id=? AND scope_key=?"),
                (batch_id, scope_key)
            ).fetchall()
            if self._is_postgres:
                meta_rows = conn.execute(
                    self._q("SELECT student_id FROM student_cache "
                            "WHERE scope_key=? AND batch_id='' "
                            "AND meta_json::jsonb->>'batch_id' = ?"),
                    (scope_key, batch_id)
                ).fetchall()
            else:
                meta_rows = conn.execute(
                    self._q("SELECT student_id FROM student_cache "
                            "WHERE scope_key=? AND batch_id='' "
                            "AND json_extract(meta_json, '$.batch_id') = ?"),
                    (scope_key, batch_id)
                ).fetchall()
            student_ids = list({r["student_id"] for r in rows} | {r["student_id"] for r in meta_rows})

            removed_embeddings = 0
            if student_ids:
                placeholders = ",".join("?" * len(student_ids))
                cur = conn.execute(
                    self._q(f"DELETE FROM face_embeddings WHERE student_id IN ({placeholders})"),
                    student_ids
                )
                removed_embeddings = cur.rowcount if hasattr(cur, "rowcount") else len(student_ids)

            # Delete by batch_id column (new-style)
            cur = conn.execute(
                self._q("DELETE FROM student_cache WHERE batch_id=? AND scope_key=?"),
                (batch_id, scope_key)
            )
            removed_students = cur.rowcount if hasattr(cur, "rowcount") else 0

            # Delete by meta_json batch_id (transition-style: batch_id column is empty)
            if self._is_postgres:
                cur2 = conn.execute(
                    self._q("DELETE FROM student_cache WHERE scope_key=? AND batch_id='' "
                            "AND meta_json::jsonb->>'batch_id' = ?"),
                    (scope_key, batch_id)
                )
            else:
                cur2 = conn.execute(
                    self._q("DELETE FROM student_cache WHERE scope_key=? AND batch_id='' "
                            "AND json_extract(meta_json, '$.batch_id') = ?"),
                    (scope_key, batch_id)
                )
            removed_students += cur2.rowcount if hasattr(cur2, "rowcount") else 0

        if removed_students:
            logger.info(
                f"Removed {removed_students} student(s) and {removed_embeddings} embedding(s) "
                f"for completed batch {batch_id} in scope '{scope_key}'."
            )
        return removed_students, removed_embeddings

    def remove_orphaned_students_for_scope(self, scope_key: str) -> tuple:
        """
        Remove all students with batch_id='' from a scope where every tracked
        batch has been cleaned up.  These are old-style rows that cannot be
        matched to a specific batch during normal batch-completion cleanup.
        Returns (removed_students, removed_embeddings).
        """
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT student_id FROM student_cache WHERE scope_key=? AND batch_id=''"),
                (scope_key,)
            ).fetchall()
            student_ids = [r["student_id"] for r in rows]

            removed_embeddings = 0
            if student_ids:
                placeholders = ",".join("?" * len(student_ids))
                cur = conn.execute(
                    self._q(f"DELETE FROM face_embeddings WHERE student_id IN ({placeholders})"),
                    student_ids
                )
                removed_embeddings = cur.rowcount if hasattr(cur, "rowcount") else len(student_ids)

            cur = conn.execute(
                self._q("DELETE FROM student_cache WHERE scope_key=? AND batch_id=''"),
                (scope_key,)
            )
            removed_students = cur.rowcount if hasattr(cur, "rowcount") else len(student_ids)

        if removed_students:
            logger.info(
                f"Removed {removed_students} orphaned old-style student(s) and "
                f"{removed_embeddings} embedding(s) from scope '{scope_key}'."
            )
        return removed_students, removed_embeddings

    def remove_batch_status(self, batch_id: str, scope_key: str) -> None:
        """Remove the batch_status row once students have been cleaned up."""
        with self._db() as conn:
            conn.execute(
                self._q("DELETE FROM batch_status WHERE batch_id=? AND scope_key=?"),
                (batch_id, scope_key)
            )

    # ── Webhook sync log ──────────────────────────────────────────────────────

    def log_webhook_sync(self, event: str, email: str, centre_id: str,
                         scope_key: str, env: str = "") -> int:
        """Insert a new webhook_sync_log row with status='running'. Returns the row id."""
        now = datetime.now().isoformat()
        sql = self._q("""
            INSERT INTO webhook_sync_log
                (event, email, centre_id, scope_key, env, status, started_at)
            VALUES (?, ?, ?, ?, ?, 'running', ?)
        """)
        if self._is_postgres:
            sql += " RETURNING id"
        with self._db() as conn:
            cur = conn.execute(sql, (event, email, centre_id, scope_key, env, now))
            return cur.fetchone()["id"] if self._is_postgres else cur.lastrowid

    def update_webhook_sync_status(self, log_id: int, status: str,
                                   error_msg: str = None) -> None:
        """Update status and finished_at on an existing webhook_sync_log row."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE webhook_sync_log "
                    "SET status=?, finished_at=?, error_msg=? WHERE id=?"
                ),
                (status, now, error_msg, log_id),
            )

    def get_incomplete_syncs(self) -> list:
        """
        Return webhook_sync_log rows still in 'running' or 'deleting' state.
        Called at startup to re-trigger any sync that was interrupted by a restart.
        """
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, event, email, centre_id, scope_key, env "
                "FROM webhook_sync_log WHERE status IN ('running', 'deleting') "
                "ORDER BY started_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_scope_keys_overlapping_centres(self, centre_ids: list, env: str = "") -> list:
        """
        Return all scope_keys in student_cache whose centre ID set has ANY
        overlap with the given centre_ids.

        Needed for the disable webhook: the User Management record may have
        had centres removed before the webhook fires, so the payload's
        centre_ids can be a subset of what was originally used to build the
        scope key in the DB. Scanning by overlap rather than exact match
        ensures all scopes are found and cleaned up.
        """
        target_ids = set(str(c) for c in centre_ids)
        with self._db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT scope_key FROM student_cache"
            ).fetchall()
        matches = []
        for row in rows:
            sk = row["scope_key"]
            # Scope key format: "{env}:C:{id1},{id2},..." or "C:{id1},{id2},..."
            try:
                c_part = sk.split(":C:", 1)[1] if ":C:" in sk else sk.split("C:", 1)[1]
                sk_ids = set(c_part.split(","))
                if sk_ids & target_ids:   # any overlap → this scope belongs to the user
                    matches.append(sk)
            except (IndexError, ValueError):
                continue
        return matches

    def get_webhook_sync_log(self, limit: int = 20) -> list:
        """Return recent webhook_sync_log entries for the admin panel."""
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT id, event, email, centre_id, env, status, "
                    "error_msg, started_at, finished_at "
                    "FROM webhook_sync_log ORDER BY id DESC LIMIT ?"
                ),
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_center_data(self, scope_key: str) -> dict:
        """
        Hard-delete all student_cache and batch_status rows for a scope_key.
        Also removes orphaned face_embeddings (students not present in any
        other scope's student_cache after this deletion).
        Returns counts for logging.

        Uses set-based SQL rather than a per-student Python loop so the entire
        operation runs as a short transaction — avoids holding a long SQLite
        write lock that would block concurrent requests.
        """
        with self._db() as conn:
            cur = conn.execute(
                self._q("DELETE FROM student_cache WHERE scope_key=?"),
                (scope_key,),
            )
            deleted_students = cur.rowcount if hasattr(cur, "rowcount") else 0

            cur = conn.execute(
                self._q("DELETE FROM batch_status WHERE scope_key=?"),
                (scope_key,),
            )
            deleted_batches = cur.rowcount if hasattr(cur, "rowcount") else 0

            # Remove embeddings for students that no longer appear in ANY scope.
            # Single subquery — no Python loop, no per-row round-trips.
            cur = conn.execute(
                "DELETE FROM face_embeddings WHERE student_id NOT IN "
                "(SELECT DISTINCT student_id FROM student_cache)"
            )
            deleted_embeddings = cur.rowcount if hasattr(cur, "rowcount") else 0

        return {
            "deleted_students":   deleted_students,
            "deleted_batches":    deleted_batches,
            "deleted_embeddings": deleted_embeddings,
        }

    def _create_daily_caches_table(self, conn):
        """
        Single key-value store for daily-TTL caches (centres, batches, feature-access).
        Survives server restarts so a single Zoho API call per day is enough.
        """
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_cache (
                cache_key  TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

    _DAILY_CACHE_TTL = 86400   # 24 hours in seconds

    def get_daily_cache(self, key: str):
        """Return cached value (parsed JSON) if fresh, else None.
        Keys prefixed with 'catalogued:' never expire — they persist until
        explicitly cleared (e.g. /admin/clear-daily-cache).
        """
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT value_json, updated_at FROM daily_cache WHERE cache_key=?"),
                (key,)
            ).fetchone()
        if not row:
            return None
        try:
            # 'catalogued:' keys never expire — only cleared by admin action
            if not key.startswith("catalogued:"):
                ts = datetime.fromisoformat(row["updated_at"]).timestamp()
                if (datetime.now().timestamp() - ts) > self._DAILY_CACHE_TTL:
                    return None
            import json as _json
            return _json.loads(row["value_json"])
        except Exception:
            return None

    def set_daily_cache(self, key: str, value) -> None:
        """Store value (serialised to JSON) with current timestamp."""
        import json as _json
        now = datetime.now().isoformat()
        val = _json.dumps(value)
        with self._db() as conn:
            if self._is_postgres:
                conn.execute(self._q("""
                    INSERT INTO daily_cache (cache_key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE
                        SET value_json=excluded.value_json,
                            updated_at=excluded.updated_at
                """), (key, val, now))
            else:
                conn.execute(self._q("""
                    INSERT OR REPLACE INTO daily_cache (cache_key, value_json, updated_at)
                    VALUES (?, ?, ?)
                """), (key, val, now))

    def clear_daily_cache(self, key_prefix: str = "") -> int:
        """Delete daily cache entries matching prefix (empty = all)."""
        with self._db() as conn:
            if key_prefix:
                cur = conn.execute(
                    self._q("DELETE FROM daily_cache WHERE cache_key LIKE ?"),
                    (key_prefix + "%",)
                )
            else:
                cur = conn.execute("DELETE FROM daily_cache")
            return cur.rowcount if hasattr(cur, "rowcount") else 0

    def _create_embeddings_table(self, conn):
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS face_embeddings (
                id          {serial} PRIMARY KEY {autoincrement},
                student_id  TEXT    NOT NULL,
                source      TEXT    NOT NULL DEFAULT 'enrollment',
                embedding   TEXT    NOT NULL,
                det_score   REAL,
                photo_url   TEXT,
                updated_at  TEXT    NOT NULL,
                UNIQUE(student_id, source)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_emb_student "
            "ON face_embeddings(student_id)"
        )

    def _migrate_photo_url_column(self, conn):
        """Add photo_url column to face_embeddings if it doesn't exist yet."""
        if self._is_postgres:
            conn.execute("SAVEPOINT add_photo_url_col")
            try:
                conn.execute("ALTER TABLE face_embeddings ADD COLUMN photo_url TEXT")
                conn.execute("RELEASE SAVEPOINT add_photo_url_col")
                logger.info("face_embeddings: added photo_url column.")
            except Exception:
                conn.execute("ROLLBACK TO SAVEPOINT add_photo_url_col")
                conn.execute("RELEASE SAVEPOINT add_photo_url_col")
        else:
            try:
                conn.execute("ALTER TABLE face_embeddings ADD COLUMN photo_url TEXT")
                logger.info("face_embeddings: added photo_url column.")
            except Exception:
                pass  # Already exists

    def _init_db(self):
        self._set_wal_mode()
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        with self._db() as conn:
            conn.execute(f"""
                CREATE TABLE IF NOT EXISTS attendance_queue (
                    id            {serial} PRIMARY KEY {autoincrement},
                    student_id    TEXT    NOT NULL,
                    student_name  TEXT    NOT NULL,
                    date_str      TEXT    NOT NULL,
                    status        TEXT    NOT NULL DEFAULT 'PENDING',
                    attempts      INTEGER NOT NULL DEFAULT 0,
                    last_error    TEXT,
                    created_at    TEXT    NOT NULL,
                    updated_at    TEXT    NOT NULL,
                    next_retry_at TEXT    NOT NULL,
                    environment   TEXT    NOT NULL DEFAULT ''
                )
            """)
            # Migrate existing tables that pre-date the environment column.
            # On PostgreSQL a failed ALTER aborts the whole transaction, so
            # wrap it in a savepoint so the outer _init_db() transaction survives.
            if self._is_postgres:
                try:
                    conn.execute("SAVEPOINT add_env_col")
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN environment TEXT NOT NULL DEFAULT ''")
                    conn.execute("RELEASE SAVEPOINT add_env_col")
                except Exception:
                    conn.execute("ROLLBACK TO SAVEPOINT add_env_col")
                    conn.execute("RELEASE SAVEPOINT add_env_col")
                try:
                    conn.execute("SAVEPOINT add_dsid_col")
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN device_session_id TEXT NOT NULL DEFAULT ''")
                    conn.execute("RELEASE SAVEPOINT add_dsid_col")
                except Exception:
                    conn.execute("ROLLBACK TO SAVEPOINT add_dsid_col")
                    conn.execute("RELEASE SAVEPOINT add_dsid_col")
                try:
                    conn.execute("SAVEPOINT add_action_col")
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN action_field TEXT NOT NULL DEFAULT ''")
                    conn.execute("RELEASE SAVEPOINT add_action_col")
                except Exception:
                    conn.execute("ROLLBACK TO SAVEPOINT add_action_col")
                    conn.execute("RELEASE SAVEPOINT add_action_col")
                try:
                    conn.execute("SAVEPOINT add_checkin_time_col")
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN checkin_time TEXT NOT NULL DEFAULT ''")
                    conn.execute("RELEASE SAVEPOINT add_checkin_time_col")
                except Exception:
                    conn.execute("ROLLBACK TO SAVEPOINT add_checkin_time_col")
                    conn.execute("RELEASE SAVEPOINT add_checkin_time_col")
                try:
                    conn.execute("SAVEPOINT add_capture_jpeg_col")
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN capture_jpeg BYTEA")
                    conn.execute("RELEASE SAVEPOINT add_capture_jpeg_col")
                except Exception:
                    conn.execute("ROLLBACK TO SAVEPOINT add_capture_jpeg_col")
                    conn.execute("RELEASE SAVEPOINT add_capture_jpeg_col")
                for _gps_col in ("checkin_lat", "checkin_lng"):
                    try:
                        conn.execute(f"SAVEPOINT add_{_gps_col}_col")
                        conn.execute(f"ALTER TABLE attendance_queue ADD COLUMN {_gps_col} REAL")
                        conn.execute(f"RELEASE SAVEPOINT add_{_gps_col}_col")
                    except Exception:
                        conn.execute(f"ROLLBACK TO SAVEPOINT add_{_gps_col}_col")
                        conn.execute(f"RELEASE SAVEPOINT add_{_gps_col}_col")
            else:
                try:
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN environment TEXT NOT NULL DEFAULT ''")
                except Exception:
                    pass  # Column already exists
                try:
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN device_session_id TEXT NOT NULL DEFAULT ''")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN action_field TEXT NOT NULL DEFAULT ''")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN checkin_time TEXT NOT NULL DEFAULT ''")
                except Exception:
                    pass
                try:
                    conn.execute("ALTER TABLE attendance_queue ADD COLUMN capture_jpeg BLOB")
                except Exception:
                    pass
                for _gps_col in ("checkin_lat", "checkin_lng"):
                    try:
                        conn.execute(f"ALTER TABLE attendance_queue ADD COLUMN {_gps_col} REAL")
                    except Exception:
                        pass
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_status_retry "
                "ON attendance_queue(status, next_retry_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_student_date "
                "ON attendance_queue(student_id, date_str)"
            )
            self._migrate_embeddings_schema(conn)
            self._create_embeddings_table(conn)
            self._migrate_photo_url_column(conn)
            self._create_student_cache_table(conn)
            self._create_centre_meta_table(conn)
            self._create_daily_caches_table(conn)
            self._create_batch_status_table(conn)
            self._create_webhook_sync_log_table(conn)
            self._create_checkin_state_table(conn)
            self._create_global_settings_table(conn)
            self._create_sync_audit_table(conn)
            self._create_checkin_photos_table(conn)
            self._create_spoof_attempts_table(conn)
            self._create_spoof_blocks_table(conn)
            self._create_trainer_cache_table(conn)
            self._create_trainer_checkin_table(conn)
            # Drop financial_year_master if it exists from a prior deployment
            conn.execute("DROP TABLE IF EXISTS financial_year_master")

    def _rebuild_dedup_from_db(self):
        today = datetime.now(_IST).strftime("%d-%b-%Y")
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT student_id FROM attendance_queue "
                    "WHERE date_str=? AND status IN ('PENDING','PROCESSING','POSTED','SDK_POSTED')"
                ),
                (today,),
            ).fetchall()
        with self._lock:
            for row in rows:
                self._mark_in_memory(row["student_id"], today)
        logger.info(f"Dedup set: {len(rows)} students already marked today.")

    # ── Public API ────────────────────────────────────────────────────────────

    def is_already_marked(self, student_id: str, date_str: str) -> bool:
        # Always check DB — the admin-clear endpoint only clears one Gunicorn worker's
        # in-memory state; other workers retain stale marks, so memory alone is not reliable.
        with self._db() as conn:
            count = conn.execute(
                self._q(
                    "SELECT COUNT(*) AS cnt FROM attendance_queue "
                    "WHERE student_id=? AND date_str=? "
                    "AND status IN ('PENDING','PROCESSING','POSTED','SDK_POSTED')"
                ),
                (student_id, date_str),
            ).fetchone()["cnt"]

        if count > 0:
            with self._lock:
                self._mark_in_memory(student_id, date_str)
            return True
        with self._lock:
            self._global_marked.get(date_str, set()).discard(student_id)
        return False

    def mark_attended(self, student_id: str, student_name: str, date_str: str) -> None:
        """Mark attendance posted via Zoho SDK — writes DB record for dedup durability."""
        now = datetime.now().isoformat()
        sql = self._q("""
            INSERT INTO attendance_queue
                (student_id, student_name, date_str,
                 status, attempts, created_at, updated_at, next_retry_at, environment)
            VALUES (?, ?, ?, 'SDK_POSTED', 0, ?, ?, ?, 'sdk')
        """)
        with self._db() as conn:
            conn.execute(sql, (student_id, student_name, date_str, now, now, now))
        with self._lock:
            self._mark_in_memory(student_id, date_str)
        logger.info(f"SDK attendance marked for {student_name} ({date_str})")

    def enqueue_if_not_marked(self, student_id: str, student_name: str,
                              date_str: str, environment: str = "",
                              device_session_id: str = "",
                              action_field: str = "",
                              checkin_time: str = "",
                              capture_jpeg: bytes = None,
                              checkin_lat: float = None,
                              checkin_lng: float = None) -> tuple:
        """
        Atomic dedup-check + enqueue in one call.
        Returns (queue_id, is_duplicate).

        record_checkin()'s UNIQUE(student_id, date_str) constraint on checkin_state
        is the real dedup gate — it's enforced atomically by the DB, so two requests
        racing to check in the same student at nearly the same instant can't both
        win it (whichever commits first wins; the second gets the constraint
        violation). The in-memory claim and the attendance_queue COUNT check below
        are only a fast path to skip the work early in the common case — a
        SELECT-then-INSERT check like that can still race, so it must never be
        trusted as the final word (that's what let two frames from one blink-check
        both slip through and post duplicate Zoho records).
        """
        with self._lock:
            in_memory = student_id in self._global_marked.get(date_str, set())
            if not in_memory:
                # Claim the slot immediately so concurrent same-process requests
                # see it as marked before this request writes to the DB.
                self._mark_in_memory(student_id, date_str)

        # Fast path only — not atomic, just avoids needless work in the common case.
        with self._db() as conn:
            count = conn.execute(
                self._q(
                    "SELECT COUNT(*) AS cnt FROM attendance_queue "
                    "WHERE student_id=? AND date_str=? "
                    "AND status IN ('PENDING','PROCESSING','POSTED','SDK_POSTED')"
                ),
                (student_id, date_str),
            ).fetchone()["cnt"]

        if count > 0:
            logger.info(f"DB dedup blocked duplicate for {student_name} ({date_str})")
            return None, True

        if in_memory:
            # Stale in-memory entry from admin-clear on a different worker — re-claim.
            with self._lock:
                self._mark_in_memory(student_id, date_str)
            logger.debug(f"Stale in-memory dedup for {student_name} ({date_str}) — allowing fresh check-in")

        # Authoritative gate: attempt the checkin_state insert BEFORE touching
        # attendance_queue. If another request already recorded this student+date
        # (even microseconds ago), the UNIQUE constraint makes record_checkin()
        # return False here and we bail out — no attendance_queue row is ever
        # created for the duplicate, so nothing is left to drain/post twice.
        checked_in = self.record_checkin(student_id, student_name, date_str, environment,
                                         zoho_record_id='', checkin_time_hhmm=checkin_time)
        if not checked_in:
            logger.info(f"checkin_state dedup blocked duplicate for {student_name} ({date_str})")
            return None, True

        now = datetime.now().isoformat()
        sql = self._q("""
            INSERT INTO attendance_queue
                (student_id, student_name, date_str,
                 status, attempts, created_at, updated_at, next_retry_at,
                 environment, device_session_id, action_field, checkin_time, capture_jpeg,
                 checkin_lat, checkin_lng)
            VALUES (?, ?, ?, 'PENDING', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """)
        if self._is_postgres:
            sql += " RETURNING id"
        with self._db() as conn:
            cur = conn.execute(sql, (
                student_id, student_name, date_str, now, now, now,
                environment, device_session_id, action_field, checkin_time, capture_jpeg,
                checkin_lat, checkin_lng,
            ))
            rec_id = cur.fetchone()["id"] if self._is_postgres else cur.lastrowid

        # Wake the drain thread immediately — don't wait for the 2-second poll interval.
        self._drain_event.set()

        logger.info(f"Queued attendance for {student_name} (queue #{rec_id})")
        return rec_id, False

    def enqueue(self, student_id: str, student_name: str, date_str: str,
                environment: str = "") -> int:
        """Legacy single-step enqueue (no dedup). Use enqueue_if_not_marked for verify flow."""
        now = datetime.now().isoformat()
        sql = self._q("""
            INSERT INTO attendance_queue
                (student_id, student_name, date_str,
                 status, attempts, created_at, updated_at, next_retry_at, environment)
            VALUES (?, ?, ?, 'PENDING', 0, ?, ?, ?, ?)
        """)
        if self._is_postgres:
            sql += " RETURNING id"
        with self._db() as conn:
            cur = conn.execute(sql, (student_id, student_name, date_str, now, now, now, environment))
            rec_id = cur.fetchone()["id"] if self._is_postgres else cur.lastrowid
        with self._lock:
            self._mark_in_memory(student_id, date_str)
        logger.info(f"Queued attendance for {student_name} (queue #{rec_id})")
        return rec_id

    def get_status_summary(self) -> dict:
        since = (datetime.now() - timedelta(days=1)).strftime("%d-%b-%Y")
        stale_cutoff = (datetime.now() - timedelta(minutes=5)).isoformat()
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT status, COUNT(*) as cnt FROM attendance_queue "
                    "WHERE date_str >= ? GROUP BY status"
                ),
                (since,),
            ).fetchall()
            counts = {row["status"]: row["cnt"] for row in rows}

            failed = conn.execute(
                "SELECT id, student_name, date_str, attempts, last_error, created_at "
                "FROM attendance_queue WHERE status='FAILED' "
                "ORDER BY created_at DESC LIMIT 50"
            ).fetchall()

            pending_old = conn.execute(
                self._q(
                    "SELECT id, student_name, date_str, attempts, created_at "
                    "FROM attendance_queue WHERE status='PENDING' "
                    "AND created_at < ? ORDER BY created_at ASC LIMIT 20"
                ),
                (stale_cutoff,),
            ).fetchall()

            # PROCESSING records — any that exist indicate an instance is mid-drain
            # or (if updated_at is old) a claim that was never released after an instance crash.
            processing = conn.execute(
                self._q(
                    "SELECT id, student_name, date_str, attempts, updated_at "
                    "FROM attendance_queue WHERE status='PROCESSING' "
                    "ORDER BY updated_at ASC LIMIT 20"
                )
            ).fetchall()

        return {
            "pending":             counts.get("PENDING",    0),
            "posted":              counts.get("POSTED",     0),
            "failed":              counts.get("FAILED",     0),
            "processing":          counts.get("PROCESSING", 0),
            "failed_records":      [dict(r) for r in failed],
            "stuck_pending":       [dict(r) for r in pending_old],
            "processing_records":  [dict(r) for r in processing],
        }

    def reset_stuck_processing(self) -> int:
        """Force-release PROCESSING records older than 5 min back to PENDING."""
        stale_iso = (datetime.now() - timedelta(minutes=5)).isoformat()
        now = datetime.now().isoformat()
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "UPDATE attendance_queue "
                    "SET status='PENDING', next_retry_at=?, updated_at=? "
                    "WHERE status='PROCESSING' AND updated_at < ?"
                ),
                (now, now, stale_iso),
            )
            return cur.rowcount

    def get_today_attendance(self, date_str: str, device_session_id: str = None) -> list:
        """
        Return today's attendance records that are not FAILED, joined with checkin_state
        for checkout status. device_session_id scopes results to one device when provided.
        """
        base_sql = (
            "SELECT aq.student_name, aq.status, aq.created_at, aq.checkin_time, "
            "       cs.is_checked_out, cs.checkout_at, cs.checkin_at "
            "FROM attendance_queue aq "
            "LEFT JOIN checkin_state cs "
            "  ON cs.student_id = aq.student_id AND cs.date_str = aq.date_str "
            "WHERE aq.date_str=? AND aq.status NOT IN ('FAILED') "
        )
        with self._db() as conn:
            if device_session_id:
                rows = conn.execute(
                    self._q(base_sql + "AND aq.device_session_id=? ORDER BY aq.created_at ASC"),
                    (date_str, device_session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    self._q(base_sql + "ORDER BY aq.created_at ASC"),
                    (date_str,),
                ).fetchall()

        records = []
        for row in rows:
            checkin_ts  = row["checkin_at"]  or ""
            checkout_ts = row["checkout_at"] or ""
            # checkin_time priority:
            #   1. checkin_state.checkin_at (IST ISO — written by drain after Zoho POST)
            #   2. attendance_queue.checkin_time (HH:MM IST — stored at queue time, always correct)
            # Never fall back to created_at which is UTC naive and would show wrong timezone.
            checkin_time_display = (
                (checkin_ts[11:16] if len(checkin_ts) > 11 else "")
                or (row["checkin_time"] or "")
            )
            records.append({
                "name":          row["student_name"],
                "status":        row["status"],
                "checkin_time":  checkin_time_display,
                "checked_out":   bool(row["is_checked_out"]),
                "checkout_time": checkout_ts[11:16] if len(checkout_ts) > 11 else "",
            })
        return records

    def clear_today_attendance(self, student_id: str = None) -> int:
        """
        Delete today's attendance records and clear the in-memory dedup set.
        Pass student_id to clear a single student; omit to clear everyone for today.
        Used for testing only — does NOT affect Zoho Creator (delete there separately).
        """
        today = datetime.now(_IST).strftime("%d-%b-%Y")
        with self._db() as conn:
            if student_id:
                cur = conn.execute(
                    self._q("DELETE FROM attendance_queue WHERE date_str=? AND student_id=?"),
                    (today, student_id),
                )
                conn.execute(
                    self._q("DELETE FROM checkin_state WHERE date_str=? AND student_id=?"),
                    (today, student_id),
                )
            else:
                cur = conn.execute(
                    self._q("DELETE FROM attendance_queue WHERE date_str=?"),
                    (today,),
                )
                conn.execute(
                    self._q("DELETE FROM checkin_state WHERE date_str=?"),
                    (today,),
                )
            count = cur.rowcount
        with self._lock:
            if student_id:
                self._global_marked.get(today, set()).discard(student_id)
            else:
                self._global_marked.pop(today, None)
        logger.info(f"Cleared {count} attendance record(s) for {today}" +
                    (f" (student {student_id})" if student_id else " (all students)"))
        return count

    def clear_trainer_checkin_today(self, trainer_id: str = None) -> int:
        """Delete today's trainer_checkin rows. Pass trainer_id to clear one trainer only."""
        today = datetime.now(_IST).strftime("%d-%b-%Y")
        with self._db() as conn:
            if trainer_id:
                cur = conn.execute(
                    self._q(
                        "DELETE FROM trainer_checkin "
                        "WHERE attendance_date=? AND trainer_id=?"
                    ),
                    (today, trainer_id),
                )
            else:
                cur = conn.execute(
                    self._q("DELETE FROM trainer_checkin WHERE attendance_date=?"),
                    (today,),
                )
        count = cur.rowcount
        logger.info(
            f"Cleared {count} trainer check-in record(s) for {today}"
            + (f" (trainer {trainer_id})" if trainer_id else " (all trainers)")
        )
        return count

    def retry_failed(self) -> int:
        now = datetime.now().isoformat()
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "UPDATE attendance_queue "
                    "SET status='PENDING', attempts=0, last_error=NULL, "
                    "    next_retry_at=?, updated_at=? "
                    "WHERE status='FAILED'"
                ),
                (now, now),
            )
            count = cur.rowcount
        logger.info(f"Reset {count} FAILED records to PENDING.")
        return count

    # ── Embedding cache ───────────────────────────────────────────────────────

    def get_local_embeddings(self, student_id: str) -> list:
        """Return all cached embeddings for a student [{source, embedding, det_score, photo_url}]."""
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT source, embedding, det_score, photo_url FROM face_embeddings "
                    "WHERE student_id=? ORDER BY source"
                ),
                (student_id,),
            ).fetchall()
        return [
            {
                "source":    r["source"],
                "embedding": r["embedding"],
                "det_score": r["det_score"],
                "photo_url": r["photo_url"],
            }
            for r in rows
        ]

    def save_local_embedding(
        self,
        student_id: str,
        embedding_json: str,
        source: str = "enrollment",
        det_score: Optional[float] = None,
        photo_url: Optional[str] = None,
    ) -> None:
        """Upsert a JSON embedding for (student_id, source)."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q("""
                    INSERT INTO face_embeddings (student_id, source, embedding, det_score, photo_url, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(student_id, source) DO UPDATE
                        SET embedding=excluded.embedding,
                            det_score=excluded.det_score,
                            photo_url=excluded.photo_url,
                            updated_at=excluded.updated_at
                """),
                (student_id, source, embedding_json, det_score, photo_url, now),
            )
            # Keep has_embedding flag in sync across all scope rows for this student
            conn.execute(
                self._q("UPDATE student_cache SET has_embedding=TRUE WHERE student_id=?"),
                (student_id,),
            )

    def clear_enrollment_embeddings(self) -> int:
        """Delete ALL enrollment embeddings (used when no scope is known)."""
        with self._db() as conn:
            cur = conn.execute(
                "DELETE FROM face_embeddings WHERE source IN ('enrollment', 'no_photo')"
            )
            count = cur.rowcount
        logger.info(f"Cleared {count} enrollment/no_photo embeddings from local cache.")
        return count

    def clear_enrollment_embeddings_for_scope(self, scope_key: str) -> int:
        """
        Delete enrollment embeddings only for students in the given scope.
        Prevents a refresh of one centre from wiping another centre's embeddings.
        """
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT student_id FROM student_cache WHERE scope_key=?"),
                (scope_key,),
            ).fetchall()
        student_ids = [r["student_id"] for r in rows]
        if not student_ids:
            return 0
        ph = ", ".join([self._ph] * len(student_ids))
        with self._db() as conn:
            cur = conn.execute(
                f"DELETE FROM face_embeddings "
                f"WHERE source IN ('enrollment', 'no_photo') AND student_id IN ({ph})",
                tuple(student_ids),
            )
            count = cur.rowcount
        logger.info(f"Cleared {count} enrollment embeddings for scope '{scope_key}'.")
        return count

    # ── Persistent student cache (Option A: survive restarts) ────────────────────

    def save_students_to_db(self, scope_key: str, students: list) -> None:
        """
        Persist student metadata for a scope key so cold starts can skip Zoho API calls.
        Embeddings are already stored in face_embeddings; this stores id/name/number/meta only.
        """
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(self._q("DELETE FROM student_cache WHERE scope_key=?"), (scope_key,))
            for s in students:
                import json as _json
                _meta = {}
                try: _meta = _json.loads(s.get("meta_json") or "{}")
                except Exception: pass
                _cid = s.get("centre_id") or _meta.get("centre_id") or ""
                # Derive centre_id from scope_key (C:<centre_id>) when not in student data
                if not _cid and scope_key.startswith("C:"):
                    _cid = scope_key.split(":", 1)[1]
                conn.execute(self._q("""
                    INSERT INTO student_cache (student_id, scope_key, name, student_number, has_embedding, batch_id, meta_json, centre_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """), (s["id"], scope_key, s.get("name", ""), s.get("student_number", ""),
                       True, s.get("batch_id", ""), s.get("meta_json", "{}"), _cid, now))
        logger.info(f"Saved {len(students)} students to local DB for scope '{scope_key}'.")

    def _create_checkin_photos_table(self, conn):
        blob_type = "BYTEA" if self._is_postgres else "BLOB"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS checkin_photos (
                student_id  TEXT NOT NULL,
                event       TEXT NOT NULL,
                date_str    TEXT NOT NULL,
                captured_at TEXT NOT NULL,
                jpeg        {blob_type} NOT NULL,
                zoho_id     TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (student_id, event, date_str)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_cp_student "
            "ON checkin_photos(student_id, date_str DESC)"
        )

    def _create_spoof_attempts_table(self, conn):
        blob_type = "BYTEA" if self._is_postgres else "BLOB"
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS spoof_attempts (
                id                {serial} PRIMARY KEY {autoincrement},
                student_id        TEXT,
                student_name      TEXT,
                date_str          TEXT NOT NULL,
                attempted_at      TEXT NOT NULL,
                liveness_score    REAL,
                device_session_id TEXT,
                capture_jpeg      {blob_type}
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_spoof_date "
            "ON spoof_attempts(date_str)"
        )

    def log_spoof_attempt(
        self,
        student_id: str = None,
        student_name: str = None,
        liveness_score: float = None,
        capture_jpeg: bytes = None,
        device_session_id: str = "",
    ) -> None:
        now = datetime.now(_IST)
        date_str     = now.strftime("%Y-%m-%d")
        attempted_at = now.strftime("%Y-%m-%d %H:%M:%S")
        try:
            with self._db() as conn:
                conn.execute(
                    self._q("""
                        INSERT INTO spoof_attempts
                            (student_id, student_name, date_str, attempted_at,
                             liveness_score, device_session_id, capture_jpeg)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """),
                    (student_id, student_name or "Unknown", date_str, attempted_at,
                     liveness_score, device_session_id or "", capture_jpeg),
                )
        except Exception as e:
            logger.warning(f"log_spoof_attempt failed: {e}")

    def has_spoof_today(self, student_id: str) -> bool:
        """Return True if this student already has a logged spoof attempt today."""
        today = datetime.now(_IST).strftime("%Y-%m-%d")
        try:
            with self._db() as conn:
                row = conn.execute(
                    self._q("SELECT 1 FROM spoof_attempts WHERE student_id=? AND date_str=? LIMIT 1"),
                    (student_id, today),
                ).fetchone()
            return row is not None
        except Exception:
            return False

    def get_spoof_attempts_today(self) -> list:
        today = datetime.now(_IST).strftime("%Y-%m-%d")
        try:
            with self._db() as conn:
                rows = conn.execute(
                    self._q(
                        "SELECT id, student_id, student_name, attempted_at, "
                        "liveness_score, device_session_id "
                        "FROM spoof_attempts WHERE date_str = ? ORDER BY attempted_at DESC"
                    ),
                    (today,),
                ).fetchall()
        except Exception:
            return []
        grouped: dict = {}
        for row in rows:
            key = row["student_id"] or "__unknown__"
            if key not in grouped:
                grouped[key] = {
                    "student_id":     row["student_id"],
                    "student_name":   row["student_name"] or "Unknown",
                    "student_number": "",
                    "batch_name":     "",
                    "count":          0,
                    "attempts":       [],
                }
            grouped[key]["count"] += 1
            grouped[key]["attempts"].append({
                "id":                row["id"],
                "attempted_at":      row["attempted_at"],
                "liveness_score":    row["liveness_score"],
                "device_session_id": row["device_session_id"] or "",
            })

        # Enrich with registration number and batch name from student_cache
        known_ids = [v["student_id"] for v in grouped.values() if v["student_id"]]
        if known_ids:
            try:
                ph = ", ".join([self._ph] * len(known_ids))
                with self._db() as conn:
                    meta_rows = conn.execute(
                        self._q(f"""
                            SELECT sc.student_id, sc.student_number, bs.batch_name
                            FROM student_cache sc
                            LEFT JOIN batch_status bs
                                ON bs.batch_id = sc.batch_id
                                AND bs.scope_key = sc.scope_key
                            WHERE sc.student_id IN ({ph})
                        """),
                        tuple(known_ids),
                    ).fetchall()
                meta_map = {}
                for m in meta_rows:
                    sid = m["student_id"]
                    if sid not in meta_map:
                        meta_map[sid] = {
                            "student_number": m["student_number"] or "",
                            "batch_name":     m["batch_name"] or "",
                        }
                for v in grouped.values():
                    if v["student_id"] and v["student_id"] in meta_map:
                        v["student_number"] = meta_map[v["student_id"]]["student_number"]
                        v["batch_name"]     = meta_map[v["student_id"]]["batch_name"]
            except Exception as e:
                logger.warning(f"get_spoof_attempts_today meta enrichment failed: {e}")

        # Enrich with checkin status from checkin_state
        if known_ids:
            try:
                today_dmy = datetime.now(_IST).strftime("%d-%b-%Y")
                ph = ", ".join([self._ph] * len(known_ids))
                with self._db() as conn:
                    cs_rows = conn.execute(
                        self._q(f"""
                            SELECT student_id, checkin_at, is_checked_out, zoho_record_id
                            FROM checkin_state
                            WHERE student_id IN ({ph}) AND date_str = {self._ph}
                        """),
                        tuple(known_ids) + (today_dmy,),
                    ).fetchall()
                cs_map = {}
                for r in cs_rows:
                    cs_map[r["student_id"]] = {
                        "checkin_status":  "checked_out" if r["is_checked_out"] else "checked_in",
                        "zoho_record_id":  r["zoho_record_id"] or "",
                    }
                for v in grouped.values():
                    if v["student_id"] and v["student_id"] in cs_map:
                        v["checkin_status"]  = cs_map[v["student_id"]]["checkin_status"]
                        v["zoho_record_id"]  = cs_map[v["student_id"]]["zoho_record_id"]
                    else:
                        v["checkin_status"]  = "not_marked"
                        v["zoho_record_id"]  = ""
            except Exception as e:
                logger.warning(f"get_spoof_attempts_today checkin enrichment failed: {e}")

        return list(grouped.values())

    def cancel_attendance_locally(self, student_id: str, date_str_dmy: str) -> None:
        """Remove a student's attendance records for today (used when marking absent)."""
        try:
            with self._db() as conn:
                conn.execute(
                    self._q("DELETE FROM attendance_queue WHERE student_id=? AND date_str=?"),
                    (student_id, date_str_dmy),
                )
                conn.execute(
                    self._q("DELETE FROM checkin_state WHERE student_id=? AND date_str=?"),
                    (student_id, date_str_dmy),
                )
            with self._lock:
                self._marked.discard(student_id)
            logger.info(f"Cancelled local attendance for {student_id} on {date_str_dmy}")
        except Exception as e:
            logger.warning(f"cancel_attendance_locally failed for {student_id}: {e}")

    def get_spoof_image(self, attempt_id: int) -> bytes | None:
        try:
            with self._db() as conn:
                row = conn.execute(
                    self._q("SELECT capture_jpeg FROM spoof_attempts WHERE id = ?"),
                    (attempt_id,),
                ).fetchone()
            return bytes(row["capture_jpeg"]) if row and row["capture_jpeg"] else None
        except Exception:
            return None

    def cleanup_old_spoof_attempts(self) -> int:
        today = datetime.now(_IST).strftime("%Y-%m-%d")
        deleted = 0
        try:
            with self._db() as conn:
                cur = conn.execute(
                    self._q("DELETE FROM spoof_attempts WHERE date_str < ?"), (today,)
                )
                deleted += cur.rowcount if hasattr(cur, "rowcount") else 0
                cur2 = conn.execute(
                    self._q("DELETE FROM spoof_blocks WHERE date_str < ?"), (today,)
                )
                deleted += cur2.rowcount if hasattr(cur2, "rowcount") else 0
            if deleted:
                logger.info(f"Cleaned up {deleted} old spoof record(s).")
        except Exception as e:
            logger.warning(f"cleanup_old_spoof_attempts failed: {e}")
        return deleted

    # ── Spoof blocks (progressive strike system) ──────────────────────────────

    def _create_spoof_blocks_table(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS spoof_blocks (
                student_id    TEXT NOT NULL,
                date_str      TEXT NOT NULL,
                spoof_count   INTEGER NOT NULL DEFAULT 0,
                blocked_until TEXT,
                day_blocked   INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (student_id, date_str)
            )
        """)

    def get_spoof_block_status(self, student_id: str, date_str: str) -> dict:
        """
        Returns the current block state for a trainee on a given day.

        Possible returns:
          {"blocked": False, "count": 0}
          {"blocked": True, "day_block": True,  "count": 5}
          {"blocked": True, "day_block": False, "count": 3, "minutes_remaining": 7}
        """
        now = datetime.now(_IST).replace(tzinfo=None)
        try:
            with self._db() as conn:
                row = conn.execute(
                    self._q(
                        "SELECT spoof_count, blocked_until, day_blocked "
                        "FROM spoof_blocks WHERE student_id=? AND date_str=?"
                    ),
                    (student_id, date_str),
                ).fetchone()
        except Exception:
            return {"blocked": False, "count": 0}

        if not row:
            return {"blocked": False, "count": 0}

        if row["day_blocked"]:
            return {"blocked": True, "day_block": True, "count": row["spoof_count"]}

        if row["blocked_until"]:
            try:
                blocked_until_dt = datetime.fromisoformat(row["blocked_until"])
                if now < blocked_until_dt:
                    remaining = max(1, int((blocked_until_dt - now).total_seconds() / 60) + 1)
                    return {
                        "blocked":           True,
                        "day_block":         False,
                        "count":             row["spoof_count"],
                        "minutes_remaining": remaining,
                    }
            except Exception:
                pass

        return {"blocked": False, "count": row["spoof_count"]}

    def record_spoof_and_apply_block(self, student_id: str, date_str: str) -> dict:
        """
        Increment spoof count and apply progressive block.

        Block schedule (3 free attempts before first block):
          count 1-2: no block (safety buffer for real trainees)
          count 3:   10-minute block
          count 4:   30-minute block
          count >= 5: day-blocked (even real face rejected)

        Returns: {"count": int, "day_block": bool, "blocked_until": str|None}
        """
        from datetime import timedelta
        now = datetime.now(_IST).replace(tzinfo=None)

        try:
            with self._db() as conn:
                row = conn.execute(
                    self._q(
                        "SELECT spoof_count, day_blocked FROM spoof_blocks "
                        "WHERE student_id=? AND date_str=?"
                    ),
                    (student_id, date_str),
                ).fetchone()

                old_count   = row["spoof_count"] if row else 0
                day_blocked = bool(row and row["day_blocked"])
                new_count   = old_count + 1

                if day_blocked or new_count >= 5:
                    day_blocked   = True
                    blocked_until = None
                elif new_count == 4:
                    blocked_until = (now + timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
                elif new_count == 3:
                    blocked_until = (now + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
                else:
                    blocked_until = None

                conn.execute(
                    self._q("""
                        INSERT INTO spoof_blocks
                            (student_id, date_str, spoof_count, blocked_until, day_blocked)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(student_id, date_str) DO UPDATE SET
                            spoof_count   = excluded.spoof_count,
                            blocked_until = excluded.blocked_until,
                            day_blocked   = excluded.day_blocked
                    """),
                    (student_id, date_str, new_count, blocked_until, 1 if day_blocked else 0),
                )
        except Exception as e:
            logger.warning(f"record_spoof_and_apply_block failed: {e}")
            return {"count": 1, "day_block": False, "blocked_until": None}

        return {
            "count":         new_count,
            "day_block":     day_blocked,
            "blocked_until": blocked_until,
        }

    def clear_spoof_block(self, student_id: str, date_str: str) -> bool:
        """Admin: remove all spoof blocks and reset count for a trainee today."""
        try:
            with self._db() as conn:
                conn.execute(
                    self._q("DELETE FROM spoof_blocks WHERE student_id=? AND date_str=?"),
                    (student_id, date_str),
                )
            logger.info(f"Spoof block cleared for student {student_id} on {date_str}.")
            return True
        except Exception as e:
            logger.warning(f"clear_spoof_block failed: {e}")
            return False

    def _create_sync_audit_table(self, conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_audit (
                environment TEXT PRIMARY KEY,
                run_at      TEXT NOT NULL,
                total_count INTEGER NOT NULL DEFAULT 0,
                student_ids TEXT    NOT NULL DEFAULT '[]'
            )
        """)

    def save_sync_audit(self, env: str, student_ids) -> None:
        """Upsert the latest gap-fill payload per environment (one row per env)."""
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        ids_json = json.dumps(sorted(str(s) for s in student_ids))
        if self._is_postgres:
            sql = self._q("""
                INSERT INTO sync_audit (environment, run_at, total_count, student_ids)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (environment) DO UPDATE SET
                    run_at      = EXCLUDED.run_at,
                    total_count = EXCLUDED.total_count,
                    student_ids = EXCLUDED.student_ids
            """)
        else:
            sql = self._q("""
                INSERT OR REPLACE INTO sync_audit (environment, run_at, total_count, student_ids)
                VALUES (?, ?, ?, ?)
            """)
        with self._db() as conn:
            conn.execute(sql, (env or '', now, len(student_ids), ids_json))

    def save_checkin_photo(
        self,
        student_id: str,
        event: str,
        jpeg: bytes,
        zoho_id: str = "",
        date_str: str = "",
    ) -> None:
        """Upsert a check-in or checkout JPEG for (student_id, event, date_str). One row per student per event per day."""
        if not jpeg:
            return
        try:
            if date_str:
                for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
                    try:
                        date_key = datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
                        break
                    except ValueError:
                        continue
                else:
                    date_key = date_str[:10]
            else:
                date_key = datetime.now().strftime("%Y-%m-%d")
            now = datetime.now().isoformat()
            if self._is_postgres:
                sql = self._q("""
                    INSERT INTO checkin_photos (student_id, event, date_str, captured_at, jpeg, zoho_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (student_id, event, date_str) DO UPDATE
                        SET captured_at=EXCLUDED.captured_at,
                            jpeg=EXCLUDED.jpeg,
                            zoho_id=EXCLUDED.zoho_id
                """)
            else:
                sql = self._q("""
                    INSERT OR REPLACE INTO checkin_photos (student_id, event, date_str, captured_at, jpeg, zoho_id)
                    VALUES (?, ?, ?, ?, ?, ?)
                """)
            with self._db() as conn:
                conn.execute(sql, (student_id, event, date_key, now, jpeg, zoho_id or ""))
        except Exception as e:
            logger.warning(f"save_checkin_photo failed for {student_id}/{event}: {e}")

    def get_checkin_photos_b64(self, student_id: str, date_str: str = "") -> dict:
        """Return today's check-in and checkout photos as base64 data URIs."""
        import base64 as _b64
        if date_str:
            for fmt in ("%d-%b-%Y", "%Y-%m-%d"):
                try:
                    date_key = datetime.strptime(date_str, fmt).strftime("%Y-%m-%d")
                    break
                except ValueError:
                    continue
            else:
                date_key = date_str[:10]
        else:
            date_key = datetime.now().strftime("%Y-%m-%d")
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT event, jpeg FROM checkin_photos WHERE student_id=? AND date_str=?"),
                (student_id, date_key),
            ).fetchall()
        result: dict = {"checkin": None, "checkout": None, "date": date_key}
        for row in rows:
            if row["jpeg"]:
                result[row["event"]] = "data:image/jpeg;base64," + _b64.b64encode(bytes(row["jpeg"])).decode()
        return result

    def purge_old_checkin_photos(self, days: int = 3) -> int:
        """Delete checkin_photos older than `days` days. Returns count deleted."""
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._db() as conn:
            cur = conn.execute(
                self._q("DELETE FROM checkin_photos WHERE date_str < ?"),
                (cutoff,),
            )
            deleted = cur.rowcount if hasattr(cur, "rowcount") else 0
        if deleted:
            logger.info(f"[PhotoCleanup] Deleted {deleted} checkin_photos older than {days} days.")
        return deleted

    def get_db_stats(self) -> dict:
        """Return student/batch counts for the stats panels."""
        with self._db() as conn:
            stu = conn.execute("""
                SELECT
                    COUNT(DISTINCT CASE WHEN scope_key LIKE 'C:%' THEN student_id END)                              AS prod_total,
                    COUNT(DISTINCT CASE WHEN scope_key LIKE 'C:%' AND has_embedding  THEN student_id END)            AS prod_with_emb,
                    COUNT(DISTINCT CASE WHEN scope_key LIKE 'C:%' AND NOT has_embedding THEN student_id END)         AS prod_no_emb,
                    COUNT(DISTINCT CASE WHEN scope_key NOT LIKE 'C:%' THEN student_id END)                           AS dev_total,
                    COUNT(DISTINCT CASE WHEN scope_key NOT LIKE 'C:%' AND has_embedding THEN student_id END)         AS dev_with_emb,
                    COUNT(DISTINCT CASE WHEN scope_key NOT LIKE 'C:%' AND NOT has_embedding THEN student_id END)     AS dev_no_emb
                FROM student_cache
            """).fetchone()
            bat = conn.execute("""
                SELECT
                    COUNT(DISTINCT batch_id)                                                AS total_batches,
                    COUNT(DISTINCT CASE WHEN status = 'Ongoing'   THEN batch_id END)       AS ongoing_batches,
                    COUNT(DISTINCT CASE WHEN status = 'Completed' THEN batch_id END)       AS completed_batches,
                    COUNT(DISTINCT scope_key)                                               AS total_scopes
                FROM batch_status
            """).fetchone()
            audits = conn.execute(
                "SELECT environment, run_at, total_count FROM sync_audit ORDER BY run_at DESC"
            ).fetchall()
        return {
            "students": dict(stu) if stu else {},
            "batches":  dict(bat) if bat else {},
            "audits":   [dict(a) for a in audits],
        }

    def get_sync_audit_diff(self, env: str = '') -> dict | None:
        """Compare latest gap-fill payload vs student_cache and return the diff."""
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT * FROM sync_audit WHERE environment = ?"),
                (env or '',)
            ).fetchone()
            if not row:
                return None
            zoho_ids = set(json.loads(row['student_ids']))
            if zoho_ids:
                ph = ','.join(['?' for _ in zoho_ids])
                sql = self._q(
                    f"SELECT student_id, MAX(name) AS name, MAX(student_number) AS student_number, "
                    f"MAX(batch_id) AS batch_id, "
                    f"MAX(CASE WHEN has_embedding THEN 1 ELSE 0 END) AS has_embedding "
                    f"FROM student_cache WHERE student_id IN ({ph}) GROUP BY student_id"
                )
                cache_rows = conn.execute(sql, list(zoho_ids)).fetchall()
            else:
                cache_rows = []
        cached_map = {r['student_id']: dict(r) for r in cache_rows}
        cached_ids = set(cached_map.keys())
        missing_ids = sorted(zoho_ids - cached_ids)
        no_emb = sorted(
            [v for v in cached_map.values() if not v['has_embedding']],
            key=lambda x: x.get('name', '')
        )
        return {
            'run_at':           row['run_at'],
            'environment':      row['environment'],
            'zoho_total':       len(zoho_ids),
            'cache_total':      len(cached_ids),
            'missing_count':    len(missing_ids),
            'no_emb_count':     len(no_emb),
            'missing_ids':      missing_ids,
            'no_embedding':     no_emb,
            'with_emb_count':   len(cached_ids) - len(no_emb),
        }

    def get_scope_key_for_batch(self, batch_id: str) -> str:
        """Return the scope_key for a batch from batch_status, or '' if not found."""
        if not batch_id:
            return ""
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT scope_key FROM batch_status WHERE batch_id = ? LIMIT 1"),
                (batch_id,)
            ).fetchone()
        return row["scope_key"] if row else ""

    def get_batch_name(self, batch_id: str) -> str:
        """Return the human-readable batch name from batch_status, or '' if not found."""
        if not batch_id:
            return ""
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT batch_name FROM batch_status WHERE batch_id = ? LIMIT 1"),
                (batch_id,)
            ).fetchone()
        return (row["batch_name"] or "") if row else ""

    def get_all_student_ids(self) -> set:
        """Return the set of all student_ids present anywhere in student_cache."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT student_id FROM student_cache")
            ).fetchall()
        return {r["student_id"] for r in rows}

    def upsert_students_for_batch(self, scope_key: str, batch_id: str, students: list) -> None:
        """
        Add/update students for a single batch without wiping other batches in the scope.
        Used by the batch-started webhook so same-day Ongoing batches are available immediately.
        Embeddings are already stored in face_embeddings by _process_record; this only
        updates student_cache metadata.
        """
        import json as _json
        now = datetime.now().isoformat()
        _scope_cid = scope_key.split(":", 1)[1] if scope_key.startswith("C:") else ""
        with self._db() as conn:
            for s in students:
                meta_json = s.get("meta_json", "{}")
                try:
                    _meta = _json.loads(meta_json or "{}")
                except Exception:
                    _meta = {}
                _cid = s.get("centre_id") or _meta.get("centre_id") or _scope_cid
                if self._is_postgres:
                    conn.execute(self._q("""
                        INSERT INTO student_cache
                            (student_id, scope_key, name, student_number, has_embedding, batch_id, meta_json, centre_id, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(student_id, scope_key) DO UPDATE
                            SET name=excluded.name,
                                student_number=excluded.student_number,
                                has_embedding=excluded.has_embedding,
                                batch_id=excluded.batch_id,
                                meta_json=excluded.meta_json,
                                centre_id=CASE WHEN excluded.centre_id != '' THEN excluded.centre_id ELSE student_cache.centre_id END,
                                updated_at=excluded.updated_at
                    """), (s["id"], scope_key, s.get("name", ""), s.get("student_number", ""),
                           True, batch_id, meta_json, _cid, now))
                else:
                    conn.execute(self._q("""
                        INSERT INTO student_cache
                            (student_id, scope_key, name, student_number, has_embedding, batch_id, meta_json, centre_id, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(student_id, scope_key) DO UPDATE
                            SET name=excluded.name,
                                student_number=excluded.student_number,
                                has_embedding=excluded.has_embedding,
                                batch_id=excluded.batch_id,
                                meta_json=excluded.meta_json,
                                centre_id=CASE WHEN excluded.centre_id != '' THEN excluded.centre_id ELSE student_cache.centre_id END,
                                updated_at=excluded.updated_at
                    """), (s["id"], scope_key, s.get("name", ""), s.get("student_number", ""),
                           True, batch_id, meta_json, _cid, now))
        logger.info(f"Upserted {len(students)} student(s) for batch {batch_id} in scope '{scope_key}'.")

    def save_no_photo_students(self, scope_key: str, students: list) -> None:
        """
        Persist students WITHOUT embeddings so we know they exist in the system
        but haven't uploaded a photo yet. Stored with has_embedding=False.
        No TTL — lives forever until a webhook encodes their photo.
        These rows are excluded from face matching but prevent unnecessary re-fetching.
        """
        if not students:
            return
        import json as _json
        now = datetime.now().isoformat()
        _scope_cid = scope_key.split(":", 1)[1] if scope_key.startswith("C:") else ""
        with self._db() as conn:
            for s in students:
                meta_json = s.get("meta_json", "{}")
                try:
                    _meta = _json.loads(meta_json or "{}")
                except Exception:
                    _meta = {}
                _cid = s.get("centre_id") or _meta.get("centre_id") or _scope_cid
                conn.execute(self._q("""
                    INSERT INTO student_cache (student_id, scope_key, name, student_number, has_embedding, batch_id, meta_json, centre_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(student_id, scope_key) DO NOTHING
                """), (s["id"], scope_key, s.get("name", ""), s.get("student_number", ""),
                       False, s.get("batch_id", ""), meta_json, _cid, now))
        logger.info(f"Stored {len(students)} no-photo students for scope '{scope_key}'.")

    def is_scope_fully_catalogued(self, scope_key: str) -> bool:
        """
        Returns True if we have ever done a full Zoho scan for this scope and saved
        all students (with and without photos). If True, subsequent preloads can skip
        the Zoho API call entirely — the webhook handles updates.
        """
        return self.get_daily_cache(f"catalogued:{scope_key}") is not None

    def mark_scope_catalogued(self, scope_key: str) -> None:
        """Mark that this scope has been fully scanned. No expiry — persists indefinitely."""
        import json as _json
        now = datetime.now().isoformat()
        key = f"catalogued:{scope_key}"
        with self._db() as conn:
            if self._is_postgres:
                conn.execute(self._q("""
                    INSERT INTO daily_cache (cache_key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE
                        SET value_json=excluded.value_json,
                            updated_at=excluded.updated_at
                """), (key, _json.dumps(True), now))
            else:
                conn.execute(self._q("""
                    INSERT OR REPLACE INTO daily_cache (cache_key, value_json, updated_at)
                    VALUES (?, ?, ?)
                """), (key, _json.dumps(True), now))

    def get_ongoing_batch_ids_from_db(self, scope_key: str) -> list:
        """Return batch IDs marked Ongoing in the local batch_status table for a scope."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT batch_id FROM batch_status WHERE scope_key=? AND status='Ongoing'"),
                (scope_key,),
            ).fetchall()
        return [r["batch_id"] for r in rows]

    def bulk_update_student_centre_ids(self, student_centre_map: dict) -> int:
        """
        Update centre_id and batch_id in student_cache.
        Accepts {student_id: {"centre_id": ..., "batch_id": ...}} or legacy
        {student_id: centre_id_string} for backwards compatibility.
        Only overwrites a column when it is currently empty.
        Returns the number of rows updated.
        """
        if not student_centre_map:
            return 0
        import json as _json
        updated = 0
        with self._db() as conn:
            for sid, val in student_centre_map.items():
                if isinstance(val, dict):
                    cid = val.get("centre_id", "")
                    bid = val.get("batch_id", "")
                else:
                    cid = val
                    bid = ""
                if cid:
                    r = conn.execute(
                        self._q("UPDATE student_cache SET centre_id = ? WHERE student_id = ? AND centre_id = ''"),
                        (cid, sid),
                    )
                    updated += r.rowcount
                    # keep meta_json.centre_id in sync
                    scope_rows = conn.execute(
                        self._q("SELECT scope_key, meta_json FROM student_cache WHERE student_id = ?"),
                        (sid,),
                    ).fetchall()
                    for row in scope_rows:
                        try:
                            meta = _json.loads(row["meta_json"] or "{}")
                        except Exception:
                            meta = {}
                        if not meta.get("centre_id"):
                            meta["centre_id"] = cid
                            conn.execute(
                                self._q("UPDATE student_cache SET meta_json = ? WHERE student_id = ? AND scope_key = ?"),
                                (_json.dumps(meta), sid, row["scope_key"]),
                            )
                if bid:
                    conn.execute(
                        self._q("UPDATE student_cache SET batch_id = ? WHERE student_id = ? AND batch_id = ''"),
                        (bid, sid),
                    )
                    # keep meta_json in sync for rows that still lack batch_id in JSON
                    scope_rows = conn.execute(
                        self._q("SELECT scope_key, meta_json FROM student_cache WHERE student_id = ?"),
                        (sid,),
                    ).fetchall()
                    for row in scope_rows:
                        try:
                            meta = _json.loads(row["meta_json"] or "{}")
                        except Exception:
                            meta = {}
                        if not meta.get("batch_id"):
                            meta["batch_id"] = bid
                            conn.execute(
                                self._q("UPDATE student_cache SET meta_json = ? WHERE student_id = ? AND scope_key = ?"),
                                (_json.dumps(meta), sid, row["scope_key"]),
                            )
        return updated

    def load_students_from_db(self, scope_key: str) -> list | None:
        """
        Reconstruct student list from local DB (student_cache + face_embeddings).
        Excludes students whose batch is known to be non-Ongoing (Pending/Completed).
        Students with no batch_id or whose batch isn't in batch_status yet are
        included conservatively (status unknown = don't block them).
        Returns list of dicts with raw_embeddings (JSON strings), or None if empty.
        """
        import json as _json
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT sc.student_id, sc.name, sc.student_number, sc.centre_id, sc.meta_json "
                    "FROM student_cache sc "
                    "LEFT JOIN batch_status bs "
                    "  ON bs.batch_id = sc.batch_id AND bs.scope_key = sc.scope_key "
                    "WHERE sc.scope_key = ? "
                    "  AND (sc.batch_id = '' OR bs.batch_id IS NULL OR bs.status = 'Ongoing')"
                ),
                (scope_key,),
            ).fetchall()
        if not rows:
            return None
        result = []
        for row in rows:
            sid = row["student_id"]
            emb_rows = self.get_local_embeddings(sid)
            valid_embs = [
                e for e in emb_rows
                if e["source"] != "no_photo" and e["embedding"]
            ]
            if not valid_embs:
                continue
            cid = row["centre_id"] or ""
            if not cid:
                try:
                    cid = (_json.loads(row["meta_json"] or "{}") or {}).get("centre_id", "")
                except Exception:
                    cid = ""
            # Last resort: scope_key for a centre scope is always "C:<centre_id>"
            if not cid and scope_key.startswith("C:"):
                cid = scope_key.split(":", 1)[1]
            result.append({
                "id":             sid,
                "name":           row["name"],
                "student_number": row["student_number"],
                "centre_id":      cid,
                "raw_embeddings": valid_embs,
            })
        return result if result else None

    def get_all_scope_keys(self) -> list:
        """Return all scope keys that have students stored in local DB."""
        with self._db() as conn:
            rows = conn.execute("SELECT DISTINCT scope_key FROM student_cache").fetchall()
        return [r["scope_key"] for r in rows]

    def get_ongoing_scope_keys(self) -> list:
        """Return scope keys that have at least one Ongoing or Hold batch.
        Used on startup to skip loading stale completed-batch scopes into memory."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("""
                    SELECT DISTINCT sc.scope_key
                    FROM student_cache sc
                    WHERE EXISTS (
                        SELECT 1 FROM batch_status bs
                        WHERE bs.scope_key = sc.scope_key
                        AND bs.status IN ('Ongoing', 'Hold')
                    )
                """)
            ).fetchall()
        return [r["scope_key"] for r in rows]

    def get_all_batch_status_scopes(self) -> list:
        """Return all distinct scope_keys that have rows in batch_status."""
        with self._db() as conn:
            rows = conn.execute(
                self._q("SELECT DISTINCT scope_key FROM batch_status")
            ).fetchall()
        return [r["scope_key"] for r in rows]

    def delete_daily_cache(self, key: str) -> None:
        """Delete a single daily_cache row by key (used to force a fresh Zoho fetch)."""
        with self._db() as conn:
            conn.execute(self._q("DELETE FROM daily_cache WHERE cache_key=?"), (key,))

    # ── Global settings ───────────────────────────────────────────────────────

    def _create_global_settings_table(self, conn):
        """Persistent key-value store for global app settings with no TTL."""
        conn.execute("""
            CREATE TABLE IF NOT EXISTS global_settings (
                key        TEXT PRIMARY KEY,
                value      TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
        """)

    def get_global_setting(self, key: str, default: str = None) -> str:
        """Return the value for a global setting key, or default if not set."""
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT value FROM global_settings WHERE key=?"),
                (key,)
            ).fetchone()
        return row["value"] if row else default

    def set_global_setting(self, key: str, value: str) -> None:
        """Upsert a global setting key/value pair."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            if self._is_postgres:
                conn.execute(self._q("""
                    INSERT INTO global_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE
                        SET value=excluded.value, updated_at=excluded.updated_at
                """), (key, value, now))
            else:
                conn.execute(self._q("""
                    INSERT OR REPLACE INTO global_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                """), (key, value, now))

    # ── Centre meta (zone IDs for attendance form) ────────────────────────────

    def upsert_centre_meta(
        self,
        centre_id: str,
        zone_id: str,
        zone_name: str,
        centre_name: str = "",
        lat: float = None,
        lng: float = None,
    ) -> None:
        """Persist zone and GPS data for a centre."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            if self._is_postgres:
                conn.execute(self._q("""
                    INSERT INTO centre_meta
                        (centre_id, centre_name, zone_id, zone_name, lat, lng, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(centre_id) DO UPDATE
                        SET centre_name = COALESCE(NULLIF(excluded.centre_name, ''), centre_meta.centre_name),
                            zone_id     = COALESCE(NULLIF(excluded.zone_id,     ''), centre_meta.zone_id),
                            zone_name   = COALESCE(NULLIF(excluded.zone_name,   ''), centre_meta.zone_name),
                            lat         = COALESCE(excluded.lat, centre_meta.lat),
                            lng         = COALESCE(excluded.lng, centre_meta.lng),
                            updated_at  = excluded.updated_at
                """), (centre_id, centre_name, zone_id, zone_name, lat, lng, now))
            else:
                conn.execute(self._q("""
                    INSERT INTO centre_meta
                        (centre_id, centre_name, zone_id, zone_name, lat, lng, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(centre_id) DO UPDATE
                        SET centre_name = COALESCE(NULLIF(excluded.centre_name, ''), centre_meta.centre_name),
                            zone_id     = COALESCE(NULLIF(excluded.zone_id,     ''), centre_meta.zone_id),
                            zone_name   = COALESCE(NULLIF(excluded.zone_name,   ''), centre_meta.zone_name),
                            lat         = COALESCE(excluded.lat, centre_meta.lat),
                            lng         = COALESCE(excluded.lng, centre_meta.lng),
                            updated_at  = excluded.updated_at
                """), (centre_id, centre_name, zone_id, zone_name, lat, lng, now))

    def get_zone_for_centre(self, centre_id: str) -> tuple:
        """Return (zone_id, zone_name) for a centre, or ('', '') if not cached."""
        if not centre_id:
            return ("", "")
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT zone_id, zone_name FROM centre_meta WHERE centre_id=?"),
                (centre_id,)
            ).fetchone()
        if row:
            return (row["zone_id"] or "", row["zone_name"] or "")
        return ("", "")

    def get_coords_for_centre(self, centre_id: str):
        """Return (lat, lng) for a centre, or (None, None) if not stored."""
        if not centre_id:
            return (None, None)
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT lat, lng FROM centre_meta WHERE centre_id=?"),
                (centre_id,)
            ).fetchone()
        if row:
            return (row["lat"], row["lng"])
        return (None, None)

    def get_unsynced_centre_ids(self, centre_ids: list) -> list:
        """Return subset of centre_ids that have no zone_id OR are missing GPS coordinates."""
        if not centre_ids:
            return []
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT centre_id FROM centre_meta "
                    "WHERE zone_id != '' AND lat IS NOT NULL AND lng IS NOT NULL"
                )
            ).fetchall()
        synced = {r["centre_id"] for r in rows}
        return [c for c in centre_ids if c not in synced]

    def get_students_missing_centre_id(self) -> list:
        """Return distinct student_ids where centre_id or batch_id column is empty."""
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT DISTINCT student_id FROM student_cache "
                    "WHERE centre_id = '' OR batch_id = ''"
                )
            ).fetchall()
        return [r["student_id"] for r in rows]

    def get_centres_missing_gps(self) -> list:
        """Return centre_ids in centre_meta where lat or lng is NULL."""
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT centre_id FROM centre_meta "
                    "WHERE lat IS NULL OR lng IS NULL"
                )
            ).fetchall()
        return [r["centre_id"] for r in rows]

    def get_ongoing_centre_ids(self) -> list:
        """
        Return distinct centre IDs from student_cache for all scopes that have
        at least one Ongoing batch. Used to seed centre_meta at startup.
        """
        import json as _json
        centre_ids: set = set()
        with self._db() as conn:
            rows = conn.execute(self._q("""
                SELECT DISTINCT sc.meta_json
                FROM student_cache sc
                WHERE sc.scope_key IN (
                    SELECT DISTINCT scope_key FROM batch_status WHERE status='Ongoing'
                )
            """)).fetchall()
        for row in rows:
            try:
                meta = _json.loads(row["meta_json"] or "{}")
                cid  = meta.get("centre_id", "")
                if cid:
                    centre_ids.add(cid)
            except Exception:
                pass
        return list(centre_ids)

    def get_student_meta(self, student_id: str, scope_key: str) -> dict:
        """Return parsed meta_json dict for a student (centre_id, batch_id)."""
        import json as _json
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT meta_json, batch_id FROM student_cache WHERE student_id=? AND scope_key=?"),
                (student_id, scope_key)
            ).fetchone()
        if not row:
            return {}
        try:
            meta = _json.loads(row["meta_json"] or "{}")
        except Exception:
            meta = {}
        if row["batch_id"] and not meta.get("batch_id"):
            meta["batch_id"] = row["batch_id"]
        return meta

    def get_student_meta_any_scope(self, student_id: str) -> dict:
        """Return parsed meta_json for a student from any scope (used by the drain worker)."""
        import json as _json
        with self._db() as conn:
            row = conn.execute(
                self._q("SELECT meta_json, batch_id FROM student_cache WHERE student_id=? LIMIT 1"),
                (student_id,)
            ).fetchone()
        if not row:
            return {}
        try:
            meta = _json.loads(row["meta_json"] or "{}")
        except Exception:
            meta = {}
        if row["batch_id"] and not meta.get("batch_id"):
            meta["batch_id"] = row["batch_id"]
        return meta

    def upsert_student_in_scope(self, scope_key: str, student: dict) -> None:
        """Add or update a single student row in student_cache for the given scope key."""
        import json as _json
        now = datetime.now().isoformat()
        _scope_cid = scope_key.split(":", 1)[1] if scope_key.startswith("C:") else ""
        try:
            _meta = _json.loads(student.get("meta_json") or "{}")
        except Exception:
            _meta = {}
        _cid = student.get("centre_id") or _meta.get("centre_id") or _scope_cid
        with self._db() as conn:
            conn.execute(self._q("""
                INSERT INTO student_cache (student_id, scope_key, name, student_number, centre_id, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(student_id, scope_key) DO UPDATE
                    SET name=excluded.name,
                        student_number=excluded.student_number,
                        centre_id=CASE WHEN excluded.centre_id != '' THEN excluded.centre_id ELSE student_cache.centre_id END,
                        updated_at=excluded.updated_at
            """), (student["id"], scope_key, student.get("name", ""), student.get("student_number", ""), _cid, now))
        logger.debug(f"Upserted student {student['id']} in scope '{scope_key}'.")

    def update_student_name_everywhere(self, student_id: str, name: str, student_number: str = "") -> int:
        """
        Update name and student_number for a student across ALL scopes in student_cache.
        Called by the webhook after encoding so the new name is persisted even when no
        active in-memory cache exists (0 scope(s) patched path).
        Returns the number of rows updated.
        """
        now = datetime.now().isoformat()
        with self._db() as conn:
            cur = conn.execute(self._q("""
                UPDATE student_cache
                SET name=?, student_number=?, updated_at=?
                WHERE student_id=?
            """), (name, student_number, now, student_id))
            count = cur.rowcount if hasattr(cur, "rowcount") else 0
        if count:
            logger.info(f"Updated name to '{name}' for student {student_id} across {count} scope(s).")
        return count

    def clear_student_scope(self, scope_key: str) -> int:
        """Remove all student metadata for a scope (called on manual refresh)."""
        with self._db() as conn:
            cur = conn.execute(
                self._q("DELETE FROM student_cache WHERE scope_key=?"), (scope_key,)
            )
            count = cur.rowcount
        logger.info(f"Cleared {count} students from local DB for scope '{scope_key}'.")
        return count

    def clear_all_embeddings_for_student(self, student_id: str) -> int:
        """Delete every face_embeddings row for a student (enrollment + no_photo + all verified_N)."""
        with self._db() as conn:
            cur = conn.execute(
                self._q("DELETE FROM face_embeddings WHERE student_id=?"),
                (student_id,),
            )
            count = cur.rowcount
        logger.info(f"Cleared all {count} embedding row(s) for student {student_id}")
        return count

    def clear_verified_embeddings(self, student_id: str) -> int:
        """
        Delete all verified_N live-capture embeddings for a student.
        Called when the enrollment photo changes so stale live captures
        from the previous person don't pollute the new identity.
        """
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "DELETE FROM face_embeddings "
                    "WHERE student_id=? AND source IN ('verified_1','verified_2','verified_3')"
                ),
                (student_id,),
            )
            count = cur.rowcount
        if count:
            logger.info(f"Cleared {count} stale verified embedding(s) for student {student_id} (photo changed)")
        return count

    def add_verified_embedding(self, student_id: str, embedding_json: str) -> None:
        """
        Persist a live-capture embedding for future angle-variant matching.
        Fills verified_1 → verified_2 → verified_3, then overwrites whichever of
        the three has the oldest updated_at — a real rotation, so no single slot
        (verified_1) ends up being the only one that ever changes.
        Called after every successful high-confidence attendance mark (see
        VERIFIED_EMBEDDING_MIN_CONFIDENCE) so the system self-improves.
        """
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT source, updated_at FROM face_embeddings "
                    "WHERE student_id=? AND source IN ('verified_1','verified_2','verified_3')"
                ),
                (student_id,),
            ).fetchall()
        existing = {r["source"]: r["updated_at"] for r in rows}

        # Fill empty slot first
        for i in range(1, 4):
            slot = f"verified_{i}"
            if slot not in existing:
                self.save_local_embedding(student_id, embedding_json, source=slot)
                logger.debug(f"Saved live capture as {slot} for student {student_id}")
                return

        # All 3 full — overwrite the oldest slot so rotation actually rotates
        oldest_slot = min(existing, key=lambda s: existing[s])
        self.save_local_embedding(student_id, embedding_json, source=oldest_slot)
        logger.debug(f"Rotated {oldest_slot} embedding for student {student_id}")

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _mark_in_memory(self, student_id: str, date_str: str):
        """Must be called while holding self._lock."""
        if date_str not in self._global_marked:
            self._global_marked[date_str] = set()
            # Purge keys older than today to prevent unbounded growth
            for old_key in [k for k in self._global_marked if k != date_str]:
                del self._global_marked[old_key]
        self._global_marked[date_str].add(student_id)

    # ── Background drain loop ─────────────────────────────────────────────────

    def ensure_drain_alive(self):
        """Restart the drain thread if it has died. Call this from before_request."""
        if not self._worker.is_alive():
            with self._drain_lock:
                if not self._worker.is_alive():  # double-check under lock
                    logger.warning("Drain thread not alive — restarting in current process")
                    self._worker = threading.Thread(target=self._drain_loop, daemon=True)
                    self._worker.start()

    def _resurrect_failed_auto(self) -> int:
        """Reset FAILED records from the last 24 h back to PENDING for another retry cycle."""
        now_dt = datetime.now()
        now    = now_dt.isoformat()
        cutoff = (now_dt - timedelta(hours=24)).isoformat()
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "UPDATE attendance_queue "
                    "SET status='PENDING', attempts=0, last_error=NULL, "
                    "    next_retry_at=?, updated_at=? "
                    "WHERE status='FAILED' AND updated_at >= ?"
                ),
                (now, now, cutoff),
            )
            count = cur.rowcount if hasattr(cur, "rowcount") else 0
        if count:
            logger.info(f"Auto-resurrected {count} FAILED queue record(s) → PENDING for retry")
            self._drain_event.set()
        return count

    def _drain_loop(self):
        consecutive_errors = 0
        last_resurrect = 0.0
        while True:
            try:
                now_ts = time.time()
                if now_ts - last_resurrect >= FAILED_RESURRECTION_INTERVAL:
                    self._resurrect_failed_auto()
                    last_resurrect = now_ts

                self._drain()
                consecutive_errors = 0
                # Wake immediately when a new item is enqueued; otherwise poll every 2 s
                self._drain_event.wait(timeout=WORKER_POLL_INTERVAL)
                self._drain_event.clear()
            except Exception as e:
                consecutive_errors += 1
                backoff = min(WORKER_POLL_INTERVAL * (2 ** consecutive_errors), 60)
                logger.error(f"Queue drain error (attempt {consecutive_errors}): {e} — retrying in {backoff}s")
                self._drain_event.wait(timeout=backoff)
                self._drain_event.clear()

    def _drain(self):
        now_iso = datetime.now().isoformat()
        stale_iso = (datetime.now() - timedelta(minutes=5)).isoformat()

        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE attendance_queue "
                    "SET status='PENDING', next_retry_at=?, updated_at=? "
                    "WHERE status='PROCESSING' AND updated_at < ?"
                ),
                (now_iso, now_iso, stale_iso),
            )

        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT id, student_id, student_name, date_str, attempts, environment, action_field, checkin_time, capture_jpeg, "
                    "checkin_lat, checkin_lng "
                    "FROM attendance_queue "
                    "WHERE status='PENDING' AND next_retry_at <= ? "
                    "ORDER BY created_at ASC LIMIT 10"
                ),
                (now_iso,),
            ).fetchall()

        for row in rows:
            rec_id = row["id"]
            with self._db() as conn:
                cur = conn.execute(
                    self._q(
                        "UPDATE attendance_queue SET status='PROCESSING', updated_at=? "
                        "WHERE id=? AND status='PENDING'"
                    ),
                    (now_iso, rec_id),
                )
            if cur.rowcount == 0:
                continue

            name         = row["student_name"]
            student_id   = row["student_id"]
            attempts     = row["attempts"]
            environment  = row["environment"]
            action_field  = row["action_field"]  if "action_field"  in row.keys() else ""
            checkin_time  = row["checkin_time"]  if "checkin_time"  in row.keys() else ""
            capture_jpeg  = row["capture_jpeg"]  if "capture_jpeg"  in row.keys() else None
            checkin_lat   = row["checkin_lat"]   if "checkin_lat"   in row.keys() else None
            checkin_lng   = row["checkin_lng"]   if "checkin_lng"   in row.keys() else None
            # Fetch lookup IDs from student_cache for new attendance form
            student_meta = self.get_student_meta_any_scope(student_id)
            if student_meta.get("centre_id"):
                zone_id, _ = self.get_zone_for_centre(student_meta["centre_id"])
                if zone_id:
                    student_meta["zone_id"] = zone_id
            logger.info(
                f"Queue #{rec_id}: posting {name} | "
                f"checkin_time='{checkin_time or 'NOT SET'}' | "
                f"photo={'yes' if capture_jpeg else 'no'} | env='{environment}' | "
                f"has_meta={'yes' if student_meta else 'no'}"
            )
            try:
                result = self._zoho.post_attendance(
                    student_id=student_id,
                    student_name=name,
                    verification_type="face_blink_verified",
                    env=environment,
                    checkin_time=checkin_time,
                    action_field=action_field,
                    meta=student_meta or None,
                    checkin_lat=checkin_lat,
                    checkin_lng=checkin_lng,
                )
                if result.get("success"):
                    self._set_posted(rec_id)
                    zoho_id = result.get("data", {}).get("data", {}).get("ID", "")
                    if not zoho_id:
                        logger.error(
                            f"Queue #{rec_id}: Zoho response missing ID for {name} on "
                            f"{row['date_str']}. Check-in recorded without Zoho ID. "
                            f"Photo will NOT be uploaded."
                        )
                    # Write checkin_state with the correct zoho_id — idempotent, so safe
                    # if SDK path already wrote it (UNIQUE constraint will just return False).
                    wrote = self.record_checkin(student_id, name, row["date_str"], environment, zoho_id,
                                               checkin_time_hhmm=checkin_time)
                    if wrote:
                        logger.info(
                            f"Queue #{rec_id}: checkin_state written for {name} "
                            f"zoho_id='{zoho_id}' photo={'yes' if capture_jpeg else 'no'}"
                        )
                    else:
                        # Provisional entry was written at enqueue time — update its zoho_record_id
                        self.update_zoho_record_id(student_id, row["date_str"], zoho_id)
                        logger.info(
                            f"Queue #{rec_id}: checkin_state zoho_id updated to '{zoho_id}' for {name}"
                        )
                    if zoho_id and capture_jpeg and ENABLE_LIVE_PHOTO_PATCH:
                        import threading as _threading
                        _threading.Thread(
                            target=self._zoho._upload_capture_photo,
                            args=(zoho_id, capture_jpeg, name, environment),
                            daemon=True,
                        ).start()
                    if capture_jpeg:
                        self.save_checkin_photo(
                            student_id, "checkin", bytes(capture_jpeg),
                            zoho_id or "", row["date_str"],
                        )
                    logger.info(f"Queue: synced {name} → Zoho (#{rec_id}) zoho_id='{zoho_id}'")
                else:
                    # POST failed — but Zoho may have already created a record
                    # (e.g. a prior retry that timed out before we got the response).
                    # Find it so we can write checkin_state and upload the photo.
                    existing_id = self._zoho.find_attendance_record(
                        student_id, row["date_str"], environment
                    ) or ""
                    if existing_id:
                        logger.warning(
                            f"Queue #{rec_id}: POST failed for {name} but existing Zoho record "
                            f"'{existing_id}' found — writing checkin_state and uploading photo"
                        )
                        self._set_posted(rec_id)
                        self.record_checkin(student_id, name, row["date_str"], environment, existing_id,
                                            checkin_time_hhmm=checkin_time)
                        if capture_jpeg and ENABLE_LIVE_PHOTO_PATCH:
                            import threading as _threading
                            _threading.Thread(
                                target=self._zoho._upload_capture_photo,
                                args=(existing_id, capture_jpeg, name, environment),
                                daemon=True,
                            ).start()
                    else:
                        self._handle_failure(rec_id, attempts, result.get("error", "Zoho returned failure"))
            except Exception as e:
                logger.error(f"Queue #{rec_id}: drain exception for {name}: {e}")
                # If post_attendance already created a Zoho record before the exception,
                # find it and write checkin_state so the student can still check out.
                try:
                    existing_id = self._zoho.find_attendance_record(
                        student_id, row["date_str"], environment
                    ) or ""
                    if existing_id:
                        logger.warning(
                            f"Queue #{rec_id}: exception mid-drain but found Zoho record "
                            f"'{existing_id}' for {name} — writing checkin_state and completing"
                        )
                        self._set_posted(rec_id)
                        self.record_checkin(
                            student_id, name, row["date_str"], environment, existing_id,
                            checkin_time_hhmm=checkin_time,
                        )
                        if capture_jpeg and ENABLE_LIVE_PHOTO_PATCH:
                            import threading as _threading
                            _threading.Thread(
                                target=self._zoho._upload_capture_photo,
                                args=(existing_id, capture_jpeg, name, environment),
                                daemon=True,
                            ).start()
                        continue  # recovery succeeded — skip _handle_failure, process next row
                except Exception as recovery_err:
                    logger.error(f"Queue #{rec_id}: exception recovery also failed: {recovery_err}")
                self._handle_failure(rec_id, attempts, str(e))

    def _set_posted(self, rec_id: int):
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE attendance_queue SET status='POSTED', updated_at=? "
                    "WHERE id=? AND status='PROCESSING'"
                ),
                (now, rec_id),
            )

    def _handle_failure(self, rec_id: int, attempts: int, error: str):
        now = datetime.now().isoformat()
        new_attempts = attempts + 1
        if new_attempts >= MAX_ATTEMPTS:
            with self._db() as conn:
                conn.execute(
                    self._q(
                        "UPDATE attendance_queue "
                        "SET status='FAILED', attempts=?, last_error=?, updated_at=? "
                        "WHERE id=? AND status='PROCESSING'"
                    ),
                    (new_attempts, error[:500], now, rec_id),
                )
            logger.error(f"Queue: #{rec_id} permanently FAILED after {MAX_ATTEMPTS} attempts: {error[:150]}")
        else:
            delay = 5 * (3 ** attempts)
            next_retry = (datetime.now() + timedelta(seconds=delay)).isoformat()
            with self._db() as conn:
                conn.execute(
                    self._q(
                        "UPDATE attendance_queue "
                        "SET status='PENDING', attempts=?, last_error=?, "
                        "    updated_at=?, next_retry_at=? "
                        "WHERE id=? AND status='PROCESSING'"
                    ),
                    (new_attempts, error[:500], now, next_retry, rec_id),
                )
            logger.warning(
                f"Queue: #{rec_id} attempt {new_attempts}/{MAX_ATTEMPTS}, "
                f"retry in {delay}s — {error[:100]}"
            )

    # ══════════════════════════════════════════════════════════════════════════
    # F3 — Trainer cache + trainer check-in
    # ══════════════════════════════════════════════════════════════════════════

    def _create_trainer_cache_table(self, conn):
        blob_type = "BYTEA" if self._is_postgres else "BLOB"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS trainer_cache (
                trainer_id    TEXT NOT NULL,
                batch_id      TEXT NOT NULL,
                scope_key     TEXT NOT NULL DEFAULT '',
                name          TEXT NOT NULL DEFAULT '',
                role          TEXT NOT NULL DEFAULT 'trainer',
                centre_id     TEXT NOT NULL DEFAULT '',
                embedding     {blob_type},
                has_embedding INTEGER NOT NULL DEFAULT 0,
                updated_at    TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (trainer_id, batch_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tc_scope "
            "ON trainer_cache(scope_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tc_trainer "
            "ON trainer_cache(trainer_id)"
        )

    def _create_trainer_checkin_table(self, conn):
        serial = "BIGSERIAL" if self._is_postgres else "INTEGER"
        autoincrement = "" if self._is_postgres else "AUTOINCREMENT"
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS trainer_checkin (
                id              {serial} PRIMARY KEY {autoincrement},
                trainer_id      TEXT NOT NULL,
                batch_id        TEXT NOT NULL,
                scope_key       TEXT NOT NULL DEFAULT '',
                attendance_date TEXT NOT NULL,
                checkin_time    TEXT,
                checkout_time   TEXT,
                checkin_lat     REAL,
                checkin_lng     REAL,
                checkout_lat    REAL,
                checkout_lng    REAL,
                checkin_dist_m  REAL,
                checkout_dist_m REAL,
                zoho_record_id  TEXT,
                status          TEXT NOT NULL DEFAULT 'PENDING',
                updated_at      TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tci_unique "
            "ON trainer_checkin(trainer_id, batch_id, attendance_date)"
        )

    def upsert_trainer_in_cache(
        self,
        trainer_id: str,
        batch_id: str,
        scope_key: str,
        name: str,
        role: str,
        centre_id: str,
        embedding=None,
    ) -> None:
        """Insert or update a trainer-batch row. Preserves existing embedding if none provided."""
        import numpy as np
        now = datetime.now().isoformat()
        emb_bytes = None
        if embedding is not None:
            arr = np.asarray(embedding, dtype=np.float32)
            emb_bytes = arr.tobytes()
        with self._db() as conn:
            if emb_bytes is not None:
                conn.execute(self._q("""
                    INSERT INTO trainer_cache
                        (trainer_id, batch_id, scope_key, name, role, centre_id,
                         embedding, has_embedding, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(trainer_id, batch_id) DO UPDATE
                        SET scope_key=excluded.scope_key,
                            name=CASE WHEN excluded.name != '' THEN excluded.name ELSE trainer_cache.name END,
                            role=excluded.role,
                            centre_id=excluded.centre_id,
                            embedding=excluded.embedding,
                            has_embedding=1,
                            updated_at=excluded.updated_at
                """), (trainer_id, batch_id, scope_key, name, role, centre_id, emb_bytes, now))
            else:
                conn.execute(self._q("""
                    INSERT INTO trainer_cache
                        (trainer_id, batch_id, scope_key, name, role, centre_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(trainer_id, batch_id) DO UPDATE
                        SET scope_key=excluded.scope_key,
                            name=CASE WHEN excluded.name != '' THEN excluded.name ELSE trainer_cache.name END,
                            role=excluded.role,
                            centre_id=excluded.centre_id,
                            updated_at=excluded.updated_at
                """), (trainer_id, batch_id, scope_key, name, role, centre_id, now))

    def save_trainer_embedding(self, trainer_id: str, embedding) -> None:
        """Save/update embedding for all rows of this trainer_id across all batches."""
        import numpy as np
        arr = np.asarray(embedding, dtype=np.float32)
        emb_bytes = arr.tobytes()
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE trainer_cache SET embedding=?, has_embedding=1, updated_at=? "
                    "WHERE trainer_id=?"
                ),
                (emb_bytes, now, trainer_id),
            )

    def load_trainers_from_db(self, scope_key: str) -> list:
        """
        Return one entry per trainer_id for face matching.
        Returns list of dicts: {trainer_id, name, centre_id, embedding (bytes)}.
        Deduplicates by trainer_id keeping the most-recently-updated row.
        """
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT trainer_id, name, centre_id, embedding "
                    "FROM trainer_cache "
                    "WHERE scope_key=? AND has_embedding=1 AND embedding IS NOT NULL "
                    "ORDER BY updated_at DESC"
                ),
                (scope_key,),
            ).fetchall()
        seen = set()
        result = []
        for r in rows:
            tid = r["trainer_id"]
            if tid not in seen:
                seen.add(tid)
                result.append({
                    "trainer_id": tid,
                    "name":       r["name"],
                    "centre_id":  r["centre_id"],
                    "embedding":  bytes(r["embedding"]),
                })
        return result

    def get_trainer_batches(self, trainer_id: str, scope_key: str) -> list:
        """Return all batch rows for a trainer in this scope."""
        with self._db() as conn:
            rows = conn.execute(
                self._q(
                    "SELECT batch_id, name, role, centre_id "
                    "FROM trainer_cache WHERE trainer_id=? AND scope_key=?"
                ),
                (trainer_id, scope_key),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_trainer_info(self, trainer_id: str) -> dict | None:
        """Return one trainer_cache row for this trainer_id regardless of scope, or None."""
        with self._db() as conn:
            row = conn.execute(
                self._q(
                    "SELECT name, centre_id FROM trainer_cache WHERE trainer_id=? LIMIT 1"
                ),
                (trainer_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_trainers_missing_embedding(self, scope_key: str = None) -> list:
        """Return trainer_ids (distinct) missing a usable embedding for a scope (or globally).

        A row is considered missing when has_embedding=0 OR the embedding blob is NULL
        (guards against the flag being set without an actual blob ever being written).
        """
        with self._db() as conn:
            if scope_key:
                rows = conn.execute(
                    self._q(
                        "SELECT DISTINCT trainer_id FROM trainer_cache "
                        "WHERE scope_key=? AND (has_embedding=0 OR embedding IS NULL)"
                    ),
                    (scope_key,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT trainer_id FROM trainer_cache "
                    "WHERE has_embedding=0 OR embedding IS NULL"
                ).fetchall()
        return [r["trainer_id"] for r in rows]

    def get_active_trainer_checkin(self, trainer_id: str, date_str: str) -> dict | None:
        """Return the trainer's checked-in-but-not-yet-checked-out row for today, or None.
        Used to detect an active session before showing a new batch picker."""
        with self._db() as conn:
            row = conn.execute(
                self._q(
                    "SELECT * FROM trainer_checkin "
                    "WHERE trainer_id=? AND attendance_date=? "
                    "AND (checkout_time IS NULL OR checkout_time='') "
                    "ORDER BY checkin_time DESC LIMIT 1"
                ),
                (trainer_id, date_str),
            ).fetchone()
        return dict(row) if row else None

    def get_main_trainer_checkin_today(self, batch_id: str, date_str: str) -> dict | None:
        """Return today's check-in row for the main trainer of a batch, or None.
        Used to show an informational warning to co-trainers."""
        with self._db() as conn:
            row = conn.execute(
                self._q(
                    "SELECT tc.trainer_id, tc.checkin_time, trc.name "
                    "FROM trainer_checkin tc "
                    "LEFT JOIN trainer_cache trc "
                    "  ON trc.trainer_id=tc.trainer_id AND trc.batch_id=tc.batch_id "
                    "WHERE tc.batch_id=? AND tc.attendance_date=? "
                    "AND trc.role='trainer' "
                    "AND (tc.checkout_time IS NULL OR tc.checkout_time='') "
                    "LIMIT 1"
                ),
                (batch_id, date_str),
            ).fetchone()
        return dict(row) if row else None

    def get_trainer_checkin_today(self, trainer_id: str, batch_id: str, date_str: str) -> dict | None:
        """Return existing check-in row for this trainer+batch on date_str, or None."""
        with self._db() as conn:
            row = conn.execute(
                self._q(
                    "SELECT * FROM trainer_checkin "
                    "WHERE trainer_id=? AND batch_id=? AND attendance_date=? "
                    "LIMIT 1"
                ),
                (trainer_id, batch_id, date_str),
            ).fetchone()
        return dict(row) if row else None

    def save_trainer_checkin(
        self,
        trainer_id: str,
        batch_id: str,
        scope_key: str,
        attendance_date: str,
        checkin_time: str,
        checkin_lat: float = None,
        checkin_lng: float = None,
        checkin_dist_m: float = None,
    ) -> None:
        """Insert a new trainer check-in; silently ignores if already exists."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            if self._is_postgres:
                conn.execute(self._q("""
                    INSERT INTO trainer_checkin
                        (trainer_id, batch_id, scope_key, attendance_date,
                         checkin_time, checkin_lat, checkin_lng, checkin_dist_m,
                         status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                    ON CONFLICT(trainer_id, batch_id, attendance_date) DO NOTHING
                """), (trainer_id, batch_id, scope_key, attendance_date,
                       checkin_time, checkin_lat, checkin_lng, checkin_dist_m, now))
            else:
                conn.execute(self._q("""
                    INSERT OR IGNORE INTO trainer_checkin
                        (trainer_id, batch_id, scope_key, attendance_date,
                         checkin_time, checkin_lat, checkin_lng, checkin_dist_m,
                         status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """), (trainer_id, batch_id, scope_key, attendance_date,
                       checkin_time, checkin_lat, checkin_lng, checkin_dist_m, now))

    def save_trainer_checkout(
        self,
        trainer_id: str,
        batch_id: str,
        attendance_date: str,
        checkout_time: str,
        checkout_lat: float = None,
        checkout_lng: float = None,
        checkout_dist_m: float = None,
    ) -> None:
        """Update checkout fields for an existing trainer check-in row."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE trainer_checkin "
                    "SET checkout_time=?, checkout_lat=?, checkout_lng=?, "
                    "    checkout_dist_m=?, updated_at=? "
                    "WHERE trainer_id=? AND batch_id=? AND attendance_date=?"
                ),
                (checkout_time, checkout_lat, checkout_lng, checkout_dist_m, now,
                 trainer_id, batch_id, attendance_date),
            )

    def save_trainer_zoho_record_id(
        self,
        trainer_id: str,
        batch_id: str,
        attendance_date: str,
        zoho_record_id: str,
        status: str = "POSTED",
    ) -> None:
        """Update zoho_record_id after a successful Zoho POST."""
        now = datetime.now().isoformat()
        with self._db() as conn:
            conn.execute(
                self._q(
                    "UPDATE trainer_checkin "
                    "SET zoho_record_id=?, status=?, updated_at=? "
                    "WHERE trainer_id=? AND batch_id=? AND attendance_date=?"
                ),
                (zoho_record_id, status, now, trainer_id, batch_id, attendance_date),
            )

    def remove_trainers_by_batch(self, batch_id: str, scope_key: str) -> int:
        """Delete trainer_cache rows for a completed batch. Returns count deleted."""
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    "DELETE FROM trainer_cache WHERE batch_id=? AND scope_key=?"
                ),
                (batch_id, scope_key),
            )
        return cur.rowcount if hasattr(cur, "rowcount") else 0

    def remove_stale_trainers_for_batch(
        self, batch_id: str, scope_key: str, keep_trainer_ids: list
    ) -> int:
        """
        Delete trainer_cache rows for this batch_id whose trainer_id is NOT in
        keep_trainer_ids. scope_key is intentionally NOT used as a filter: the
        same batch may have been written under different scope_key variants (bare
        vs env-prefixed) by different code paths, and the incoming webhook list is
        always authoritative for the whole batch regardless of scope_key.
        Returns the count of rows deleted.
        """
        if not keep_trainer_ids:
            return 0
        placeholders = ",".join(["?" for _ in keep_trainer_ids])
        with self._db() as conn:
            cur = conn.execute(
                self._q(
                    f"DELETE FROM trainer_cache "
                    f"WHERE batch_id=? "
                    f"AND trainer_id NOT IN ({placeholders})"
                ),
                [batch_id] + list(keep_trainer_ids),
            )
        return cur.rowcount if hasattr(cur, "rowcount") else 0

    def get_all_trainer_scopes(self) -> list:
        """Return distinct scope_keys present in trainer_cache."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT scope_key FROM trainer_cache WHERE scope_key != ''"
            ).fetchall()
        return [r["scope_key"] for r in rows]

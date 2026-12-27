"""Database abstraction supporting SQLite (local/tests) and PostgreSQL (production via DATABASE_URL) with versioned migrations."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
import os, re, sqlite3, sys, threading

IST = ZoneInfo('Asia/Kolkata')

def now_ist_iso() -> str:
    return datetime.now(IST).isoformat(timespec='seconds')

DATABASE_URL = os.getenv('DATABASE_URL', '').strip()
IS_POSTGRES = DATABASE_URL.startswith(('postgres://', 'postgresql://'))

_default_db = '/tmp/twiggy.db' if os.getenv('VERCEL') else 'twiggy.db'
dbpath = os.getenv('DB') or _default_db
if not IS_POSTGRES:
    _db_parent = Path(dbpath).parent
    if dbpath != ':memory:' and str(_db_parent) not in ('', '.'):
        _db_parent.mkdir(parents=True, exist_ok=True)

_BLOB_TOKEN = os.getenv('BLOB_READ_WRITE_TOKEN', '')
_use_blob = (not IS_POSTGRES) and bool(_BLOB_TOKEN) and dbpath != ':memory:'
_BLOB_KEY = 'state/twiggy.db'
_BLOB_STORE_ID = (
    _BLOB_TOKEN.split('_')[3].lower()
    if _BLOB_TOKEN.startswith('vercel_blob_rw_') and len(_BLOB_TOKEN.split('_')) >= 5
    else ''
)
if _use_blob:
    import httpx as _httpx
    from vercel.blob import sync as _vblob, BlobNotFoundError as _BlobNotFound

if IS_POSTGRES:
    try:
        import psycopg as _psycopg
    except ImportError as exc:
        raise RuntimeError(
            "DATABASE_URL points to PostgreSQL but 'psycopg' is not installed. "
            "Install 'psycopg[binary]' to enable PostgreSQL persistence."
        ) from exc

_blob_synced = ContextVar('_blob_synced', default=False)
_sync_lock = threading.RLock()

def sync_start():
    _blob_synced.set(False)

def _blob_pull(force=False):
    if not _use_blob or (not force and _blob_synced.get()):
        return True
    found = False
    try:
        if _BLOB_STORE_ID:
            url = f'https://{_BLOB_STORE_ID}.private.blob.vercel-storage.com/{_BLOB_KEY}?cache=0'
            r = _httpx.get(
                url,
                headers={'Authorization': f'Bearer {_BLOB_TOKEN}', 'Cache-Control': 'no-cache, no-store'},
                timeout=15,
            )
            if r.status_code == 200:
                body = r.content
                found = True
            elif r.status_code == 404:
                body = None
            else:
                r.raise_for_status()
        else:
            res = _vblob.get_blob(_BLOB_KEY, access='private')
            body = res.body
            found = True
        if found and body:
            tmp = f'{dbpath}.tmp.{os.getpid()}.{threading.get_ident()}'
            Path(tmp).write_bytes(body)
            os.replace(tmp, dbpath)
    except _BlobNotFound:
        found = False
    except Exception as exc:
        print(f'[db] blob pull warning: {exc}', file=sys.stderr, flush=True)
    _blob_synced.set(True)
    return found

def _blob_push():
    if not _use_blob:
        return
    try:
        data = Path(dbpath).read_bytes()
        _vblob.put_blob(
            _BLOB_KEY,
            data,
            access='private',
            add_random_suffix=False,
            allow_overwrite=True,
            cache_control_max_age=0,
        )
    except Exception as exc:
        print(f'[db] blob push warning: {exc}', file=sys.stderr, flush=True)


class IntegrityConflict(Exception):
    """Unified unique/foreign-key constraint violation across SQLite and PostgreSQL."""


def _translate_sql(sql: str) -> str:
    """Convert SQLite-style '?' placeholders to PostgreSQL '%s'."""
    return sql.replace('?', '%s')


class _PGCursorProxy:
    def __init__(self, cur, lastrowid=None):
        self._cur = cur
        self.lastrowid = lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    @property
    def rowcount(self):
        return self._cur.rowcount


class DBConnection:
    """Thin uniform wrapper over sqlite3.Connection and psycopg.Connection."""
    def __init__(self, raw, is_postgres: bool):
        self._raw = raw
        self.is_postgres = is_postgres

    def execute(self, sql: str, params=()):
        if not self.is_postgres:
            try:
                return self._raw.execute(sql, params)
            except sqlite3.IntegrityError as exc:
                raise IntegrityConflict(str(exc)) from exc
        pg_sql = _translate_sql(sql)
        cur = self._raw.cursor()
        try:
            cur.execute(pg_sql, params)
            return _PGCursorProxy(cur)
        except Exception as exc:
            if exc.__class__.__name__ in ('UniqueViolation', 'IntegrityError', 'ForeignKeyViolation'):
                raise IntegrityConflict(str(exc)) from exc
            raise

    def insert_returning_id(self, sql: str, params=()) -> int:
        """Execute an INSERT statement and return the generated integer primary key."""
        if not self.is_postgres:
            cur = self.execute(sql, params)
            return cur.lastrowid
        pg_sql = _translate_sql(sql).rstrip().rstrip(';') + ' RETURNING id'
        cur = self.execute(pg_sql, params)
        row = cur.fetchone()
        return int(row[0])

    def upsert(self, table: str, cols: list[str], conflict_col: str, values: tuple):
        placeholders = ','.join(['?'] * len(cols))
        col_list = ','.join(cols)
        updates = ','.join(f'{c}=EXCLUDED.{c}' for c in cols if c != conflict_col)
        sql = f'INSERT INTO {table}({col_list}) VALUES({placeholders}) ON CONFLICT({conflict_col}) DO UPDATE SET {updates}'
        self.execute(sql, values)


# Ordered idempotent migrations for both SQLite and PostgreSQL
def _sqlite_has_column(conn: DBConnection, table: str, column: str) -> bool:
    rows = conn.execute(f'PRAGMA table_info({table})').fetchall()
    return any(r[1] == column for r in rows)

def _pg_has_column(conn: DBConnection, table: str, column: str) -> bool:
    row = conn.execute(
        'SELECT 1 FROM information_schema.columns WHERE table_name=? AND column_name=?',
        (table, column),
    ).fetchone()
    return row is not None

def _has_column(conn: DBConnection, table: str, column: str) -> bool:
    return _pg_has_column(conn, table, column) if conn.is_postgres else _sqlite_has_column(conn, table, column)


def _migration_001_initial(conn: DBConnection):
    pk = 'SERIAL PRIMARY KEY' if conn.is_postgres else 'INTEGER PRIMARY KEY'
    stmts = [
        f"""CREATE TABLE IF NOT EXISTS users(
            id {pk},
            email TEXT UNIQUE,
            pw TEXT,
            profile TEXT NOT NULL,
            cart TEXT DEFAULT '{{}}',
            confirmation TEXT,
            expiry INTEGER,
            stage INTEGER DEFAULT 0
        )""",
        """CREATE TABLE IF NOT EXISTS limits(
            uid INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            policy TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS sessions(
            token TEXT PRIMARY KEY,
            uid INTEGER REFERENCES users(id) ON DELETE CASCADE,
            expiry INTEGER
        )""",
        """CREATE TABLE IF NOT EXISTS orders(
            id TEXT PRIMARY KEY,
            uid INTEGER REFERENCES users(id) ON DELETE CASCADE,
            snapshot TEXT,
            created DOUBLE PRECISION,
            cancelled INTEGER DEFAULT 0
        )""",
        """CREATE INDEX IF NOT EXISTS history ON orders(uid, created)""",
        """CREATE TABLE IF NOT EXISTS groups(
            id TEXT PRIMARY KEY,
            host_uid INTEGER REFERENCES users(id) ON DELETE CASCADE,
            city TEXT NOT NULL,
            restaurant_id TEXT DEFAULT '',
            items TEXT DEFAULT '[]',
            created DOUBLE PRECISION
        )""",
        """CREATE TABLE IF NOT EXISTS chat_history(
            uid INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            messages TEXT DEFAULT '[]'
        )""",
    ]
    for s in stmts:
        conn.execute(s)


def _migration_002_account_and_session_types(conn: DBConnection):
    if not _has_column(conn, 'users', 'account_type'):
        conn.execute("ALTER TABLE users ADD COLUMN account_type TEXT DEFAULT 'user'")
    if not _has_column(conn, 'users', 'confirmation_cart_hash'):
        conn.execute("ALTER TABLE users ADD COLUMN confirmation_cart_hash TEXT")
    if not _has_column(conn, 'sessions', 'session_type'):
        conn.execute("ALTER TABLE sessions ADD COLUMN session_type TEXT DEFAULT 'user'")


def _migration_003_conversations_and_messages(conn: DBConnection):
    pk = 'SERIAL PRIMARY KEY' if conn.is_postgres else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    conn.execute("""CREATE TABLE IF NOT EXISTS conversations(
        id TEXT PRIMARY KEY,
        uid INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT 'New chat',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_conversations_uid_updated ON conversations(uid, updated_at)")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS messages(
        id {pk},
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        uid INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        tools_json TEXT DEFAULT '[]',
        client_msg_id TEXT,
        created_at TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv_id ON messages(conversation_id, id)")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_idemp ON messages(conversation_id, client_msg_id) WHERE client_msg_id IS NOT NULL"
    )


def _migration_004_cart_migrations(conn: DBConnection):
    conn.execute("""CREATE TABLE IF NOT EXISTS cart_migrations(
        uid INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        idempotency_key TEXT NOT NULL,
        result_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (uid, idempotency_key)
    )""")


MIGRATIONS = [
    (1, '001_initial', _migration_001_initial),
    (2, '002_account_and_session_types', _migration_002_account_and_session_types),
    (3, '003_conversations_and_messages', _migration_003_conversations_and_messages),
    (4, '004_cart_migrations', _migration_004_cart_migrations),
]


def run_migrations(conn: DBConnection) -> bool:
    conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations(
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at TEXT NOT NULL
    )""")
    applied = {r[0] for r in conn.execute('SELECT version FROM schema_migrations').fetchall()}
    changed = False
    for version, name, fn in MIGRATIONS:
        if version not in applied:
            fn(conn)
            conn.execute(
                'INSERT INTO schema_migrations(version, name, applied_at) VALUES(?, ?, ?)',
                (version, name, now_ist_iso()),
            )
            changed = True
    return changed


@contextmanager
def db(write: bool = False):
    if IS_POSTGRES:
        raw = _psycopg.connect(DATABASE_URL, autocommit=False)
        try:
            conn = DBConnection(raw, is_postgres=True)
            yield conn
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()
        return

    with _sync_lock:
        pulled = False
        if _use_blob:
            was_synced = _blob_synced.get()
            _blob_pull()
            pulled = not was_synced
        raw = sqlite3.connect(dbpath, timeout=10)
        try:
            raw.execute('PRAGMA foreign_keys=ON')
            if _use_blob:
                raw.execute('PRAGMA journal_mode=DELETE')
            raw.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            conn = DBConnection(raw, is_postgres=False)
            if pulled and write:
                run_migrations(conn)
            yield conn
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()
        if write and _use_blob:
            _blob_push()


def init_db():
    if IS_POSTGRES:
        with db(True) as conn:
            run_migrations(conn)
        return
    existed = _blob_pull(force=True) if _use_blob else False
    migrated = False
    raw = sqlite3.connect(dbpath, timeout=10)
    try:
        raw.execute('PRAGMA foreign_keys=ON')
        raw.execute('PRAGMA journal_mode=DELETE' if _use_blob else 'PRAGMA journal_mode=WAL')
        conn = DBConnection(raw, is_postgres=False)
        migrated = run_migrations(conn)
        raw.commit()
    except sqlite3.OperationalError:
        pass
    finally:
        raw.close()
    if _use_blob and (not existed or migrated):
        _blob_push()


def get_storage_backend() -> str:
    if IS_POSTGRES:
        return 'postgresql'
    if _use_blob:
        return 'sqlite+vercel-blob'
    return 'sqlite'

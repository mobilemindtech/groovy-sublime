"""SQLite-backed symbol index used by autocomplete and goto-definition.

Schema (see plan): files / imports / symbols, with `symbols.parent_symbol_id`
self-referencing a class/interface/trait/enum row for its methods/fields.

Connections are cached per db_path (SQLite connections are cheap to share
across threads here since all access goes through this module and writes are
serialized with a lock; PRAGMA journal_mode=WAL lets autocomplete reads run
concurrently with an in-progress indexing write).
"""

import hashlib
import json
import os
import sqlite3
import threading
import time

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    mtime REAL NOT NULL,
    content_hash TEXT NOT NULL,
    package TEXT,
    last_indexed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    import_path TEXT NOT NULL,
    is_static INTEGER NOT NULL DEFAULT 0,
    alias TEXT,
    line INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS symbols (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN
        ('class','interface','trait','enum','method','field','property')),
    name TEXT NOT NULL,
    qualified_name TEXT,
    parent_symbol_id INTEGER REFERENCES symbols(id) ON DELETE CASCADE,
    return_type TEXT,
    field_type TEXT,
    modifiers TEXT,
    params TEXT,
    extends_name TEXT,
    implements_names TEXT,
    line INTEGER NOT NULL,
    col INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS idx_symbols_parent ON symbols(parent_symbol_id);
CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);
"""

_connections = {}
_connections_lock = threading.Lock()
_write_locks = {}


def db_path_for_project(project_roots, cache_root):
    """`project_roots`: list of folder paths (e.g. window.folders()).
    `cache_root`: base cache dir (e.g. sublime.cache_path())."""
    key = "|".join(sorted(project_roots)) if project_roots else "no-project"
    digest = hashlib.sha1(key.encode('utf-8')).hexdigest()[:16]
    return os.path.join(cache_root, "GroovySublime", "%s.sqlite3" % digest)


def connect(db_path):
    with _connections_lock:
        conn = _connections.get(db_path)
        if conn is None:
            os.makedirs(os.path.dirname(db_path), exist_ok=True)
            conn = sqlite3.connect(db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_SCHEMA_SQL)
            conn.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
            conn.commit()
            _connections[db_path] = conn
            _write_locks[db_path] = threading.Lock()
        return conn


def _write_lock(db_path):
    with _connections_lock:
        return _write_locks.setdefault(db_path, threading.Lock())


def close_all():
    with _connections_lock:
        for conn in _connections.values():
            try:
                conn.close()
            except Exception:
                pass
        _connections.clear()
        _write_locks.clear()


def get_file_meta(db_path, path):
    conn = connect(db_path)
    row = conn.execute(
        "SELECT mtime, content_hash FROM files WHERE path = ?", (path,)).fetchone()
    return (row['mtime'], row['content_hash']) if row else (None, None)


def delete_file(db_path, path):
    conn = connect(db_path)
    with _write_lock(db_path):
        conn.execute("DELETE FROM files WHERE path = ?", (path,))
        conn.commit()


def delete_files_not_in(db_path, keep_paths):
    conn = connect(db_path)
    with _write_lock(db_path):
        rows = conn.execute("SELECT path FROM files").fetchall()
        keep = set(keep_paths)
        stale = [r['path'] for r in rows if r['path'] not in keep]
        conn.executemany("DELETE FROM files WHERE path = ?", [(p,) for p in stale])
        conn.commit()
        return stale


def touch_file_mtime(db_path, path, mtime):
    """Bumps just the stored mtime, without touching hash/symbols -- used
    when a full scan sees a changed mtime but an unchanged content hash
    (e.g. `touch`, or a git checkout that doesn't preserve mtime), so the
    next scan can go back to skipping this file on the cheap mtime check."""
    conn = connect(db_path)
    with _write_lock(db_path):
        conn.execute("UPDATE files SET mtime = ? WHERE path = ?", (mtime, path))
        conn.commit()


def upsert_file(db_path, path, mtime, content_hash, parsed):
    """Replaces the file's row plus all its imports/symbols with the ones
    from `parsed` (the dict returned by groovy_parser.parse_source)."""
    conn = connect(db_path)
    with _write_lock(db_path):
        conn.execute("DELETE FROM files WHERE path = ?", (path,))
        cur = conn.execute(
            "INSERT INTO files (path, mtime, content_hash, package, last_indexed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (path, mtime, content_hash, parsed.get('package'), time.time()))
        file_id = cur.lastrowid

        for imp in parsed.get('imports', []):
            conn.execute(
                "INSERT INTO imports (file_id, import_path, is_static, alias, line) "
                "VALUES (?, ?, ?, ?, ?)",
                (file_id, imp['import_path'], 1 if imp['is_static'] else 0,
                 imp.get('alias'), imp['line']))

        # symbols reference their parent by *index* into this same list
        # (parser guarantees a parent's index is always smaller than its
        # children's); translate that to real row ids as we insert in order.
        index_to_id = {}
        for i, sym in enumerate(parsed.get('symbols', [])):
            parent_index = sym.get('parent_index')
            parent_id = index_to_id.get(parent_index) if parent_index is not None else None
            cur = conn.execute(
                "INSERT INTO symbols (file_id, kind, name, qualified_name, "
                "parent_symbol_id, return_type, field_type, modifiers, params, "
                "extends_name, implements_names, line, col) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (file_id, sym['kind'], sym['name'], sym.get('qualified_name'),
                 parent_id, sym.get('return_type'), sym.get('field_type'),
                 sym.get('modifiers'), json.dumps(sym.get('params')) if sym.get('params') is not None else None,
                 sym.get('extends_name'),
                 json.dumps(sym.get('implements_names')) if sym.get('implements_names') is not None else None,
                 sym['line'], sym.get('col', 0)))
            index_to_id[i] = cur.lastrowid

        conn.commit()
        return file_id


def search_symbols_prefix(db_path, prefix, limit=50):
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT s.name, s.kind, s.qualified_name, s.return_type, s.field_type, "
        "       f.path, s.line, s.col "
        "FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.name LIKE ? ESCAPE '\\' COLLATE NOCASE "
        "ORDER BY s.name COLLATE NOCASE LIMIT ?",
        (_like_prefix(prefix), limit)).fetchall()
    return rows


def find_symbol(db_path, name, current_file_path=None, limit=25):
    """Looks up a symbol by qualified name first (e.g. "Classe.metodo"),
    falling back to a plain simple-name match -- no type resolution, exactly
    the "by name" contract decided for v1."""
    conn = connect(db_path)
    rows = conn.execute(
        "SELECT s.name, s.kind, s.qualified_name, f.path, s.line, s.col "
        "FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.qualified_name LIKE ? "
        "ORDER BY (f.path = ?) DESC, s.kind, f.path LIMIT ?",
        ('%' + name, current_file_path or '', limit)).fetchall()
    if rows:
        return rows
    return conn.execute(
        "SELECT s.name, s.kind, s.qualified_name, f.path, s.line, s.col "
        "FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.name = ? "
        "ORDER BY (f.path = ?) DESC, s.kind, f.path LIMIT ?",
        (name, current_file_path or '', limit)).fetchall()


def counts(db_path):
    conn = connect(db_path)
    files = conn.execute("SELECT COUNT(*) c FROM files").fetchone()['c']
    symbols = conn.execute("SELECT COUNT(*) c FROM symbols").fetchone()['c']
    return files, symbols


def _like_prefix(prefix):
    escaped = prefix.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return escaped + '%'

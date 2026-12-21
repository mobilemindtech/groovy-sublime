"""Orchestrates building/maintaining the SQLite symbol index:

- a full project scan (background, throttled, mtime/hash-incremental) that
  runs once per window per Sublime session, the first time a Groovy file
  from that window is loaded;
- a per-file incremental reindex on every save;
- a manual "Groovy: Rebuild Index" command that forces a full rescan.

All the actual work happens on a single background daemon thread consuming a
queue -- one writer is enough since groovy_index_db serializes writes per db
anyway, and this is I/O/regex-bound, not CPU-parallel work.
"""

import hashlib
import os
import queue
import threading
import time

import sublime
import sublime_plugin

from GroovySublime import groovy_settings
from GroovySublime import groovy_parser
from GroovySublime import groovy_index_db
from GroovySublime import groovy_format  # reuse check_is_enabled_file

_SKIP_DIRS = {'.git', '.hg', '.svn', 'node_modules', 'build', 'target', '.gradle', '.idea'}

_task_queue = queue.Queue()
_worker_lock = threading.Lock()
_worker_started = False

_scanned_windows = set()  # window ids already full-scanned this session
_scanned_lock = threading.Lock()


def _ensure_worker():
    global _worker_started
    with _worker_lock:
        if not _worker_started:
            t = threading.Thread(target=_worker_loop, daemon=True)
            t.start()
            _worker_started = True


def _worker_loop():
    while True:
        task = _task_queue.get()
        try:
            task()
        except Exception as e:
            print("GroovyIndexer: task failed: %s" % e)
        finally:
            _task_queue.task_done()


def _enqueue(task):
    _ensure_worker()
    _task_queue.put(task)


def _db_path_for_window(window):
    return groovy_index_db.db_path_for_project(window.folders() or [], sublime.cache_path())


def _iter_project_files(window):
    exts = tuple(groovy_settings.enabled_extensions())
    for folder in window.folders():
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            for fname in files:
                if fname.lower().endswith(exts):
                    yield os.path.join(root, fname)


def _index_one_path(db_path, path, force):
    """Returns True if the file was (re)parsed, False if skipped unchanged."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False

    old_mtime, old_hash = (None, None) if force else groovy_index_db.get_file_meta(db_path, path)
    if not force and old_mtime == mtime:
        return False

    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            content = f.read()
    except OSError:
        return False

    content_hash = hashlib.sha1(content.encode('utf-8')).hexdigest()
    if not force and content_hash == old_hash:
        groovy_index_db.touch_file_mtime(db_path, path, mtime)
        return False

    parsed = groovy_parser.parse_source(content, path)
    groovy_index_db.upsert_file(db_path, path, mtime, content_hash, parsed)
    return True


def full_scan(window, force=False):
    db_path = _db_path_for_window(window)
    found_paths = []
    reparsed = 0
    for i, path in enumerate(_iter_project_files(window)):
        found_paths.append(path)
        if _index_one_path(db_path, path, force):
            reparsed += 1
        if (i + 1) % 25 == 0:
            n = i + 1
            sublime.set_timeout(
                lambda n=n: sublime.status_message("Groovy: indexando... %d arquivos" % n), 0)
            time.sleep(0)  # cooperative yield for large projects

    groovy_index_db.delete_files_not_in(db_path, found_paths)
    total_files, total_symbols = groovy_index_db.counts(db_path)
    sublime.set_timeout(
        lambda: sublime.status_message(
            "Groovy: índice pronto (%d arquivos, %d símbolos, %d reindexados)" %
            (total_files, total_symbols, reparsed)), 0)


def index_single_file(window, path, content):
    db_path = _db_path_for_window(window)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return
    content_hash = hashlib.sha1(content.encode('utf-8')).hexdigest()
    _, old_hash = groovy_index_db.get_file_meta(db_path, path)
    if content_hash == old_hash:
        return
    parsed = groovy_parser.parse_source(content, path)
    groovy_index_db.upsert_file(db_path, path, mtime, content_hash, parsed)


def db_path_for_view(view):
    window = view.window()
    if window is None:
        return None
    return _db_path_for_window(window)


class GroovyRebuildIndexCommand(sublime_plugin.ApplicationCommand):
    """Command Palette: "Groovy: Rebuild Index". Forces a full rescan of
    every folder open in the active window, ignoring the mtime cache."""

    def run(self):
        window = sublime.active_window()
        if window is None or not window.folders():
            sublime.status_message("Groovy: nenhuma pasta de projeto aberta")
            return
        sublime.status_message("Groovy: reconstruindo índice...")
        with _scanned_lock:
            _scanned_windows.add(window.id())
        _enqueue(lambda: full_scan(window, force=True))


class GroovyIndexListener(sublime_plugin.EventListener):
    def on_load_async(self, view):
        if not groovy_settings.get('index_enabled'):
            return
        if not groovy_format.check_is_enabled_file(view.file_name()):
            return
        window = view.window()
        if window is None:
            return
        with _scanned_lock:
            already = window.id() in _scanned_windows
            _scanned_windows.add(window.id())
        if not already:
            _enqueue(lambda: full_scan(window, force=False))

    def on_post_save_async(self, view):
        if not groovy_settings.get('index_enabled'):
            return
        file_name = view.file_name()
        if not groovy_format.check_is_enabled_file(file_name):
            return
        window = view.window()
        if window is None:
            return
        content = view.substr(sublime.Region(0, view.size()))
        _enqueue(lambda: index_single_file(window, file_name, content))

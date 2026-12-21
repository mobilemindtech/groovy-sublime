import pathlib
import threading

import sublime
import sublime_plugin

from GroovySublime import groovy_settings
from GroovySublime import groovy_lint_runner

# buffer_id -> True while a programmatic (post-format) save is in flight.
# GroovyFormatAsyncListener.on_post_save_async checks this to avoid re-linting
# the file it just wrote itself, which would otherwise loop forever.
_pending_programmatic_save = set()

# buffer_id -> {'in_progress': bool, 'dirty_again': bool, 'dirty_resave': bool}
# Debounce state: only one lint runs per view at a time; a save that arrives
# while one is already running just flags 'dirty_again' instead of spawning a
# second concurrent subprocess, and is reprocessed (with the freshest buffer
# content) once the in-flight one finishes.
_lint_state = {}
_lint_state_lock = threading.Lock()

_OUTPUT_PANEL_NAME = "groovy_lint"


def check_is_enabled_file(file_name):
    if not file_name:
        return False
    lower = file_name.lower()
    return any(lower.endswith(ext) for ext in groovy_settings.enabled_extensions())


def _config_path():
    current = pathlib.Path(__file__).parent.resolve()
    return str(current / groovy_settings.get('lint_config_file'))


def _log_to_panel(window, text):
    if window is None:
        return
    panel = window.find_output_panel(_OUTPUT_PANEL_NAME)
    if panel is None:
        panel = window.create_output_panel(_OUTPUT_PANEL_NAME)
    panel.set_read_only(False)
    panel.run_command('append', {'characters': text + "\n"})
    panel.set_read_only(True)


def _start_lint(view, resave):
    """Kicks off (or queues) a background lint/format pass for `view`.

    `resave` controls whether a successful reformat should be followed by a
    silent programmatic save (used for format-on-save) or just applied to the
    buffer (used for the manual "GroovySublime format" command).
    """
    buffer_id = view.buffer_id()
    with _lint_state_lock:
        state = _lint_state.setdefault(
            buffer_id, {'in_progress': False, 'dirty_again': False, 'dirty_resave': False})
        if state['in_progress']:
            state['dirty_again'] = True
            state['dirty_resave'] = state['dirty_resave'] or resave
            return
        state['in_progress'] = True

    thread = threading.Thread(target=_lint_worker, args=(view, resave))
    thread.daemon = True
    thread.start()


def _lint_worker(view, resave):
    buffer_id = view.buffer_id()
    try:
        content = view.substr(sublime.Region(0, view.size()))
        result = groovy_lint_runner.run_format(
            content,
            _config_path(),
            npm_groovy_lint_path=groovy_settings.get('npm_groovy_lint_path'),
            server_host=groovy_settings.get('server_host'),
            server_port=groovy_settings.get('server_port'))

        if not result.ok:
            msg = "GroovyLint error: %s" % (result.error or result.stderr)
            sublime.set_timeout(lambda: _report_error(view, msg), 0)
        elif result.updated_source and result.updated_source != content \
                and not groovy_lint_runner.is_structurally_safe(content, result.updated_source):
            msg = ("GroovyFormat: formatting discarded -- the linter changed the "
                   "brace balance ({ minus }) from %d to %d, which would break the "
                   "code. Buffer left untouched." % (
                       groovy_lint_runner.brace_balance(content),
                       groovy_lint_runner.brace_balance(result.updated_source)))
            sublime.set_timeout(lambda: _report_discarded(view, msg), 0)
        elif result.updated_source and result.updated_source != content:
            sublime.set_timeout(
                lambda: _apply_and_maybe_resave(view, result.updated_source, resave), 0)
        else:
            sublime.set_timeout(
                lambda: sublime.status_message("Groovy: no formatting changes"), 0)
    finally:
        dirty_again = False
        next_resave = resave
        with _lint_state_lock:
            state = _lint_state.get(buffer_id)
            if state is not None:
                dirty_again = state.pop('dirty_again', False)
                next_resave = state.pop('dirty_resave', False) or resave
                state['in_progress'] = False
        if dirty_again:
            _start_lint(view, next_resave)


def _report_error(view, msg):
    sublime.status_message("Groovy: lint error, see the groovy_lint output panel")
    print("GroovyFormat: %s" % msg)
    _log_to_panel(view.window(), msg)


def _report_discarded(view, msg):
    sublime.status_message("Groovy: formatting discarded (unbalanced braces), "
                           "see the groovy_lint output panel")
    print(msg)
    _log_to_panel(view.window(), msg)


def _apply_and_maybe_resave(view, updated_source, resave):
    if resave:
        _pending_programmatic_save.add(view.buffer_id())
    view.run_command('groovy_apply_formatted_text', {'text': updated_source})
    if resave:
        view.run_command('save')
    else:
        sublime.status_message("Groovy: formatted")


class GroovyApplyFormattedTextCommand(sublime_plugin.TextCommand):
    """Applies formatted text to the buffer. Requires an edit token, so this
    is always run on the main thread, never called directly from a
    background lint thread."""

    def run(self, edit, text):
        region = sublime.Region(0, self.view.size())
        self.view.replace(edit, region, text)


class GroovyFormatCommand(sublime_plugin.TextCommand):
    """Manual "format now" command (Command Palette / .sublime-commands).
    Runs the same async pipeline as format-on-save, but doesn't trigger a
    follow-up save -- the user is expected to save (or not) themselves."""

    def run(self, edit):
        _start_lint(self.view, resave=False)


class GroovyFormatAsyncListener(sublime_plugin.EventListener):
    def on_post_save_async(self, view):
        if not check_is_enabled_file(view.file_name()):
            return
        if not groovy_settings.get('format_on_save'):
            return

        buffer_id = view.buffer_id()
        if buffer_id in _pending_programmatic_save:
            _pending_programmatic_save.discard(buffer_id)
            return

        _start_lint(view, resave=True)

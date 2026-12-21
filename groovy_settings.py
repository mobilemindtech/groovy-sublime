import sublime

SETTINGS_FILE = "GroovySublime.sublime-settings"

DEFAULTS = {
    "format_on_save": True,
    "npm_groovy_lint_path": "npm-groovy-lint",
    "server_host": "http://127.0.0.1",
    "server_port": None,
    "lint_config_file": "groovylintrc-recommended.json",
    "index_enabled": True,
    "index_extra_extensions": [],
    "index_debounce_ms": 800,
    "completion_min_prefix_len": 2,
    "inhibit_word_completions": False,
}

ENABLED_EXTENSIONS = ['.groovy', '.gvy']


def load():
    return sublime.load_settings(SETTINGS_FILE)


def get(key, default=None):
    settings = load()
    if default is None:
        default = DEFAULTS.get(key)
    return settings.get(key, default)


def enabled_extensions():
    """Extensions considered Groovy source for format-on-save and indexing.

    Base set matches the extensions declared by Sublime's bundled
    Groovy.sublime-syntax (groovy, gvy). '.gradle' is opt-in only, via the
    index_extra_extensions setting, since Gradle files are a build DSL and
    not always safe to lint/format the same way as plain Groovy sources.
    """
    extra = get("index_extra_extensions", [])
    return list(ENABLED_EXTENSIONS) + ["." + e.lstrip(".") for e in extra]

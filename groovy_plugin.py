"""Entry point for the GroovySublime package.

Deliberately NOT named "GroovySublime.py" (matching the package/folder name)
-- a file sharing its package's name is a real self-import-collision hazard
under Python's import system (an easy way for the "GroovySublime" package
name to resolve to this single file instead of the package directory, which
then breaks every `from GroovySublime import ...` below). Sublime Text loads
every .py file at the root of a Package on its own, so none of these imports
are strictly required for the TextCommand/EventListener subclasses defined
in them to be picked up -- they're here so this file still documents the
whole plugin's layout at a glance, and so `plugin_unloaded` below can reach
`groovy_index_db` to close connections cleanly on reload/shutdown.
"""

from GroovySublime import groovy_settings     # noqa: F401  (settings helper, no commands/listeners)
from GroovySublime import groovy_lint_runner   # noqa: F401  (pure subprocess wrapper, no commands/listeners)
from GroovySublime import groovy_format        # noqa: F401  (GroovyFormatCommand, GroovyFormatAsyncListener, ...)
from GroovySublime import groovy_parser        # noqa: F401  (pure parser, no commands/listeners)
from GroovySublime import groovy_index_db
from GroovySublime import groovy_indexer       # noqa: F401  (GroovyRebuildIndexCommand, GroovyIndexListener)
from GroovySublime import groovy_completion    # noqa: F401  (GroovyCompletionsListener)
from GroovySublime import groovy_goto          # noqa: F401  (GroovyGotoDefinitionCommand)

def plugin_unloaded():
    groovy_index_db.close_all()

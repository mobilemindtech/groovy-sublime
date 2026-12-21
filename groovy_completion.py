import sublime
import sublime_plugin

from GroovySublime import groovy_settings
from GroovySublime import groovy_format
from GroovySublime import groovy_indexer
from GroovySublime import groovy_index_db

_KIND_MAP = {
    'class': (sublime.KIND_TYPE, 'c'),
    'interface': (sublime.KIND_TYPE, 'i'),
    'trait': (sublime.KIND_TYPE, 't'),
    'enum': (sublime.KIND_TYPE, 'e'),
    'method': (sublime.KIND_FUNCTION, 'm'),
    'field': (sublime.KIND_VARIABLE, 'f'),
    'property': (sublime.KIND_VARIABLE, 'p'),
}


def _kind_for(row_kind):
    base, letter = _KIND_MAP.get(row_kind, (sublime.KIND_AMBIGUOUS, '?'))
    return (base[0], letter, row_kind)


class GroovyCompletionsListener(sublime_plugin.EventListener):
    def on_query_completions(self, view, prefix, locations):
        if not groovy_settings.get('index_enabled'):
            return None
        if not groovy_format.check_is_enabled_file(view.file_name()):
            return None

        min_len = groovy_settings.get('completion_min_prefix_len')
        if len(prefix) < min_len:
            return None

        db_path = groovy_indexer.db_path_for_view(view)
        if db_path is None:
            return None

        try:
            rows = groovy_index_db.search_symbols_prefix(db_path, prefix, limit=50)
        except Exception as e:
            print("GroovyCompletion: query failed: %s" % e)
            return None

        if not rows:
            return None

        items = []
        seen = set()
        for row in rows:
            key = (row['name'], row['kind'], row['qualified_name'])
            if key in seen:
                continue
            seen.add(key)
            details = row['qualified_name'] or ''
            items.append(sublime.CompletionItem(
                trigger=row['name'],
                annotation=row['kind'],
                completion=row['name'],
                kind=_kind_for(row['kind']),
                details=details))

        flags = 0
        if groovy_settings.get('inhibit_word_completions'):
            flags |= sublime.INHIBIT_WORD_COMPLETIONS
        return sublime.CompletionList(items, flags=flags)

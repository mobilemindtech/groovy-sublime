import sublime
import sublime_plugin

from GroovySublime import groovy_indexer
from GroovySublime import groovy_index_db

_KIND_ORDER = {'class': 0, 'interface': 0, 'trait': 0, 'enum': 0,
               'method': 1, 'field': 2, 'property': 2}


def _extract_symbol_at(view, pt):
    """Returns the token under the cursor, expanded to "Classe.metodo" when
    preceded by a '.', for the qualified-name-first lookup. Falls back to
    the plain word. No type resolution -- pure text, as decided for v1."""
    word_region = view.word(pt)
    word = view.substr(word_region)
    if not word or not word.strip():
        return None

    start = word_region.begin()
    if start > 0 and view.substr(start - 1) == '.':
        prev_region = view.word(start - 2)
        prev_word = view.substr(prev_region)
        if prev_word and prev_word.strip():
            return "%s.%s" % (prev_word, word)
    return word


class GroovyGotoDefinitionCommand(sublime_plugin.TextCommand):
    def run(self, edit):
        view = self.view
        window = view.window()
        if window is None:
            return

        pt = view.sel()[0].begin()
        symbol = _extract_symbol_at(view, pt)
        if not symbol:
            sublime.status_message("Groovy: nenhum símbolo sob o cursor")
            return

        db_path = groovy_indexer.db_path_for_view(view)
        if db_path is None:
            sublime.status_message("Groovy: nenhum projeto/índice associado a este arquivo")
            return

        # if it's "Classe.metodo", try the qualified match; otherwise (or if
        # that finds nothing) fall back to the simple name.
        simple_name = symbol.rsplit('.', 1)[-1]
        try:
            matches = groovy_index_db.find_symbol(db_path, symbol, current_file_path=view.file_name())
            if not matches and simple_name != symbol:
                matches = groovy_index_db.find_symbol(db_path, simple_name, current_file_path=view.file_name())
        except Exception as e:
            sublime.status_message("Groovy: erro consultando o índice")
            print("GroovyGoto: query failed: %s" % e)
            return

        if not matches:
            sublime.status_message("Groovy: definição não encontrada para '%s'" % symbol)
            return

        matches = sorted(matches, key=lambda m: (
            m['path'] != view.file_name(), _KIND_ORDER.get(m['kind'], 9), m['path']))

        if len(matches) == 1:
            self._open(window, matches[0])
        else:
            self._show_quick_panel(window, matches)

    def _open(self, window, match):
        window.open_file(
            "%s:%d:%d" % (match['path'], match['line'], match['col'] + 1),
            sublime.ENCODED_POSITION)

    def _show_quick_panel(self, window, matches):
        items = []
        for m in matches:
            trigger = "%s %s" % (m['kind'], m['name'])
            details = "%s:%d" % (m['path'], m['line'])
            items.append(sublime.QuickPanelItem(
                trigger=trigger, details=details, annotation=m['qualified_name'] or ''))

        def on_select(index):
            if index >= 0:
                self._open(window, matches[index])

        window.show_quick_panel(items, on_select)

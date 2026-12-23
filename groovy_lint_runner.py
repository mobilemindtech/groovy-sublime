"""Low-level wrapper around the `npm-groovy-lint` CLI.

Deliberately free of any `sublime.*` import so it can be exercised from a
plain `python3` shell for debugging, independent of the editor:

    python3 groovy_lint_runner.py path/to/config.json path/to/file.groovy
"""

import bisect
import json
import os
import re
import subprocess
import sys
import tempfile


class LintResult(object):
    def __init__(self, ok, updated_source=None, stdout='', stderr='', error=None):
        self.ok = ok
        self.updated_source = updated_source
        self.stdout = stdout
        self.stderr = stderr
        self.error = error


def brace_balance(source):
    """Returns count('{') - count('}') over the raw text.

    Deliberately naive (doesn't skip strings/comments): the formatter never
    touches braces inside literals, so those cancel out when comparing the
    balance before and after formatting. What it catches is a fix that adds
    or removes a brace without its pair -- e.g. npm-groovy-lint's
    IfStatementBraces fix, which opens `{` on a brace-less multi-line `if`
    and never closes it, leaving the file uncompilable.
    """
    return source.count('{') - source.count('}')


def is_structurally_safe(original, formatted):
    return brace_balance(original) == brace_balance(formatted)


# What may come right before a `/` that starts a slashy string (else: division).
_SLASHY_PREFIX_RE = re.compile(r'(?:^|[(,=:\[!&|?{};~<>+]|\b(?:return|in|case))\s*$')


def _match_code_braces(source):
    """Pairs up the `{`/`}` that are real code, skipping comments, strings
    ('', "", ''', \"\"\", /slashy/, $/dollar slashy/$) and the literal parts
    of GStrings, while still following code inside `${ ... }` interpolations
    (which may hold closures).

    Returns (pairs, string_lines): a list of (open_offset, close_offset,
    anchor_line) ordered by close_offset, and the set of 0-based line numbers that start
    inside a string literal, whose leading whitespace is therefore data.
    anchor_line is the line whose indentation the block follows: the one with
    the `{`, or, when that line ends a parenthesis opened earlier (parameters
    or a condition spanning lines), the one where the parenthesis starts.
    Returns None when the braces don't balance (unterminated string, stray
    brace...), so callers can bail out instead of guessing.
    """
    pairs = []
    string_lines = set()
    line = 0
    braces = []    # (offset, anchor line) of open code `{`, innermost last
    parens = []    # lines of open code `(`, innermost last
    anchors = {}   # line -> anchor line, where they differ
    # Mode stack. 'code' entries opened by `${` remember the string they
    # interrupt, so its closing `}` resumes scanning that string.
    modes = [('code', None)]
    i, n = 0, len(source)
    while i < n:
        mode, quote = modes[-1]
        c = source[i]
        if c == '\n':
            line += 1
            if any(m == 'string' for m, _ in modes):
                string_lines.add(line)
            i += 1
            continue
        if mode == 'code':
            if source.startswith('//', i):
                nl = source.find('\n', i)
                i = n if nl == -1 else nl
                continue
            if source.startswith('/*', i):
                end = source.find('*/', i + 2)
                if end == -1:
                    return None
                line += source.count('\n', i, end)
                i = end + 2
                continue
            if source.startswith('$/', i) and not (i and (source[i - 1].isalnum() or source[i - 1] in '_$')):
                modes.append(('string', '/$'))
                i += 2
                continue
            if c == '/' and _SLASHY_PREFIX_RE.search(source[max(0, i - 200):i]):
                modes.append(('string', '/'))
                i += 1
                continue
            if c in ('"', "'"):
                q = c * 3 if source.startswith(c * 3, i) else c
                modes.append(('string', q))
                i += len(q)
                continue
            if c == '(':
                parens.append(line)
            elif c == ')' and parens:
                start = parens.pop()
                if start != line:
                    start = anchors.get(start, start)
                    anchors[line] = min(start, anchors.get(line, start))
            elif c == '{':
                braces.append((i, anchors.get(line, line)))
                modes.append(('code', None))
            elif c == '}':
                if len(modes) < 2 or not braces:
                    return None
                open_off, anchor = braces.pop()
                pairs.append((open_off, i, anchor))
                modes.pop()
                if quote is not None:
                    # `}` closing a `${` interpolation: braces[] holds the
                    # `$` position, not a real code brace -- drop that pair.
                    pairs.pop()
            i += 1
        else:
            if quote == '/$':
                if source.startswith(('$$', '$/'), i):
                    i += 2
                    continue
            elif c == '\\' and (quote != '/' or source.startswith('/', i + 1)):
                # Step over a line continuation one char at a time, so the
                # newline still gets counted.
                i += 1 if source.startswith('\n', i + 1) else 2
                continue
            if source.startswith(quote, i):
                modes.pop()
                i += len(quote)
                continue
            if quote[0] != "'" and source.startswith('${', i):
                braces.append((i, line))
                modes.append(('code', quote))
                i += 2
                continue
            i += 1
    if len(modes) != 1 or braces:
        return None
    return pairs, string_lines


# Lines led by a closing brace that belongs to the block being closed: a lone
# `}` / `})` / `});`, or one that chains into the next clause.
_CLOSING_LINE_RE = re.compile(r'\}(?:\)?;?$|\s*(?:catch|finally|else|while)\b)')
# The same clauses when they start on the line after the `}`.
_NEXT_CLAUSE_RE = re.compile(r'(?:catch|finally|else)\b')


def _line_starts(source):
    return [0] + [i + 1 for i, ch in enumerate(source) if ch == '\n']


def _indent_of(line):
    return len(line) - len(line.lstrip(' '))


def fix_closing_brace_indentation(source):
    """Re-indents lines holding only a closing brace (`}`, `})`, `});`), or one
    chained into `catch`/`finally`/`else`/`while`, to the indentation of the
    line that opened that block.

    This is what npm-groovy-lint's own IndentationClosingBraces fix intends to
    do -- it always runs under --format and can't be disabled from the config
    -- but it only checks *whether* a line contains `{`/`}`, not how many.
    A line like `if (!list.any { x -> x.ok }) {` (two opens, one close)
    throws its matching off, and every closing brace after it ends up
    dedented to the wrong block. Running this afterwards on the same lines
    undoes that. Chained lines (`} catch (...) {`) need it for another reason:
    npm-groovy-lint re-indents the block bodies but leaves those lines alone
    (likewise a `catch`/`finally`/`else` on the line right after the `}`).
    Returns `source` unchanged if the braces can't be paired.
    """
    matched = _match_code_braces(source)
    if matched is None:
        return source
    pairs, _ = matched
    line_starts = _line_starts(source)

    def line_of(offset):
        return bisect.bisect_right(line_starts, offset) - 1

    lines = source.split('\n')
    # Pairs come ordered by closing offset, so when a block was opened by a
    # chained line (`} catch {`), that line has already been re-indented.
    for _, close_off, anchor in pairs:
        close_line = line_of(close_off)
        text = lines[close_line]
        if not _CLOSING_LINE_RE.match(text.strip()):
            continue
        if close_off != line_starts[close_line] + (len(text) - len(text.lstrip())):
            continue  # the `}` on this line isn't the first non-blank char
        opener = lines[anchor]
        indent = opener[:len(opener) - len(opener.lstrip())]
        lines[close_line] = indent + text.lstrip()

        if text.strip() == '}' and close_line + 1 < len(lines):
            following = lines[close_line + 1].lstrip()
            if _NEXT_CLAUSE_RE.match(following):
                lines[close_line + 1] = indent + following
    return '\n'.join(lines)


_INDENT = 4
# What may follow a `{` on its line for the next line to be the block's first
# statement: nothing, closure parameters and/or a comment.
_BLOCK_OPENER_TAIL_RE = re.compile(r'\s*(?:[^{}()"\']*->)?\s*(?://.*)?$')


def fix_over_indented_blocks(source):
    """Pulls block bodies indented by more than one level back to one level.

    CodeNarc's Indentation rule accepts 1, 2 or 3 levels inside a closure, so
    npm-groovy-lint leaves over-indented closure bodies alone. The whole body
    is shifted by the same amount, preserving its relative layout; lines that
    start inside a multi-line string are left alone. Expects closing braces to
    be aligned already (see fix_closing_brace_indentation) and skips blocks
    where they aren't.
    """
    matched = _match_code_braces(source)
    if matched is None:
        return source
    pairs, string_lines = matched
    line_starts = _line_starts(source)
    lines = source.split('\n')

    # Outermost first: shifting a block moves the ones nested in it.
    for open_off, close_off, anchor in sorted(pairs):
        first = bisect.bisect_right(line_starts, open_off) - 1
        last = bisect.bisect_right(line_starts, close_off) - 1
        if first == last:
            continue
        tail = source[open_off + 1:line_starts[first + 1] - 1]
        if not _BLOCK_OPENER_TAIL_RE.match(tail):
            continue
        base = _indent_of(lines[anchor])
        if not lines[last].lstrip(' ').startswith('}') or _indent_of(lines[last]) != base:
            continue
        body = [n for n in range(first + 1, last)
                if lines[n].strip() and n not in string_lines]
        if not body or lines[body[0]].lstrip(' ').startswith('\t'):
            continue
        excess = _indent_of(lines[body[0]]) - base - _INDENT
        if excess <= 0:
            continue
        for n in body:
            lines[n] = lines[n][min(excess, _indent_of(lines[n])):]
    return '\n'.join(lines)


def fix_block_layout(source):
    return fix_over_indented_blocks(fix_closing_brace_indentation(source))


def run_format(content, config_path, npm_groovy_lint_path='npm-groovy-lint',
               server_host='http://127.0.0.1', server_port=None):
    """Formats `content` (a Groovy source string) via npm-groovy-lint.

    Writes `content` to a fresh temp file (never a fixed shared path, so
    concurrent saves across different views/windows never collide), invokes
    the linter in --format mode, and returns a LintResult.

    `updated_source` on the result is the formatted source when the linter
    changed something, `None` when the linter reported no changes (or on
    failure -- check `ok`/`error` to distinguish).
    """
    tmp = tempfile.NamedTemporaryFile(
        mode='w', suffix='.groovy', delete=False, encoding='utf-8')
    tmp_path = tmp.name
    try:
        # Fixed up front as well: given a body more than 3 levels off, the
        # linter moves only its first lines, losing the relative layout.
        tmp.write(fix_block_layout(content))
        tmp.close()

        cmd = [npm_groovy_lint_path,
               '--serverhost', server_host,
               '--format',
               '--output', 'json',
               '--config', config_path,
               tmp_path]
        if server_port:
            cmd[3:3] = ['--serverport', str(server_port)]

        try:
            proc = subprocess.Popen(
                [" ".join(cmd)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=True)
            stdout, stderr = proc.communicate()
        except OSError as e:
            return LintResult(False, error=str(e))

        stdout = stdout.decode('UTF-8', errors='replace')
        stderr = stderr.decode('UTF-8', errors='replace')

        try:
            result = json.loads(stdout)
        except ValueError as e:
            # No JSON usually means the CLI never ran (e.g. not on Sublime's
            # PATH), so the real cause is in stderr, not in the parse error.
            detail = stderr.strip() or stdout.strip()[:500] or str(e)
            return LintResult(False, stdout=stdout, stderr=stderr,
                               error="npm-groovy-lint returned no valid JSON (exit code %s): %s"
                                     % (proc.returncode, detail))

        files = result.get('files', {})
        file_result = files.get(tmp_path, {})
        updated_source = file_result.get('updatedSource')
        # Also runs when the linter had nothing to change: it doesn't report
        # misaligned `} catch` lines or over-indented closures, so they'd
        # otherwise never be fixed.
        fixed = fix_block_layout(updated_source or content)
        if updated_source or fixed != content:
            updated_source = fixed
        return LintResult(True, updated_source=updated_source,
                           stdout=stdout, stderr=stderr)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print("usage: python3 groovy_lint_runner.py <config.json> <file.groovy>")
        sys.exit(1)
    config_path, file_path = sys.argv[1], sys.argv[2]
    with open(file_path, 'r', encoding='utf-8') as f:
        source = f.read()
    res = run_format(source, config_path)
    print(json.dumps({
        'ok': res.ok,
        'error': res.error,
        'changed': bool(res.updated_source) and res.updated_source != source,
        'updated_source': res.updated_source,
    }, indent=2))

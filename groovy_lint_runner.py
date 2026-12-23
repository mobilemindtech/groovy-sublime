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

    Returns (pairs, string_lines, masked): a list of (open_offset,
    close_offset, anchor_line) ordered by close_offset; the set of 0-based line
    numbers that start inside a string literal, whose leading whitespace is
    therefore data; and the source with comments blanked and string literals
    replaced by `x`s, same length and line breaks.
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
    strings = []   # offsets where the open strings start, innermost last
    masks = []     # (start, end, replacement char) of comments and strings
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
                end = n if nl == -1 else nl
                masks.append((i, end, ' '))
                i = end
                continue
            if source.startswith('/*', i):
                end = source.find('*/', i + 2)
                if end == -1:
                    return None
                line += source.count('\n', i, end)
                masks.append((i, end + 2, ' '))
                i = end + 2
                continue
            if source.startswith('$/', i) and not (i and (source[i - 1].isalnum() or source[i - 1] in '_$')):
                modes.append(('string', '/$'))
                strings.append(i)
                i += 2
                continue
            if c == '/' and _SLASHY_PREFIX_RE.search(source[max(0, i - 200):i]):
                modes.append(('string', '/'))
                strings.append(i)
                i += 1
                continue
            if c in ('"', "'"):
                q = c * 3 if source.startswith(c * 3, i) else c
                modes.append(('string', q))
                strings.append(i)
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
                start = strings.pop()
                if not strings:
                    masks.append((start, i, 'x'))
                continue
            if quote[0] != "'" and source.startswith('${', i):
                braces.append((i, line))
                modes.append(('code', quote))
                i += 2
                continue
            i += 1
    if len(modes) != 1 or braces:
        return None
    masked = list(source)
    for start, end, char in masks:
        for k in range(start, end):
            if masked[k] != '\n':
                masked[k] = char
    return pairs, string_lines, ''.join(masked)


# Clauses that may start on the line after the `}` they chain to.
_NEXT_CLAUSE_RE = re.compile(r'(?:catch|finally|else)\b')
# Lines opening a block such a clause can chain to. Rules out e.g. a closure
# that is the brace-less body of the `if` the `else` belongs to.
_CHAINABLE_OPENER_RE = re.compile(r'(?:\}\s*)?(?:(?:else\s+)?if|try|catch)\b|\{')


def _line_starts(source):
    return [0] + [i + 1 for i, ch in enumerate(source) if ch == '\n']


def _indent_of(line):
    return len(line) - len(line.lstrip(' '))


def fix_closing_brace_indentation(source):
    """Re-indents lines led by a closing brace, whatever follows it (`}`, `})`,
    `} catch (...) {`, `}.each {`, `} as List`...), to the indentation of the
    line that opened that block.

    This is what npm-groovy-lint's own IndentationClosingBraces fix intends to
    do -- it always runs under --format and can't be disabled from the config
    -- but it only checks *whether* a line contains `{`/`}`, not how many.
    A line like `if (!list.any { x -> x.ok }) {` (two opens, one close)
    throws its matching off, and every closing brace after it ends up
    dedented to the wrong block. Running this afterwards on the same lines
    undoes that. Lines where the `}` is followed by something else (`} catch
    (...) {`, `}.each {`, `} as List`) need it for another reason:
    npm-groovy-lint re-indents the block bodies but leaves those lines alone
    (likewise a `catch`/`finally`/`else` on the line right after the `}`).
    Returns `source` unchanged if the braces can't be paired.
    """
    matched = _match_code_braces(source)
    if matched is None:
        return source
    pairs, _, _ = matched
    line_starts = _line_starts(source)

    def line_of(offset):
        return bisect.bisect_right(line_starts, offset) - 1

    lines = source.split('\n')
    # Pairs come ordered by closing offset, so when a block was opened by a
    # chained line (`} catch {`), that line has already been re-indented.
    for _, close_off, anchor in pairs:
        close_line = line_of(close_off)
        text = lines[close_line]
        if close_off != line_starts[close_line] + (len(text) - len(text.lstrip())):
            continue  # the `}` on this line isn't the first non-blank char
        opener = lines[anchor]
        indent = opener[:len(opener) - len(opener.lstrip())]
        lines[close_line] = indent + text.lstrip()

        if text.strip() == '}' and close_line + 1 < len(lines):
            following = lines[close_line + 1].lstrip()
            if _NEXT_CLAUSE_RE.match(following) and _CHAINABLE_OPENER_RE.match(opener.lstrip()):
                lines[close_line + 1] = indent + following
    return '\n'.join(lines)


_INDENT = 4
# What may follow a `{` on its line for the next line to be the block's first
# statement: nothing, closure parameters and/or a comment.
_BLOCK_OPENER_TAIL_RE = re.compile(r'\s*(?:[^{}()"\']*->)?\s*(?://.*)?$')


_LABEL_RE = re.compile(r'\s*(?:case\b|\w+\s*:)')


def fix_block_body_indentation(source):
    """Brings block bodies indented by more or less than one level to one level.

    CodeNarc's Indentation rule accepts 1, 2 or 3 levels inside a closure, so
    npm-groovy-lint leaves over-indented closure bodies alone, and it doesn't
    check closures inside named arguments (`foo(a: list.any {`) at all. An
    under-indented body is only moved when no line of it is to the left of the
    first one, and when it doesn't start with a label. The whole body
    is shifted by the same amount, preserving its relative layout; lines that
    start inside a multi-line string are left alone. Expects closing braces to
    be aligned already (see fix_closing_brace_indentation) and skips blocks
    where they aren't.
    """
    matched = _match_code_braces(source)
    if matched is None:
        return source
    pairs, string_lines, masked = matched
    code = masked.split('\n')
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
        if excess < 0:
            statements = [n for n in body if code[n].strip()]
            if not statements or _LABEL_RE.match(code[statements[0]]):
                continue
            indent = _indent_of(lines[statements[0]])
            if any(_indent_of(lines[n]) < indent or lines[n].lstrip(' ').startswith('\t')
                   for n in statements):
                continue
            excess = indent - base - _INDENT
        for n in body:
            if excess > 0:
                lines[n] = lines[n][min(excess, _indent_of(lines[n])):]
            elif excess < 0:
                lines[n] = ' ' * -excess + lines[n]
    return '\n'.join(lines)


_CONDITION_HEADER_RE = re.compile(r'\s*(?:\}\s*)?(?:else\s+)?(?:if|for|while)\s*(?=\()')
_ELSE_HEADER_RE = re.compile(r'\s*(?:\}\s*)?else\s*$')
_IF_RE = re.compile(r'(?:\}\s*)?(?:else\s+)?if\b')
# A statement goes on in the next line when a line ends / the next one starts
# with one of these.
_CONTINUED_RE = re.compile(r'(?:(?<!\+)\+|(?<!-)-|[*/%=<>&|?:,.]|\b(?:as|in|instanceof))$')
_CONTINUATION_RE = re.compile(r'\.|\*\.|\?|:|&&|\|\|')


def fix_braceless_bodies(source):
    """Indents the brace-less body of an `if`/`else`/`for`/`while` one level
    from its header, and aligns an `else` that follows such a body to its `if`.

    npm-groovy-lint moves the header line to its place but leaves the body
    and the `else` where they were. A body spanning several lines is shifted as
    a whole, preserving its relative layout.
    """
    return _layout_braceless_bodies(source)[0]


def _layout_braceless_bodies(source):
    """Does the work of fix_braceless_bodies. Returns the new source and the
    bodies found: {header's last line: (header's first line, column where the
    header's code ends in its last line of `source`, body's last line)}."""
    matched = _match_code_braces(source)
    if matched is None:
        return source, {}
    bodies = {}
    pairs, string_lines, masked = matched
    line_starts = _line_starts(source)
    lines = source.split('\n')
    code = masked.split('\n')

    # Lines with the `}` of a `do {` block: a `while` after it has no body.
    do_ends = set()
    for open_off, close_off, _ in pairs:
        if re.search(r'\bdo\s*$', masked[max(0, open_off - 80):open_off]):
            do_ends.add(bisect.bisect_right(line_starts, close_off) - 1)

    def next_code(n):
        while n < len(code) and not code[n].strip():
            n += 1
        return n if n < len(code) else None

    def header_end(n):
        """Last line of the header starting at line n, None if line n doesn't
        start one or if its body is on the same line."""
        if n in string_lines:
            return None
        if _ELSE_HEADER_RE.match(code[n]):
            return n
        m = _CONDITION_HEADER_RE.match(code[n])
        if not m:
            return None
        if code[n].lstrip().startswith('while'):
            prev = n - 1
            while prev >= 0 and not code[prev].strip():
                prev -= 1
            if prev in do_ends:
                return None
        depth, col = 0, m.end()
        while n < len(code):
            for i in range(col, len(code[n])):
                if code[n][i] == '(':
                    depth += 1
                elif code[n][i] == ')':
                    depth -= 1
                    if depth == 0:
                        return None if code[n][i + 1:].strip() else n
            n, col = n + 1, 0
        return None

    def statement_end(n):
        """Last line of the (non-header) statement starting at line n."""
        is_if = _IF_RE.match(code[n].strip())
        depth = 0
        while True:
            text = code[n].strip()
            depth += sum(text.count(c) for c in '([{') - sum(text.count(c) for c in ')]}')
            following = next_code(n + 1)
            if following is None:
                return n
            after = code[following].strip()
            if not (depth > 0 or n + 1 in string_lines
                    or _CONTINUED_RE.search(text) or _CONTINUATION_RE.match(after)
                    or (text.endswith('}') and re.match(r'(?:catch|finally)\b', after))
                    or (is_if and text.endswith('}') and re.match(r'else\b', after))):
                return n
            n = n + 1 if n + 1 in string_lines else following

    def move(first, last, indent):
        delta = indent - _indent_of(lines[first])
        for n in range(first, last + 1):
            if n in string_lines or not lines[n].strip():
                continue
            if delta > 0:
                lines[n] = ' ' * delta + lines[n]
            else:
                lines[n] = lines[n][min(-delta, _indent_of(lines[n])):]

    def tabbed(n):
        return lines[n].lstrip(' ').startswith('\t')

    def layout(n, end):
        """Lays out what depends on the header at lines n..end. Returns the
        last line of the whole statement, None if it was left alone."""
        body = next_code(end + 1)
        if body is None or code[body].strip()[0] == '}' or tabbed(n) or tabbed(body):
            return None
        indent = _indent_of(lines[n])
        if code[body].strip()[0] == '{':
            last = statement_end(body)  # a block after all, on its own line
        else:
            for comment in range(end + 1, body):
                move(comment, comment, indent + _INDENT)
            last = place(body, indent + _INDENT)
            if last is not None:
                bodies[end] = (n, len(code[end].rstrip()), last)
        if last is None or not _IF_RE.match(code[n].strip()):
            return last
        other = next_code(last + 1)
        if other is None or tabbed(other) or not re.match(r'else\b', code[other].strip()):
            return last
        return place(other, indent)

    def place(n, indent):
        end = header_end(n)
        if end is None:
            last = statement_end(n)
            move(n, last, indent)
            return last
        move(n, end, indent)
        return layout(n, end)

    # Outermost first: moving a body moves the statements nested in it.
    for n in range(len(lines)):
        end = header_end(n)
        if end is not None:
            layout(n, end)
    return '\n'.join(lines), bodies


_MARK = '/*groovysublime-tmp*/'
_MARKED_OPEN_RE = re.compile(r' *\{ *' + re.escape(_MARK))
_MARKED_CLOSE_RE = re.compile(r'^[ \t]*\} *' + re.escape(_MARK) + r'[ \t]*(?:\n|\Z)', re.MULTILINE)


def add_temporary_braces(source):
    """Wraps brace-less bodies in marked braces, for the linter's eyes only.

    CodeNarc doesn't count a brace-less body as a nesting level, so the linter
    dedents the contents of any block inside one. Expects a source already
    through fix_block_layout. Returns (source, number of bodies wrapped).
    """
    if _MARK in source:
        return source, 0
    laid_out, bodies = _layout_braceless_bodies(source)
    if laid_out != source or not bodies:
        return source, 0
    lines = source.split('\n')
    closers = {}
    # Innermost (last) headers first, so that their braces close first.
    for end in sorted(bodies, reverse=True):
        start, col, last = bodies[end]
        closers.setdefault(last, []).append(' ' * _indent_of(lines[start]) + '} ' + _MARK)
        lines[end] = lines[end][:col] + ' { ' + _MARK + lines[end][col:]
    out = []
    for n, line in enumerate(lines):
        out.append(line)
        out.extend(closers.get(n, ()))
    return '\n'.join(out), len(bodies)


def remove_temporary_braces(source, count):
    """Undoes add_temporary_braces. Returns None if the linter didn't keep
    every marked brace recognizable."""
    source, closed = _MARKED_CLOSE_RE.subn('', source)
    source, opened = _MARKED_OPEN_RE.subn('', source)
    if opened != count or closed != count or _MARK in source:
        return None
    return source


def fix_block_layout(source):
    return fix_braceless_bodies(
        fix_block_body_indentation(fix_closing_brace_indentation(source)))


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
    def lint(source):
        return _run_linter(source, config_path, npm_groovy_lint_path,
                           server_host, server_port)

    # Fixed up front as well: given a body more than 3 levels off, the
    # linter moves only its first lines, losing the relative layout.
    laid_out = fix_block_layout(content)
    braced, count = add_temporary_braces(laid_out)
    result = lint(braced)
    if count:
        restored = None
        if result.ok:
            restored = remove_temporary_braces(result.updated_source or braced, count)
        if restored is None:
            result = lint(laid_out)
        else:
            result.updated_source = restored
    if not result.ok:
        return result

    # Also runs when the linter had nothing to change: it doesn't report
    # misaligned `} catch` lines, over-indented closures or brace-less
    # bodies, so they'd otherwise never be fixed.
    fixed = fix_block_layout(result.updated_source or laid_out)
    result.updated_source = fixed if fixed != content else None
    return result


def _run_linter(content, config_path, npm_groovy_lint_path, server_host, server_port):
    """Runs npm-groovy-lint on `content` as is. Returns a LintResult."""
    tmp = tempfile.NamedTemporaryFile(
        mode='w', suffix='.groovy', delete=False, encoding='utf-8')
    tmp_path = tmp.name
    try:
        tmp.write(content)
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

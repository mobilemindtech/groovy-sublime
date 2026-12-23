"""Low-level wrapper around the `npm-groovy-lint` CLI.

Deliberately free of any `sublime.*` import so it can be exercised from a
plain `python3` shell for debugging, independent of the editor:

    python3 groovy_lint_runner.py path/to/config.json path/to/file.groovy
"""

import json
import os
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


def _match_code_braces(source):
    """Pairs up the `{`/`}` that are real code, skipping comments, strings
    ('', "", ''', \"\"\") and the literal parts of GStrings, while still
    following code inside `${ ... }` interpolations (which may hold closures).

    Returns a list of (open_offset, close_offset), or None when the braces
    don't balance (unterminated string, stray brace...), so callers can bail
    out instead of guessing. Slashy strings (/regex/) are not recognised;
    a brace inside one is rare enough to accept the bail-out.
    """
    pairs = []
    braces = []    # offsets of open code `{`, innermost last
    # Mode stack. 'code' entries opened by `${` remember the string they
    # interrupt, so its closing `}` resumes scanning that string.
    modes = [('code', None)]
    i, n = 0, len(source)
    while i < n:
        mode, quote = modes[-1]
        c = source[i]
        if mode == 'code':
            if source.startswith('//', i):
                nl = source.find('\n', i)
                i = n if nl == -1 else nl
                continue
            if source.startswith('/*', i):
                end = source.find('*/', i + 2)
                if end == -1:
                    return None
                i = end + 2
                continue
            if c in ('"', "'"):
                q = c * 3 if source.startswith(c * 3, i) else c
                modes.append(('string', q))
                i += len(q)
                continue
            if c == '{':
                braces.append(i)
                modes.append(('code', None))
            elif c == '}':
                if len(modes) < 2 or not braces:
                    return None
                pairs.append((braces.pop(), i))
                modes.pop()
                if quote is not None:
                    # `}` closing a `${` interpolation: braces[] holds the
                    # `$` position, not a real code brace -- drop that pair.
                    pairs.pop()
            i += 1
        else:
            if c == '\\':
                i += 2
                continue
            if source.startswith(quote, i):
                modes.pop()
                i += len(quote)
                continue
            if quote[0] == '"' and source.startswith('${', i):
                braces.append(i)
                modes.append(('code', quote))
                i += 2
                continue
            i += 1
    if len(modes) != 1 or braces:
        return None
    return pairs


_CLOSING_ONLY_LINES = ('}', '})', '});')


def fix_closing_brace_indentation(source):
    """Re-indents lines holding only a closing brace (`}`, `})`, `});`) to the
    indentation of the line that opened that block.

    This is what npm-groovy-lint's own IndentationClosingBraces fix intends to
    do -- it always runs under --format and can't be disabled from the config
    -- but it only checks *whether* a line contains `{`/`}`, not how many.
    A line like `if (!list.any { x -> x.ok }) {` (two opens, one close)
    throws its matching off, and every closing brace after it ends up
    dedented to the wrong block. Running this afterwards on the same lines
    undoes that. Returns `source` unchanged if the braces can't be paired.
    """
    pairs = _match_code_braces(source)
    if pairs is None:
        return source

    line_starts = [0]
    for idx, ch in enumerate(source):
        if ch == '\n':
            line_starts.append(idx + 1)

    def line_of(offset):
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if line_starts[mid] <= offset:
                lo = mid
            else:
                hi = mid - 1
        return lo

    lines = source.split('\n')
    original_lines = list(lines)
    for open_off, close_off in pairs:
        close_line = line_of(close_off)
        text = lines[close_line]
        if text.strip() not in _CLOSING_ONLY_LINES:
            continue
        if close_off != line_starts[close_line] + (len(text) - len(text.lstrip())):
            continue  # the `}` on this line isn't the first non-blank char
        opener = original_lines[line_of(open_off)]
        indent = opener[:len(opener) - len(opener.lstrip())]
        lines[close_line] = indent + text.lstrip()
    return '\n'.join(lines)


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
        if updated_source:
            updated_source = fix_closing_brace_indentation(updated_source)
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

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
        except Exception as e:
            return LintResult(False, stdout=stdout, stderr=stderr,
                               error="failed to parse npm-groovy-lint output: %s" % e)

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

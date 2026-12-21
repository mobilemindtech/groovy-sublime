"""Lightweight, regex-based Groovy symbol extractor.

No JVM/Groovy compiler involved on purpose (see plan): this is a best-effort
scanner good enough to power name-based autocomplete and goto-definition. It
does NOT resolve types -- it only extracts declarations (package, imports,
classes/interfaces/traits/enums, methods, fields) with their source
line/column, and a parent/child relationship between a class and its members.

Pure Python, no `sublime.*` import, so it can be run and debugged standalone:

    python3 groovy_parser.py path/to/file.groovy
"""

import json
import re
import sys


CONTROL_KEYWORDS = {
    'if', 'for', 'while', 'switch', 'catch', 'synchronized', 'else', 'do',
    'try', 'finally', 'return', 'new', 'throw', 'assert', 'this', 'super',
    'class', 'interface', 'trait', 'enum', 'import', 'package',
}

CLASS_RE = re.compile(
    r'^[ \t]*(?:@\w+(?:\([^)]*\))?\s+)*'          # annotations (discarded, may be on their own line)
    r'(?:(?:public|private|protected|static|final|abstract)\s+)*'  # modifiers (discarded)
    r'\b(class|interface|trait|enum)\s+(\w+)',
    re.MULTILINE)

PACKAGE_RE = re.compile(r'^[ \t]*package\s+([\w.]+)\s*;?\s*$', re.MULTILINE)

IMPORT_RE = re.compile(
    r'^[ \t]*import\s+(static\s+)?([\w.]+(?:\.\*)?)\s*(?:as\s+(\w+))?\s*;?\s*$',
    re.MULTILINE)

# Note: annotations use `\s+` (not `[ \t]`) between/after them so a standalone
# annotation line (e.g. "@Field" alone, declaration on the next line) is
# still part of the same logical match instead of leaking the declaration
# below it, or the annotation's own line, into the sibling-symbol scan.
METHOD_RE = re.compile(
    r'^[ \t]*(?:@\w+(?:\([^)]*\))?\s+)*'         # annotations (discarded)
    r'((?:(?:public|private|protected|static|final|abstract|synchronized)\s+)*)'  # 1: modifiers blob
    r'(?:(def)\s+|([\w.\[\]<>]+)\s+)?'           # 2: 'def' literal / 3: explicit type
    r'(\w+)\s*'                                  # 4: method name
    r'\(([^()]*)\)'                              # 5: params (no nested parens)
    r'(?:\s*throws\s+[\w.,\s]+)?'
    r'\s*(\{|;)',                                # 6: body-open or abstract decl
    re.MULTILINE)

FIELD_RE = re.compile(
    r'^[ \t]*(?:@(\w+)(?:\([^)]*\))?\s+)*'       # 1: (last) annotation name
    r'((?:(?:public|private|protected|static|final)\s+)*)'  # 2: modifiers blob
    r'(?:(def)\s+|([\w.\[\]<>]+)\s+)?'           # 3: 'def' literal / 4: explicit type
    r'(\w+)\s*'                                  # 5: field name
    r'(?:=\s*[^;\n]+)?'                          # initializer (discarded)
    r'\s*;?\s*$',
    re.MULTILINE)


def parse_source(source, file_path=None):
    """Returns a dict: {package, imports, symbols, file_path}.

    Each symbol is a dict with keys: kind, name, qualified_name,
    parent_index (index into this same symbols list, or None -- the caller
    maps this to a real DB id), return_type, field_type, modifiers, params,
    extends_name, implements_names, line, col.

    Never raises for malformed/partial code: unmatched regions are simply
    left unindexed.
    """
    masked = _mask_source(source)
    package = _parse_package(masked)
    imports = _parse_imports(masked)
    symbols = []
    _process_range(masked, 0, len(masked), None, symbols)
    _fill_qualified_names(package, symbols)
    return {
        'package': package,
        'imports': imports,
        'symbols': symbols,
        'file_path': file_path,
    }


# ---------------------------------------------------------------------------
# Comment/string masking ("blanking"): replace comments and string literals
# with spaces (keeping newlines intact) so declaration regexes below never
# match text that only *looks* like a declaration inside a comment or string.
# ---------------------------------------------------------------------------

def _mask_source(source):
    n = len(source)
    out = list(source)

    def blank(a, b):
        for k in range(a, b):
            if out[k] != '\n':
                out[k] = ' '

    i = 0
    while i < n:
        c = source[i]

        if c == '/' and i + 1 < n and source[i + 1] == '/':
            j = source.find('\n', i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
            continue

        if c == '/' and i + 1 < n and source[i + 1] == '*':
            j = source.find('*/', i + 2)
            j = n if j == -1 else j + 2
            blank(i, j)
            i = j
            continue

        if source.startswith('"""', i) or source.startswith("'''", i):
            quote = source[i:i + 3]
            j = source.find(quote, i + 3)
            j = n if j == -1 else j + 3
            blank(i, j)
            i = j
            continue

        if c == '"' or c == "'":
            j = i + 1
            while j < n:
                if source[j] == '\\':
                    j += 2
                    continue
                if source[j] == c:
                    j += 1
                    break
                if source[j] == '\n':
                    break  # unterminated on this line, stop masking here
                j += 1
            blank(i, j)
            i = j
            continue

        i += 1

    return ''.join(out)


def _line_col(masked, pos):
    line = masked.count('\n', 0, pos) + 1
    last_nl = masked.rfind('\n', 0, pos)
    col = pos - last_nl - 1 if last_nl != -1 else pos
    return line, col


def _find_matching_brace(masked, brace_pos, end):
    depth = 0
    i = brace_pos
    while i < end:
        if masked[i] == '{':
            depth += 1
        elif masked[i] == '}':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _subtract_ranges(start, end, consumed):
    """Gaps in [start, end) not covered by any (s, e) in `consumed`."""
    gaps = []
    cur = start
    for s, e in sorted(consumed):
        if s > cur:
            gaps.append((cur, min(s, end)))
        cur = max(cur, e)
        if cur >= end:
            break
    if cur < end:
        gaps.append((cur, end))
    return gaps


# ---------------------------------------------------------------------------
# package / import
# ---------------------------------------------------------------------------

def _parse_package(masked):
    m = PACKAGE_RE.search(masked)
    return m.group(1) if m else None


def _parse_imports(masked):
    imports = []
    for m in IMPORT_RE.finditer(masked):
        line, _ = _line_col(masked, m.start())
        imports.append({
            'import_path': m.group(2),
            'is_static': bool(m.group(1)),
            'alias': m.group(3),
            'line': line,
        })
    return imports


# ---------------------------------------------------------------------------
# class / interface / trait / enum spans (brace-balanced)
# ---------------------------------------------------------------------------

def _parse_extends_implements(header_text):
    header_text = re.sub(r'<[^<>]*>', '', header_text)  # strip generics
    extends_name = None
    implements_names = None

    m = re.search(r'\bextends\s+([\w.]+(?:\s*,\s*[\w.]+)*)', header_text)
    if m:
        parts = [p.strip() for p in m.group(1).split(',') if p.strip()]
        if parts:
            extends_name = parts[0]
            if len(parts) > 1:  # interface extending multiple interfaces
                implements_names = parts[1:]

    m2 = re.search(r'\bimplements\s+([\w.]+(?:\s*,\s*[\w.]+)*)', header_text)
    if m2:
        parts = [p.strip() for p in m2.group(1).split(',') if p.strip()]
        implements_names = (implements_names or []) + parts

    return extends_name, implements_names


def _find_class_spans(masked, start, end):
    spans = []
    pos = start
    while True:
        m = CLASS_RE.search(masked, pos, end)
        if not m:
            break
        brace_pos = masked.find('{', m.end(), end)
        if brace_pos == -1:
            pos = m.end()
            continue
        header_text = masked[m.end():brace_pos].replace('\n', ' ')
        extends_name, implements_names = _parse_extends_implements(header_text)
        body_end = _find_matching_brace(masked, brace_pos, end)
        if body_end is None:
            body_end = end
        spans.append({
            'kind': m.group(1),
            'name': m.group(2),
            'header_start': m.start(),
            'body_start': brace_pos + 1,
            'body_end': body_end,
            'extends_name': extends_name,
            'implements_names': implements_names,
        })
        pos = body_end + 1
    return spans


def _new_symbol(**kwargs):
    base = {
        'kind': None, 'name': None, 'parent_index': None,
        'qualified_name': None, 'return_type': None, 'field_type': None,
        'modifiers': None, 'params': None, 'extends_name': None,
        'implements_names': None, 'line': None, 'col': None,
    }
    base.update(kwargs)
    return base


def _process_range(masked, start, end, parent_index, symbols):
    class_spans = _find_class_spans(masked, start, end)

    span_indices = []
    for span in class_spans:
        line, col = _line_col(masked, span['header_start'])
        idx = len(symbols)
        symbols.append(_new_symbol(
            kind=span['kind'], name=span['name'], parent_index=parent_index,
            extends_name=span['extends_name'],
            implements_names=span['implements_names'],
            line=line, col=col))
        span_indices.append(idx)

    consumed = [(s['header_start'], s['body_end']) for s in class_spans]
    for gstart, gend in _subtract_ranges(start, end, consumed):
        _extract_members(masked, gstart, gend, parent_index, symbols)

    for span, idx in zip(class_spans, span_indices):
        _process_range(masked, span['body_start'], span['body_end'], idx, symbols)


# ---------------------------------------------------------------------------
# methods / fields
# ---------------------------------------------------------------------------

def _parse_params(params_str):
    if not params_str or not params_str.strip():
        return []
    cleaned = re.sub(r'<[^<>]*>', '', params_str)  # drop generics before splitting
    result = []
    for part in cleaned.split(','):
        part = re.sub(r'=.*$', '', part).strip()  # drop default value
        if not part:
            continue
        tokens = part.split()
        name = tokens[-1].lstrip('*')
        type_ = ' '.join(tokens[:-1]) if len(tokens) > 1 else None
        result.append({'name': name, 'type': type_})
    return result


def _extract_members(masked, start, end, parent_index, symbols):
    pos = start
    consumed = []
    while True:
        m = METHOD_RE.search(masked, pos, end)
        if not m:
            break
        name = m.group(4)
        if name in CONTROL_KEYWORDS:
            pos = m.end()
            continue

        header_start = m.start()
        if m.group(6) == '{':
            brace_pos = m.end() - 1
            body_end = _find_matching_brace(masked, brace_pos, end)
            if body_end is None:
                body_end = end
        else:
            body_end = m.end()

        line, col = _line_col(masked, header_start)
        return_type = None if m.group(2) else m.group(3)
        modifiers = ' '.join(m.group(1).split()) or None

        symbols.append(_new_symbol(
            kind='method', name=name, parent_index=parent_index,
            return_type=return_type, modifiers=modifiers,
            params=_parse_params(m.group(5)), line=line, col=col))

        consumed.append((header_start, body_end))
        pos = body_end + 1

    for gstart, gend in _subtract_ranges(start, end, consumed):
        _extract_fields(masked, gstart, gend, parent_index, symbols)


def _extract_fields(masked, start, end, parent_index, symbols):
    for m in FIELD_RE.finditer(masked, start, end):
        name = m.group(5)
        if name in CONTROL_KEYWORDS:
            continue

        line, col = _line_col(masked, m.start())
        field_type = None if m.group(3) else m.group(4)
        modifiers_parts = m.group(2).split()
        if m.group(1):
            modifiers_parts.insert(0, '@' + m.group(1))

        symbols.append(_new_symbol(
            kind='field', name=name, parent_index=parent_index,
            field_type=field_type, modifiers=' '.join(modifiers_parts) or None,
            line=line, col=col))


# ---------------------------------------------------------------------------
# qualified names (package.Class, Class.member) -- filled in a single forward
# pass since a symbol's parent_index always points to an earlier index
# (parents are always appended before their members/nested classes).
# ---------------------------------------------------------------------------

def _fill_qualified_names(package, symbols):
    prefix = package + '.' if package else ''
    for sym in symbols:
        parent_index = sym.get('parent_index')
        if parent_index is not None:
            parent = symbols[parent_index]
            parent_qn = parent.get('qualified_name') or parent['name']
            sym['qualified_name'] = parent_qn + '.' + sym['name']
        else:
            sym['qualified_name'] = prefix + sym['name']


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print("usage: python3 groovy_parser.py <file.groovy>")
        sys.exit(1)
    with open(sys.argv[1], 'r', encoding='utf-8') as f:
        content = f.read()
    print(json.dumps(parse_source(content, sys.argv[1]), indent=2))

"""Parse GitLab CI YAML with source locations, using the Python standard library."""
import math
import re
from bisect import bisect_right
from dataclasses import dataclass


@dataclass(frozen=True)
class ParseIssue:
    filename: str
    line: int
    column: int
    severity: str
    code: str
    message: str


@dataclass
class Document:
    data: object
    marks: dict


@dataclass(frozen=True)
class Reference:
    path: tuple


@dataclass
class Node:
    value: object
    offset: int


class SyntaxProblem(ValueError):
    pass


_BOOL = {"true": True, "yes": True, "on": True, "false": False, "no": False, "off": False}
_INTEGER = re.compile(r"[-+]?(?:0|[1-9][\d_]*|0[0-7_]+|0x[\da-fA-F_]+|0b[01_]+)\Z", re.ASCII)
_FLOAT = re.compile(r"[-+]?(?:(?:\d[\d_]*\.[\d_]*|\.\d[\d_]*)(?:[eE][-+]?\d+)?|\d+[eE][-+]\d+)\Z", re.ASCII)
_ESCAPES = {"0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n", "v": "\v",
            "f": "\f", "r": "\r", "e": "\x1b", '"': '"', "/": "/", "\\": "\\",
            " ": " ", "\t": "\t", "_": "\xa0", "N": "\x85", "L": "\u2028", "P": "\u2029"}
_BAD_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")
_MARKER = re.compile(r"^(---|\.\.\.)(?=[ \t\n]|$)", re.M)
_PROPERTY = re.compile(r"[^\s,\[\]{}]+")
_FLOW_SPACE = re.compile(r"(?:[\t \n]+|\#[^\n]*)+")


def scalar(text):
    lower = text.lower()
    if text in ("", "~", "null", "Null", "NULL"):
        return None
    if lower in _BOOL and text in (lower, lower.upper(), lower.capitalize()):
        return _BOOL[lower]
    if _INTEGER.fullmatch(text):
        digits = text.lstrip("+-").replace("_", "")
        base = 16 if digits.startswith("0x") else 2 if digits.startswith("0b") else 8 if digits.startswith("0") else 10
        try:
            return int(text.replace("_", ""), base)
        except ValueError:
            raise SyntaxProblem("Invalid integer.") from None
    if _FLOAT.fullmatch(text):
        number = float(text.replace("_", ""))
        if math.isfinite(number):
            return number
        raise SyntaxProblem("Use a finite floating-point value.")
    if lower.lstrip("+-") in (".inf", ".nan"):
        raise SyntaxProblem("Use a finite number or quote the value.")
    if re.fullmatch(r"\d{4}-\d\d-\d\d(?:[Tt ].*)?", text):
        raise SyntaxProblem("Quote dates and timestamps to use them as strings.")
    return text


class Reader:
    def __init__(self, text, filename):
        self.text = text
        self.filename = filename
        self.starts = [0] + [m.end() for m in re.finditer("\n", text)]
        self.pos = 0
        self.end = len(text)
        self.anchors = {}
        self.issues = []
        self.merged_keys = 0
        self.skipped_comment = False

    def location(self, offset):
        line = bisect_right(self.starts, offset)
        return line, offset - self.starts[line - 1] + 1

    def fail(self, message, at=None):
        if at is not None:
            self.pos = at
        raise SyntaxProblem(message)

    def issue(self, at, severity, code, message):
        self.issues.append(ParseIssue(self.filename, *self.location(at), severity, code, message))

    def peek(self):
        return self.text[self.pos] if self.pos < self.end else ""

    def line_end(self):
        end = self.text.find("\n", self.pos, self.end)
        return self.end if end < 0 else end

    def horizontal(self):
        while self.peek() in (" ", "\t"):
            self.pos += 1

    def next_content(self):
        """Advance past complete comment/blank lines; return the next indentation."""
        self.skipped_comment = False
        while self.pos < self.end:
            start = self.pos
            self.horizontal()
            c = self.peek()
            if c not in ("", "#", "\n"):
                tab = self.text.find("\t", start, self.pos)
                if tab >= 0:
                    self.fail("A tab cannot indent a YAML node.", tab)
                return self.location(self.pos)[1] - 1
            self.skipped_comment |= c == "#"
            self.pos = min(self.line_end() + 1, self.end)
        return -1

    def end_line(self):
        start = self.pos
        self.horizontal()
        comment = self.peek() == "#" and self.pos > start
        if comment:
            self.pos = self.line_end()
        if self.peek() == "\n":
            self.pos += 1
        elif self.peek():
            self.fail("Unexpected content after the YAML value.")
        return comment

    def block_colon(self):
        """Find a simple block key's separator. Quotes inside plain keys are literal."""
        end = self.line_end()
        if self.peek() in ("[", "{", "!", "&", "*", "|", ">"):
            return None
        if self.peek() in ("'", '"'):
            start = self.pos
            self.quoted()
            self.horizontal()
            end_quote = self.pos
            self.pos = start
            if end_quote < end and self.text[end_quote] == ":" and self.separated(end_quote + 1):
                return end_quote
            return None
        for at in range(self.pos, end):
            char = self.text[at]
            if char == "#" and (at == self.pos or self.text[at - 1].isspace()):
                break
            if char == ":" and self.separated(at + 1):
                return at
        return None

    def separated(self, pos):
        return pos >= self.end or self.text[pos] in " \t\n"

    def dash(self):
        return self.peek() == "-" and self.separated(self.pos + 1)

    def block(self, indent, expected):
        start = self.pos
        sequence = self.dash()
        if not sequence and self.block_colon() is None:
            return self.block_value(indent)
        if indent != expected:
            self.issue(start, "warning", "yaml-indent", f"Use {expected} spaces at this level (found {indent}).")
        result = [] if sequence else {}
        seen = {}
        while self.pos < self.end:
            entry = self.pos
            if sequence:
                if not self.dash():
                    break
                self.pos += 1
                self.horizontal()
                result.append(self.block_value(indent, compact=True))
            else:
                colon = self.block_colon()
                if colon is None:
                    break
                raw = self.text[entry:colon].rstrip()
                key = self.key(raw, entry)
                self.pos = colon + 1
                self.horizontal()
                node = self.block_value(indent, indentless=True)
                self.put(result, seen, key, raw == "<<", entry, node)
            if self.pos >= self.end:
                break
            actual = self.location(self.pos)[1] - 1
            if actual > indent:
                self.fail("Unexpected indentation.")
            if actual < indent:
                break
        return Node(result, start)

    def key(self, raw, at):
        if not raw:
            self.fail("Empty mapping keys are unsupported.", at)
        if raw[0] in "\"'":
            self.pos = at
            return self.quoted()
        if raw[0] in "?%@`" and (raw[0] != "?" or raw == "?" or raw[1].isspace()):
            self.fail("Unsupported mapping key syntax.", at)
        value = scalar(raw)
        if type(value) not in (str, int):
            self.fail("Quote this mapping key to use it as a name.", at)
        return str(value)

    def put(self, mapping, seen, key, merge, at, node):
        identity = (key, merge)
        if identity in seen:
            self.issue(at, "error", "yaml-duplicate-key",
                       f"Key {key!r} was already defined on line {self.location(seen[identity])[0]}.")
        seen[identity] = at
        if not merge:
            mapping[key] = Node(node.value, at)
            return
        sources = node.value if isinstance(node.value, list) else [node]
        for source in reversed(sources):
            if not isinstance(source.value, dict):
                self.fail("A merge key requires a mapping or sequence of mappings.", at)
            self.merged_keys += len(source.value)
            if self.merged_keys > 200000:
                self.fail("Document exceeds 200,000 merged YAML keys.", at)
            mapping.update(source.value)

    def properties(self):
        anchor = tag = None
        while self.peek() in ("&", "!"):
            start = self.pos
            match = _PROPERTY.match(self.text, start, self.end)
            name = match.group()
            self.pos = match.end()
            if name.startswith("&") and len(name) > 1 and anchor is None:
                anchor = name[1:]
                # A self-reference cannot be materialized as CI configuration.
                self.anchors.pop(anchor, None)
            elif name in ("!reference", "!!str", "!!int", "!!bool", "!!null", "!!float", "!!map", "!!seq") and tag is None:
                tag = name
            else:
                self.fail("Unknown or duplicate YAML node property.", start)
            self.horizontal()
        return anchor, tag

    def tagged(self, node, anchor, tag, raw, start):
        value = node.value
        if tag == "!reference":
            if not isinstance(value, list) or not value or any(type(n.value) is not str for n in value):
                self.fail("!reference requires a sequence of names.", start)
            value = Reference(tuple(n.value for n in value))
        elif tag == "!!str":
            if isinstance(value, (dict, list)):
                self.fail("!!str requires a scalar.", start)
            value = raw if type(value) is not str else value
        elif tag:
            if isinstance(value, str) and tag in ("!!bool", "!!null", "!!float", "!!int"):
                value = scalar(value)
            if tag == "!!float" and type(value) is int:
                try:
                    value = float(value)
                except OverflowError:
                    self.fail("Use a finite floating-point value.", start)
            required = {"!!int": int, "!!float": float, "!!null": type(None),
                        "!!bool": bool, "!!map": dict, "!!seq": list}[tag]
            if type(value) is not required:
                self.fail(f"Invalid value for {tag}.", start)
        node = Node(value, start)
        if anchor is not None:
            self.anchors[anchor] = node
        return node

    def block_value(self, parent, compact=False, indentless=False):
        start = self.pos
        anchor, tag = self.properties()
        value_start = self.pos
        c = self.peek()
        raw = ""
        if c in ("", "#", "\n"):
            self.pos = min(self.line_end() + 1, self.end)
            indent = self.next_content()
            if indent > parent or (indentless and indent == parent and self.dash()):
                node = self.block(indent, indent if indent == parent else parent + 2)
            else:
                node = Node(None, start)
        elif compact and (self.dash() or self.block_colon() is not None):
            node = self.block(self.location(self.pos)[1] - 1, parent + 2)
        elif c in ("|", ">"):
            node = Node(self.block_string(parent), start)
            self.next_content()
        else:
            plain = c not in ("[", "{", '"', "'", "*")
            if plain and self.block_colon() is not None:
                self.fail("A block mapping cannot begin here.")
            node = self.inline(flow=False, resolve=False)
            raw = self.text[value_start:self.pos].rstrip()
            comment = self.end_line()
            indent = self.next_content()
            if plain:
                parts = [raw]
                while indent > parent:
                    if comment or self.skipped_comment:
                        self.fail("Unexpected continuation after a comment.")
                    if self.dash() or self.block_colon() is not None:
                        self.fail("Unexpected nested collection after a scalar.")
                    line = self.location(self.pos)[0]
                    prev_line = self.location(value_start)[0]
                    parts.append("\n" * (line - prev_line - 1) if line > prev_line + 1 else " ")
                    value_start = self.pos
                    parts.append(self.plain(False))
                    comment = self.end_line()
                    indent = self.next_content()
                raw = "".join(parts)
                try:
                    value = raw if tag == "!!str" else scalar(raw)
                except SyntaxProblem as error:
                    self.fail(str(error), start)
                node = Node(value, start)
        return self.tagged(node, anchor, tag, raw, start)

    def block_string(self, parent):
        start = self.pos
        end = self.line_end()
        header = self.text[start:end]
        match = re.fullmatch(r"([|>])([+-]?[1-9]?|[1-9][+-])[ \t]*(?:[ \t]#.*)?", header)
        if not match:
            self.fail("Invalid block scalar header.")
        style, flags = match.groups()
        digit = next((int(c) for c in flags if c.isdigit()), None)
        indent = parent + digit if digit else None
        self.pos = min(end + 1, self.end)
        lines = []
        while self.pos < self.end:
            end = self.line_end()
            line = self.text[self.pos:end]
            spaces = len(line) - len(line.lstrip(" "))
            if line.strip(" "):
                if indent is None:
                    if spaces <= parent:
                        break
                    indent = spaces
                if spaces < indent:
                    break
            lines.append((line, end < self.end))
            self.pos = min(end + 1, self.end)
        chunks = [s[indent or 0:] for s, _ in lines]
        # A blank line between ordinary paragraphs consumes one folding break.
        # Blank lines adjoining more-indented text keep every break.
        next_nonempty = ""
        fold_before = set()
        for i in range(len(chunks) - 1, -1, -1):
            if chunks[i]:
                if next_nonempty and not next_nonempty[0].isspace():
                    fold_before.add(i)
                next_nonempty = chunks[i]
        result = []
        for i, (line, has_break) in enumerate(lines):
            current = chunks[i]
            result.append(current)
            if not has_break:
                continue
            separator = "\n"
            if style == ">" and current and not current[0].isspace() and i + 1 < len(chunks):
                following = chunks[i + 1]
                if following and not following[0].isspace():
                    separator = " "
                elif not following and i in fold_before:
                    separator = ""
            result.append(separator)
        value = "".join(result)
        if "-" in flags:
            return value.rstrip("\n")
        if "+" in flags or not value.endswith("\n"):
            return value
        return value.rstrip("\n") + "\n" if value.strip("\n") else ""

    def quoted(self):
        quote = self.peek()
        self.pos += 1
        pieces = []
        while self.pos < self.end:
            c = self.peek()
            self.pos += 1
            if c == quote:
                if quote == "'" and self.peek() == "'":
                    pieces.append("'")
                    self.pos += 1
                    continue
                return "".join(pieces)
            if c == "\n":
                while pieces and pieces[-1] in (" ", "\t"):
                    pieces.pop()
                pieces.append(self.fold_breaks())
            elif c == "\\" and quote == '"':
                escape = self.peek()
                if escape:
                    self.pos += 1
                if escape in _ESCAPES:
                    pieces.append(_ESCAPES[escape])
                elif escape in ("x", "u", "U"):
                    length = {"x": 2, "u": 4, "U": 8}[escape]
                    digits = self.text[self.pos:self.pos + length]
                    if len(digits) != length or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                        self.fail("Invalid Unicode escape.")
                    code = int(digits, 16)
                    if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
                        self.fail("Invalid Unicode code point.")
                    pieces.append(chr(code))
                    self.pos += length
                elif escape == "\n":
                    self.horizontal()
                else:
                    self.fail("Unknown YAML string escape.")
            else:
                pieces.append(c)
        self.fail("Unterminated quoted string.")

    def fold_breaks(self):
        count = 0
        self.horizontal()
        while self.peek() == "\n":
            self.pos += 1
            count += 1
            self.horizontal()
        return "\n" * count if count else " "

    def plain(self, flow):
        start = self.pos
        if self.peek() in ("@", "`", "%", ",", "]", "}") or (self.peek() in ("?", "-", ":") and self.separated(start + 1)):
            self.fail("Invalid start of a plain scalar.")
        while self.pos < self.end:
            c = self.peek()
            if c == "\n" or (flow and c in "[]{},"):
                break
            if c == "#" and (self.pos == start or self.text[self.pos - 1].isspace()):
                break
            if c == ":" and (self.separated(self.pos + 1) or
                             (flow and self.text[self.pos + 1:self.pos + 2] in (",", "}", "]", "[", "{"))):
                break
            self.pos += 1
        text = self.text[start:self.pos].rstrip()
        # Leave horizontal separation for the end-of-line/comment check.
        self.pos = start + len(text)
        if not text:
            self.fail("Expected a scalar.")
        return text

    def flow_space(self):
        match = _FLOW_SPACE.match(self.text, self.pos, self.end)
        if match:
            if self.peek() == "#" and self.pos and not self.text[self.pos - 1].isspace():
                self.fail("Separate a comment from the preceding value with whitespace.")
            self.pos = match.end()

    def inline(self, flow, resolve=True):
        start = self.pos
        c = self.peek()
        if c in ("[", "{"):
            return self.collection()
        if c in ("'", '"'):
            return Node(self.quoted(), start)
        if c == "*":
            self.pos += 1
            match = _PROPERTY.match(self.text, self.pos, self.end)
            if not match or match.group() not in self.anchors:
                self.fail("Unknown or recursive YAML alias.", start)
            self.pos = match.end()
            return Node(self.anchors[match.group()].value, start)
        if c in ("|", ">") and flow:
            self.fail("Block scalars require block context.")
        if c in ("&", "!") and flow:
            anchor, tag = self.properties()
            self.flow_space()
            begin = self.pos
            node = self.inline(True, resolve=tag != "!!str")
            return self.tagged(node, anchor, tag, self.text[begin:self.pos], start)
        raw = self.plain(flow)
        if flow:
            parts = [raw]
            while True:
                self.horizontal()
                if self.peek() != "\n":
                    break
                self.pos += 1
                separator = self.fold_breaks()
                if self.peek() in ("]", "}", ",", "#", ":", ""):
                    break
                parts.extend((separator, self.plain(True)))
            raw = "".join(parts)
        return Node(scalar(raw) if resolve else raw, start)

    def collection(self):
        start = self.pos
        mapping = self.peek() == "{"
        close = "}" if mapping else "]"
        result = {} if mapping else []
        seen = {}
        self.pos += 1
        self.flow_space()
        while self.peek() != close:
            at = self.pos
            if not self.peek():
                self.fail(f"Expected {close!r}.")
            item = self.inline(True)
            raw = self.text[at:self.pos].rstrip()
            self.flow_space()
            pair = self.peek() == ":"
            if pair or mapping:
                if type(item.value) not in (str, int):
                    self.fail("Expected a scalar mapping key.", at)
                if pair:
                    self.pos += 1
                    self.flow_space()
                node = Node(None, at) if not pair or self.peek() in (close, ",") else self.inline(True)
                target = result if mapping else {}
                self.put(target, seen if mapping else {}, str(item.value), raw == "<<", at, node)
                if not mapping:
                    result.append(Node(target, at))
            else:
                result.append(item)
            self.flow_space()
            if self.peek() == close:
                break
            if self.peek() != ",":
                self.fail(f"Expected ',' or {close!r}.")
            self.pos += 1
            self.flow_space()
        self.pos += 1
        return Node(result, start)

    def document(self, start, end):
        self.pos, self.end = start, end
        self.anchors.clear()
        self.merged_keys = 0
        indent = self.next_content()
        if indent < 0:
            return None
        root = self.block(indent, 0)
        if self.pos != self.end:
            self.fail("Unexpected content after the root node.")
        marks = {}

        def expand(node, path):
            if len(marks) >= 200000:
                self.fail("Document exceeds 200,000 expanded YAML nodes.", node.offset)
            marks[path] = self.location(node.offset)
            if isinstance(node.value, dict):
                return {k: expand(v, path + (k,)) for k, v in node.value.items()}
            if isinstance(node.value, list):
                return [expand(v, path + (i,)) for i, v in enumerate(node.value)]
            return node.value

        return Document(expand(root, ()), marks)


def parse_yaml(text: str, filename: str):
    """Return documents and diagnostics with one-based line and column numbers."""
    text = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    reader = Reader(text, str(filename))
    documents = []
    start = 0
    ended = False
    try:
        bad = _BAD_CHAR.search(text)
        if bad:
            reader.fail("Invalid control character in YAML.", bad.start())
        for marker in _MARKER.finditer(text):
            doc = reader.document(start, marker.start())
            if doc is not None:
                if ended:
                    reader.fail("Expected an explicit document start (---).", start)
                documents.append(doc)
            start = marker.end()
            ended = marker.group() == "..."
        doc = reader.document(start, len(text))
        if doc is not None:
            if ended:
                reader.fail("Expected an explicit document start (---).", start)
            documents.append(doc)
    except SyntaxProblem as error:
        reader.issue(reader.pos, "error", "yaml-syntax", str(error))
    except RecursionError:
        reader.issue(reader.pos, "error", "yaml-depth", "YAML nesting exceeds the reader limit.")
    return documents, reader.issues

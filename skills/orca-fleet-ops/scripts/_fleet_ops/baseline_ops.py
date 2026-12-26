"""Conservative scalar edits. All offsets refer to the original UTF-8 bytes."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys

from _shared import _fleet_fs as fs


def guarded_read(path):
    fs.validate_no_link_ancestors(path)
    try:
        info = fs.ensure_single_hardlink(path)
    except FileNotFoundError:
        return b"", 0o600
    if os.name != "nt":
        fs.verify_private_owner_acl(path)
        if info.st_mode & 0o7077 or not info.st_mode & 0o400:
            raise ValueError("Expected a private user configuration file")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _json_index(data):
    # Decode once strictly for duplicates, nonfinite numbers and structural errors.
    root = fs.loads_strict_json(data.decode())
    if not isinstance(root, dict):
        raise ValueError("Expected JSON object")
    spans, ends = {}, {}
    token = re.compile(rb'"(?:\\.|[^"\\])*"|[^ \t\r\n,{}\[\]:]+|[{},\[\]:]')
    tokens = iter(token.finditer(data))

    def walk(first, key):
        last = first
        if first[0] in (b"{", b"["):
            obj = first[0] == b"{"
            last = next(tokens)
            count = 0
            while last[0] not in (b"}", b"]"):
                if count:
                    last = next(tokens)
                if obj:
                    name = json.loads(last[0])
                    next(tokens)
                else:
                    name = count
                walk(next(tokens) if obj else last, key + (name,))
                count += 1
                last = next(tokens)
            if obj:
                ends[key] = (last.start(), count)
        spans[key] = first.start(), last.end()

    walk(next(tokens), ())
    return spans, ends


_KEY = rb"[A-Za-z0-9_-]+(?:[.][A-Za-z0-9_-]+)*"
_STRING = rb"""(?:"(?:\\.|[^"\\\x00-\x1f\x7f])*"|'[^'\x00-\x1f\x7f]*')"""
_SCALAR = rb"(?:true|false|[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?|" + _STRING + rb")"
_ARRAY = rb"\[[ \t]*(?:" + _SCALAR + rb"[ \t]*(?:,[ \t]*" + _SCALAR + rb"[ \t]*)*(?:,[ \t]*)?)?\]"
_LINE = re.compile(rb"(" + _KEY + rb")[ \t]*=[ \t]*(" + _SCALAR + rb"|" + _ARRAY + rb")[ \t]*(?:#.*)?")
_SEGMENT = rb"(?:[A-Za-z0-9_-]+|" + _STRING + rb")"
_TABLE = re.compile(rb"\[[ \t]*(" + _SEGMENT + rb"(?:[ \t]*\.[ \t]*" + _SEGMENT + rb")*)[ \t]*\][ \t]*(?:#.*)?")


_ESCAPES = {"b": "\b", "t": "\t", "n": "\n", "f": "\f", "r": "\r", '"': '"', "\\": "\\"}
_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")


def _decode_basic_string(token):
    # The token grammar already checked delimiters and raw characters.
    text = token[1:-1].decode()
    parts = []
    start = 0
    while True:
        slash = text.find("\\", start)
        if slash < 0:
            parts.append(text[start:])
            return "".join(parts)
        parts.append(text[start:slash])
        escape = text[slash + 1:slash + 2]
        start = slash + 2
        if escape in _ESCAPES:
            parts.append(_ESCAPES[escape])
        elif escape in ("u", "U"):
            width = 4 if escape == "u" else 8
            digits = text[start:start + width]
            if len(digits) != width or not re.fullmatch("[0-9a-fA-F]+", digits):
                raise ValueError("Invalid TOML Unicode escape")
            scalar = int(digits, 16)
            if scalar > 0x10FFFF or 0xD800 <= scalar <= 0xDFFF:
                raise ValueError("Invalid TOML Unicode scalar")
            parts.append(chr(scalar))
            start += width
        else:
            raise ValueError("Invalid TOML escape")


def _segment(token):
    if token.startswith(b'"'):
        return _decode_basic_string(token)
    if token.startswith(b"'"):
        return token[1:-1].decode()
    return token.decode()


def _toml_index(data):
    text = data.decode()
    if sys.version_info >= (3, 11):
        import tomllib
        tomllib.loads(text)
    spans, ends = {}, {}
    section = ()
    offset = 0
    for raw in data.split(b"\n"):
        line = raw
        if offset + len(raw) < len(data) and raw.endswith(b"\r"):
            line = raw[:-1]
        if _CONTROL.search(line):
            raise ValueError("Invalid TOML control character")
        line = line.lstrip(b" \t")
        table = _TABLE.fullmatch(line)
        if table:
            ends[section] = (offset, 0)
            section = tuple(_segment(part) for part in re.findall(_SEGMENT, table[1]))
            if (section in ends or section in spans
                    or any(key[:len(section)] == section for key in spans)):
                raise ValueError("Repeated TOML table")
        elif line and not line.startswith(b"#"):
            match = _LINE.fullmatch(line)
            if not match:
                raise ValueError("Unsupported TOML structure")
            key = section + tuple(match[1].decode().split("."))
            if key in spans or key in ends:
                raise ValueError("Duplicate TOML key")
            if any(key[:i] in ends for i in range(len(section) + 1, len(key))):
                raise ValueError("Dotted key redefines a TOML table")
            for token in re.findall(_SCALAR, match[2]):
                if token.startswith(b'"'):
                    _decode_basic_string(token)
                elif len(token.lstrip(b"+-")) > 4300 and not token.startswith(b"'"):
                    raise ValueError("TOML number too long")
            start = offset + len(raw) - len(raw.lstrip(b" \t"))
            spans[key] = start + match.start(2), start + match.end(2)
        offset += len(raw) + 1
    ends[section] = (len(data), 0)
    for key in (*spans, *ends):
        if any(key[:i] in spans for i in range(1, len(key))):
            raise ValueError("TOML scalar/table conflict")
    return spans, ends


def patch(data, values, toml):
    index = _toml_index if toml else _json_index
    if not toml and not data:
        data = b"{}\n"
    spans, ends = index(data)
    for name in values:
        if any(other.startswith(name + ".") for other in values):
            raise ValueError("Overlapping baseline keys")
    edits, additions, changed = [], {}, []
    for name, value in values.items():
        if not re.fullmatch(_KEY, name.encode()) or type(value) not in (bool, str, int):
            raise ValueError("Expected a scalar and a portable dotted key")
        key = tuple(name.split("."))
        encoded = json.dumps(value, ensure_ascii=False).encode()
        if toml and isinstance(value, str):
            encoded = encoded.replace(b"\x7f", b"\\u007f")
        if key in spans:
            start, end = spans[key]
            old = data[start:end]
            if old.startswith((b"{", b"[")):
                raise ValueError("Cannot replace a container")
            if toml and old.startswith(b'"'):
                current = _decode_basic_string(old)
            elif toml and old.startswith(b"'"):
                current = old[1:-1].decode()
            else:
                current = json.loads(old.removeprefix(b"+") if toml else old)
            if type(current) is type(value) and current == value:
                continue
            edits.append((start, end, encoded))
        else:
            prefix = key[:-1]
            while prefix not in ends:
                if prefix in spans:
                    raise ValueError("Cannot descend through a scalar")
                prefix = prefix[:-1]
            group = additions.setdefault(prefix, {})
            rest = key[len(prefix):]
            if toml:
                group[".".join(rest)] = encoded
            else:
                for part in rest[:-1]:
                    group = group.setdefault(part, {})
                group[rest[-1]] = value
        changed.append(name)
    for prefix, group in additions.items():
        pos, count = ends[prefix]
        if toml:
            newline = b"\r\n" if b"\r\n" in data else b"\n"
            chunk = newline if pos and data[pos-1:pos] != b"\n" else b""
            for name, value in group.items():
                chunk += name.encode() + b" = " + value + newline
        else:
            chunk = (b"," if count else b"") + json.dumps(group, ensure_ascii=False).encode()[1:-1]
        edits.append((pos, pos, chunk))
    for start, end, replacement in sorted(edits, reverse=True):
        data = data[:start] + replacement + data[end:]
    if changed:
        index(data)
    return data, changed


def inspect_baselines(config, catalog, plan=None):
    results = {}
    for tool in config["safetyBaseline"]:
        item = catalog[tool]
        path = Path.home() / item["path"]
        try:
            data, mode = guarded_read(path)
            if not path.exists() and not shutil.which(tool):
                results[tool] = {"status": "not_configured"}
                continue
            values = {**item["values"], **config.get("baselineValues", {}).get(tool, {})}
            updated, changed = patch(data, values, path.suffix == ".toml")
            results[tool] = dict(changed=changed)
            if plan is not None and changed:
                plan.file(path, updated, mode, original=data if path.exists() else None)
        except (ValueError, OSError, TypeError, RecursionError) as exc:
            if plan is not None:
                raise
            results[tool] = dict(status="indeterminate", reason=str(exc))
    return results

"""Bounded JSON repair for model text. Routing and permissions remain the caller's job."""

import ast
import json
import re


LEXEME = re.compile(r'''"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[“”‘’]|[^"'“”‘’]+''')
KEY = re.compile(r'([{,]\s*)([a-zA-Z_][a-zA-Z_0-9]*)(?=\s*:)')
FENCE = re.compile(r'^\s*```(?:jsonl?|javascript|python)?\s*$', re.IGNORECASE | re.MULTILINE)
ALIASES = {"trace_id": "trace", "text": "content", "message": "content", "answer": "content"}
TRACE_PATH = re.compile(r"(?:0|[1-9][0-9]{0,17})(?:\.(?:0|[1-9][0-9]{0,17})){1,5}")
PAYLOAD_KEY = re.compile(r'"(?P<key>content|text|message|answer|summary|new|old|query)"\s*:\s*"')
OTHER_FIELD = re.compile(r'"\s*,\s*(?:["\'][a-zA-Z_][\w-]*["\']|[a-zA-Z_][\w-]*)\s*:')
OTHER_OBJECT = re.compile(r'"\s*,?\s*}\s*,?\s*{')
JSON_ESCAPE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')


class AmbiguousJSON(ValueError):
    pass


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise AmbiguousJSON(f"Duplicate key: {key}")
        result[key] = value
    return result


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def load(text):
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject_constant)


def punctuation(text):
    """Repair common punctuation outside strings and translate Python-style literals."""
    pieces = []
    previous = 0
    for match in LEXEME.finditer(text):
        if match.start() != previous:
            raise ValueError("Incomplete quoted string")
        previous = match.end()
        part = match.group()
        if part.startswith('"'):
            pieces.append(part)
        elif part.startswith("'"):
            pieces.append(json.dumps(ast.literal_eval(part), ensure_ascii=False))
        elif part not in {"“", "”", "‘", "’"}:
            part = part.translate(str.maketrans("：，｛｝", ":,{}"))
            pieces.append(re.sub(r'\b(True|False|None)\b',
                                 lambda m: {"True": "true", "False": "false", "None": "null"}[m[0]], part))
        else:
            raise ValueError("Ambiguous quotation mark")
    if previous != len(text):
        raise ValueError("Incomplete quoted string")
    patched = "".join(pieces)
    # Introduce quotes only for unquoted keys and remove trailing separators outside strings.
    return "".join(
        part if part.startswith('"') else re.sub(r',(?=\s*[]}]|\s*$)', "", KEY.sub(r'\1"\2"', part))
        for part in re.findall(r'"(?:\\.|[^"\\])*"|[^"]+', patched)
    )


def repaired_value(value):
    if isinstance(value, dict):
        return value, False
    if not isinstance(value, str):
        raise ValueError("Expected JSON text or an object")
    stripped = value.strip()
    candidate = FENCE.sub("", stripped).strip()
    try:
        return load(candidate), candidate != stripped
    except (json.JSONDecodeError, ValueError) as error:
        if isinstance(error, AmbiguousJSON):
            raise
        try:
            return load(punctuation(candidate)), True
        except (ValueError, SyntaxError) as repaired_error:
            if isinstance(repaired_error, AmbiguousJSON):
                raise
            return recover_final_text(candidate), True


def recover_final_text(text):
    """Repair literal newlines or quotes in the final free-text field only."""
    end = re.search(r'"\s*,?\s*}\s*$', text)
    if not end:
        raise ValueError("Incomplete JSON object")
    for match in PAYLOAD_KEY.finditer(text, 0, end.start()):
        # The prefix must independently parse as an object up through this field.
        try:
            safe = load(text[:match.end()] + '"}')
        except json.JSONDecodeError:
            continue
        body = text[match.end():end.start()]
        for pattern in (OTHER_FIELD, OTHER_OBJECT):
            for boundary in pattern.finditer(body):
                preceding = body[:boundary.start()]
                if (len(preceding) - len(preceding.rstrip("\\"))) % 2 == 0:
                    raise ValueError("Ambiguous boundary between free text and another field or object")
        key = match["key"]
        cursor = 0
        escaped = []
        for sequence in JSON_ESCAPE.finditer(body):
            escaped.append(json.dumps(body[cursor:sequence.start()], ensure_ascii=False)[1:-1])
            escaped.append(sequence[0])
            cursor = sequence.end()
        escaped.append(json.dumps(body[cursor:], ensure_ascii=False)[1:-1])
        safe[key] = load('"' + ''.join(escaped) + '"')
        return safe
    raise ValueError("No unambiguous final free-text field")


def object_spans(text):
    """Yield closed outer objects for line recovery, excluding nested objects and text in strings."""
    depth = 0
    quote = None
    escape = False
    start = 0
    for index, letter in enumerate(text):
        if quote:
            if escape:
                escape = False
            elif letter == "\\":
                escape = True
            elif letter == quote:
                quote = None
            continue
        if depth and letter in {'"', "'"}:
            quote = letter
        elif letter in "{｛":
            if depth == 0:
                start = index
            depth += 1
        elif letter in "}｝" and depth:
            depth -= 1
            if depth == 0:
                yield start, index + 1


def integer(value):
    if type(value) is int:
        return value
    if isinstance(value, str) and len(value) <= 20 and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        return int(value)
    raise ValueError("Expected integer")


def boolean(value):
    if type(value) is bool:
        return value
    if type(value) is int and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        if value.strip().casefold() in {"true", "1"}:
            return True
        if value.strip().casefold() in {"false", "0"}:
            return False
    raise ValueError("Expected boolean")


def reply(record):
    if not isinstance(record, dict):
        raise ValueError("Expected a reply object")
    result = {}
    for key, value in record.items():
        canonical = ALIASES.get(key, key)
        if canonical not in {"trace", "content", "route", "to"} or canonical in result:
            raise ValueError(f"Unknown or conflicting field {key}")
        result[canonical] = value
    value = result.get("trace")
    trace = value.strip() if isinstance(value, str) and TRACE_PATH.fullmatch(value.strip()) else integer(value)
    content = result.get("content")
    if (type(trace) is int and trace <= 0) or not isinstance(content, str) or not content.strip():
        raise ValueError("Expected a trace and nonempty content")
    result["trace"] = trace
    if "route" in result:
        result["route"] = boolean(result["route"])
    return result


def replies(text):
    """Return valid objects with their original end lines, plus repair and rejection counts."""
    text = text or ""
    if not text.strip():
        return [], 0, 0
    parsed, repairs, rejected = [], 0, 0

    def append(records, line, repaired):
        nonlocal repairs, rejected
        if isinstance(records, str) and records.lstrip().startswith(("{", "[")):
            try:
                records, _ = repaired_value(records)
            except (ValueError, SyntaxError, RecursionError):
                rejected += 1
                return
            repaired = True
        if isinstance(records, dict) and set(records) in ({"messages"}, {"replies"}):
            records = next(iter(records.values()))
            repaired = True
        if isinstance(records, list):
            for record in records:
                append(record, line, True)
            return
        try:
            normalized = reply(records)
        except ValueError:
            rejected += 1
            return
        repairs += repaired or normalized != records or any(
            type(normalized[k]) is not type(records.get(k)) for k in normalized
        )
        parsed.append((normalized, line))

    # Canonical JSONL keeps original offsets and isolates malformed records.
    lines = list(enumerate(text.split("\n")))
    if all(not row.strip() or row.lstrip().startswith(("{", "｛")) for _, row in lines):
        for index, row in lines:
            if row.strip():
                try:
                    value, repaired = repaired_value(row)
                    append(value, index, repaired)
                except (ValueError, SyntaxError, RecursionError):
                    rejected += 1
        if parsed or len(lines) == 1 or not any(row.strip() == "}" for _, row in lines):
            return parsed, repairs, rejected
        rejected = 0

    try:
        value, repaired = repaired_value(text)
    except (ValueError, SyntaxError, RecursionError):
        # Whole-response wrappers, commentary and multiline objects can be handled separately.
        spans = list(object_spans(text))
        if not spans:
            return [], 0, 1
        previous = line = 0
        for start, end in spans:
            line += text.count("\n", previous, end)
            try:
                value, _ = repaired_value(text[start:end])
                append(value, line, True)
            except (ValueError, SyntaxError, RecursionError):
                rejected += 1
            previous = end
        if text[previous:].strip().strip("`]").strip():
            rejected += 1
    else:
        append(value, text.count("\n"), repaired)
    return parsed, repairs, rejected


def arguments(call, fields):
    function = call["function"]
    name = function["name"].strip().casefold()
    _, required, optional = fields[name]
    raw = function.get("arguments", {})
    args, repaired = repaired_value({} if raw == "" and not required else raw)
    if isinstance(args, dict) and set(args) == {"arguments"} and isinstance(args["arguments"], dict):
        args, repaired = args["arguments"], True
    schema = required | optional
    if not isinstance(args, dict) or not required.keys() <= args.keys() <= schema.keys():
        raise ValueError("Bad tool arguments")
    normalized = {}
    for key, value in args.items():
        if value is None and key in optional:
            continue
        if schema[key] == "integer":
            value = integer(value)
        elif schema[key] == "boolean":
            value = boolean(value)
        elif not isinstance(value, str):
            raise ValueError(f"Expected text for {key}")
        normalized[key] = value
    return name, normalized, repaired or normalized != args or name != function["name"]

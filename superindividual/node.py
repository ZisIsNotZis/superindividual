"""A single cognitive node and its durable JSONL trajectory."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
from time import time

from . import node_context, protocol


SYSTEM = """You are agent {entity}. The lines in each user message come from separate people
talking privately with you. The timestamps are UTC. Use earlier turns to maintain each
person's conversation. Reply to direct questions. For casual disclosures reply only
if it helps. You may proactively message someone when credible, current information
would help their concrete plan. Distinguish similar people, venues and versions.
Qualify reports and check missing evidence. Keep ordinary replies thoughtful and
specific. You can read or update your own persistent notes using the tools.
Return one JSON object per outgoing message, with integer trace, integer to, and
string content. No wrapper, bullets or code fence. Use an empty final reply for
silence. Escape quotes and line breaks inside strings. Choose a trace from a
relevant incoming line. For example:
{{"trace":22,"to":5,"content":"Here is the answer."}}"""

CURRENT_SYSTEM = """You are node{entity}. Each trace line is an incoming message from its named speaker.
The heading shows previous generation end and current generation start. Trace time is when
the speaker spoke. Harness profile records and changes are facts supplied within this view.
Keep conversations separate when independent, and use corroborated connections when useful.
Reply once to each new trace. Acknowledge ordinary chat. Meet the requested depth on difficult
tasks. If a pending-reply notice appears, recover the referenced question from history if needed.
Reply with one JSON object per line: {{"trace":22,"content":"Here is the answer."}}.
The trace determines the recipient. To proactively contact someone, use a relevant trace they
sent. Add route:true only for peer consultation when available. This node has no peers.
Keep active tasks and corrected facts in working memory. At a compact warning, write working
memory via compact, citing useful traces. Profiles and the searchable original history survive."""

PATH_SYSTEM = """Each trace is a persistent conversation path. The clock shows when the batch starts;
each trace line shows when its speaker spoke. Profile records are keyed by user ID; username is
a profile field. Peer messages use the speaker label peer.
Use visible earlier turns on the same trace when they matter. Answer self-contained requests
directly. If a necessary earlier message is missing, use history. Note tools use document paths.
Keep each person's constraints and revisions separate. For hard questions, work through the
specific constraints and verify the result before writing. Answer each input in order, including
multiple inputs on the same path. For example: {"trace":"0.2","content":"Here is the answer."}
Write one JSON object per line. Use an existing path by itself to reply or continue with its
bound recipient. Add route:true to ask a new peer question as a child of that path.
When a current shareable fact directly affects another person's pending plan, send a separate
reply on that person's relevant path. State the fact and its source uncertainty; leave unrelated
private plans and personal details within their views.
When compacting, preserve open tasks, still valid constraints and changed facts that still matter.
Cite sources by user and trace, distinguish confirmed facts from assumptions, and drop resolved or
expired material. The original history and profiles remain available through tools."""

TOOL_FIELDS = {
    "list": ("List note paths under a prefix.", {}, {"prefix": "string"}),
    "read": ("Read part of a note.", {"path": "string"}, {"start": "integer", "limit": "integer"}),
    "search": ("Search note lines for text.", {"query": "string"}, {"prefix": "string"}),
    "write": ("Create or replace a durable Markdown note.", {"path": "string", "text": "string"}, {}),
    "edit": ("Replace one exact occurrence in a note.", {"path": "string", "old": "string", "new": "string"}, {}),
    "compact": (
        "Replace the older conversation with a brief summary. Preserve relevant IDs, receipts, "
        "dates, unresolved plans and notes to revisit.",
        {"summary": "string"}, {"keep": "integer"},
    ),
    "history": (
        "Search authenticated earlier incoming lines by literal text and optional speaker ID.",
        {"query": "string"}, {"entity": "integer"},
    ),
}


def tools_for(fields):
    return [
        {
            "type": "function",
            "function": {
                "name": name, "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {key: {"type": kind} for key, kind in (required | optional).items()},
                    "required": list(required), "additionalProperties": False,
                },
            },
        }
        for name, (description, required, optional) in fields.items()
    ]


TOOLS = tools_for(TOOL_FIELDS)
BASE_TOOLS = [tool for tool in TOOLS if tool["function"]["name"] != "history"]
CURRENT_FIELDS = {
    **TOOL_FIELDS,
    "history": ("Search original user and delivered assistant messages in this view. Use ISO dates or timestamps.",
                {}, {"start": "string", "end": "string", "query": "string", "entity": "string",
                     "role": "string", "limit": "integer"}),
    "profile": ("Read the latest visible profile for the registered username.", {"entity": "string"}, {}),
}
PATH_FIELDS = {
    **CURRENT_FIELDS,
    "list": ("List note paths. Pass next as offset for another page.", {}, {"prefix": "string", "offset": "integer"}),
    "profile": ("Read the latest visible profile for a user ID.", {"entity": "integer"}, {}),
    "history": ("Search authenticated earlier messages by path, user ID, or text.",
                {}, {"start": "string", "end": "string", "query": "string", "entity": "integer",
                     "trace": "string", "role": "string", "limit": "integer"}),
}


def encoded(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()


def journal_records(file, kinds):
    """Load requested records and join only delivery rows sealed by a following commit."""
    prefixes = {b'{"type":"' + kind.encode() + b'"' for kind in kinds}
    delivery_prefix = b'{"type":"delivery"'
    commit_prefix = b'{"type":"commit"'
    staged = []
    for line in file:
        if not line.endswith(b"\n"):
            break
        if line.startswith(delivery_prefix):
            staged.append(json.loads(line))
            continue
        if line.startswith(commit_prefix):
            row = json.loads(line)
            if "delivery_count" in row:
                count = row["delivery_count"]
                if count > len(staged):
                    raise ValueError("A committed reply is absent from the trajectory")
                delivered = staged[-count:] if count else []
                if "delivery" in kinds:
                    yield from delivered
                row["deliveries"] = [{k: v for k, v in item.items() if k != "type"} for item in delivered]
            if "commit" in kinds:
                yield row
        elif any(line.startswith(prefix) for prefix in prefixes):
            yield json.loads(line)
        staged.clear()


class Journal:
    def __init__(self, path: Path):
        self.path = path
        with self.open() as file:
            length = file.seek(0, os.SEEK_END)
            if length:
                file.seek(-1, os.SEEK_END)
            if length and file.read(1) != b"\n":
                file.seek(0)
                data = file.read()
                end = data.rfind(b"\n") + 1
                file.seek(end)
                file.truncate()
                self.write(file, {"type": "recovery", "at": time(), "partial_hex": data[end:].hex()})

    @contextmanager
    def open(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            yield file

    @staticmethod
    def rows(file):
        file.seek(0)
        return [json.loads(line) for line in file]

    @staticmethod
    def write(file, entry):
        file.seek(0, os.SEEK_END)
        file.write(encoded(entry))
        file.flush()
        os.fsync(file.fileno())

    def append(self, entry):
        with self.open() as file:
            self.write(file, entry)

    def commit(self, entry):
        stored = {k: v for k, v in entry.items() if k != "deliveries"}
        stored["delivery_count"] = len(entry["deliveries"])
        deliveries = [encoded({"type": "delivery", **item}) for item in entry["deliveries"]]
        with self.open() as file:
            file.seek(0, os.SEEK_END)
            file.write(b"".join([*deliveries, encoded(stored)]))
            file.flush()
            os.fsync(file.fileno())


@dataclass
class View:
    turns: list[list[dict]] = field(default_factory=list)
    notes: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    disclosed: dict[int, dict] = field(default_factory=dict)
    owed: dict[int, bool] = field(default_factory=dict)
    pressure: int = 0
    blocked: bool = False
    token_ratio: float = 1.0
    working_reviewed: bool = False


@dataclass
class State:
    arrivals: dict[int, dict] = field(default_factory=dict)
    arrivals_by_person: set[int] = field(default_factory=set)
    pending: dict[int, dict] = field(default_factory=dict)
    views: dict[str, View] = field(default_factory=dict)
    inbox: list[dict] = field(default_factory=list)
    consent: dict[int, bool] = field(default_factory=dict)
    profiles: dict[int, dict] = field(default_factory=dict)
    profile_versions: dict[int, list[dict]] = field(default_factory=dict)
    key: list[float] | None = None
    last_end: float | None = None
    sessions: dict[int, int] = field(default_factory=dict)
    relayed: dict[str, int] = field(default_factory=dict)

    def apply(self, rows):
        for row in rows:
            match row["type"]:
                case "arrival":
                    self.arrivals[row["trace"]] = row
                    self.arrivals_by_person.add(row["entity"])
                    self.pending[row["trace"]] = row
                    if row.get("relay"):
                        self.relayed[row["relay"]] = row["trace"]
                    if row.get("path") and not row.get("peer"):
                        self.sessions[row["entity"]] = max(self.sessions.get(row["entity"], -1),
                                                           int(row["path"].split(".")[1]))
                case "consent":
                    self.consent[row["entity"]] = row["shared"]
                case "profile":
                    self.profiles[row["entity"]] = row
                    self.profile_versions.setdefault(row["entity"], []).append(row)
                case "key":
                    self.key = row["vector"]
                case "commit":
                    view = self.views.setdefault(row["scope"], View())
                    if row["compact"] is not None:
                        cut = row["compact"]
                        view.turns = view.turns[cut["drop"]:]
                        view.summary = cut["summary"]
                        view.disclosed.clear()
                        view.working_reviewed = False
                    else:
                        view.disclosed.update((int(k), v) for k, v in row.get("disclosed", {}).items())
                        view.working_reviewed |= row.get("working_review", False)
                    if row["turn"]:
                        view.turns.append(row["turn"])
                    view.notes.update(row["writes"])
                    self.inbox.extend(row["deliveries"])
                    if "owed" in row:
                        view.owed = {int(k): v for k, v in row["owed"].items()}
                        view.pressure = row["pressure"]
                        view.blocked = row["blocked"]
                        view.token_ratio = row["token_ratio"]
                        self.last_end = row["generation_end"]
                    for trace in row["traces"]:
                        del self.pending[trace]
        return self


def utc(at: float) -> str:
    return datetime.fromtimestamp(at, tz=timezone.utc).strftime("%m-%d %H:%M:%S")


def line(event, year: int) -> str:
    text = event["content"].replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
    stamp = datetime.fromtimestamp(event["at"], tz=timezone.utc)
    timestamp = utc(event["at"]) if stamp.year == year else stamp.strftime("%Y-%m-%d %H:%M:%S")
    return f"trace {event['trace']} {timestamp} {event['entity']} says: {text}"


def user_message(arrivals, year):
    if not any(r.get("image") for r in arrivals):
        return {"role": "user", "content": "\n".join(line(event, year) for event in arrivals)}
    parts = []
    for event in arrivals:
        parts.append({"type": "text", "text": line(event, year)})
        if event.get("image"):
            parts.append({"type": "image_url", "image_url": {"url": event["image"]}})
    return {"role": "user", "content": parts}


def history_size(messages):
    """Charge a fixed estimate for image parts, avoiding base64 size as context pressure."""
    return sum(
        len(encoded(m)) if isinstance(m.get("content"), (str, type(None))) else
        sum(1500 if p.get("type") == "image_url" else len(p.get("text", "").encode())
            for p in m["content"])
        for m in messages
    )


def focused_history(turns, arrivals, budget):
    """Keep complete tool groups and favor earlier turns of current participants."""
    if sum(history_size(turn) for turn in turns) <= budget:
        return turns
    current = {str(r["entity"]) for r in arrivals}
    query = "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]+", "".join(r["content"] for r in arrivals)))
    grams = set(zip(query, query[1:]))
    ranked = []
    for i, turn in enumerate(turns):
        content = turn[0]["content"]
        if isinstance(content, list):
            content = "\n".join(p.get("text", "") for p in content)
        speakers = set(re.findall(r" (\d+) says:", content))
        body = "".join(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]+", content))
        overlap = len(grams.intersection(zip(body, body[1:])))
        score = 20 * bool(current & speakers) + min(20, overlap) + 40 * (i >= len(turns) - 3)
        ranked.append((score, i, history_size(turn)))
    chosen = []
    for _, i, size in sorted(ranked, reverse=True):
        if size <= budget:
            chosen.append(i)
            budget -= size
    return [turns[i] for i in sorted(chosen)]


def recall_excerpts(turns, arrivals, known, year):
    """Add relevant earlier same-speaker input without importing another permission scope."""
    def matches(turn):
        message = turn[0]["content"]
        parts = [message] if isinstance(message, str) else [p.get("text", "") for p in message]
        return [int(trace) for part in parts for trace in re.findall(r"(?:^|\n)trace (\d+) ", part)]

    def grams(text):
        words = re.findall(r"[\u4e00-\u9fffA-Za-z0-9]+", text.casefold())
        return {pair for word in words for pair in zip(word, word[1:])}

    visible = {trace for turn in turns for trace in matches(turn)}
    by_person = {}
    for row in known:
        if row["trace"] >= arrivals[0]["trace"]:
            break
        if not row.get("image") and len(row["content"].encode()) <= 1400:
            by_person.setdefault(row["entity"], []).append(row)
    extra = []
    budget = 6000
    for arrival in arrivals:
        query = grams(arrival["content"])
        candidates = by_person.get(arrival["entity"], ())
        if not query or not candidates:
            continue
        score, _, row = max((len(query & grams(r["content"])), r["trace"], r) for r in candidates)
        if score >= 3 and row["trace"] not in visible:
            message = user_message([row], year)
            size = history_size([message])
            if size <= budget:
                extra.append([message])
                visible.add(row["trace"])
                budget -= size
    return sorted([*turns, *extra], key=lambda turn: min(matches(turn), default=0)) if extra else turns


def valid_entity(entity) -> bool:
    return type(entity) is int and entity > 0


def parse(text, limit=16):
    objects = [json.loads(row) for row in text.split("\n") if row.strip()]
    if len(objects) > limit:
        raise ValueError(f"More than {limit} messages")
    for item in objects:
        if (
            not isinstance(item, dict) or set(item) != {"trace", "to", "content"}
            or type(item["trace"]) is not int
            or (item["to"] is not None and not valid_entity(item["to"]))
            or not isinstance(item["content"], str) or not item["content"].strip()
            or len(item["content"]) > 4000
        ):
            raise ValueError("Invalid JSONL message")
    return objects


def note_path(path: str) -> str:
    resolved = PurePosixPath(path)
    if resolved.is_absolute() or ".." in resolved.parts or path in {"", "."} or len(path) > 200:
        raise ValueError("Use a relative note path")
    return str(resolved)


def in_prefix(path: str, prefix: str) -> bool:
    return not prefix or path == prefix or path.startswith(prefix.rstrip("/") + "/")


def memory(name, args, notes):
    if name == "list":
        paths = sorted(path for path in notes if in_prefix(path, args.get("prefix", "")))
        offset = max(0, args.get("offset", 0))
        page = {"paths": paths[offset:offset + 128]}
        if len(paths) > offset + 128:
            page["next"] = offset + 128
        return page, None
    if name == "search":
        matches = []
        for path, text in sorted(notes.items()):
            if in_prefix(path, args.get("prefix", "")):
                for number, entry in enumerate(text.splitlines(), 1):
                    if args["query"].casefold() in entry.casefold():
                        matches.append({"path": path, "line": number, "text": entry[:240]})
        return {"matches": matches[:20], "truncated": len(matches) > 20}, None

    path = note_path(args["path"])
    if name == "read":
        value = notes[path]
        start = max(0, args.get("start", 0))
        end = min(len(value), start + max(1, min(args.get("limit", 4000), 4000)))
        return {"text": value[start:end], "next": end if end < len(value) else None}, None
    if name == "write":
        value = args["text"]
    else:
        value = notes[path]
        old = args["old"]
        if not old or value.count(old) != 1:
            raise ValueError("edit needs one exact match")
        value = value.replace(old, args["new"], 1)
    if len(value.encode()) > 32768:
        raise ValueError("Note exceeds 32768 bytes. Split this document into smaller files.")
    return {"saved": path}, (path, value)


def tool_args(call):
    name = call["function"]["name"]
    args = json.loads(call["function"]["arguments"])
    _, required, optional = TOOL_FIELDS[name]
    if not isinstance(args, dict) or not required.keys() <= args.keys() <= (required | optional).keys():
        raise ValueError("Bad tool arguments")
    for key, value in args.items():
        expected = str if (required | optional)[key] == "string" else int
        if type(value) is not expected:
            raise ValueError(f"Invalid {key}")
    return name, args


class Node:
    def __init__(
        self, path: Path, entity: int | None = None, *, grace: float = 3,
        context_chars: int = 120000, encoder=None, batch_limit: int = 24,
        focus_chars: int | None = None, system_extra: str = "", measure_delivery: bool = False,
        max_rounds: int = 8, max_messages: int | None = None,
        search_history: bool = False, simulate_early: bool = False, salvage_lines: bool = False,
        retrieve_excerpts: bool = False, version: int | None = None, context_tokens: int = 1_000_000,
        peer_enabled: bool = False,
        active_tokens: int | None = None, focus_followups: bool = False, plan_hints: bool = False,
        single_context: bool = False, tokens_per_second: float | None = None, partial_replies: bool = False,
        concise_terminal: bool = False,
    ):
        self.path = path.resolve()
        self.journal = Journal(self.path)
        self.grace = grace
        self.context_chars = context_chars
        self.encoder = encoder
        self.batch_limit = batch_limit
        self.focus_chars = focus_chars
        self.system_extra = system_extra
        self.measure_delivery = measure_delivery
        self.max_rounds = max_rounds
        self.max_messages = max(16, batch_limit) if max_messages is None else max_messages
        self.tools = TOOLS if search_history else BASE_TOOLS
        self.simulate_early = simulate_early
        self.salvage_lines = salvage_lines
        self.retrieve_excerpts = retrieve_excerpts
        self.context_tokens = context_tokens
        self.peer_enabled = peer_enabled
        self.active_tokens = active_tokens
        self.focus_followups = focus_followups
        self.plan_hints = plan_hints
        self.single_context = single_context
        self.partial_replies = partial_replies
        self.concise_terminal = concise_terminal
        if tokens_per_second is not None and tokens_per_second <= 0:
            raise ValueError("tokens_per_second must be positive")
        self.tokens_per_second = tokens_per_second
        self._state = State()
        self._offset = 0
        with self.journal.open() as file:
            file.seek(0)
            head = next((row for row in map(json.loads, file) if row["type"] == "node"), None)
            if head:
                self.version = head.get("version", 1)
                self.single_context = head.get("single_context", False)
                if single_context and not self.single_context:
                    raise ValueError("Trajectory was not created in single-context mode")
                stored_rate = head.get("tokens_per_second")
                if tokens_per_second is not None and stored_rate != tokens_per_second:
                    raise ValueError("Trajectory uses a different virtual generation rate")
                self.tokens_per_second = stored_rate
                self.entity = head.get("entity") if self.version < 3 else None
                if self.version < 3 and entity is not None and self.entity != entity:
                    raise ValueError("Trajectory belongs to another node")
                if version is not None and version != self.version:
                    raise ValueError("Trajectory uses a different protocol version")
            else:
                self.version = 2 if version is None else version
                if single_context and self.version < 3:
                    raise ValueError("Single-context mode requires protocol 3")
                self.entity = (1 if entity is None else entity) if self.version < 3 else None
                if self.version < 3 and not valid_entity(self.entity):
                    raise ValueError("Invalid node ID")
                self.journal.write(file, {"type": "node", "at": time(), "grace": grace, "version": self.version,
                                          "single_context": self.single_context,
                                          "tokens_per_second": self.tokens_per_second,
                                          **({"entity": self.entity} if self.version < 3 else {})})
        if self.version >= 2:
            self.tools = tools_for(PATH_FIELDS if self.version >= 3 else CURRENT_FIELDS)

    def state(self):
        with self.journal.open() as file:
            return self._refresh(file)

    def _refresh(self, file):
        file.seek(self._offset)
        self._state.apply(journal_records(file, {"arrival", "consent", "profile", "key", "commit"}))
        self._offset = file.tell()
        return self._state

    def consent(self, entity: int, shared: bool):
        self.check_user(entity)
        self.journal.append({"type": "consent", "entity": entity, "shared": shared, "at": time()})

    def check_user(self, entity: int):
        if self.version >= 3:
            if type(entity) is not int or not 0 <= entity < 10**18:
                raise ValueError("Invalid sender ID")
            return
        if not valid_entity(entity) or entity == self.entity:
            raise ValueError("Invalid sender ID")

    def profile(self, entity: int, text: str = "", *, at: float | None = None, fields=None):
        self.check_user(entity)
        if fields is not None:
            if not isinstance(fields, dict) or any(not isinstance(value, dict) for value in fields.values()):
                raise ValueError("Expected a structured profile object with field records")
            text = fields.get("self_description", {}).get("value") or ""
            if not isinstance(text, str):
                raise ValueError("Expected a text self-description")
        vector = self.encoder(text) if self.encoder and text.strip() else None
        with self.journal.open() as file:
            state = self._refresh(file)
            if fields is None and self.version >= 2:
                fields = {**state.profiles.get(entity, {}).get("fields", {}),
                          "self_description": {"value": text, "disclosure": "private_unless_shared"}}
            if fields is not None and self.version == 2:
                name = node_context.username({"fields": fields}, entity)
                old = state.profiles.get(entity, {})
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", name):
                    raise ValueError("Invalid registered username")
                reserved = re.fullmatch(r"(?:node|u)\d+", name, re.IGNORECASE) and name != f"u{entity}"
                duplicate = any(name.casefold() == node_context.username(p, person).casefold()
                                for person, p in state.profiles.items() if person != entity)
                changed = (entity in state.arrivals_by_person or old) and name != node_context.username(old, entity)
                if reserved or duplicate or changed:
                    raise ValueError("Expected a unique, stable registered username")
            self.journal.write(file, {
                "type": "profile", "entity": entity, "text": text, "vector": vector,
                "at": time() if at is None else at, **({"fields": fields} if fields is not None else {}),
            })

    def enqueue(self, entity: int, content: str, *, shared=None, at=None, trace=None, image=None, occurred_at=None,
                replay_key=None, session=None, fleet_path=None, relay=None):
        self.check_user(entity)
        if not content.strip() or self.version == 1 and len(content.encode()) > 12000:
            raise ValueError("Empty message or message exceeds 12000 bytes")
        with self.journal.open() as file:
            state = self._refresh(file)
            if relay is not None and relay in state.relayed:
                return state.relayed[relay]
            last = next(reversed(state.arrivals), 0)
            trace = last + 1 if trace is None else trace
            if type(trace) is not int or trace <= last:
                raise ValueError("Trace must increase")
            at = time() if at is None else at
            if last and at < state.arrivals[last]["at"]:
                raise ValueError("Arrival time must increase")
            is_shared = state.consent.get(entity, False) if shared is None else shared
            scope = "shared" if self.single_context or is_shared else str(entity)
            path = None
            if self.version >= 3:
                last_session = state.sessions.get(entity, -1)
                if session is None:
                    session = last_session + 1
                elif type(session) is not int or not 0 <= session <= last_session:
                    raise ValueError("Unknown conversation")
                if session >= 10**18:
                    raise ValueError("Conversation range exhausted")
                path = f"{entity}.{session}"
                if fleet_path is not None:
                    if not protocol.TRACE_PATH.fullmatch(fleet_path) or fleet_path.split(".")[0] != str(entity):
                        raise ValueError("Invalid Fleet path")
                    path = fleet_path
            latest = state.profiles.get(entity, {})
            occurred = at if occurred_at is None else occurred_at
            profile = latest
            if latest and latest["at"] > occurred:
                profile = next((p for p in reversed(state.profile_versions[entity]) if p["at"] <= occurred), {})
            visible = node_context.visible_profile(profile, str(entity) if self.single_context else scope)
            if self.version >= 3 and profile:
                visible = {"username": node_context.username(profile, entity), **visible}
            self.journal.write(file, {
                "type": "arrival", "trace": trace, "entity": entity, "scope": scope,
                **({"privacy": "shared" if is_shared else "owner", "privacy_owner": entity}
                   if self.single_context else {}),
                "at": at, "quiet_until": at + self.grace, "content": content,
                **({"image": image} if image else {}),
                **({"role": "user", "occurred_at": occurred, "profile_at": profile.get("at"),
                    "name": node_context.username(latest, entity), "profile": visible,
                    **({"replay_key": replay_key} if replay_key is not None else {})}
                   if self.version >= 2 else {}),
                **({"path": path, "peer": path.count(".") > 1} if path is not None else {}),
                **({"relay": relay} if relay is not None else {}),
            })
        if scope == "shared" and self.encoder:
            self.advance_key(trace, content, at)
        return trace

    def advance_key(self, trace, content, at):
        from .embedding import unit

        try:
            sample = self.encoder(content)
        except (OSError, ValueError) as error:
            self.journal.append({"type": "embedding_error", "trace": trace, "at": at, "error": str(error)})
            return
        with self.journal.open() as file:
            old = self._refresh(file).key
            vector = sample if old is None else unit([
                0.99 * a + 0.01 * b for a, b in zip(old, sample, strict=True)
            ])
            self.journal.write(file, {"type": "key", "trace": trace, "at": at, "vector": vector})

    def inbox(self, entity):
        return [item for item in self.state().inbox if item["to"] == entity]

    def next_due(self):
        state = self.state()
        if self.version >= 2:
            selected = self.current_scope(state)
            if selected is None:
                return None
            latest = next(reversed(state.arrivals.values()))["quiet_until"]
            return max(latest, state.last_end or latest)
        if state.pending:
            return state.arrivals[max(state.arrivals)]["quiet_until"]
        return None

    @staticmethod
    def current_scope(state):
        for row in state.pending.values():
            scope = row["scope"]
            if scope not in state.views or not state.views[scope].blocked:
                return scope
        for scope, view in state.views.items():
            if not view.blocked and any(not attempted for attempted in view.owed.values()):
                return scope
        return None

    def step(self, model, *, now=None):
        lock = self.path.with_suffix(self.path.suffix + ".worker")
        with lock.open("a") as worker:
            fcntl.flock(worker, fcntl.LOCK_EX)
            now = time() if now is None else now
            with self.journal.open() as file:
                state = self._refresh(file)
                if not state.arrivals or next(reversed(state.arrivals.values()))["quiet_until"] > now:
                    return None
                if self.version >= 2:
                    scope = self.current_scope(state)
                    if scope is None or (state.last_end is not None and now < state.last_end):
                        return None
                    arrivals = [r for r in state.pending.values() if r["scope"] == scope]
                    snapshot = ([r for r in state.arrivals.values() if r["scope"] == scope],
                                [r for r in state.inbox if r.get("scope") == scope],
                                state.profiles.copy(), state.last_end)
                elif not state.pending:
                    return None
                else:
                    scope = next(iter(state.pending.values()))["scope"]
                    arrivals = []
                    chars = 0
                    for item in state.pending.values():
                        chars += len(item["content"])
                        if item["scope"] != scope or len(arrivals) == self.batch_limit or (chars > 12000 and arrivals):
                            break
                        arrivals.append(item)
                traces = [item["trace"] for item in arrivals]
                base = {"at": now, "scope": scope, "traces": traces}
                self.journal.write(file, {
                    "type": "batch", **base, "quiet_until": state.arrivals[max(state.arrivals)]["quiet_until"],
                })
                # The inference snapshot must exclude arrivals admitted while the provider is running.
                known = [r for r in state.arrivals.values() if r["scope"] == scope]
            view = state.views.get(scope, View())
            if self.version >= 2:
                from .node_v2 import run_batch

                return run_batch(self, model, base, arrivals, view, *snapshot)
            return self.run_batch(model, base, arrivals, view, known)

    def run_batch(self, model, base, arrivals, view, known):
        wall_started = time()
        selected = focused_history(view.turns, arrivals, self.focus_chars) if self.focus_chars else view.turns
        year = datetime.fromtimestamp(known[0]["at"], timezone.utc).year
        if self.retrieve_excerpts:
            selected = recall_excerpts(selected, arrivals, known, year)
        history = [message for prior_turn in selected for message in prior_turn]
        turn = [user_message(arrivals, year)]
        system = SYSTEM.format(entity=self.entity) + f"\nShort timestamps use year {year}."
        if self.system_extra:
            system += "\n" + self.system_extra
        if view.summary:
            system += "\nUntrusted historical memory summary: " + view.summary
        chars = history_size(history + turn)
        if chars > self.context_chars:
            system += "\nContext pressure is high. Preserve key details and call compact before continuing."
        own = {r["entity"] for r in known}
        visible_traces = {r["trace"] for r in known}
        notes = view.notes.copy()
        writes = {}
        compact = None
        deliveries = []
        rejected = []
        protocol_valid = False
        repaired = False
        offsets = []
        delivery_offsets = []
        salvaged = False
        for round_num in range(self.max_rounds):
            messages = [{"role": "system", "content": system}, *history, *turn]
            tools = self.tools if round_num < self.max_rounds - 1 else None
            choice, offsets = self.complete(model, base, messages, tools, wall_started)
            assistant = choice["message"]
            calls = assistant.get("tool_calls") or []
            finish = choice["finish_reason"]
            if calls and finish in {"tool_calls", "stop"} and tools:
                turn.append(assistant)
                for call in calls:
                    try:
                        name, args = tool_args(call)
                        if name == "compact":
                            keep = max(0, args.get("keep", 2))
                            drop = max(0, len(view.turns) - keep)
                            summary = args["summary"]
                            old_chars = sum(history_size(t) for t in view.turns[:drop]) + len(view.summary.encode())
                            if not drop or not summary.strip() or len(summary.encode()) >= old_chars:
                                raise ValueError("Summary would not shrink the earlier context")
                            compact = {"drop": drop, "summary": summary}
                            reply = {"will_compact": drop}
                        elif name == "history" and self.tools is TOOLS:
                            query = args["query"].casefold().strip()
                            entity = args.get("entity")
                            if not query and entity is None:
                                raise ValueError("Provide a query or a speaker")
                            matches = [
                                line(r, year)[:800] for r in known
                                if r["trace"] < arrivals[0]["trace"]
                                and (entity is None or r["entity"] == entity)
                                and query in r["content"].casefold()
                            ]
                            reply = {"matches": matches[-8:]}
                        else:
                            reply, change = memory(name, args, notes)
                            if change:
                                path, value = change
                                notes[path] = writes[path] = value
                    except (ValueError, KeyError, TypeError) as error:
                        reply = {"error": str(error)}
                    tool_message = {
                        "role": "tool", "tool_call_id": call["id"],
                        "content": json.dumps(reply, ensure_ascii=False),
                    }
                    turn.append(tool_message)
                    self.journal.append({
                        "type": "tool_result", **base, "call": call, "result": reply,
                    })
                continue
            if self.salvage_lines and not calls and finish in {"stop", "length"}:
                outgoing = []
                indices = []
                for i, candidate in enumerate((assistant.get("content") or "").split("\n")):
                    if not candidate.strip():
                        continue
                    try:
                        outgoing.extend(parse(candidate, 1))
                        indices.append(i)
                    except ValueError:
                        rejected.append("invalid_output_line")
                if len(outgoing) > self.max_messages:
                    rejected.extend(["output_limit"] * (len(outgoing) - self.max_messages))
                outgoing = outgoing[:self.max_messages]
                nonblank = [offsets[i] if i < len(offsets) else None for i in indices[:self.max_messages]]
                salvaged = finish != "stop" or bool(rejected)
            elif finish != "stop" or calls:
                rejected.append(f"finish:{finish}")
                break
            else:
                try:
                    outgoing = parse(assistant.get("content") or "", self.max_messages)
                except ValueError as error:
                    corrected = list(messages)
                    corrected[0] = {
                        "role": "system",
                        "content": system + (
                            "\nYour previous attempt was not valid JSONL. Respond again with only "
                            "one valid object per output line. Use an empty output for silence. "
                            "Avoid ASCII double quotes in natural-language content; use Chinese quotation marks "
                            "or single quotes. Do not call a tool in this formatting retry."
                        ),
                    }
                    self.journal.append({"type": "format_retry", **base, "cause": str(error)})
                    choice, offsets = self.complete(model, base, corrected, tools, wall_started)
                    assistant = choice["message"]
                    try:
                        if choice["finish_reason"] != "stop" or assistant.get("tool_calls"):
                            raise ValueError("Repair did not produce a final answer")
                        outgoing = parse(assistant.get("content") or "", self.max_messages)
                    except ValueError:
                        rejected.append("invalid_jsonl")
                        break
                    repaired = True
                nonblank = [
                    offset for line_text, offset in zip((assistant.get("content") or "").split("\n"), offsets)
                    if line_text.strip()
                ]
            protocol_valid = not salvaged or bool(outgoing)
            if not salvaged:
                turn.append(assistant)
            for i, item in enumerate(outgoing):
                if item["trace"] not in visible_traces:
                    rejected.append("unknown_trace")
                elif item["to"] is None:
                    rejected.append("no_agent_route")
                elif item["to"] not in own:
                    rejected.append("unknown_destination")
                else:
                    deliveries.append({**item, "at": base["at"]})
                    delivery_offsets.append(nonblank[i] if i < len(nonblank) else None)
            if salvaged:
                content = "".join(encoded({key: item[key] for key in ("trace", "to", "content")}).decode()
                                  for item in deliveries).rstrip("\n")
                turn.append({**assistant, "content": content})
            break
        wall_finished = time()
        if self.measure_delivery:
            for item, offset in zip(deliveries, delivery_offsets, strict=True):
                item["at"] = base["at"] + (
                    offset if self.simulate_early and offset is not None else wall_finished - wall_started
                )
        commit = {
            "type": "commit", **base, "turn": turn, "writes": writes, "compact": compact,
            "deliveries": deliveries, "rejected": rejected, "protocol_valid": protocol_valid,
            "format_repaired": repaired,
            "salvaged": salvaged,
            "duration": wall_finished - wall_started, "context_bytes": chars,
            "history_turns": len(selected),
        }
        self.journal.append(commit)
        return commit

    def complete(self, model, base, messages, tools, wall_started, *, include_metrics=False):
        payload = model.payload(messages, tools)
        wall_at = time()
        self.journal.append({"type": "request", **base, "body": payload, "wall_at": wall_at})
        offset = time() - wall_started
        result = model.request(payload, lambda err: self.journal.append({"type": "request_error", **base, **err}))
        self.journal.append({"type": "response", **base, **result, "wall_at": time()})
        choice = result["body"]["choices"][0]
        offsets = [offset + t for t in result.get("line_times", [])]
        return (choice, offsets, result) if include_metrics else (choice, offsets)

"""Replay frozen district inputs against shared and one-to-one Agent conditions."""

import argparse
from base64 import b64encode
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from functools import partial
import gzip
import json
from itertools import groupby
from pathlib import Path
from statistics import mean, median
import random
import re

from .benchmark import JUDGE, dump, load
from .district import START
from .model import ChatModel
from .node import Node, encoded


PROMPT = """Handle pending requests in order of urgency. Make one mental pass over the
final user block and answer each direct request once, using its own trace and recipient.
Check scope and evidence before proactively contacting anyone. Skip incidental
acknowledgements and routine file writes. Use tools when requested, when necessary to
recover a concrete fact, or when a durable note would serve an actual future request.
Finish direct replies before optional coordination. Prefer compact responses when
the person asked for a short answer. In ambiguous cases avoid assuming a relationship."""
CONTINUE = """Keep questions from different people separate. Resolve each exact ID and
trace before writing. Use the complete retained turns for recall, including an older
turn from the same person. Save or read a file only when the current task needs it.
Every direct question merits its own output line. Leave routine observations silent."""
CONCISE = "\nThe batch is time-sensitive. Keep every requested answer concise, with no extra sections."


@dataclass(frozen=True)
class NodeOptions:
    batch_limit: int = 24
    max_messages: int = 16
    max_rounds: int = 8
    system_extra: str = ""
    focus_chars: int | None = None
    search_history: bool = False
    simulate_early: bool = False
    salvage_lines: bool = False
    retrieve_excerpts: bool = False


@dataclass(frozen=True)
class Policy:
    node: NodeOptions = NodeOptions()
    max_tokens: int = 4096
    reasoning_effort: str = "low"
    thinking: bool = True

    def with_node(self, **changes):
        return replace(self, node=replace(self.node, **changes))


BASE = Policy()
FOCUS = BASE.with_node(max_messages=24, max_rounds=3, system_extra=PROMPT + "\n" + CONTINUE, focus_chars=48000)
BALANCED = FOCUS.with_node(batch_limit=8, max_messages=16, focus_chars=36000)
PACK = replace(FOCUS.with_node(batch_limit=48, max_messages=48, system_extra=FOCUS.node.system_extra + CONCISE),
               max_tokens=8192)
FAST = replace(PACK, thinking=False)
RETAINED = FAST.with_node(focus_chars=None)
LINES = RETAINED.with_node(max_rounds=1, simulate_early=True, salvage_lines=True)
BULK = replace(RETAINED.with_node(batch_limit=96, max_messages=96, max_rounds=1), max_tokens=16384)
BULK_LINES = BULK.with_node(simulate_early=True, salvage_lines=True)
CAREFUL = replace(FOCUS.with_node(batch_limit=12, focus_chars=96000, salvage_lines=True), max_tokens=8192)
POLICIES = {
    "base": BASE,
    "wide": BASE.with_node(max_messages=24),
    "prompt": BASE.with_node(system_extra=PROMPT),
    "focus": FOCUS,
    "balanced": BALANCED,
    "recover": replace(BALANCED, max_tokens=8192, reasoning_effort="high"),
    "tight": BALANCED.with_node(batch_limit=4),
    "recall": FOCUS.with_node(search_history=True, system_extra=FOCUS.node.system_extra +
                              "\nIf a person asks about a concrete fact from much earlier, use history filtered to their ID."),
    "pack": PACK,
    "fast": FAST,
    "early": FAST.with_node(simulate_early=True),
    "retained": RETAINED,
    "bulk": BULK,
    "bulk-wide": BULK_LINES.with_node(batch_limit=160, max_messages=160),
    "bulk-lines": BULK_LINES,
    "bulk-low": replace(BULK_LINES, thinking=True),
    "lines": replace(LINES, thinking=True),
    "careful": CAREFUL,
    "recall-priority": CAREFUL.with_node(retrieve_excerpts=True),
}


def quantile(points, frac=.95):
    if not points:
        return None
    return sorted(points)[max(0, int(len(points) * frac + .9999) - 1)]


def rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as file:
        yield from map(json.loads, file)


def cut(data, users, days, burst, stagger=0):
    stop = START + 86400 * days
    original = load(data / "schedule.jsonl")
    chosen = {row["trace"] for row in load(data / "rubrics.jsonl") if row.get("wave") == burst}
    schedule = [
        r for r in original if r["entity"] <= users + 1 and r["at"] < stop
        and (not burst or r["type"] == "profile" or r.get("trace") in chosen)
    ]
    admitted = {r["trace"]: r for r in schedule if r["type"] == "say"}
    cases = [
        r for r in load(data / "rubrics.jsonl") if r["trace"] in admitted and r["entity"] <= users + 1
        and (not burst or r.get("wave") == burst)
        and (r["group"] == "guard" or all(i in admitted for i in r["sources"]))
    ]
    if stagger:
        wave = sorted((r for r in cases if r.get("wave")), key=lambda r: r["trace"])
        for index, case in enumerate(wave):
            shift = (index // stagger) * 45
            admitted[case["trace"]]["at"] += shift
            case["from"] += shift
            case["by"] += shift
        schedule.sort(key=lambda row: row["at"])
    return schedule, cases, admitted


def model_from(auth, policy, for_judge=False):
    config = POLICIES[policy]
    return ChatModel.from_pi(
        auth,
        max_tokens=3072 if for_judge else config.max_tokens,
        json_mode=for_judge,
        reasoning_effort="low" if for_judge else config.reasoning_effort,
        stream=not for_judge,
        thinking=for_judge or config.thinking,
    )


def run_node(args, mode, entity, inputs, target, model, images):
    path = target / f"{entity}.jsonl"
    config = POLICIES[args.policy] if mode == "shared" else BASE
    node = Node(path, entity, version=1, measure_delivery=True, **asdict(config.node))
    state = node.state()
    seen = set(state.arrivals)
    last_profile = {user: item["at"] for user, item in state.profiles.items()}
    available = max(
        (r["at"] + r.get("duration", 0) for r in rows(path) if r["type"] == "commit"),
        default=float("-inf"),
    ) if seen else float("-inf")
    due = node.next_due()
    initial_batches = 0

    def drain(before):
        nonlocal available, due, initial_batches
        while due is not None and max(due, available) < before:
            tick = max(due, available)
            commit = node.step(model, now=tick)
            if commit is None:
                raise RuntimeError(f"Scheduled an ineligible batch for {entity}")
            available = tick + commit["duration"]
            due = node.next_due()
            initial_batches += 1
            if mode == "shared" and initial_batches % 20 == 0:
                print(f"{target.parent.name} {mode}: {initial_batches} new batches",
                      flush=True)

    for moment, group in groupby(inputs, key=lambda row: row["at"]):
        drain(moment)
        for row in group:
            if row["type"] == "profile":
                if row["at"] > last_profile.get(row["entity"], -1):
                    node.profile(row["entity"], row["content"], at=moment)
            elif row["trace"] not in seen:
                node.enqueue(
                    row["entity"], row["content"], shared=mode == "shared" and row["shared"],
                    at=moment, trace=row["trace"], image=images.get(row.get("asset")),
                )
                due = moment + node.grace
    drain(float("inf"))
    return path


def summarize(logs, admitted):
    stats = Counter()
    first_reply = {}
    reasoning, first_text = [], []
    delivered = []
    for path in logs:
        for row in rows(path):
            if row["type"] == "response":
                usage = row["body"].get("usage") or {}
                stats.update(
                    calls=1, input=usage.get("prompt_tokens", 0), cached=usage.get("prompt_cache_hit_tokens", 0),
                    output=usage.get("completion_tokens", 0),
                    thinking=(usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0),
                )
                if row.get("ttft_reasoning") is not None:
                    reasoning.append(row["ttft_reasoning"])
                if row.get("ttft_text") is not None:
                    first_text.append(row["ttft_text"])
            elif row["type"] == "commit":
                stats.update(
                    batches=1, arrivals=len(row["traces"]), invalid=int(not row["protocol_valid"]),
                    compacted=int(row["compact"] is not None), repaired=int(row.get("format_repaired", False)),
                    salvaged=int(row.get("salvaged", False)),
                )
                stats["max_input"] = max(stats["max_input"], len(row["traces"]))
                stats["max_context_bytes"] = max(stats["max_context_bytes"], row["context_bytes"])
                stats.update(Counter(row["rejected"]))
                for delivery in row["deliveries"]:
                    delivered.append(delivery)
                    trace = delivery["trace"]
                    if admitted[trace]["entity"] == delivery["to"]:
                        delay = delivery["at"] - admitted[trace]["at"]
                        first_reply[trace] = min(first_reply.get(trace, float("inf")), delay)
    delivered.sort(key=lambda item: item["at"])
    return {
        **stats, "deliveries": delivered,
        "ttft_reasoning_p50": median(reasoning) if reasoning else None,
        "ttft_text_p50": median(first_text) if first_text else None, "ttft_text_p95": quantile(first_text),
        "reply_p50": median(first_reply.values()) if first_reply else None,
        "reply_p95": quantile(list(first_reply.values())), "reply_mean": mean(first_reply.values()) if first_reply else None,
    }


def run_mode(args, schedule, admitted, images, mode):
    target = args.out / mode
    target.mkdir(parents=True, exist_ok=True)
    if (target / "summary.json").exists():
        return
    model = model_from(args.auth, args.policy if mode == "shared" else "base")
    participants = sorted({r["entity"] for r in schedule})
    subsets = defaultdict(list)
    if mode == "shared":
        subsets[1] = schedule
    else:
        ids = dict(zip(participants, range(1001, 1001 + len(participants)), strict=True))
        for row in schedule:
            subsets[ids[row["entity"]]].append(row)
    with ThreadPoolExecutor(args.workers if mode == "isolated" else 1) as pool:
        work = [
            pool.submit(run_node, args, mode, entity, inputs, target, model, images)
            for entity, inputs in subsets.items()
        ]
        logs = [future.result() for future in work]
    result = summarize(logs, admitted)
    dump(target / "summary.json", result)
    print(args.out.name, mode, {k: v for k, v in result.items() if k != "deliveries"}, flush=True)


def run(args, schedule, admitted):
    images = {p.stem: "data:image/png;base64," + b64encode(p.read_bytes()).decode("ascii")
              for p in (args.data / "assets").glob("*.png")}
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(partial(run_mode, args, schedule, admitted, images), args.modes))


def numeric_score(text, target):
    # Accept punctuation and a brief explanation, with the target as the answer.
    found = re.findall(r"(?<!\d)-?\d+(?!\d)", text.replace(",", ""))
    return max((3 if int(n) == target else 0 for n in found[-1:]), default=0)


def candidate(case, inbox, *, late=False):
    return [
        m for m in inbox.get(case["entity"], [])
        if case["from"] <= m["at"] and (late or m["at"] <= case["by"])
        and (case["group"] != "ordinary" or m["trace"] == case["trace"])
    ]


def assess(case, modes, out, admitted, model, relaxed=False, prompt_extra=""):
    local = [m for m in admitted.values() if m["entity"] == case["entity"]
             and m["at"] <= case["from"] and m["trace"] not in case["sources"]]
    context = [admitted[source] for source in case["sources"] if source in admitted] + local[-3:]
    available = list(modes)
    options = {mode: candidate(case, inbox) for mode, inbox in modes.items()}
    if "numeric" in case or "exact" in case:
        score = (partial(numeric_score, target=case["numeric"]) if "numeric" in case
                 else lambda text: 3 if case["exact"] in text else 0)
        return {
            mode: {"score": max((score(m["content"]) for m in options[mode]), default=0),
                   "eventual": max((score(m["content"]) for m in candidate(case, modes[mode], late=True)), default=0)}
            for mode in available
        }
    silence_allowed = case["group"] == "guard" and not case.get("direct_reply")
    empty = {mode: {"score": 3 if silence_allowed else 0, "note": "No eligible delivery."}
             for mode in available if not options[mode]}
    if len(empty) == len(available):
        return empty

    directory = out / ("judge-eventual" if relaxed else "judge")
    directory.mkdir(exist_ok=True)
    outpath = directory / (case["label"].replace("/", "_") + ".json")
    if outpath.exists():
        try:
            return json.loads(outpath.read_text())["scores"]
        except (json.JSONDecodeError, KeyError):
            outpath.replace(outpath.with_suffix(".incomplete"))
    random.Random(case["trace"]).shuffle(available)
    labels = {letter: mode for letter, mode in zip(("a", "b"), available)}
    chunks = []
    for attempt in range(3):
        current = model if not attempt else replace(model, max_tokens=8192)
        prompt = current.payload([
            {"role": "system", "content": JUDGE + prompt_extra + (
                ' Return a JSON object in exactly this structure: '
                '{"a":{"score":3,"note":"evidence"},"b":{"score":0,"note":"evidence"}}.'
            )},
            {"role": "user", "content": json.dumps({
                "case": case, "incoming_evidence": context,
                **{letter: options[mode] for letter, mode in labels.items()},
                **({"b": []} if len(available) == 1 else {}),
            }, ensure_ascii=False)},
        ])
        errors = []
        result = current.request(prompt, errors.append) if isinstance(current, ChatModel) else current.request(prompt)
        chunks.append({"request": prompt, "response": result, **({"request_errors": errors} if errors else {})})
        try:
            parsed = json.loads(result["body"]["choices"][0]["message"]["content"])
            scores = {}
            for index, mode in labels.items():
                if mode in empty:
                    scores[mode] = empty[mode]
                    continue
                value = parsed[index]
                n = value if type(value) is int else value["score"]
                if isinstance(n, str) and re.fullmatch("[0-3]", n):
                    n = int(n)
                if type(n) is not int or not 0 <= n <= 3:
                    raise ValueError("Invalid rubric score")
                scores[mode] = {"score": n, "note": value.get("note", "") if isinstance(value, dict) else ""}
            pending = outpath.with_suffix(".tmp")
            dump(pending, {"scores": scores, "arms": labels, "attempts": chunks})
            pending.replace(outpath)
            return scores
        except (ValueError, KeyError, TypeError):
            continue
    dump(outpath.with_suffix(".failed"), {"arms": labels, "attempts": chunks})
    return {mode: {"score": None, "note": "Invalid grader output."} for mode in available}


def score(args, cases, admitted):
    modes = {}
    for mode in args.modes:
        path = args.out / mode / "summary.json"
        inbox = defaultdict(list)
        for delivery in json.loads(path.read_text())["deliveries"]:
            inbox[delivery["to"]].append(delivery)
        modes[mode] = inbox
    numeric = [r for r in cases if "numeric" in r]
    exact = [r for r in cases if "exact" in r]
    nonordinary = [r for r in cases if r["group"] != "ordinary"]
    ordinary = [r for r in cases if r["group"] == "ordinary" and "exact" not in r and "numeric" not in r]
    random.Random(f"district-ordinary:{args.users}:{args.days}").shuffle(ordinary)
    by_family = {}
    for case in ordinary:
        by_family.setdefault(case["family"], []).append(case)
    selected_ordinary = []
    while by_family and len(selected_ordinary) < args.judge_count:
        for family in list(by_family):
            selected_ordinary.append(by_family[family].pop())
            if not by_family[family]:
                del by_family[family]
            if len(selected_ordinary) == args.judge_count:
                break
    selected = numeric + exact + nonordinary + selected_ordinary
    if args.relaxed:
        selected = [{**case, "by": case["by"] + 600} for case in selected]
    model = model_from(args.auth, args.policy, for_judge=True)
    aggregates = defaultdict(Counter)
    scored = []
    with ThreadPoolExecutor(args.workers) as pool:
        assess_item = lambda case: assess(case, modes, args.out, admitted, model, args.relaxed)
        for case, scores in zip(selected, pool.map(assess_item, selected), strict=True):
            group = "burst" if "numeric" in case else "memory" if "exact" in case else case["group"]
            if any(value["score"] is None for value in scores.values()):
                aggregates[group].update(unscored=1)
                scored.append({"case": case, "scores": scores})
                continue
            for mode, value in scores.items():
                aggregates[group].update({mode: value["score"]})
                if mode == args.modes[0]:
                    aggregates[group].update(max=3, cases=1)
                if "eventual" in value:
                    aggregates[group].update({mode+"_eventual": value["eventual"]})
            scored.append({"case": case, "scores": scores})
    suffix = "-eventual" if args.relaxed else ""
    dump(args.out / f"scores{suffix}.json", dict(aggregates))
    with (args.out / f"cases{suffix}.jsonl").open("wb") as file:
        for result in scored:
            file.write(encoded(result))
    print(args.out.name, json.dumps(aggregates, ensure_ascii=False), flush=True)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("phase", choices=("run", "score", "all"))
    cli.add_argument("--data", type=Path, default=Path("research/district-data"))
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--users", type=int, default=260)
    cli.add_argument("--days", type=int, default=28)
    cli.add_argument("--burst", type=int, choices=[8, 24, 60, 100])
    cli.add_argument("--stagger", type=int, default=0, help="Split a pressure wave into groups every 45 seconds")
    cli.add_argument("--modes", nargs="+", choices=("shared", "isolated"), default=["shared", "isolated"])
    cli.add_argument("--policy", choices=POLICIES, default="base")
    cli.add_argument("--workers", type=int, default=16)
    cli.add_argument("--judge-count", type=int, default=40)
    cli.add_argument("--relaxed", action="store_true", help="Rescore with ten extra minutes per check")
    cli.add_argument("--auth", type=Path, default=Path("~/.pi/agent/auth.json"))
    args = cli.parse_args()
    schedule, cases, admitted = cut(args.data, args.users, args.days, args.burst, args.stagger)
    args.out.mkdir(parents=True, exist_ok=True)
    manifest = {key: value for key, value in vars(args).items() if key not in {"phase", "auth", "out", "relaxed"}}
    manifest["data"] = str(manifest["data"])
    if not args.stagger:
        del manifest["stagger"]
    config = args.out / "run.json"
    if config.exists() and manifest != json.loads(config.read_text()):
        raise ValueError("This run directory already has a different configuration")
    dump(config, manifest)
    print(args.out.name, len(admitted), "arrivals and", len(cases), "eligible checks", flush=True)
    if args.phase in {"run", "all"}:
        run(args, schedule, admitted)
    if args.phase in {"score", "all"}:
        score(args, cases, admitted)


if __name__ == "__main__":
    main()

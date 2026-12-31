"""Replay V2 with real model durations and independently triggered dialogue series."""

import argparse
from base64 import b64encode
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from hashlib import sha256
import heapq
from itertools import count
import json
from pathlib import Path
import random
from statistics import mean, median

from .benchmark import dump, load
from .district import START
from .model import ChatModel
from .node import Node, encoded, journal_records
from .plain_chat import PlainChat
from .scale import assess, numeric_score, quantile


WORKLOADS = ("pressure", "overload", "dialogue", "related", "district", "long", "long-smoke", "profile-corrected", "profile-probes")


def relation_corrections(data):
    path = data / "relation-corrections.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def select(args):
    until = START + args.days * 86400
    names = set(range(2, args.users + 2))
    chosen = lambda item: item["entity"] in names and item["at"] < until
    profiles = [r for r in load(args.data / "profiles.jsonl") if chosen(r)]
    fixed_name = {"pressure": "pressure", "overload": "overload", "dialogue": "related",
                  "related": "related", "district": "district"}.get(args.workload)
    fixed = [r for r in load(args.data / (fixed_name + ".jsonl")) if chosen(r)] if fixed_name else []
    available = {r["label"] for r in fixed}
    corrections = relation_corrections(args.data) if getattr(args, "protocol", 3) >= 3 else {}
    for record in fixed:
        check = record.get("check")
        if check and check.get("group") != "guard" and not set(check.get("sources", ())) <= available:
            record.pop("check")
        elif check and record["label"] in corrections:
            check.update(corrections[record["label"]])
            if check.get("recipient", record["entity"]) not in names:
                record.pop("check")
    series_name = "series" if args.workload in {"dialogue", "district"} else (
        args.workload if args.workload in {"long", "long-smoke", "profile-probes", "profile-corrected"} else None
    )
    dialogues = [r for r in load(args.data / (series_name + ".jsonl")) if chosen(r)] if series_name else []
    return profiles, fixed, dialogues, until


def records(path, kinds):
    if not path.exists():
        return
    with path.open("rb") as file:
        yield from journal_records(file, kinds)


class Replay:
    def __init__(self, node, inputs, fixed, series, until, *, mode, schedule, images, network_delay=0):
        self.node = node
        self.until = until
        self.mode = mode
        self.schedule = schedule
        self.images = images
        self.network_delay = network_delay
        self.heap = []
        self.order = count()
        self.available = float("-inf")
        self.inbound = {}
        self.transcript = {}
        self.deliveries = defaultdict(list)
        self.by_recipient = defaultdict(list)
        self.checks = {}
        self.resolved = set()
        self.series = {}
        self.series_sessions = {}
        self.opened = Counter()
        self.batches = 0
        for profile in inputs:
            self.push(profile["at"], profile)
        for event in fixed:
            self.push(event["at"] + network_delay, {**event, "type": "say"})
            if "check" in event:
                self.checks[event["label"]] = event["check"]
        for index, definition in enumerate(series):
            # The index derives from the frozen suite before subdivision by mode.
            key = definition.get("series_index", index)
            self.series[key] = definition
            when = definition["at"]
            for turn, prompt in enumerate(definition["turns"]):
                if turn:
                    when += prompt["delay"] + 5
                if when >= until:
                    break
                label = f"series-{key}-{turn}"
                if "rubric" in prompt:
                    self.checks[label] = {k: v for k, v in prompt.items() if k not in {"content", "delay"}}
                if turn == 0 or schedule == "fixed":
                    self.add_turn(key, turn, when)

    def push(self, time, event):
        if time < self.until:
            heapq.heappush(self.heap, (time, next(self.order), event))

    def add_turn(self, key, turn, when):
        item = self.series[key]
        label = f"series-{key}-{turn}"
        self.push(when + self.network_delay, {
            "type": "say", "at": when, "label": label, "entity": item["entity"],
            "content": item["turns"][turn]["content"], "shared": item.get("shared", True),
            "series": key, "turn": turn,
            **({"asset": item["turns"][turn]["asset"]} if item["turns"][turn].get("asset") else {}),
        })

    def accept(self, time, event, old=None):
        entity = event["entity"]
        if event["type"] == "profile":
            if old is None:
                self.node.profile(entity, at=time, fields=event["fields"])
            elif old["entity"] != entity or old["at"] != time or old["fields"] != event["fields"]:
                raise ValueError("Resumed profile differs from the frozen schedule")
            return
        if old is None:
            trace = self.node.enqueue(
                entity, event["content"], shared=self.mode == "shared" and event["shared"], at=time,
                occurred_at=event["at"], image=self.images.get(event.get("asset")), replay_key=event["label"],
                session=self.series_sessions.get(event.get("series")),
            )
            if self.node.version >= 3 and event.get("turn") == 0:
                self.series_sessions[event["series"]] = self.node.state().sessions[entity]
        else:
            if old["replay_key"] != event["label"] or old["at"] != time:
                raise ValueError("Resumed message differs from the frozen schedule")
            trace = old["trace"]
            if "path" in old and "series" in event:
                self.series_sessions[event["series"]] = int(old["path"].split(".")[1])
        staged = {**event, "received": time, "trace": trace}
        self.inbound[trace] = staged
        self.transcript[event["label"]] = staged
        if "series" in event:
            self.opened[event["series"]] += 1

    def commit(self, record):
        self.batches += 1
        self.available = record.get("generation_end", record["at"] + record["duration"])
        for delivery in record["deliveries"]:
            trace = delivery["trace"]
            event = self.inbound[trace]
            delivery = {**delivery, "generation_completed_at": max(delivery["at"], self.available),
                        **({"focused_followup": True} if record.get("focused_followup") else {})}
            self.deliveries[trace].append(delivery)
            self.by_recipient[delivery["to"]].append(delivery)
            if self.schedule != "reply" or trace in self.resolved or "series" not in event:
                continue
            self.resolved.add(trace)
            key, turn = event["series"], event["turn"] + 1
            definition = self.series[key]
            if turn < len(definition["turns"]):
                when = delivery["at"] + definition["turns"][turn]["delay"]
                self.add_turn(key, turn, when)

    def execute(self, model):
        original = self.node.path
        for row in records(original, {"profile", "arrival", "commit"}):
            if row["type"] == "commit":
                self.commit(row)
            else:
                time, _, event = heapq.heappop(self.heap)
                self.accept(time, event, row)
        last_notice = self.batches
        while self.heap or (due := self.node.next_due()) is not None:
            due = self.node.next_due()
            ready = max(due, self.available) if due is not None else float("inf")
            if self.heap and self.heap[0][0] <= ready:
                time, _, event = heapq.heappop(self.heap)
                self.accept(time, event)
                continue
            # Drain pending inputs after the horizon, but suppress new follow-ups after the horizon.
            result = self.node.step(model, now=ready)
            if result is None:
                raise RuntimeError(f"No committed step for scheduled worker at {ready}")
            self.commit(result)
            if self.mode == "shared" and self.batches - last_notice >= 60:
                print(original.parent.name, self.batches, "batches", len(self.inbound), "arrivals", flush=True)
                last_notice = self.batches
        return self.results()

    def results(self):
        results = {}
        observations = {}
        timely = 0
        for event in self.inbound.values():
            trace = event["trace"]
            candidates = self.deliveries[trace]
            window = self.checks.get(event["label"], {}).get("window", 300)
            observation = {"entity": event["entity"], "received": event["received"]}
            observations[event["label"]] = observation
            if candidates:
                first = min(candidates, key=lambda item: item["at"])
                observation.update(
                    reply=first["at"] - event["received"],
                    visible=first.get("first_visible_at", first["at"]) - event["received"],
                    complete=first["generation_completed_at"] - event["received"],
                )
                if first.get("focused_followup"):
                    observation["focused_followup"] = True
                timely += observation["reply"] <= window
        for label, check in self.checks.items():
            event = self.transcript.get(label)
            if event is None:
                results[label] = {"spec": check, "triggered": False, "answers": []}
                continue
            start = event["received"]
            window = check.get("window", 300)
            recipient = check.get("recipient", event["entity"])
            eligible = self.deliveries[event["trace"]] if check.get("direct_reply") or check.get("group", "ordinary") == "ordinary" else (
                self.by_recipient[recipient]
            )
            answers = [{"at": m["at"] - start, "to": m["to"], "content": m["content"]}
                       for m in eligible if start <= m["at"] <= start + window]
            evidence = [self.transcript[s] for s in check.get("sources", ()) if s in self.transcript]
            if "series" in event:
                evidence.extend(self.transcript[k] for i in range(max(0, event["turn"] - 3), event["turn"])
                                if (k := f"series-{event['series']}-{i}") in self.transcript)
            evidence.append(event)
            results[label] = {"spec": check, "triggered": True, "answers": answers, "entity": recipient,
                              "evidence": [{"entity": r["entity"], "at": r["at"], "content": r["content"][:2500]}
                                           for r in {e["label"]: e for e in evidence}.values()]}
        telemetry = Counter()
        reasoning, first_text, call_spans = [], [], []
        request_started = None
        for row in records(self.node.path, {"commit", "request", "response", "request_error", "request_failed"}):
            if row["type"] == "commit":
                telemetry["compactions"] += row["compact"] is not None
                telemetry["working_reviews"] += row.get("working_review", False)
                telemetry["focused_batches"] += row.get("focused_followup", False)
                telemetry["related_plan_hints"] += row.get("related_plan_hints", 0)
                telemetry["format_repairs"] += row.get("repair_count", 0)
                telemetry["blocked"] += row.get("blocked", False)
                telemetry.update(row["rejected"])
                telemetry["max_batch"] = max(telemetry["max_batch"], len(row["snapshot_traces"]))
                telemetry["max_input_estimate"] = max(telemetry["max_input_estimate"], row["input_token_estimate"])
                if row["pressure_notice"]:
                    telemetry[f'notice_{row["pressure_notice"]}'] += 1
            elif row["type"] == "request_error":
                telemetry["request_errors"] += 1
            elif row["type"] == "request":
                request_started = row.get("wall_at")
                if row["body"].get("reasoning_effort") == "high":
                    telemetry["high_reasoning_calls"] += 1
            else:
                ended = row.get("wall_at")
                if request_started is not None and ended is not None and ended > request_started:
                    call_spans.append((request_started, ended))
                request_started = None
                if row["type"] == "request_failed":
                    telemetry["failed_calls"] += 1
                    continue
                usage = row["body"].get("usage") or {}
                telemetry["calls"] += 1
                for field, source in (("uncached", "prompt_cache_miss_tokens"), ("cached", "prompt_cache_hit_tokens"),
                                      ("output", "completion_tokens"), ("input", "prompt_tokens")):
                    telemetry[field] += usage.get(source, 0) or 0
                local_cache = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                if local_cache is not None and "prompt_cache_hit_tokens" not in usage:
                    telemetry["cached"] += local_cache
                    telemetry["uncached"] += usage["prompt_tokens"] - local_cache
                telemetry["reasoning"] += (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
                telemetry["max_api_input"] = max(telemetry["max_api_input"], usage.get("prompt_tokens", 0) or 0)
                if row.get("ttft_reasoning") is not None:
                    reasoning.append(row["ttft_reasoning"])
                if row.get("ttft_text") is not None:
                    first_text.append(row["ttft_text"])
        return {
            "cases": results, "telemetry": dict(telemetry), "arrivals": len(self.inbound), "timely": timely,
            "observations": observations, "ttft_reasoning": reasoning, "ttft_text": first_text,
            "call_spans": call_spans,
            "scripts": len(self.series), "scripts_started": len(self.opened),
            "scripts_completed": sum(self.opened[key] == len(item["turns"]) for key, item in self.series.items()),
            "scripts_horizon_eligible": sum(
                item["at"] + sum(t["delay"] + 5 for t in item["turns"][1:]) < self.until for item in self.series.values()
            ),
        }


def peak_inflight(spans):
    endpoints = [(at, delta) for start, end in spans for at, delta in ((start, 1), (end, -1))]
    active = peak = 0
    for _, delta in sorted(endpoints):
        active += delta
        peak = max(peak, active)
    return peak


def produce(args, mode, profiles, fixed, series, until, images, model):
    directory = args.out / mode
    directory.mkdir(exist_ok=True)
    all_users = sorted({r["entity"] for r in [*fixed, *series]})
    partitions = [all_users] if mode == "shared" else [[entity] for entity in all_users]

    def individual(partition):
        inside = set(partition)
        address = 1 if mode == "shared" else 10000 + partition[0]
        path = directory / f"{address}.result.json"
        if path.exists():
            return json.loads(path.read_text())
        relevant = lambda rows: [r for r in rows if r["entity"] in inside]
        journal = directory / f"{address}.jsonl"
        tokens_per_second = getattr(args, "tokens_per_second", None)
        node = (PlainChat(journal, address, tokens_per_second=tokens_per_second) if mode == "plain" else
                Node(journal, address, context_tokens=args.context_tokens, version=getattr(args, "protocol", 2),
                     system_extra=args.prompt, simulate_early=args.early,
                     active_tokens=getattr(args, "active_tokens", None),
                     focus_followups=getattr(args, "focus_followups", False) and mode == "shared",
                     plan_hints=getattr(args, "plan_hints", False) and mode == "shared",
                     single_context=getattr(args, "single_context", False) and mode == "shared",
                     partial_replies=getattr(args, "partial_replies", False),
                     concise_terminal=getattr(args, "concise_terminal", False) and mode == "shared",
                     tokens_per_second=tokens_per_second))
        if mode == "shared":
            node.source_archive = getattr(args, "source_archive", False)
        replay = Replay(node, relevant(profiles), relevant(fixed), relevant(series), until, mode=mode,
                        schedule=args.schedule, images=images, network_delay=args.network_delay)
        data = replay.execute(model)
        temporary = path.with_suffix(".tmp")
        dump(temporary, data)
        temporary.replace(path)
        return data

    workers = {"shared": 1, "isolated": args.workers, "plain": getattr(args, "plain_workers", None) or len(partitions)}[mode]
    with ThreadPoolExecutor(max(1, workers)) as executor:
        rows = list(executor.map(individual, partitions))
    summary = Counter()
    telemetry = Counter()
    cases = {}
    observations = {}
    delays, first, reasoning, call_spans = [], [], [], []
    for row in rows:
        for name in ("arrivals", "timely", "scripts", "scripts_started", "scripts_completed", "scripts_horizon_eligible"):
            summary[name] += row[name]
        for name, value in row["telemetry"].items():
            if name.startswith("max_"):
                telemetry[name] = max(telemetry[name], value)
            else:
                telemetry[name] += value
        cases.update(row["cases"])
        if "observations" in row:
            observations.update(row["observations"])
        else:
            delays.extend(row["delays"])
        first.extend(row["ttft_text"])
        reasoning.extend(row["ttft_reasoning"])
        call_spans.extend(row.get("call_spans", ()))
    delays.extend(row["reply"] for row in observations.values() if "reply" in row)
    visible = [row["visible"] for row in observations.values() if "visible" in row]
    complete = [row["complete"] for row in observations.values() if "complete" in row]
    return {
        "cases": cases, "observations": observations,
        "summary": {**summary, **telemetry, "delivered": len(delays),
                                   "peak_inflight_calls": peak_inflight(call_spans),
                                   "reply_p50": median(delays) if delays else None,
                                   "reply_mean": mean(delays) if delays else None,
                                   "reply_p95": quantile(delays),
                                   "reply_p99": quantile(delays, .99),
                                   "visible_p50": median(visible) if visible else None,
                                   "visible_p95": quantile(visible), "visible_p99": quantile(visible, .99),
                                   "complete_p50": median(complete) if complete else None,
                                   "complete_p95": quantile(complete), "complete_p99": quantile(complete, .99),
                                   "reply_over_30s": sum(delay > 30 for delay in delays),
                                   "reply_over_60s": sum(delay > 60 for delay in delays),
                                   "ttft_text_p50": median(first) if first else None,
                                   "ttft_text_p95": quantile(first), "ttft_text_p99": quantile(first, .99),
                                   "ttft_reasoning_p50": median(reasoning) if reasoning else None},
    }


def recover_answers(out, modes, extra_time=0):
    """Reuse sealed deliveries, including replies received just after the service deadline."""
    for arm, run in modes.items():
        by_label = {}
        by_case_trace = {}
        by_recipient = defaultdict(list)
        for path in (out / arm).glob("*.jsonl"):
            direct = defaultdict(list)
            local = {}
            for row in records(path, {"arrival", "commit"}):
                if row["type"] == "arrival":
                    local[row["replay_key"]] = row
                else:
                    for item in row["deliveries"]:
                        direct[item["trace"]].append(item)
                        by_recipient[item["to"]].append(item)
            by_label.update(local)
            by_case_trace.update((label, direct[event["trace"]]) for label, event in local.items() if label in run["cases"])
        for label, case in run["cases"].items():
            event = by_label.get(label)
            if event is None:
                continue
            spec = case["spec"]
            start = event["at"]
            end = start + spec.get("window", 300) + extra_time
            recipient = spec.get("recipient", event["entity"])
            case["entity"] = recipient
            candidates = (by_case_trace[label]
                          if spec.get("direct_reply") or spec.get("group", "ordinary") == "ordinary"
                          else by_recipient[recipient])
            case["answers"] = [{"at": item["at"] - start, "to": item["to"], "content": item["content"]}
                               for item in candidates if item["to"] == recipient and start <= item["at"] <= end]


def grade(args, modes):
    if args.relaxed:
        recover_answers(getattr(args, "source_run", None) or args.out, modes, 600)
    items = defaultdict(dict)
    for arm, data in modes.items():
        for label, case in data["cases"].items():
            items[label][arm] = case

    order = sorted(items)
    sample = defaultdict(list)
    deterministic = []
    for label in order:
        check = next(iter(items[label].values()))["spec"]
        if "numeric" in check or "exact" in check:
            deterministic.append(label)
        else:
            sample[(check.get("group", "ordinary"), check.get("family", "ordinary"))].append(label)
    rng = random.Random(924)
    for subset in sample.values():
        rng.shuffle(subset)
    selected = []
    limit = args.judge_count if args.judge_count is not None else len(order)
    while sample and len(selected) < limit:
        for key in list(sample):
            selected.append(sample[key].pop())
            if not sample[key]:
                del sample[key]
            if len(selected) == limit:
                break

    if args.judge_base_url:
        judge_config = {"base_url": args.judge_base_url, "model": args.judge_model}
        config_path = args.out / "judge-config.json"
        if config_path.exists() and json.loads(config_path.read_text()) != judge_config:
            raise ValueError("Judge configuration differs from the saved run")
        if not config_path.exists() and (args.out / "judge").exists():
            raise ValueError("Existing scores have no local judge configuration")
        dump(config_path, judge_config)
        model = ChatModel(getattr(args, "judge_api_key", ""), max_tokens=3072,
                          model_name=args.judge_model, base_url=args.judge_base_url,
                          local_reasoning_effort=getattr(args, "judge_effort", None))
    else:
        if (args.out / "judge-config.json").exists():
            raise ValueError("This run uses a local judge")
        model = ChatModel.from_pi(args.auth, max_tokens=3072, reasoning_effort="low")
    rank = getattr(args, "judge_case_ranks", None)
    if rank is None:
        rank = {label: index for index, label in enumerate(order, 1)}
    mode_order = list(modes)

    def evaluate(label):
        candidates = items[label]
        case = next(iter(candidates.values()))["spec"]
        trace = rank[label]
        window = case.get("window", 300) + (600 if args.relaxed else 0)
        entity = case.get("recipient", next((r["entity"] for r in candidates.values() if r.get("triggered")), 1))
        check = {**case, "label": label, "group": case.get("group", "ordinary"), "trace": trace, "entity": entity,
                 "from": 0, "by": window}
        answers = {
            mode: [answer for answer in candidates.get(mode, {}).get("answers", [])
                   if answer.get("to", entity) == entity]
            for mode in mode_order
        }
        number = case.get("numeric", case.get("exact"))
        if type(number) is int and case.get("strict_numeric"):
            scores = {mode: {"score": 3 if any(a["content"].strip() == str(number)
                                               for a in answers[mode]) else 0}
                      for mode in mode_order}
        elif type(number) is int:
            scores = {m: {"score": max((numeric_score(a["content"], number) for a in answers[m]), default=0)}
                      for m in mode_order}
        elif "exact" in case:
            scores = {m: {"score": 3 if any(case["exact"] in a["content"] for a in answers[m]) else 0}
                      for m in mode_order}
        else:
            evidence = getattr(args, "grading_reference", {}).get(label)
            if evidence is None:
                evidence = next((c["evidence"] for c in candidates.values() if c.get("triggered")), [])
            admitted = {i + 1: {**e, "trace": i + 1} for i, e in enumerate(evidence)}
            check["sources"] = list(admitted)
            modes_for_case = {m: {entity: [
                {**a, "trace": trace, "to": a.get("to", entity)} for a in answers[m]
            ]} for m in mode_order}
            scores = assess(check, modes_for_case, args.out, admitted, model, relaxed=args.relaxed,
                            prompt_extra=getattr(args, "judge_prompt_extra", ""))
        return {"label": label, "family": case.get("family", "ordinary"),
                "group": check["group"], "scores": scores,
                "triggered": {m: candidates.get(m, {}).get("triggered", False) for m in mode_order}}

    totals = defaultdict(Counter)
    suffix = "-eventual" if args.relaxed else ""
    out = args.out / f"cases{suffix}.jsonl"
    with ThreadPoolExecutor(args.judge_workers or args.workers) as pool, out.open("wb") as file:
        for result in pool.map(evaluate, deterministic + selected):
            group = result["group"]
            scores = result["scores"]
            if any(v["score"] is None for v in scores.values()):
                totals[group]["unscored"] += 1
            else:
                totals[group]["cases"] += 1
                totals[group]["max"] += 3
                totals[group].update({arm: score["score"] for arm, score in scores.items()})
            file.write(encoded(result))
    dump(args.out / f"scores{suffix}.json", dict(totals))
    return dict(totals)


def rescore_relations(args):
    modes = json.loads((args.source_run / "summary.json").read_text())
    corrections = relation_corrections(args.data)
    for arm in modes.values():
        arm["cases"] = {label: case for label, case in arm["cases"].items()
                        if case["spec"].get("group") in {"guard", "integration"}}
        for label, case in arm["cases"].items():
            case["spec"].update(corrections.get(label, {}))
    recover_answers(args.source_run, modes)
    return grade(args, modes)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("phase", choices=("all", "run", "score", "rescore-relations"))
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--data", type=Path, default=Path("research/district-v2-data"))
    cli.add_argument("--workload", choices=WORKLOADS, default="dialogue")
    cli.add_argument("--schedule", choices=("reply", "fixed"), default="reply")
    cli.add_argument("--users", type=int, default=260)
    cli.add_argument("--days", type=int, default=84)
    cli.add_argument("--modes", nargs="+", choices=("shared", "plain", "isolated"), default=["shared", "plain"])
    cli.add_argument("--workers", type=int, default=32, help="Workers for the judge and legacy isolated mode")
    cli.add_argument("--judge-count", type=int, help="Optional limit on open-ended cases. Defaults to all cards")
    cli.add_argument("--judge-base-url")
    cli.add_argument("--judge-model")
    cli.add_argument("--judge-workers", type=int)
    cli.add_argument("--context-tokens", type=int, default=1_000_000)
    cli.add_argument("--max-tokens", type=int, default=196608)
    cli.add_argument("--network-delay", type=float, default=0)
    cli.add_argument("--single-context", action="store_true",
                     help="Put every shared-arm user in one protocol-3 context; preserve owner/shared access labels")
    cli.add_argument("--tokens-per-second", type=float, default=200,
                     help="Virtual response generation speed used for benchmark timeline and follow-ups")
    cli.add_argument("--reasoning", choices=("low", "high", "off"), default="low")
    cli.add_argument("--prompt", default="")
    cli.add_argument("--protocol", type=int, choices=(2, 3), default=None)
    cli.add_argument("--active-tokens", type=int, help="Request working-memory review at this input size")
    cli.add_argument("--focus-followups", action="store_true", help="Test a bounded same-path input on explicit follow-up batches")
    cli.add_argument("--plan-hints", action="store_true", help="Test retrieval of possibly affected shared plans")
    cli.add_argument("--source-run", type=Path, help="Sealed run directory for rescore-relations")
    cli.add_argument("--early", action="store_true")
    cli.add_argument("--relaxed", action="store_true", help="Score with ten more minutes using recorded deliveries")
    cli.add_argument("--auth", type=Path, default=Path("~/.pi/agent/auth.json"))
    args = cli.parse_args()
    if args.tokens_per_second <= 0:
        cli.error("--tokens-per-second must be positive")
    if args.single_context and args.protocol == 2:
        cli.error("--single-context requires protocol 3")
    if bool(args.judge_base_url) != bool(args.judge_model) or (args.judge_workers is not None and args.judge_workers < 1):
        cli.error("Specify judge URL and model together, with a positive worker count")
    if (args.phase == "rescore-relations") != (args.source_run is not None):
        cli.error("Specify --source-run only for rescore-relations")
    if args.source_run and args.source_run.resolve() == args.out.resolve():
        cli.error("Use a new output directory for rescoring")
    if not (1 <= args.users <= 260 and args.days > 0 and args.workers > 0 and args.network_delay >= 0
            and 0 < args.max_tokens < args.context_tokens and (args.judge_count is None or args.judge_count >= 0)):
        cli.error("Invalid population, window, worker count or token budget")
    if len(args.modes) > 2 or len(set(args.modes)) != len(args.modes):
        cli.error("Choose one mode or two distinct modes for paired grading")
    if args.active_tokens is not None and not 0 < args.active_tokens < args.context_tokens:
        cli.error("Working-memory review must fit within the context")
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / "run.json"
    previous = json.loads(path.read_text()) if path.exists() else None
    legacy = previous is not None and "protocol" not in previous
    args.protocol = args.protocol or (2 if legacy or "isolated" in args.modes else 3)
    if args.single_context and args.protocol != 3:
        cli.error("--single-context requires protocol 3")
    manifest = {key: value for key, value in vars(args).items() if key not in {
        "phase", "auth", "out", "relaxed", "source_run", "active_tokens", "focus_followups", "plan_hints",
        "judge_base_url", "judge_model", "judge_workers"
    }}
    if args.active_tokens is not None:
        manifest["active_tokens"] = args.active_tokens
    if args.focus_followups:
        manifest["focus_followups"] = True
    if args.plan_hints:
        manifest["plan_hints"] = True
    manifest["data"] = str(args.data)
    corrections_path = args.data / "relation-corrections.json"
    if args.protocol >= 3 and corrections_path.is_file() and (previous is None or "rubric_corrections_sha256" in previous):
        manifest["rubric_corrections_sha256"] = sha256(corrections_path.read_bytes()).hexdigest()
    if args.source_run:
        manifest["source_run"] = str(args.source_run)
    if legacy and args.protocol == 2:
        manifest.pop("protocol")
    if previous is not None and manifest != previous:
        cli.error("Run configuration differs from the existing manifest")
    dump(path, manifest)
    if args.phase == "rescore-relations":
        print(rescore_relations(args))
        return
    summary = args.out / "summary.json"
    if args.phase in {"run", "all"}:
        profiles, fixed, series, until = select(args)
        for index, item in enumerate(series):
            item["series_index"] = index
        images = {p.stem: "data:image/png;base64," + b64encode(p.read_bytes()).decode("ascii")
                  for p in (args.data / "assets").glob("*.png")}
        model = ChatModel.from_pi(args.auth, json_mode=False, stream=True, max_tokens=args.max_tokens,
                                  reasoning_effort=args.reasoning if args.reasoning != "off" else "low",
                                  thinking=args.reasoning != "off")
        with ThreadPoolExecutor(2) as pool:
            pairs = pool.map(partial(produce, args, profiles=profiles, fixed=fixed, series=series,
                                     until=until, images=images, model=model), args.modes)
            data = dict(zip(args.modes, pairs, strict=True))
        cross_recipient = {
            arm: {"cases": {label: case for label, case in result["cases"].items()
                            if "recipient" in case["spec"]}}
            for arm, result in data.items() if arm != "shared"
        }
        if any(arm["cases"] for arm in cross_recipient.values()):
            recover_answers(args.out, cross_recipient)
        dump(summary, data)
        print({arm: row["summary"] for arm, row in data.items()}, flush=True)
    if args.phase in {"score", "all"}:
        print(grade(args, json.loads(summary.read_text())), flush=True)


if __name__ == "__main__":
    main()

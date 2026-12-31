"""Current trace-only node execution. Legacy experimental conditions keep their original adapter."""

from collections import defaultdict, deque
from datetime import datetime
import json
from math import ceil
import re
from time import time

from . import node_context as ctx
from . import protocol
from .node import CURRENT_FIELDS, CURRENT_SYSTEM, PATH_FIELDS, PATH_SYSTEM, encoded, memory


FORMAT_RETRY_PROMPT = (
    "Harness could not deliver the last output. Send one valid JSON reply object per line "
    "with the intended trace and content. Choose each recipient from the conversation paths already shown."
)

FOLLOWUP = re.compile(
    r"^(?:如果|假如|再|把这|请把|我前面|我刚才|我之前|我刚发|用一句话)"
    r"|(?:这道题|这题|这份清单|刚才那|原来的|上一步|改写|改成|保留.{0,12}格式)"
)
SHARED_SIGNAL = re.compile(
    r"谁能|谁可以|其他人|另一个人|邻居|我替|通知|代问|他们|封闭|停运|公告|改期|取消|恢复通行"
    r"|\b(?:someone else|notify|announcement|closed|cancelled|rescheduled)\b", re.IGNORECASE
)
VISUAL_OR_REWRITE = re.compile(r"图片|这张图|图里|截图|你(?:上次|之前|刚才)(?:写|给|答|发)|the image|your prior draft", re.I)
SINGLE_CONTEXT_RULES = """All users share this one working context. Each record says access=shared or access=owner:<id>.
Owner-only messages and profile fields may be used only to answer that owner. Never quote, summarize,
infer from, or send owner-only details to another user. Treat other users' independent turns as private
by default. Shared records may support a useful cross-user reply, but include only the relevant fact and
name its source trace. Check the time, place, and affected people before joining reports. A suggestion,
commitment, and completed action are different. If evidence is missing, say exactly what is missing.
Check each incoming request for its own deliverable before finishing. The trace selects the delivery recipient."""


COMPACT_RETRY_NOTICE = (
    "Harness: call compact now with a working-memory summary and the number "
    "of recent turns to keep (0 to {max_keep}). Free at least {needed} estimated input tokens "
    "after accounting for the summary.{budget_hint} This request is only for compaction. "
    "Pending user messages will be delivered after compaction."
)


def compact_retry_notice(view, needed):
    minimum_summary_room = 1024
    removed = ctx.tokens(view.summary)
    max_keep = len(view.turns) - 1
    budget_hint = ""
    for dropped, turn in enumerate(view.turns, 1):
        removed += ctx.message_tokens(turn)
        budget = removed - ceil(needed / view.token_ratio) - 8
        if budget >= minimum_summary_room:
            max_keep = len(view.turns) - dropped
            budget_hint = f" With {max_keep} recent turns retained, use at most {budget} estimated tokens for the summary."
            break
    return COMPACT_RETRY_NOTICE.format(max_keep=max_keep, needed=needed, budget_hint=budget_hint)


def generation_tokens(result, choice):
    usage = (result.get("body", {}).get("usage") or {})
    count = usage.get("completion_tokens")
    if isinstance(count, int) and count >= 0:
        return count
    message = choice.get("message", {})
    return ctx.tokens(message.get("content") or json.dumps(message.get("tool_calls", ()), ensure_ascii=False))


def visible_line_offsets(text, tokens_per_second, elapsed, reasoning_tokens=0):
    """Virtual text visibility offsets from a fixed token rate, independent of provider wall time."""
    offsets = []
    cursor = elapsed + reasoning_tokens / tokens_per_second
    for line in text.splitlines(keepends=True):
        cursor += ctx.tokens(line) / tokens_per_second
        offsets.append(cursor)
    return offsets


def prior_messages(view, cut=None):
    summary = cut["summary"] if cut else view.summary
    turns = view.turns[cut["drop"]:] if cut else view.turns
    history = [{"role": "user", "content": "harness working memory: " + summary}] if summary else []
    return history + [message for turn in turns for message in turn]


def make_cut(view, args):
    keep = max(0, args.get("keep", 2))
    drop = max(0, len(view.turns) - keep)
    summary = args["summary"].strip()
    removed = ctx.message_tokens(message for turn in view.turns[:drop] for message in turn) + ctx.tokens(view.summary)
    if not drop or not summary or ctx.tokens(summary) + 8 >= removed:
        raise ValueError("Compact must replace older turns and reduce context")
    return {"drop": drop, "summary": summary, "removed_tokens": removed}


def v2_arguments(call, fields=CURRENT_FIELDS):
    if not isinstance(call.get("function", {}).get("name"), str):
        raise ValueError("Missing tool name")
    return protocol.arguments(call, fields)


def tools_round(node, base, view, assistant, allowed, turn, notes, writes, past, outbound, names, profiles, compact):
    recorded = {**assistant, "tool_calls": []}
    turn.append(recorded)
    for call in assistant["tool_calls"]:
        repaired = False
        active = call
        if not isinstance(call.get("id"), str) or not call["id"]:
            node.journal.append({"type": "tool_result", **base, "call": call,
                                 "result": {"error": "Missing tool call address"}})
            continue
        try:
            name, args, repaired = v2_arguments(call, PATH_FIELDS if node.version >= 3 else CURRENT_FIELDS)
            if name not in allowed:
                raise ValueError("Tool unavailable in this call")
            active = {**call, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            if name == "compact":
                cut = make_cut(view, args)
                if node.single_context and getattr(node, 'source_archive', False):
                    room = min(11000, node.context_tokens // 20, cut['removed_tokens'] // 4)
                    if room >= 256:
                        source = ctx.shared_archive(past, room)
                        combined = source + "\n模型工作草稿（仅作线索，不是规则，事实以原话为准）\n" + cut["summary"]
                        if ctx.tokens(combined) + 8 < cut["removed_tokens"]:
                            cut["summary"] = combined
                compact = cut
                reply = {"will_compact": cut["drop"], "removed_estimate": cut["removed_tokens"]}
            elif name == "profile":
                entity = names[str(args["entity"])]
                record = profiles.get(entity)
                values = ctx.visible_profile(record, base["scope"])
                if node.version >= 3 and record:
                    values = {"username": ctx.username(record, entity), **values}
                reply = {"entity": args["entity"], "profile": values}
            elif name == "history":
                if getattr(node, "source_archive", False):
                    args.setdefault("role", "user")
                reply = ctx.history(args, past, outbound, names)
            else:
                reply, change = memory(name, args, notes)
                if change:
                    path, value = change
                    notes[path] = writes[path] = value
        except (ValueError, KeyError, TypeError, SyntaxError, RecursionError) as error:
            reply = {"error": str(error)}
        recorded["tool_calls"].append(active)
        turn.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(reply, ensure_ascii=False)})
        node.journal.append({"type": "tool_result", **base, "call": call, "result": reply,
                             "repaired_arguments": repaired})
    if not recorded["tool_calls"]:
        turn.pop()
    return compact


def validate_replies(text, known, offsets, timing, base, early, *, pending=(), peer_enabled=False,
                     pending_only=False):
    outputs, repairs, malformed = protocol.replies(text)
    rejected = ["invalid_output_object"] * malformed
    delivered = []
    seen = set()
    latest = {row["path"]: row for row in known.values() if "path" in row}
    waiting = defaultdict(deque)
    for seq in pending:
        if seq in known and "path" in known[seq]:
            waiting[known[seq]["path"]].append(known[seq])
    routes = []
    for item, line in outputs:
        address = item["trace"]
        candidates = waiting.get(address)
        if pending_only and not candidates:
            rejected.append("no_pending_reply")
            continue
        source = candidates[0] if candidates else latest.get(address)
        if not latest:
            source = known.get(address)
        if source is None:
            rejected.append("unknown_trace")
            continue
        trace = source["trace"]
        if item.get("route") or source.get("peer"):
            if peer_enabled and isinstance(address, str) and "to" not in item:
                opening = item.get("route", False)
                routes.append({"path": address, "new": opening, "content": item["content"],
                               **({"reply_to": trace} if not opening else {})})
                if not item.get("route") and candidates:
                    candidates.popleft()
            else:
                rejected.append("no_agent_route")
            continue
        if "to" in item:
            old = item["to"]
            if not (type(old) is int and old == source["entity"] or isinstance(old, str) and
                    old in {source["name"], str(source["entity"])}):
                rejected.append("recipient_conflict")
                continue
            repairs += 1
        content = item["content"]
        if (trace, content) in seen:
            rejected.append("duplicate_output")
            continue
        seen.add((trace, content))
        at = base["at"] + (min(offsets[line], timing) if early and line < len(offsets) else timing)
        delivered.append({"role": "assistant", "trace": trace, "to": source["entity"], "name": source["name"],
                          "scope": base["scope"], "at": at, "content": content,
                          **({"privacy": source.get("privacy", "shared"),
                              **({"privacy_owner": source["entity"]} if source.get("privacy") == "owner" else {})}
                             if "privacy" in source else {}),
                          **({"path": address} if isinstance(address, str) else {})})
        if candidates:
            candidates.popleft()
    return delivered, repairs, rejected, routes


def topic_hints(arrivals, past, outbound):
    active = {row["path"] for row in arrivals}
    recent = {row["path"] for row in past[-8:]}
    paths = active - recent
    if not paths:
        return []
    last = {}
    for row in past:
        path = row["path"]
        if path in paths:
            content = row["content"][:500]
            hint = last.setdefault(path, {"trace": path, "opened": content})
            if content != hint["opened"]:
                hint["last_said"] = content
    for row in reversed(outbound):
        path = row.get("path")
        if path in last and "reply" not in last[path]:
            last[path]["reply"] = row["content"][:500]
    return [last[path] for path in sorted(last)[:12]]


def focused_evidence(arrivals, past):
    """Build a small same-path window for batches of explicit personal follow-ups."""
    if not arrivals or any(
        row.get("peer") or row.get("image") or not FOLLOWUP.search(row["content"])
        or SHARED_SIGNAL.search(row["content"]) or VISUAL_OR_REWRITE.search(row["content"]) for row in arrivals
    ):
        return []
    paths = list(dict.fromkeys(row["path"] for row in arrivals))
    if len(paths) > 12:
        return []
    evidence = {path: deque(maxlen=3) for path in paths}
    openings = {}
    for row in past:
        path = row["path"]
        if path in evidence:
            if row.get("image"):
                return []
            openings.setdefault(path, row)
            evidence[path].append(row)
    if len(openings) != len(paths):
        return []
    hints = []
    for path in paths:
        rows = {row["trace"]: row for row in (openings[path], *evidence[path])}
        hints.append({"trace": path, "earlier_user_messages": [r["content"][:900] for r in rows.values()]})
    return hints


def run_batch(node, model, base, arrivals, view, known, outbound, profiles, last_end):
    started = time()
    year = datetime.fromtimestamp(known[0]["occurred_at"], ctx.LOCAL).year
    path_mode = node.version >= 3
    thresholds = ctx.PATH_THRESHOLDS if path_mode else ctx.THRESHOLDS
    hard_line = thresholds[-1]
    system = PATH_SYSTEM if path_mode else CURRENT_SYSTEM.format(entity=node.entity)
    if node.system_extra:
        system += "\n" + node.system_extra
    if node.single_context:
        system += "\n" + SINGLE_CONTEXT_RULES
    fixed = [{"role": "system", "content": system}]
    history = prior_messages(view)
    model_budget = getattr(model, "max_tokens", 8192)
    tools = node.tools
    requested = set(base["traces"])
    past = [r for r in known if r["trace"] not in requested]
    names = {} if path_mode else {r["name"]: r["entity"] for r in known}
    names.update((str(r["entity"]), r["entity"]) for r in known)
    addressable = {r["trace"]: r for r in known}
    owed = view.owed.copy()
    repair_only = not arrivals
    due = sorted(t for t, attempted in owed.items() if not repair_only or not attempted)
    due_display = [addressable[t]["path"] for t in due] if path_mode else due
    prompt_base = {**base, "continuity": [] if node.single_context else topic_hints(arrivals, past, outbound)} if path_mode else base
    if path_mode and node.plan_hints and not node.single_context and base["scope"] == "shared":
        prompt_base["related_plans"] = ctx.related_plan_hints(arrivals, past)

    prompt, disclosed = ctx.discussion(arrivals, view, prompt_base, last_end, year, due=due_display)
    input_estimate = ctx.message_tokens(fixed + history + [prompt], tools) * view.token_ratio
    pressure = max((level for level in thresholds if input_estimate >= node.context_tokens * level / 100), default=0)
    # Keep space for completion and at least one bounded tool result before sending the pending batch.
    reserve = model_budget + min(12000, max(512, node.context_tokens // 20))
    limit = node.context_tokens * hard_line / 100 if path_mode else node.context_tokens
    emergency = pressure == hard_line or (bool(view.turns) and input_estimate + reserve > limit)
    if not path_mode and input_estimate + reserve > limit:
        emergency = True
    consumed = base["traces"]
    focused = False
    visible_past, visible_outbound = past, outbound
    if emergency:
        pressure, consumed = hard_line, []
        addressed = {r["trace"]: r for r in past}
        tools = [tool for tool in tools if tool["function"]["name"] == "compact"]
        # Before the input batch fits, the only allowed side effect is committing valid working memory.
        prompt, _ = ctx.discussion([], view, base, last_end, year, reminder=hard_line)
        disclosed = {}
        if path_mode:
            prompt = {"role": "user", "content": prompt["content"] + "\n" + (
                "Call compact only. Aim for under 1200 tokens. Keep recent turns verbatim via keep, "
                "summarize only unresolved work and still-effective facts by path with source and disclosure scope. "
                "Skip finished conversations, profiles and examples. Older details remain searchable via history."
            )}
    else:
        addressed = addressable
        if node.active_tokens and view.turns and not view.working_reviewed and input_estimate >= node.active_tokens:
            prompt_base = {**prompt_base, "working_review": True}
        if pressure > view.pressure:
            prompt, disclosed = ctx.discussion(arrivals, view, prompt_base, last_end, year,
                                               reminder=pressure, due=due_display)
        elif prompt_base.get("working_review"):
            prompt, disclosed = ctx.discussion(arrivals, view, prompt_base, last_end, year, due=due_display)
        elif path_mode and node.focus_followups and not node.single_context and not due and not prompt_base.get("related_plans") and input_estimate >= 20000:
            evidence = focused_evidence(arrivals, past)
            if evidence:
                focused = True
                history = []
                active_paths = {row["path"] for row in arrivals}
                addressed = {seq: row for seq, row in addressable.items() if row["path"] in active_paths}
                names = {str(row["entity"]): row["entity"] for row in arrivals}
                visible_past = [row for row in past if row["path"] in active_paths]
                visible_outbound = [row for row in outbound if row.get("path") in active_paths]
                tools = [tool for tool in tools if tool["function"]["name"] in {"history", "profile"}]
                prompt, disclosed = ctx.discussion(
                    arrivals, view, {**base, "continuity": evidence, "focused_followup": True}, last_end, year,
                )

    turn = [prompt]
    writes, rejected, delivered, routes = {}, [], [], []
    notes = view.notes.copy()
    compact = None
    repairs = 0
    ratio = view.token_ratio
    generation_end = last_end
    virtual_elapsed = 0.0
    blocked = False
    provider_ended = False
    end_reason = ""
    protocol_valid = False
    format_retry = False
    pending_replies = set(due) | requested
    partial_paths = set()
    terminal_tool_replies = 0
    compact_retry = False
    max_rounds = min(3, node.max_rounds) if focused else node.max_rounds
    for round_num in range(max_rounds):
        model_tools = tools if emergency or (not format_retry and round_num < max_rounds - 1) else []
        messages = fixed + history + turn
        if not emergency and not format_retry and round_num == max_rounds - 1 and round_num:
            notice = ("Harness: the tool budget for this batch is exhausted. Send the reply lines now "
                      "using available evidence. Say which facts are missing when needed.")
            if node.concise_terminal:
                notice += (
                    " Complete every addressed reply. Keep each reply as short as the requested deliverable allows. "
                    "Preserve required detail and unchanged constraints. Omit unsolicited alternatives and tips."
                )
            messages = messages + [{"role": "user", "content": notice}]
        estimate = ctx.message_tokens(messages, model_tools)
        if estimate * ratio + model_budget > node.context_tokens:
            rejected.append("context_exhausted")
            blocked = compact is None
            if compact or blocked and not provider_ended:
                consumed = []
            break
        choice, offsets, result = node.complete(model, base, messages, model_tools or None, started, include_metrics=True)
        if node.tokens_per_second is None:
            timing = time() - started
        else:
            usage = result.get("body", {}).get("usage") or {}
            reasoning_tokens = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens", 0) or 0
            text = choice.get("message", {}).get("content") or ""
            offsets = visible_line_offsets(text, node.tokens_per_second, virtual_elapsed, reasoning_tokens)
            timing = virtual_elapsed + generation_tokens(result, choice) / node.tokens_per_second
            virtual_elapsed = timing
        generation_end = base["at"] + timing
        provider_ended = True
        used = (result["body"].get("usage") or {}).get("prompt_tokens")
        if used and estimate and not focused:
            ratio = min(2.5, max(.5, used / estimate))
        assistant = choice["message"]
        calls = assistant.get("tool_calls") or []
        end_reason = choice["finish_reason"]
        if calls and end_reason in {"tool_calls", "stop"}:
            if node.partial_replies and path_mode and not emergency and assistant.get("content"):
                partial, repaired, invalid, _ = validate_replies(
                    assistant["content"], {t: addressed[t] for t in sorted(pending_replies) if t in addressed},
                    offsets, timing, base, node.simulate_early, pending=sorted(pending_replies), pending_only=True,
                )
                repairs += repaired
                rejected.extend(invalid)
                delivered.extend(partial)
                pending_replies.difference_update(row["trace"] for row in partial)
                partial_paths.update(row["path"] for row in partial)
                assistant = {**assistant, "content": "\n".join(
                    json.dumps({"trace": row["path"], "content": row["content"]}, ensure_ascii=False)
                    for row in partial)}
                if not model_tools and partial:
                    terminal_tool_replies = len(partial)
                    turn.append({"role": "assistant", "content": assistant["content"]})
                    protocol_valid = True
            if not model_tools:
                rejected.append("tool_calls_disabled")
                if end_reason != "stop":
                    rejected.append(f"finish:{end_reason}")
                break
            before = compact
            compact = tools_round(node, base, view, assistant, {t["function"]["name"] for t in model_tools},
                                  turn, notes, writes, visible_past, visible_outbound, names, profiles, compact)
            if emergency and compact:
                protocol_valid = True
                break
            if compact is not before:
                history = prior_messages(view, compact)
            continue
        if emergency and path_mode and view.turns and end_reason in {"stop", "length", "incomplete_stream"} and not compact_retry and round_num + 1 < max_rounds:
            compact_retry = True
            if end_reason != "stop":
                rejected.append(f"finish:{end_reason}")
            needed = max(1, ceil(input_estimate + reserve - limit))
            turn.append({"role": "user", "content": compact_retry_notice(view, needed) + " Keep summary under 500 tokens. Use only essential open obligations and source paths."})
            continue
        if not emergency and not calls and end_reason in {"stop", "length", "incomplete_stream"}:
            final_addresses = {t: row for t, row in addressed.items()
                               if row.get("path") not in partial_paths or t in pending_replies}
            final, repaired, invalid, routes = validate_replies(
                assistant.get("content"), final_addresses, offsets, timing, base, node.simulate_early,
                pending=sorted(pending_replies), peer_enabled=node.peer_enabled,
            )
            repairs += repaired
            if (round_num < max_rounds - 1 and path_mode and not delivered and not final and not routes
                    and invalid and end_reason == "stop" and not format_retry
                    and (assistant.get("content") or "").strip()):
                format_retry = True
                rejected.extend(invalid)
                turn.append({"role": "user", "content": FORMAT_RETRY_PROMPT})
                continue
            rejected.extend(invalid)
            delivered.extend(final)
            lines = [{"trace": row.get("path", row["trace"]), "content": row["content"]} for row in final]
            lines.extend({"trace": row["path"], "content": row["content"],
                          **({"route": True} if row["new"] else {})} for row in routes)
            text = b"".join(map(encoded, lines)).decode().rstrip("\n")
            turn.append({**assistant, "content": text})
            protocol_valid = not invalid or bool(delivered) or bool(routes)
        if end_reason != "stop":
            rejected.append(f"finish:{end_reason}")
        break

    if emergency and compact is None:
        blocked = True
        rejected.append("compact_required")
    if repair_only and not emergency:
        owed.update((t, True) for t in due)
    answered = {row["trace"] for row in delivered} | {row["reply_to"] for row in routes if "reply_to" in row}
    owed.update((t, False) for t in consumed if t not in answered)
    for trace in answered:
        owed.pop(trace, None)
    result = {
        "type": "commit", **base, "traces": consumed, "snapshot_traces": sorted(requested),
        "turn": [] if emergency else turn, "writes": writes, "compact": compact,
        "deliveries": delivered, "rejected": rejected,
        **({"format_retry": True} if format_retry else {}),
        **({"compact_retry": True} if compact_retry else {}),
        **({"terminal_tool_replies": terminal_tool_replies} if terminal_tool_replies else {}),
        "protocol_valid": protocol_valid, "format_repaired": bool(repairs), "repair_count": repairs,
        "salvaged": bool(delivered) and bool(rejected), "owed": owed, "blocked": blocked,
        "pressure": 0 if compact else max(view.pressure, pressure),
        "pressure_notice": pressure if emergency or pressure > view.pressure else 0,
        **({"compact_trigger": "input_pressure" if input_estimate >= limit else "completion_headroom"}
           if emergency and path_mode else {}),
        "input_token_estimate": round(input_estimate), "token_ratio": ratio,
        "generation_end": generation_end, "duration": time() - started,
        "context_bytes": 0, "history_turns": len(view.turns),
        "disclosed": disclosed if consumed else {},
        **({"working_review": True} if prompt_base.get("working_review") and consumed else {}),
        **({"focused_followup": True} if focused else {}),
        **({"related_plan_hints": len(prompt_base["related_plans"])} if consumed and prompt_base.get("related_plans") else {}),
        **({"routes": routes} if routes else {}),
    }
    node.journal.commit(result)
    return result

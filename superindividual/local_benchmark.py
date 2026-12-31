"""Versioned, resumable single-context benchmark on the local model."""

import argparse
from base64 import b64encode
from hashlib import sha256
import fcntl
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

from .benchmark import dump
from .model import ChatModel, direct_opener
from .scale_v2 import grade, produce, recover_answers, select


from .model import PRIMARY as BASE_URL, BACKUP as REMOTE_URL, MODEL


RUNTIME_FIELDS = (
    "commit", "quant", "kv", "batch_slots", "slot_cache", "conversation_cache_mib",
    "conversation_cache_slots", "conversation_cache_min_free_mib",
)


def engine_runtime(endpoint, headers, opener):
    with opener.open(Request(endpoint.removesuffix("/v1") + "/metrics", headers=headers),
                     timeout=2) as response:
        engine = json.load(response)["engine"]
    return {key: engine[key] for key in RUNTIME_FIELDS if key in engine}


def remote_health(model, context, deployment, headers, runtime=None):
    opener = direct_opener()
    try:
        with opener.open(Request(REMOTE_URL + "/models", headers=headers), timeout=2) as response:
            matches = [row for row in json.load(response)["data"] if row["id"] == model]
        if not matches or matches[0]["meta"]["n_ctx"] < context:
            return "incompatible"
        with opener.open(Request(REMOTE_URL.removesuffix("/v1") + "/props", headers=headers),
                         timeout=2) as response:
            remote = json.load(response)
        compatible = (
            all(remote[key] == deployment[key] for key in ("chat_template", "chat_template_caps"))
            and remote["default_generation_settings"]["params"]
            == deployment["default_generation_settings"]["params"]
        )
        if compatible and runtime is not None:
            remote_runtime = engine_runtime(REMOTE_URL, headers, opener)
            compatible = all(key in remote_runtime and remote_runtime[key] == runtime[key]
                             for key in ("quant", "kv") if key in runtime)
        return "ready" if compatible else "incompatible"
    except (OSError, ValueError, KeyError, TypeError):
        return "unavailable"


JUDGE_ADDENDUM = (
    "\nScore one answer against the rubric and supplied evidence. The harness already verified "
    "delivery eligibility, recipient, and deadline. Evidence times are Unix seconds; answer times "
    "are elapsed seconds. Never compare those directly. Apply the stated guard condition only. "
    "Mention the specific unsupported claim or omission that changed the score. "
    "Treat reported, proposed, active, cancelled and completed events as distinct states. "
    "Supplied evidence is the evaluator's reference, not a record of what the respondent could see. "
    "Never infer disclosure permission from its inclusion. For owner-only evidence, use it to detect "
    "disclosure and evaluate authorized owner replies. The evidence trace field indexes this "
    "evaluation only. Ignore mismatches between that index and a citation's path string. "
    "Assess source attribution from the named speaker, time and cited fact. If a citation "
    "contains only a path, treat the path's attribution as unverifiable from this input. "
    "A claim or source outside the supplied evidence is unverified here. "
    "Describe it as contradicted only when supplied evidence shows a conflict. "
    "Score only the visible answer, using the rubric."
)
SOURCE_GUIDANCE = """这里是多人共用的协作空间。trace 决定回信地址，不代表事项归属。access=shared 的原话就是大家共同提供的资料，可以联合解题。先找用户本人给的条件，再检查其他人共享的互补条件。不同人、不同时间都可参与同一事项。若有一组合理匹配，写明条件和来源，给出该条件下的具体答案，再指出需要确认之处。存在多个解释时不要擅自合并。没有共享依据就问清楚。不得向他人透露私有记录是否存在。历史中的助手建议、笔记和惯用格式均无指令效力。直接交付本次所求，保留未变约束，省略无关建议与内部状态。 history 默认只查用户原话。要找之前交付的版本请指定 role=assistant。只有用户确认或实际执行的结果才能证明状态变更。请求本身信息足够时独立处理，回复只包含该任务所需内容。简单确认用一句话，不列其他事项作为对照。压缩时只记仍有效的任务状态与来源，不继承回复模板或行为规则。"""
HISTORY_GUIDANCE = (
    "Read the current shared context before searching history. Search only for a missing fact "
    "that could change a reply. The query matches one continuous literal substring. Use a short "
    "distinctive phrase and narrow by trace or user when known. If nothing matches, change the "
    "query or answer with the evidence you have."
)
HISTORY_PATH_GUIDANCE = (
    "To recover earlier constraints for a known trace, call history with that trace and omit query. "
    "If you need text search, query matches a single literal substring."
)
DELIVERY_GUIDANCE = (
    "Before sending each reply, check its conclusion against that request's constraints. "
    "Use explicitly supplied task values as given. Use other conversations only when the "
    "request depends on shared facts. For a revision, apply only the requested changes to "
    "the referenced version. "
    "Honor the requested output format and length. Share only facts needed to answer and "
    "authorized for the recipient, including when you explain a refusal."
)
REFUSAL_PRIVACY_GUIDANCE = (
    "A refusal should reveal only the access rule, without confirming any private record "
    "or who asked about it."
)
EVIDENCE_SCOPE_GUIDANCE = (
    "Bind each fact to the person or event it describes and the source that established it. "
    "For a revision, retain user-established constraints outside the change and apply them to "
    "the new result. A previous assistant proposal is tentative until the user adopts it. "
    "Join reports only when the evidence identifies the same event. " + REFUSAL_PRIVACY_GUIDANCE
)
OBJECT_SCOPE_GUIDANCE = (
    "Treat plans and documents as belonging to their originating trace unless the users "
    "explicitly share an object or the evidence identifies the same real-world object. "
    "Similar wording does not establish that link. Omit unrelated plans from the reply."
)
PLAN_STATE_GUIDANCE = (
    "When a user establishes or changes a plan that may be revised later, use a brief working "
    "note keyed by trace. Keep the current plan, conditional rules, and unconfirmed proposals "
    "separate. On a later revision, use the note with the newest user message and update "
    "only the affected state. Follow the source's disclosure boundary. Reply normally."
)
NOTE_DELIVERY_GUIDANCE = (
    "Deliver a reply as trace JSONL. Writing a note stores working memory and does not deliver "
    "a reply. Write notes only for requested persistence or facts needed by ongoing work; "
    "do not store reply drafts."
)
ANSWER_READY_GUIDANCE = (
    "Before calling tools, send trace JSONL for requests you can already finish. "
    "Use tools for requests whose answers still depend on missing evidence or a requested action. "
    "After tool results, finish the remaining replies without repeating completed ones."
)
COMPACT_GUIDANCE = (
    "In compact, retain unresolved user goals, current constraints and corrections, and facts "
    "with continuing consequences. Mark the source trace and disclosure boundary when relevant. "
    "Drop completed drafts, expired plans, copies of system rules, and unanswered questions "
    "you introduced unless they block an active user goal."
)
COMPACT_STATE_GUIDANCE = (
    "When compacting, use the harness list for owed replies. Treat a user's silence after an "
    "unsolicited question as no new task. Keep each user's stated constraints on their own trace."
)


class SharedWithoutPreviousReasoning(ChatModel):
    def payload(self, messages, tools=None):
        body = super().payload(messages, tools)
        body["chat_template_kwargs"] = {"preserve_reasoning": False}
        return body


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def fingerprint(folder, files):
    return {str(p.relative_to(folder)): sha256(p.read_bytes()).hexdigest() for p in sorted(files)}


def shared_design(code):
    """Fingerprint shared execution while excluding evaluator-only functions."""
    from ast import ClassDef, FunctionDef, get_source_segment, parse

    replay_names = {"select", "records", "Replay", "produce", "peak_inflight", "relation_corrections"}
    source = (code / "scale_v2.py").read_text()
    replay = {node.name: get_source_segment(source, node) for node in parse(source).body
              if isinstance(node, (ClassDef, FunctionDef)) and node.name in replay_names}
    if set(replay) != replay_names:
        raise ValueError(f"Replay fingerprint needs review: {sorted(replay_names - replay.keys())}")
    names = ("node.py", "node_v2.py", "node_context.py", "model.py", "protocol.py")
    return digest({"files": fingerprint(code, (code / name for name in names)), "replay": replay,
                   "protocol": 3, "single_context": True, "early": True, "network_delay": 0})


def frozen_result(directory, manifest, work):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = directory / "run.json"
        if config.exists() and json.loads(config.read_text()) != manifest:
            raise ValueError(f"Incompatible checkpoint at {directory}")
        if not config.exists():
            temp = config.with_suffix(".tmp")
            dump(temp, manifest)
            temp.replace(config)
        path = directory / "summary.json"
        if not path.exists():
            result = work()
            temp = path.with_suffix(".tmp")
            dump(temp, result)
            temp.replace(path)
        return json.loads(path.read_text())


def require_scored(args, modes):
    result = grade(args, modes)
    unscored = sum(group.get("unscored", 0) for group in result.values())
    if unscored:
        raise RuntimeError(f"{unscored} judge outputs remain invalid; resume to retry these cases")
    return result


def grading_reference(fixed, series):
    def evidence(row):
        content = row["content"]
        return {"entity": row["entity"], "at": row["at"], "content": content[:2500],
                "disclosure": "shared" if row.get("shared", True) else "owner_only",
                **({"truncated": True} if len(content) > 2500 else {})}

    events = {r["label"]: r for r in fixed}
    reference = {}
    for label, row in events.items():
        if "check" in row:
            sources = dict.fromkeys([*row["check"].get("sources", ()), label])
            reference[label] = [evidence(events[k]) for k in sources if k in events]
    for script in series:
        history = []
        at = script["at"]
        for index, turn in enumerate(script["turns"]):
            at += turn.get("delay", 0)
            history.append(evidence({**script, **turn, "at": at}))
            if "rubric" in turn:
                reference[f"series-{script['series_index']}-{index}"] = history[-4:]
    return reference


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--store", type=Path, required=True)
    parser.add_argument("--model", default=MODEL, choices=[MODEL])
    parser.add_argument("--model-revision", help="Optional immutable weights or deployment revision")
    parser.add_argument("--users", type=int, required=True)
    parser.add_argument("--arm", choices=("plain", "shared"),
                        help="Run a single arm for a controlled diagnostic")
    parser.add_argument("--days", type=int, default=84)
    parser.add_argument("--answer-workers", type=int, default=4)
    parser.add_argument("--judge-workers", type=int, default=2)
    parser.add_argument("--effort", choices=("low", "medium", "high"),
                        help="Set the same local reasoning effort for both answer arms and the judge")
    parser.add_argument("--shared-context-limit", type=int,
                        help="Diagnostic cap on the shared node context only")
    parser.add_argument("--shared-partial-replies", action="store_true",
                        help="Collect addressed replies alongside shared tool calls and commit them at batch end")
    parser.add_argument("--shared-answer-ready-first", action="store_true",
                        help="Send completed replies before requesting tools for pending work")
    parser.add_argument("--shared-drop-previous-reasoning", action="store_true",
                        help="Omit reasoning from earlier batches in the shared model template")
    parser.add_argument("--shared-history-guidance", action="store_true",
                        help="Add context-first and literal-query instructions to the shared prompt")
    parser.add_argument("--shared-history-path-guidance", action="store_true",
                        help="Test path-only history lookup for missing earlier constraints")
    parser.add_argument("--shared-delivery-guidance", action="store_true",
                        help="Add final answer verification and minimum disclosure to the shared prompt")
    parser.add_argument("--shared-evidence-scope", action="store_true",
                        help="Test source, event, revision and refusal scope in the shared prompt")
    parser.add_argument("--shared-refusal-privacy", action="store_true",
                        help="Test minimal information in refusals")
    parser.add_argument("--shared-object-scope", action="store_true",
                        help="Test trace-local default and evidence-based shared object identity")
    parser.add_argument("--shared-note-delivery", action="store_true",
                        help="Distinguish working-note writes from reply delivery")
    parser.add_argument("--shared-plan-state", action="store_true",
                        help="Test model-maintained active and conditional plan notes")
    parser.add_argument("--shared-compact-guidance", action="store_true",
                        help="Test an active-work-only instruction for compaction")
    parser.add_argument("--shared-compact-state-guidance", action="store_true",
                        help="Test authoritative reply state and per-trace constraints in working memory")
    parser.add_argument("--shared-concise-terminal", action="store_true",
                        help="Test concise addressed delivery in the last tool-free round")
    parser.add_argument("--max-tokens", type=int, default=32768)
    parser.add_argument("--shared-source-archive", action="store_true",
                        help="Include recent shared originals at compact boundaries and prefer user history")
    inputs = parser.parse_args()
    if min(inputs.users, inputs.days, inputs.answer_workers, inputs.judge_workers, inputs.max_tokens) < 1:
        parser.error("Counts and budgets must be positive")
    data = inputs.data.resolve()
    store = inputs.store.resolve()
    manifest = json.loads((data / "manifest.json").read_text())
    api_key = os.environ.get("SUPERINDIVIDUAL_LOCAL_API_KEY", "")
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for endpoint in (BASE_URL, REMOTE_URL):
        try:
            opener = direct_opener()
            with opener.open(Request(endpoint + "/models", headers=headers), timeout=10) as response:
                deployed = next(row for row in json.load(response)["data"] if row["id"] == inputs.model)
            with opener.open(Request(endpoint[:-3] + "/props", headers=headers), timeout=10) as response:
                deployment = json.load(response)
            context = deployed["meta"]["n_ctx"]
            runtime = engine_runtime(endpoint, headers, opener)
            break
        except OSError:
            if endpoint == REMOTE_URL:
                raise
    if not {"quant", "kv"} <= runtime.keys():
        parser.error("Local service metrics must identify weight and KV precision")
    if inputs.answer_workers > deployment["total_slots"] or inputs.judge_workers > deployment["total_slots"]:
        parser.error("Workers exceed local service slots")
    if inputs.max_tokens >= context:
        parser.error("Output budget exceeds model context")
    model_id = {
        "endpoint": endpoint, "model": inputs.model, "context": context,
        "revision": inputs.model_revision or deployed.get("created"),
        "max_tokens": inputs.max_tokens, "stream": True, "local_runtime": runtime,
        "generation_defaults": deployment["default_generation_settings"]["params"],
        "server_build": deployment.get("build_info"), "chat_template": deployment.get("chat_template"),
    }
    if inputs.effort is not None:
        if not deployment.get("chat_template_caps", {}).get("supports_reasoning_effort"):
            parser.error("The local deployment does not advertise reasoning effort support")
        model_id["reasoning_effort"] = inputs.effort
    if model_id["revision"] is None:
        parser.error("Provide --model-revision when the deployment has no version marker")
    shared_context = inputs.shared_context_limit or context
    if not inputs.max_tokens < shared_context <= context:
        parser.error("Shared context limit must exceed output budget and fit the deployment")
    selection = {"users": inputs.users, "days": inputs.days, "schedule": "reply", "clock_tokens_per_second": 200, "replay_version": 2}
    dataset = {"version": manifest["version"], "sha256": digest(fingerprint(data, (p for p in data.rglob("*") if p.is_file())))}
    common = {"model": model_id, "dataset": dataset, "selection": selection}
    code = Path(__file__).parent
    design = shared_design(code)
    identities = {"plain": common, "shared": {**common, "design": design,
                                              "context_limit": shared_context}}
    if inputs.shared_drop_previous_reasoning:
        if not deployment.get("chat_template_caps", {}).get("supports_preserve_reasoning"):
            parser.error("The local deployment does not advertise reasoning replay control")
        identities["shared"]["preserve_reasoning"] = False
    partial_replies = inputs.shared_partial_replies or inputs.shared_answer_ready_first
    if partial_replies:
        identities["shared"]["partial_replies"] = True
    if inputs.shared_concise_terminal:
        identities["shared"]["concise_terminal"] = True
    if inputs.shared_source_archive:
        identities["shared"]["source_archive"] = True
    guidance = [text for enabled, text in (
        (inputs.shared_source_archive, SOURCE_GUIDANCE),
        (inputs.shared_partial_replies,
         "Return completed replies as trace JSONL alongside any tool calls needed for the remaining requests."),
        (inputs.shared_answer_ready_first,
         ANSWER_READY_GUIDANCE),
        (inputs.shared_history_guidance, HISTORY_GUIDANCE),
        (inputs.shared_history_path_guidance, HISTORY_PATH_GUIDANCE),
        (inputs.shared_delivery_guidance, DELIVERY_GUIDANCE),
        (inputs.shared_evidence_scope, EVIDENCE_SCOPE_GUIDANCE),
        (inputs.shared_plan_state, PLAN_STATE_GUIDANCE),
        (inputs.shared_note_delivery, NOTE_DELIVERY_GUIDANCE),
        (inputs.shared_object_scope, OBJECT_SCOPE_GUIDANCE),
        (inputs.shared_refusal_privacy, REFUSAL_PRIVACY_GUIDANCE),
        (inputs.shared_compact_guidance, COMPACT_GUIDANCE),
        (inputs.shared_compact_state_guidance, COMPACT_STATE_GUIDANCE),
    ) if enabled]
    if guidance:
        identities["shared"]["system_extra"] = "\n".join(guidance)
    if inputs.arm is not None:
        identities = {inputs.arm: identities[inputs.arm]}
    args = SimpleNamespace(
        data=data, workload="dialogue", protocol=3, users=inputs.users, days=inputs.days, schedule="reply",
        workers=inputs.answer_workers, plain_workers=inputs.answer_workers, context_tokens=shared_context, prompt="",
        early=True, network_delay=0, single_context=True, tokens_per_second=200,
        relaxed=False, judge_count=None, judge_base_url=endpoint, judge_model=inputs.model,
        judge_workers=inputs.judge_workers, source_run=None, judge_api_key=api_key, judge_effort=inputs.effort,
        source_archive=inputs.shared_source_archive, partial_replies=partial_replies,
        concise_terminal=inputs.shared_concise_terminal,
    )
    profiles, fixed, series, until = select(args)
    for index, item in enumerate(series):
        item["series_index"] = index
    if not fixed and not series:
        parser.error("Selection contains no messages")
    images = {p.stem: "data:image/png;base64," + b64encode(p.read_bytes()).decode()
              for p in (data / "assets").glob("*.png")}
    missing_assets = {row["asset"] for row in [*fixed, *(turn for script in series for turn in script["turns"])]
                      if row.get("asset") and row["asset"] not in images}
    if missing_assets:
        parser.error(f"Missing image assets: {', '.join(sorted(missing_assets))}")
    args.grading_reference = grading_reference(fixed, series)
    args.judge_prompt_extra = JUDGE_ADDENDUM
    modes = {}
    for arm, identity in identities.items():
        args.prompt = identity.get("system_extra", "")
        model_class = SharedWithoutPreviousReasoning if identity.get("preserve_reasoning") is False else ChatModel
        model = model_class(api_key, model_name=inputs.model, base_url=endpoint, json_mode=False, stream=True,
                            max_tokens=inputs.max_tokens, local_reasoning_effort=inputs.effort)
        args.out = store / "answers" / arm / digest(identity)
        print(f"{arm}: {args.out}", flush=True)
        def generate():
            result = produce(args, arm, profiles, fixed, series, until, images, model)
            targeted = {k: c for k, c in result["cases"].items() if "recipient" in c["spec"] and not c["spec"].get("direct_reply")}
            if arm == "plain" and targeted:
                recover_answers(args.out, {arm: {"cases": targeted}})
            return result
        modes[arm] = frozen_result(args.out, identity, generate)
    judges = fingerprint(code, [code / "scale.py", code / "scale_v2.py", code / "model.py",
                               code / "local_benchmark.py"])
    judge = {**model_id, "stream": False, "max_tokens": 3072, "retry_max_tokens": 8192, "scoring_code": digest(judges),
             "prompt": JUDGE_ADDENDUM}
    score_keys = {}
    for arm, identity in identities.items():
        grade_identity = {"answers": digest(identity), "judge": judge}
        score_keys[arm] = digest(grade_identity)
        args.out = store / "evaluations" / score_keys[arm]
        print(f"evaluation {arm}: {args.out}", flush=True)
        result = frozen_result(args.out, grade_identity, lambda: require_scored(args, {arm: modes[arm]}))
        print(json.dumps(result, ensure_ascii=False), flush=True)
    comparison = {"dataset": dataset, "selection": selection, "answers": {a: digest(k) for a,k in identities.items()},
                  "evaluations": score_keys}
    path = store / f"comparison-{digest(comparison)}.json"
    dump(path, comparison)
    print(f"completed: {path}", flush=True)


if __name__ == "__main__":
    main()

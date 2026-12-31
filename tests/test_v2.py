from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
import json
import unittest

from superindividual.benchmark import load
from superindividual.district_v2 import build
from superindividual.fleet import Fleet
from superindividual.model import ChatModel
from superindividual.node import Node, journal_records
from superindividual.node_context import history, related_plan_hints
from superindividual.plain_chat import PlainChat
from superindividual.protocol import replies
from superindividual.scale_v2 import Replay, produce, recover_answers
from test_node import Stub, call


def output(trace, content, **extra):
    return json.dumps({"trace": trace, "content": content, **extra}, ensure_ascii=False)


def profile(name, description, location=None):
    fields = {
        "username": {"value": name, "disclosure": "public_profile"},
        "self_description": {"value": description, "disclosure": "public_profile"},
        "birthday": {"value": "1993-04-04", "disclosure": "private_unless_shared"},
    }
    if location:
        fields["geography"] = {"current_location": {"value": location, "source": "opt_in",
                                                   "disclosure": "explicit_opt_in"}}
    return fields


class PlainChatTests(unittest.TestCase):
    def test_preserves_native_history_and_virtual_timing_on_resume(self):
        start = 1778459400
        series = [{"entity": 2, "at": start, "turns": [
            {"content": "first", "delay": 0}, {"content": "follow-up", "delay": 5}]}]
        fixed = [
            {"entity": 2, "at": start, "label": "other", "content": "same second", "shared": True},
            {"entity": 2, "at": start + 10800, "label": "late", "content": "three hours later", "shared": True},
        ]
        settings = {"mode": "plain", "schedule": "reply", "images": {}}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "plain.jsonl"
            model = Stub(["reply", "reply 2", "reply 3", "reply 4"])
            replay = Replay(PlainChat(path, 10002), [], fixed, series, start + 11000, **settings)
            result = replay.execute(model)
            self.assertEqual(result["arrivals"], 4)
            self.assertEqual(model.requests[0], {
                "messages": [{"role": "user", "content": "same second"}], "tools": None})
            self.assertEqual(model.requests[1]["messages"], [
                {"role": "user", "content": "same second"}, {"role": "assistant", "content": "reply"},
                {"role": "user", "content": "first"},
            ])
            self.assertEqual(replay.transcript["late"]["received"], start + 10800)
            first = replay.transcript["series-0-0"]
            self.assertEqual(replay.transcript["series-0-1"]["received"],
                             replay.deliveries[first["trace"]][0]["at"] + 5)
            resumed = Replay(PlainChat(path, 10002), [], fixed, series, start + 11000, **settings)
            self.assertEqual(resumed.execute(Stub([]))["observations"], result["observations"])

    def test_plain_worker_pool_dispatches_all_users_and_keeps_histories_separate(self):
        barrier = Barrier(64, timeout=10)

        class ParallelModel(Stub):
            def request(self, body, observe=None):
                barrier.wait()
                return super().request(body, observe)

        fixed = [{"entity": i, "at": 1, "label": str(i), "content": f"message {i}", "shared": True}
                 for i in range(2, 66)]
        with TemporaryDirectory() as folder:
            args = SimpleNamespace(out=Path(folder), schedule="fixed", network_delay=0, workers=1)
            model = ParallelModel(["reply"] * len(fixed))
            result = produce(args, "plain", [], fixed, [], 100, {}, model)
            self.assertEqual(result["summary"]["delivered"], 64)
            self.assertEqual(result["summary"]["peak_inflight_calls"], 64)
            self.assertCountEqual([call["messages"] for call in model.requests],
                                  [[{"role": "user", "content": item["content"]}] for item in fixed])

    def test_visible_text_precedes_reply_completion(self):
        class TimedModel(Stub):
            def request(self, body, observe=None):
                return {**super().request(body, observe), "seconds": 4, "ttft_text": 1}

        with TemporaryDirectory() as folder:
            node = PlainChat(Path(folder) / "plain.jsonl", 10002)
            node.enqueue(2, "question", at=10)
            with patch("superindividual.plain_chat.time", side_effect=[100, 104, 104]):
                result = node.step(TimedModel(["plain text, including {braces}"]), now=10)
            reply = result["deliveries"][0]
            self.assertEqual((reply["first_visible_at"], reply["at"]), (11, 14))
            self.assertEqual(reply["content"], "plain text, including {braces}")


class ConversationPathTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)

    def node(self, file):
        return Node(self.directory / file, version=3)

    def test_single_context_preserves_one_shared_view_and_owner_access_labels(self):
        node = Node(self.directory / "unified.jsonl", version=3, single_context=True)
        node.profile(0, at=0, fields=profile("ada", "owner secret"))
        node.enqueue(0, "private request", at=1, shared=False)
        node.enqueue(1, "public notice", at=1, shared=True)
        model = Stub([output("0.0", "answer") + "\n" + output("1.0", "ack")])
        result = node.step(model, now=4)
        state = node.state()
        self.assertEqual(set(state.views), {"shared"})
        self.assertEqual([r["privacy"] for r in state.arrivals.values()], ["owner", "shared"])
        content = model.requests[0]["messages"][-1]["content"]
        self.assertIn("access=owner:0 says: private request", content)
        self.assertIn('profile 0 access=owner:0 {"username":"ada"', content)
        self.assertIn("access=shared says: public notice", content)
        self.assertIn("Never quote, summarize", model.requests[0]["messages"][0]["content"])
        self.assertEqual([(r["to"], r["privacy"]) for r in result["deliveries"]],
                         [(0, "owner"), (1, "shared")])
        reopened = Node(self.directory / "unified.jsonl", version=3)
        self.assertTrue(reopened.single_context)

    def test_shared_event_keeps_profile_private_and_history_keeps_reply_owner(self):
        node = Node(self.directory / "privacy.jsonl", version=3, single_context=True)
        node.profile(0, at=0, fields=profile("ada", "owner secret"))
        node.enqueue(0, "public notice", at=1, shared=True)
        node.enqueue(1, "private question", at=1, shared=False)
        model = Stub([output("0.0", "public answer") + "\n" + output("1.0", "private answer")])
        result = node.step(model, now=4)
        prompt = model.requests[0]["messages"][-1]["content"]
        self.assertIn("profile 0 access=owner:0", prompt)
        self.assertIn("access=shared says: public notice", prompt)
        matches = history({"query": "private answer"}, [], result["deliveries"], {})["matches"]
        self.assertEqual([row["access"] for row in matches], ["owner:1"])

    def test_visible_offsets_wait_for_complete_lines(self):
        from superindividual.node_context import tokens
        from superindividual.node_v2 import visible_line_offsets

        first = output("0.0", "first") + "\n"
        second = output("1.0", "second")
        self.assertEqual(visible_line_offsets(first + second, 1, 4, 3),
                         [7 + tokens(first), 7 + tokens(first) + tokens(second)])

    def test_virtual_generation_timeline_uses_fixed_rate(self):
        node = Node(self.directory / "virtual.jsonl", version=3, tokens_per_second=200)
        node.enqueue(0, "question", at=10)
        result = node.step(Stub([output("0.0", "The concise answer.")]), now=13)
        duration = result["generation_end"] - result["at"]
        from superindividual.node_context import tokens
        self.assertAlmostEqual(duration, tokens(output("0.0", "The concise answer.")) / 200)
        self.assertAlmostEqual(result["deliveries"][0]["at"], result["generation_end"])

    def test_zero_based_user_profile_rename_and_fifo_on_one_path(self):
        node = self.node("root")
        node.profile(0, at=0, fields=profile("first", "one"))
        node.enqueue(0, "a", at=1, shared=True)
        node.profile(0, at=2, fields=profile("renamed", "two"))
        node.enqueue(0, "b", at=3, shared=True, session=0)
        model = Stub([output("0.0", "reply a") + "\n" + output("0.0", "reply b")])
        result = node.step(model, now=6)
        self.assertEqual([(m["trace"], m["path"], m["to"]) for m in result["deliveries"]],
                         [(1, "0.0", 0), (2, "0.0", 0)])
        self.assertEqual(result["owed"], {})
        system, user = model.requests[0]["messages"]
        self.assertNotIn("node1", system["content"])
        self.assertIn('profile 0 {"username":"first"', user["content"])
        self.assertIn('"username":"renamed"', user["content"])
        self.assertEqual(user["content"].count("trace 0.0 "), 2)
        node = self.node("root")
        self.assertEqual(node.state().sessions[0], 0)
        node.enqueue(0, "new topic", at=12)
        self.assertEqual(node.state().arrivals[3]["path"], "0.1")

    def test_fleet_sticky_root_routes_to_peer_and_round_trips_without_cycle(self):
        a, b, c = (self.node(f"storage-{i}") for i in range(3))
        vectors = {"entry": [1, 0, 0], "peer B": [0, 1, 0], "peer C": [0, 0, 1]}
        encode = lambda value: vectors.get(value, [0, 1, 0])
        fleet = Fleet(self.directory / "routes.sqlite3", [a, b, c], encode, draw=lambda: 0)
        for node, value in zip([a, b, c], vectors):
            fleet.seed(node, value)
        path = fleet.send(0, "question", profile="entry", shared=True, at=10)
        self.assertEqual(path, "0.0")
        root_answer = output(path, "ack") + "\n" + output(path, "peer B", route=True)
        first = fleet.step(a, Stub([root_answer]), now=13)
        child = first["fleet"][0]["path"]
        self.assertEqual(child, "0.0.0")
        self.assertEqual(fleet.flush(a), [])
        self.assertEqual(list(b.state().arrivals), [1])
        model = Stub([output(child, "peer answer") + "\n" + output(child, "entry", route=True)])
        second = fleet.step(b, model, now=b.next_due())
        self.assertEqual([item["path"] for item in second["fleet"]], [child, "0.0.0.0"])
        self.assertIn(" peer says: peer B", model.requests[0]["messages"][-1]["content"])
        self.assertEqual(next(iter(c.state().arrivals.values()))["path"], "0.0.0.0")
        fleet = Fleet(self.directory / "routes.sqlite3", [a, b, c], encode, draw=lambda: 0)
        fleet.send(0, "follow-up", profile="peer B", shared=True, session=0, at=30)
        self.assertEqual(a.state().arrivals[3]["path"], path)
        follow = fleet.step(a, Stub([output(child, "a question on the original branch"), output(path, "follow-up")]),
                            now=a.next_due())
        self.assertEqual(follow["fleet"][0]["path"], child)
        self.assertEqual(b.state().arrivals[2]["path"], child)
        nested = fleet.step(c, Stub([output("0.0.0.0", "entry", route=True)]), now=c.next_due())
        self.assertEqual(nested["fleet"][0]["error"], "No eligible peer")

    def test_relation_recovery_uses_true_recipient_in_a_different_journal(self):
        arm = self.directory / "plain"
        arm.mkdir()
        source, recipient = (Node(arm / f"{i}.jsonl", version=3) for i in range(2))
        source.enqueue(0, "report", at=10, replay_key="alert")
        source.step(Stub([output("0.0", "thanks")]), now=13)
        recipient.enqueue(1, "plan", at=11, replay_key="plan")
        recipient.step(Stub([output("1.0", "important alert")]), now=14)
        case = {"spec": {"group": "integration", "recipient": 1, "window": 20}, "triggered": True}
        recover_answers(self.directory, {"plain": {"cases": {"alert": case}}})
        self.assertEqual([(r["to"], r["content"]) for r in case["answers"]], [(1, "important alert")])
        direct_case = {"spec": {**case["spec"], "direct_reply": True}, "triggered": True}
        recover_answers(self.directory, {"plain": {"cases": {"alert": direct_case}}})
        self.assertEqual(direct_case["answers"], [])

    def test_single_context_soft_pressure_bands_still_deliver(self):
        for size, band in [(1000, 20), (3000, 40), (5000, 60)]:
            with self.subTest(band=band):
                node = Node(self.directory / f"band-{band}.jsonl", version=3,
                            single_context=True, context_tokens=10000)
                node.enqueue(0, "甲" * size, at=1)
                model = Stub([output("0.0", "收到")])
                model.max_tokens = 64
                result = node.step(model, now=4)
                self.assertEqual(result["pressure_notice"], band)
                self.assertIn(f"compact={band}%", model.requests[0]["messages"][-1]["content"])
                self.assertEqual(len(result["deliveries"]), 1)

    def test_pending_input_survives_v3_compaction_at_eighty_percent(self):
        for size, trigger in [(1600, "input_pressure"), (700, "completion_headroom")]:
            with self.subTest(trigger=trigger):
                node = Node(self.directory / f"{trigger}.jsonl", version=3, context_tokens=9000)
                model = Stub([output("0.0", "initial"),
                              [call("compact", {"summary": "User 0 still needs the result.", "keep": 0})],
                              output("0.0", "final")])
                model.max_tokens = 64
                node.enqueue(0, "旧" * 4600, at=1)
                first = node.step(model, now=4)
                self.assertTrue(first["deliveries"])
                node.enqueue(0, "新" * size, at=10, session=0)
                cut = node.step(model, now=13)
                self.assertEqual(cut["pressure_notice"], 80)
                self.assertEqual(cut["compact_trigger"], trigger)
                self.assertIn("compact=80%", model.requests[1]["messages"][-1]["content"])
                self.assertIsNotNone(cut["compact"])
                self.assertEqual(list(node.state().pending), [2])
                done = node.step(model, now=node.next_due())
                self.assertEqual(done["deliveries"][0]["path"], "0.0")
                self.assertEqual(done["owed"], {})

    def test_truncated_compact_is_retried_without_replaying_partial_summary(self):
        class Truncated(Stub):
            def request(self, body, observe=None):
                result = super().request(body, observe)
                if len(self.requests) == 2:
                    result["body"]["choices"][0]["finish_reason"] = "length"
                return result

        node = Node(self.directory / "length.jsonl", version=3, context_tokens=9000, single_context=True)
        model = Truncated([output("0.0", "first"), "unfinished summary",
                           [call("compact", {"summary": "keep the deadline", "keep": 0})],
                           output("0.0", "next")])
        model.max_tokens = 64
        node.enqueue(0, "旧" * 4600, at=1)
        node.step(model, now=4)
        node.enqueue(0, "新" * 1600, at=10, session=0)
        row = node.step(model, now=13)
        self.assertFalse(row["blocked"])
        self.assertTrue(row["compact_retry"])
        self.assertIn("finish:length", row["rejected"])
        self.assertNotIn("unfinished summary", str(model.requests[2]))
        self.assertEqual(list(node.state().pending), [2])
        self.assertEqual(node.step(model, now=node.next_due())["deliveries"][0]["content"], "next")

    def test_emergency_compaction_retries_after_unaddressed_text(self):
        node = Node(self.directory / "compact-retry.jsonl", version=3, context_tokens=9000)
        model = Stub([output("0.0", "initial"), output("0.0", "premature"),
                      [call("compact", {"summary": "Earlier material was archived.", "keep": 0})],
                      output("0.0", "final")])
        model.max_tokens = 64
        node.enqueue(0, "旧" * 4600, at=1)
        node.step(model, now=4)
        node.enqueue(0, "新" * 1600, at=10, session=0)
        cut = node.step(model, now=13)
        self.assertTrue(cut["compact_retry"])
        self.assertIsNotNone(cut["compact"])
        self.assertEqual(cut["deliveries"], [])
        self.assertEqual(list(node.state().pending), [2])
        self.assertEqual([r["content"] for r in node.step(model, now=node.next_due())["deliveries"]], ["final"])

    def test_focused_followup_omits_foreign_history_but_public_update_keeps_it(self):
        node = Node(self.directory / "context.jsonl", version=3, context_tokens=200000, focus_followups=True)
        node.enqueue(0, "维修清单的条件是两件工具。", at=1, shared=True)
        node.enqueue(1, "不同用户的路线笔记 " + "行" * 22000, at=1, shared=True)
        model = Stub([
            output("0.0", "按两件工具。") + "\n" + output("1.0", "收到"),
            output("0.0", "核对两件工具。"),
            output("0.0", "已记录公告。"),
        ])
        node.step(model, now=4)
        node.enqueue(0, "把这份清单再缩到一行。", session=0, at=10, shared=True)
        focused = node.step(model, now=13)
        self.assertTrue(focused["focused_followup"])
        messages = model.requests[1]["messages"]
        self.assertEqual(len(messages), 2)
        self.assertIn("两件工具", messages[-1]["content"])
        self.assertNotIn("不同用户", messages[-1]["content"])
        node.enqueue(0, "我刚发现有公告，北门封闭。", session=0, at=20, shared=True)
        shared = node.step(model, now=23)
        self.assertNotIn("focused_followup", shared)
        self.assertIn("不同用户", str(model.requests[2]["messages"]))

    def test_related_plan_candidates_exclude_private_and_future_records(self):
        update = {"scope": "shared", "path": "0.0", "entity": 0, "occurred_at": 100,
                  "content": "南苑社区北门便道封闭到下午两点。"}
        plan = {"scope": "shared", "path": "1.0", "entity": 1, "occurred_at": 30,
                "content": "今天上午我打算走南苑社区北门便道。"}
        private = {**plan, "entity": 2, "path": "2.0", "scope": "2"}
        future = {**plan, "entity": 3, "path": "3.0", "occurred_at": 101}
        hints = related_plan_hints([update], [plan, private, future])
        self.assertEqual([r["trace"] for r in hints[0]["candidates"]], ["1.0"])
        self.assertEqual(related_plan_hints([{**update, "scope": "0"}], [plan]), [])

    def test_fleet_evicts_closed_root_and_restores_sticky_handle(self):
        a, b = self.node("a"), self.node("b")
        fleet = Fleet(self.directory / "small.sqlite3", [a, b],
                      lambda text: [0, 1] if text == "b" else [1, 0], capacity=1)
        fleet.seed(a, "a")
        fleet.seed(b, "b")
        root = fleet.send(0, "opening", profile="a", at=0)
        with self.assertRaisesRegex(ValueError, "full of active"):
            fleet.send(1, "opening", profile="b", at=1)
        a.step(Stub([output(root, "done")]), now=3)
        fleet.close(root)
        other = fleet.send(1, "opening", profile="b", at=5)
        b.step(Stub([output(other, "done")]), now=8)
        fleet.close(other)
        self.assertEqual(fleet.send(0, "return", profile="b", session=0, at=12), root)
        self.assertEqual(a.state().arrivals[2]["path"], root)

    def test_unchanged_profile_applies_to_future_sessions_until_user_edits_it(self):
        a, b = self.node("a"), self.node("b")
        fleet = Fleet(self.directory / "sticky.sqlite3", [a, b],
                      lambda text: [0, 1] if text == "b" else [1, 0])
        fleet.seed(a, "a")
        fleet.seed(b, "b")
        self.assertEqual(fleet.send(0, "first", profile="a", at=0), "0.0")
        self.assertEqual(fleet.send(0, "new topic", at=1), "0.1")
        self.assertEqual(fleet.send(0, "profile updated; new topic", profile="b", at=2), "0.2")
        self.assertEqual(fleet.send(0, "old conversation", session=0, at=3), "0.0")
        self.assertEqual([r["path"] for r in a.state().arrivals.values()], ["0.0", "0.1", "0.0"])
        self.assertEqual([r["path"] for r in b.state().arrivals.values()], ["0.2"])


class CurrentProtocolTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "node.jsonl"
        self.node = Node(self.path)
        self.start = datetime(2026, 12, 4, 1, tzinfo=timezone.utc).timestamp()

    def test_tool_round_replies_are_committed_once_with_terminal_replies(self):
        class MixedStub(Stub):
            def request(self, body, observe=None):
                response = super().request(body, observe)
                if len(self.requests) == 1:
                    response["body"]["choices"][0]["message"]["content"] = "\n".join([
                        output("2.0", "early"), output("2.0", "next"), output("2.0", "unsolicited"),
                    ])
                return response

        node = Node(self.path.with_name("mixed.jsonl"), version=3, single_context=True,
                    partial_replies=True)
        node.enqueue(2, "question", at=0)
        node.enqueue(3, "another question", at=0)
        node.enqueue(2, "follow-up", at=0, session=0)
        model = MixedStub([[call("list", {})],
                           "\n".join([output("2.0", "repeat"), output("3.0", "terminal")])])
        result = node.step(model, now=3)
        self.assertEqual([(row["to"], row["content"]) for row in result["deliveries"]],
                         [(2, "early"), (2, "next"), (3, "terminal")])
        self.assertIn("no_pending_reply", result["rejected"])
        self.assertEqual(result["owed"], {})
        self.assertEqual([row["content"] for row in Node(node.path).inbox(2)], ["early", "next"])

    def test_path_format_retry_requires_explicit_address_and_keeps_raw_evidence(self):
        node = Node(self.path.with_name("path.jsonl"), version=3, single_context=True)
        node.enqueue(2, "question", at=0)
        node.enqueue(3, "another question", at=0)
        model = Stub(["Unaddressed answer.", output("3.0", "For the second user")])
        result = node.step(model, now=3)
        self.assertTrue(result["format_retry"])
        self.assertEqual([(row["to"], row["content"]) for row in result["deliveries"]],
                         [(3, "For the second user")])
        self.assertIn("could not deliver", model.requests[1]["messages"][-1]["content"])
        with node.path.open("rb") as file:
            responses = list(journal_records(file, {"response"}))
        self.assertEqual(responses[0]["body"]["choices"][0]["message"]["content"],
                         "Unaddressed answer.")

    def test_concise_terminal_reminder_preserves_prior_messages_and_removes_tools(self):
        node = Node(self.path.with_name("concise-terminal.jsonl"), version=3, single_context=True,
                    concise_terminal=True, max_rounds=2)
        node.enqueue(2, "question", at=0)
        model = Stub([[call("list", {})], output("2.0", "answer")])
        node.step(model, now=3)
        first, last = model.requests
        self.assertEqual(last["messages"][:len(first["messages"])], first["messages"])
        self.assertFalse(last.get("tools"))
        self.assertIn("Preserve required detail", last["messages"][-1]["content"])
        self.assertEqual([row["content"] for row in node.inbox(2)], ["answer"])

    def test_terminal_tool_call_keeps_addressed_text_without_executing_tool(self):
        class TerminalStub(Stub):
            def request(self, body, observe=None):
                response = super().request(body, observe)
                response["body"]["choices"][0]["message"]["content"] = output("2.0", "answer")
                return response

        node = Node(self.path.with_name("terminal.jsonl"), version=3, single_context=True,
                    partial_replies=True, max_rounds=1)
        node.enqueue(2, "question", at=0)
        node.enqueue(3, "other question", at=0)
        result = node.step(TerminalStub([[call("list", {})]]), now=3)
        self.assertEqual([row["content"] for row in node.inbox(2)], ["answer"])
        self.assertEqual(len(result["owed"]), 1)
        self.assertEqual(result["terminal_tool_replies"], 1)
        self.assertIn("tool_calls_disabled", result["rejected"])
        self.assertFalse(any(message.get("tool_calls") for message in result["turn"]))
        restarted = Node(node.path, single_context=True)
        restarted.enqueue(3, "follow-up", at=10, session=0)
        followup = Stub([output("3.0", "follow-up answer")])
        restarted.step(followup, now=13)
        self.assertIn({"role": "assistant", "content": output("2.0", "answer")},
                      followup.requests[0]["messages"])

    def test_path_format_retry_stops_after_one_attempt(self):
        node = Node(self.path.with_name("path.jsonl"), version=3, single_context=True)
        node.enqueue(2, "question", at=0)
        model = Stub(["Unaddressed answer.", "Still unaddressed."])
        result = node.step(model, now=3)
        self.assertTrue(result["format_retry"])
        self.assertEqual(result["deliveries"], [])
        self.assertEqual(len(model.requests), 2)

    def test_valid_reply_survives_a_malformed_neighbor_without_retry(self):
        node = Node(self.path.with_name("path.jsonl"), version=3, single_context=True)
        node.enqueue(2, "question", at=0)
        model = Stub([output("2.0", "valid") + '\n{"trace":'])
        result = node.step(model, now=3)
        self.assertEqual([row["content"] for row in result["deliveries"]], ["valid"])
        self.assertEqual(len(model.requests), 1)

    def test_tolerant_objects_preserve_good_lines_and_reject_conflicts(self):
        text = '''```json
[{trace:"1",content:'good',route:False,}, {"trace":2,"trace":3,"content":"conflict"},
{trace:4,text:"also good"}, {"trace":9,"content":
```'''
        parsed, repair, rejected = replies(text)
        self.assertEqual([row["trace"] for row, _ in parsed], [1, 4])
        self.assertEqual((repair, rejected), (2, 2))
        self.assertEqual(replies('{"trace":1,"content":"{"}\n{"trace":2,"content":"ok"}')[2], 0)
        self.assertEqual(replies('{trace:1,content:"x",route:\'true}')[0], [])

    def test_terminal_text_repairs_unescaped_quotes_without_swallowing_fields(self):
        original = '{"trace":7,"content":"按"原定"记录。\n保留原日期。"}'
        repaired, repairs, rejected = replies(original)
        self.assertEqual(repaired[0][0], {"trace": 7, "content": '按"原定"记录。\n保留原日期。'})
        self.assertEqual((repairs, rejected), (1, 0))
        unsafe = '{"trace":7,"content":"按"原定"记录。","to":"somebody-else"}'
        self.assertEqual(replies(unsafe)[0], [])
        pair = original + '\n{"trace":8,"content":"separate"}'
        parsed, _, _ = replies(pair)
        self.assertEqual([item["trace"] for item, _ in parsed], [7, 8])
        self.assertNotIn("separate", parsed[0][0]["content"])

    def test_trace_routing_cannot_be_overridden_and_delivery_rows_replay(self):
        self.node.enqueue(2, "question one", shared=True, at=0)
        self.node.enqueue(3, "question two", shared=True, at=0)
        model = Stub(["\n".join([
            output(1, "one"),
            output(1, "duplicate recipient override", to=3),
            output(2, "no fleet", route=True),
            output(2, "two"),
        ])])
        result = self.node.step(model, now=3)
        self.assertEqual(result["rejected"], ["recipient_conflict", "no_agent_route"])
        self.assertEqual([m["content"] for m in Node(self.path).inbox(2)], ["one"])
        self.assertEqual([m["content"] for m in Node(self.path).inbox(3)], ["two"])
        with self.path.open("rb") as file:
            events = list(journal_records(file, {"delivery", "commit"}))
        self.assertEqual([e["type"] for e in events], ["delivery", "delivery", "commit"])
        self.assertEqual(len(events[-1]["deliveries"]), 2)
        during_write = BytesIO(self.path.read_bytes()
                               + b'{"type":"delivery","content":"pending"}\n'
                               + b'{"type":"commit","delivery_count":1')
        self.assertEqual(list(journal_records(during_write, {"delivery", "commit"})), events)

    def test_no_row_cap_and_unrelated_scope_never_crosses(self):
        for entity in range(2, 177):
            self.node.enqueue(entity, "x" * 80, shared=entity % 2 == 0, at=1)
        shared = [trace for trace in range(1, 176) if trace % 2]
        model = Stub(["\n".join(output(t, "ok") for t in shared), output(2, "private")])
        commit = self.node.step(model, now=4)
        self.assertEqual(commit["traces"], shared)
        self.assertEqual(len(commit["deliveries"]), 88)
        self.assertNotIn("trace 2 ", model.requests[0]["messages"][-1]["content"])
        self.assertEqual(self.node.step(model, now=5)["traces"], [2])

    def test_profile_delta_only_on_owners_next_message_and_after_compact(self):
        self.node.profile(2, fields=profile("river2", "one", "first"), at=1)
        self.node.enqueue(2, "hello", shared=True, at=2)
        model = Stub([output(1, "a"), output(2, "b"), output(3, "c"),
                      [call("compact", {"summary": "Remember action.", "keep": 0})], output(4, "d"), output(5, "e")])
        self.node.step(model, now=5)
        self.node.profile(2, fields=profile("river2", "two"), at=6)
        self.node.enqueue(3, "other person", shared=True, at=7)
        self.node.step(model, now=10)
        self.node = Node(self.path)
        self.node.enqueue(2, "again", shared=True, at=11)
        self.node.step(model, now=14)
        first, other, delta = [r["messages"][-1]["content"] for r in model.requests]
        self.assertIn('"current_location"', first)
        self.assertNotIn("birthday", first)
        self.assertNotIn("profile river2", other)
        self.assertIn('profile river2 {"current_location":null,"self_description":"two"}', delta)
        self.node.enqueue(2, "compact now", shared=True, at=15)
        self.node.step(model, now=18)
        self.node.enqueue(2, "post compact", shared=True, at=19)
        self.node.step(model, now=22)
        self.assertIn('profile river2 {"self_description":"two"}', model.requests[-1]["messages"][-1]["content"])

    def test_late_arrival_preserves_occurrence_and_does_not_revert_profile(self):
        base = self.start
        self.node.profile(2, fields=profile("river2", "initial"), at=base)
        self.node.profile(2, fields=profile("river2", "updated"), at=base+4)
        self.node.enqueue(2, "new", at=base+5, occurred_at=base+5)
        model = Stub([output(1, "new"), output(2, "old")])
        self.node.step(model, now=base+8)
        self.node.enqueue(2, "late old", at=base+10, occurred_at=base+1)
        self.node.step(model, now=base+13)
        text = model.requests[-1]["messages"][-1]["content"]
        self.assertIn("12-04 周五 09:00:01", text)
        self.assertIn("prev_end=12-04 周五 09:00:08", text)
        self.assertNotIn("profile river2", text)

    def test_automatic_compensation_replies_once(self):
        self.node.enqueue(2, "question", at=1)
        first = self.node.step(Stub([""]), now=4)
        self.assertEqual(first["owed"], {1: False})
        second = self.node.step(Stub([output(1, "compensated")]), now=5)
        self.assertEqual(second["traces"], [])
        self.assertEqual(second["owed"], {})
        self.assertIsNone(Node(self.path).next_due())

    def test_tool_repair_is_schema_checked(self):
        self.node.enqueue(2, "save a note", at=1)
        good = call("write", {})
        good["function"]["arguments"] = "```json\n{path:'note.md',text:'worked',}\n```"
        bad = call("write", {"path": "../escape", "text": "no"}, "bad")
        model = Stub([[good, bad], output(1, "done")])
        outcome = self.node.step(model, now=4)
        self.assertEqual(outcome["writes"], {"note.md": "worked"})
        returned = model.requests[-1]["messages"]
        self.assertIn("relative note path", returned[-1]["content"])
        with self.path.open("rb") as file:
            tools = list(journal_records(file, {"tool_result"}))
        self.assertTrue(tools[0]["repaired_arguments"])

    def test_exact_history_uses_head_tail_and_searches_replies(self):
        incoming = [{"at": self.start+i, "trace": i+1, "entity": 2, "content": str(i+1)} for i in range(6)]
        outgoing = [{"at": self.start+7, "trace": 3, "to": 2, "content": "private answer"}]
        all_rows = history({"limit": 4}, incoming, outgoing, {})
        self.assertEqual([i.get("trace") for i in all_rows["matches"]], [1, 2, None, 6, 3])
        self.assertEqual(all_rows["matches"][2]["omitted"], 3)
        hit = history({"query": "answer", "role": "assistant", "entity": "river2"}, incoming, outgoing, {"river2": 2})
        self.assertEqual(hit["matches"][0]["content"], "private answer")

    def test_reply_relative_interleaving_and_resume(self):
        start = self.start
        series = [
            {"entity": 2, "at": start, "turns": [{"content": "a1", "delay": 0}, {"content": "a2", "delay": 10}]},
            {"entity": 2, "at": start+4, "turns": [{"content": "b1", "delay": 0}, {"content": "b2", "delay": 1}]},
        ]
        params = dict(mode="shared", schedule="reply", images={})
        scenario = Replay(self.node, [], [], series, start+80, **params)
        result = scenario.execute(Stub([output(1, "A"), output(2, "B"), output(3, "B2"), output(4, "A2")]))
        self.assertEqual(result["scripts_completed"], 2)
        self.assertEqual([r["content"] for r in scenario.inbound.values()], ["a1", "b1", "b2", "a2"])
        resumed = Replay(Node(self.path), [], [], series, start+80, **params)
        self.assertEqual(resumed.execute(Stub([]))["arrivals"], 4)

    def test_emergency_compaction_preserves_the_whole_pending_batch(self):
        self.node = Node(self.path, context_tokens=3850)
        model = Stub([output(1, "first"), [call("compact", {"summary": "Earlier receipt confirmed.", "keep": 0})],
                      output(2, "second")])
        model.max_tokens = 256
        self.node.enqueue(2, "旧" * 1250, shared=True, at=1)
        self.node.step(model, now=4)
        self.node.enqueue(2, "现" * 1500, shared=True, at=6)
        cut = self.node.step(model, now=9)
        self.assertEqual(cut["pressure_notice"], 95)
        self.assertEqual(cut["traces"], [])
        self.assertEqual(list(Node(self.path).state().pending), [2])
        self.assertNotIn("现现", model.requests[1]["messages"][-1]["content"])
        answer = self.node.step(model, now=10)
        self.assertEqual(answer["deliveries"][0]["trace"], 2)

    def test_uncommitted_delivery_does_not_reappear_after_restart(self):
        self.node.enqueue(2, "to be handled", at=1)
        self.node.journal.append({"type": "delivery", "trace": 1, "to": 2, "content": "uncommitted"})
        self.node = Node(self.path)
        self.assertEqual(self.node.inbox(2), [])
        self.node.step(Stub([output(1, "committed")]), now=4)
        self.assertEqual([item["content"] for item in Node(self.path).inbox(2)], ["committed"])

    def test_prefix_is_stable_until_compaction(self):
        model = Stub([output(1, "first"), output(2, "later")])
        self.node.enqueue(2, "first question", at=self.start)
        self.node.step(model, now=self.start + 3)
        self.node.enqueue(2, "second question", at=self.start + 15)
        self.node.step(model, now=self.start + 18)
        first, second = (r["messages"] for r in model.requests)
        self.assertEqual(first, second[:len(first)])
        self.assertEqual(second[len(first)]["role"], "assistant")

    @unittest.skipUnless(Path("research/district-data").is_dir(), "requires local frozen benchmark")
    def test_frozen_v2_regeneration_and_probe_access(self):
        rebuilt = self.path.parent / "district"
        build(Path("research/district-data"), rebuilt, Path("research/district-double"))
        frozen = Path("research/district-v2-data")
        for file in rebuilt.rglob("*"):
            if file.is_file():
                self.assertEqual(file.read_bytes(), (frozen / file.relative_to(rebuilt)).read_bytes())
        corrected = load(frozen / "profile-corrected.jsonl")
        location = [r for r in corrected if any(t.get("family") == "profile_location" for t in r["turns"])]
        self.assertEqual(len(location), 3)
        self.assertTrue(all(not r["shared"] and r["turns"][0]["delay"] == 0 for r in location))

    def test_redirects_retry_only_the_official_endpoint(self):
        with patch("superindividual.model.build_opener") as factory, patch("superindividual.model.sleep"):
            opener = factory.return_value
            opener.open.side_effect = [HTTPError(
                "http://127.0.0.1:8080/v1/chat/completions", 307, "test redirect",
                {"Location": "https://example.invalid"}, BytesIO(b"temporary"),
            ), BytesIO(b'{"choices":[]}')]
            observations = []
            result = ChatModel("test-only").request({"stream": False}, observations.append)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(observations[0]["status"], 307)
        self.assertEqual([item.args[0].full_url for item in opener.open.call_args_list],
                         ["http://127.0.0.1:8080/v1/chat/completions"] * 2)


if __name__ == "__main__":
    unittest.main()

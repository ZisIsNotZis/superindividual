import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from concurrent.futures import ThreadPoolExecutor
import unittest

from superindividual.node import Node


def call(name, args, provider_id="func_1"):
    return {"id": provider_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args),
    }}


class Stub:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def payload(self, messages, tools=None):
        return {"messages": list(messages), "tools": tools}

    def request(self, body, observe=None):
        self.requests.append(body)
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        assistant = {"role": "assistant", "reasoning_content": "Recorded in full.", "content": ""}
        if isinstance(response, str):
            assistant["content"] = response
        else:
            assistant["tool_calls"] = response
        return {
            "body": {"choices": [{
                "message": assistant, "finish_reason": "stop" if isinstance(response, str) else "tool_calls",
            }]}, "seconds": 0, "attempts": 1,
        }


class CognitiveNodeTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "trajectory.jsonl"
        self.node = Node(self.path, version=1)

    def test_quiet_window_resets_on_every_arrival(self):
        model = Stub([""])
        for at in (0, 2, 4, 7):
            self.node.enqueue(2, f"arrival at {at}", shared=True, at=at)
            self.assertIsNone(self.node.step(model, now=at))
        self.assertIsNone(self.node.step(model, now=9.999))
        commit = self.node.step(model, now=10)
        self.assertEqual(commit["traces"], [1, 2, 3, 4])
        payload = model.requests[0]["messages"]
        self.assertEqual(payload[-1]["role"], "user")
        self.assertIn(" 2 says: arrival at 4", payload[-1]["content"])
        self.assertEqual(payload[-1]["content"].count("\n"), 3)

    def test_native_roles_and_full_reasoning_survive_restart(self):
        self.node.enqueue(2, "hello", at=0)
        first = '{"trace":1,"to":2,"content":"Hello"}'
        self.node.step(Stub([first]), now=3)
        self.node = Node(self.path)
        self.node.enqueue(2, "again", at=8)
        model = Stub([""])
        self.node.step(model, now=11)
        prompt = model.requests[0]["messages"]
        self.assertEqual([item["role"] for item in prompt], ["system", "user", "assistant", "user"])
        self.assertEqual(prompt[2]["content"], first)
        self.assertEqual(prompt[2]["reasoning_content"], "Recorded in full.")
        self.assertEqual(len(self.node.inbox(2)), 1)

    def test_concurrent_arrival_uses_its_own_quiet_window(self):
        self.node.enqueue(2, "first", shared=True, at=0)
        arrived = Event()
        release = Event()

        class WaitingModel(Stub):
            def request(self, body, observe=None):
                arrived.set()
                if not release.wait(5):
                    raise TimeoutError("Test producer did not finish")
                return super().request(body, observe)

        model = WaitingModel([""])
        with ThreadPoolExecutor(1) as workers:
            first = workers.submit(self.node.step, model, now=3)
            try:
                self.assertTrue(arrived.wait(5))
                self.node.enqueue(3, "late", shared=True, at=4)
            finally:
                release.set()
            self.assertEqual(first.result()["traces"], [1])
        self.assertNotIn("late", json.dumps(model.requests))
        self.assertIsNone(self.node.step(Stub([""]), now=6.999))
        self.assertEqual(self.node.step(Stub([""]), now=7)["traces"], [2])

    def test_scope_blocks_private_contents_files_and_recipients(self):
        self.node.enqueue(2, "public 2", shared=True, at=0)
        self.node.enqueue(3, "public 3", shared=True, at=1)
        self.node.enqueue(2, "secret 2", at=2)
        self.node.step(Stub([""]), now=5)
        model = Stub([[call("write", {"path": "hidden.md", "text": "surprise"})],
                      '{"trace":3,"to":3,"content":"surprise"}'])
        self.assertEqual(self.node.step(model, now=5)["rejected"], ["unknown_destination"])
        self.node.enqueue(3, "list files", shared=True, at=8)
        model = Stub([[call("list", {})], ""])
        self.node.step(model, now=11)
        self.assertNotIn("surprise", json.dumps(model.requests))
        self.assertNotIn("secret 2", json.dumps(model.requests))
        self.assertIn("hidden.md", self.node.state().views["2"].notes)

    def test_retrieved_excerpt_matches_speaker_and_scope(self):
        self.node = Node(self.path, focus_chars=1, retrieve_excerpts=True)
        self.node.enqueue(2, "图书室还书箱的公开标记是黄叶。", shared=True, at=0)
        self.node.step(Stub([""]), now=3)
        self.node.enqueue(3, "图书室还书箱的公开标记是绿叶。", shared=True, at=5)
        self.node.step(Stub([""]), now=8)
        self.node.enqueue(2, "我个人图书室还书箱的公开标记在私下改为红叶。", at=10)
        self.node.step(Stub([""]), now=13)
        self.node.enqueue(2, "我之前说过图书室还书箱的公开标记是什么？", shared=True, at=15)
        model = Stub([""])
        self.node.step(model, now=18)
        history = model.requests[0]["messages"][1:-1]
        self.assertEqual([message["role"] for message in history], ["user"])
        self.assertIn("黄叶", history[0]["content"])
        self.assertNotIn("绿叶", history[0]["content"])
        self.assertNotIn("红叶", history[0]["content"])

    def test_tools_compact_without_losing_memory_or_trace(self):
        self.node.enqueue(2, "older information " * 30, at=0)
        self.node.step(Stub([[call("write", {"path": "note.md", "text": "remember"})], ""]), now=3)
        self.node.enqueue(2, "compress", at=7)
        model = Stub([[call("compact", {"summary": "Memory is in note.md", "keep": 0})], ""])
        self.assertEqual(self.node.step(model, now=10)["compact"]["drop"], 1)
        self.node = Node(self.path)
        self.node.enqueue(2, "read your note", at=13)
        model = Stub([[call("read", {"path": "note.md"})], '{"trace":1,"to":2,"content":"remember"}'])
        self.node.step(model, now=16)
        self.assertNotIn("older information", json.dumps(model.requests))
        self.assertIn("remember", json.dumps(model.requests))
        self.assertEqual(self.node.inbox(2)[0]["trace"], 1)

    def test_malformed_reply_releases_no_partial_delivery(self):
        self.node.enqueue(2, "first", at=0)
        model = Stub(['{"trace":1,"to":2,"content":"almost"}\nbroken', "still broken"])
        outcome = self.node.step(model, now=3)
        self.assertFalse(outcome["protocol_valid"])
        self.assertEqual(self.node.inbox(2), [])

    def test_invalid_jsonl_can_be_retried_once(self):
        self.node.enqueue(2, "first", at=0)
        model = Stub(['{"trace":1,"to":2,"content":"almost"}\nbroken',
                      '{"trace":1,"to":2,"content":"corrected"}'])
        outcome = self.node.step(model, now=3)
        self.assertTrue(outcome["format_repaired"])
        self.assertEqual(self.node.inbox(2)[0]["content"], "corrected")
        self.assertEqual(len(model.requests), 2)

    def test_line_salvage_keeps_only_complete_authorized_replies(self):
        self.node = Node(self.path, salvage_lines=True, max_rounds=1)
        self.node.enqueue(2, "private", at=0)

        class TruncatedModel(Stub):
            def request(self, body, observe=None):
                result = super().request(body, observe)
                result["body"]["choices"][0]["finish_reason"] = "length"
                return result

        raw = '{"trace":1,"to":2,"content":"valid"}\n{"trace":1,"to":3,"content":"out of scope"}\n{"trace":'
        outcome = self.node.step(TruncatedModel([raw]), now=3)
        self.assertTrue(outcome["salvaged"])
        self.assertEqual(outcome["rejected"], ["invalid_output_line", "unknown_destination"])
        self.assertEqual(outcome["turn"][-1]["content"], '{"trace":1,"to":2,"content":"valid"}')
        self.assertEqual([m["content"] for m in self.node.inbox(2)], ["valid"])
        self.assertEqual(self.node.inbox(3), [])

    def test_default_output_capacity_covers_an_entire_batch(self):
        rows = []
        for person in range(2, 26):
            trace = self.node.enqueue(person, "Answer my question", shared=True, at=0)
            rows.append(json.dumps({"trace": trace, "to": person, "content": "Answer"}))
        outcome = self.node.step(Stub(["\n".join(rows)]), now=3)
        self.assertTrue(outcome["protocol_valid"])
        self.assertEqual(len(outcome["deliveries"]), 24)

    def test_failed_request_leaves_inputs_and_writes_uncommitted(self):
        self.node.enqueue(2, "first", at=0)
        with self.assertRaises(TimeoutError):
            self.node.step(Stub([[call("write", {"path": "temp.txt", "text": "tentative"})], TimeoutError()]), now=3)
        state = self.node.state()
        self.assertIn(1, state.pending)
        self.assertEqual(state.views, {})
        self.node.step(Stub([""]), now=3)
        self.assertEqual(self.node.state().pending, {})

    def test_recovery_preserves_partial_tail(self):
        self.node.enqueue(2, "stored", at=0)
        with self.path.open("ab") as file:
            file.write(b'{"type":"response"')
        self.node = Node(self.path)
        self.assertIn(1, self.node.state().pending)
        self.assertEqual(json.loads(self.path.read_text().splitlines()[-1])["type"], "recovery")

    def test_profile_and_key_use_separate_inputs(self):
        def encoder(text):
            return [1.0, 0.0] if text == "old" else [0.0, 1.0]
        self.node = Node(self.path, encoder=encoder)
        self.node.profile(2, "old", at=0)
        self.node.profile(2, "updated", at=1)
        self.node.enqueue(2, "old", shared=True, at=2)
        self.node.enqueue(2, "updated", shared=True, at=3)
        self.node.enqueue(2, "private", shared=False, at=4)
        state = self.node.state()
        self.assertEqual(state.profiles[2]["vector"], [0, 1])
        self.assertGreater(state.key[0], 0.99)
        self.assertLess(state.key[1], 0.011)

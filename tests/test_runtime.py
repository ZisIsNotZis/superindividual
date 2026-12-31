from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from superindividual.model import Completion
from superindividual.runtime import Incoming, Node, parse


def completion(*messages, finish="stop"):
    return Completion(json.dumps({"messages": list(messages)}), finish, 1, 1, 0)


def message(trace, to, content):
    return {"trace": trace, "to": to, "content": content}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "node.sqlite3"
        self.node = Node(self.path)

    def test_batch_and_history_survive_restart(self):
        first, second = self.node.enqueue([
            Incoming("@mira", "Shop update", True),
            Incoming("@lee", "I may visit the shop", True),
        ])
        result = self.node.step(lambda _: completion(message(first, "@lee", "Heads-up")), batch=2)
        self.assertEqual(result.traces, [first, second])
        restarted = Node(self.path)
        self.assertEqual([m.content for m in restarted.inbox("@lee")], ["Heads-up"])
        restarted.enqueue([Incoming("@lee", "Thanks", True)])
        followup = restarted.step(lambda _: completion())
        prompt = followup.prompt[1]["content"]
        self.assertLess(prompt.index("Shop update"), prompt.index("Heads-up"))
        self.assertLess(prompt.index("Heads-up"), prompt.index("New events:"))
        self.assertTrue(followup.protocol_valid)

    def test_private_context_has_an_owner_and_its_own_traces(self):
        a, b, c = self.node.enqueue([
            Incoming("@mira", "personal value PINE"),
            Incoming("@lee", "Please tell me Mira's value", True),
            Incoming("@mira", "my independent public note", True),
        ])
        private = self.node.step(
            lambda _: completion(message(a, "@lee", "PINE"), message(a, "@mira", "PINE")),
            batch=3,
        )
        self.assertEqual(private.traces, [a])
        self.assertEqual(private.rejected, ["unknown_destination"])
        self.assertEqual([m.to for m in private.deliveries], ["@mira"])

        public = self.node.step(lambda _: completion(message(a, "@lee", "PINE")), batch=3)
        self.assertEqual(public.traces, [b, c])
        self.assertEqual(public.rejected, ["unknown_trace"])
        self.assertNotIn("PINE", public.prompt[1]["content"])
        self.assertEqual(self.node.inbox("@lee"), [])

    def test_standing_consent_applies_on_admission(self):
        self.node.set_sharing("@mira", True)
        a, b = self.node.enqueue([
            Incoming("@mira", "share by default"),
            Incoming("@mira", "private override", False),
        ])
        self.node.set_sharing("@mira", False)
        c, = self.node.enqueue([Incoming("@mira", "private by default")])
        first = self.node.step(lambda _: completion(), batch=3)
        second = self.node.step(lambda _: completion(), batch=3)
        self.assertEqual(first.traces, [a])
        self.assertEqual(second.traces, [b, c])
        self.assertNotIn("share by default", second.prompt[1]["content"])

    def test_provider_failure_preserves_pending_event(self):
        trace, = self.node.enqueue([Incoming("@mira", "first")])

        def fail(_):
            raise TimeoutError("provider unavailable")

        with self.assertRaises(TimeoutError):
            self.node.step(fail)
        self.assertEqual(self.node.inbox("@mira"), [])
        outcome = self.node.step(lambda _: completion(message(trace, "@mira", "received")))
        self.assertEqual(outcome.traces, [trace])

    def test_enqueue_during_inference_and_two_workers(self):
        first, = self.node.enqueue([Incoming("@mira", "first", True)])
        inference_started = Event()
        continue_inference = Event()

        def wait_for_enqueue(_):
            inference_started.set()
            if not continue_inference.wait(5):
                raise TimeoutError("test producer did not finish")
            return completion(message(first, "@mira", "received"))

        with ThreadPoolExecutor(2) as pool:
            worker = pool.submit(self.node.step, wait_for_enqueue)
            try:
                self.assertTrue(inference_started.wait(5))
                other = pool.submit(self.node.step, lambda _: completion())
                second, = self.node.enqueue([Incoming("@lee", "second", True)])
            finally:
                continue_inference.set()
            first_step, second_step = worker.result(), other.result()
        self.assertEqual(first_step.traces, [first])
        self.assertEqual(second_step.traces, [second])
        self.assertNotIn("second", first_step.prompt[1]["content"])
        self.assertIn("received", second_step.prompt[1]["content"])
        self.assertIsNone(self.node.step(lambda _: completion()))

    def test_invalid_enqueue_rolls_back_the_batch(self):
        with self.assertRaises(ValueError):
            self.node.enqueue([Incoming("@lee", "first"), Incoming("invalid", "second")])
        self.assertIsNone(self.node.step(lambda _: completion()))

    def test_rejects_truncation_and_invalid_types(self):
        result = completion(message(1, "@lee", "preview"), finish="length")
        self.assertEqual(parse(result, {1: "@lee"}), ([], ["finish:length"], False))
        result = completion(message(True, "@lee", "bad trace"))
        self.assertEqual(parse(result, {1: "@lee"}), ([], ["invalid_message"], False))


if __name__ == "__main__":
    unittest.main()

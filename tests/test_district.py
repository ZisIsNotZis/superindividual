from io import BytesIO
from http.client import IncompleteRead
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import Mock, patch

from superindividual.district import generate
from superindividual.district_pressure import build
from superindividual.local_benchmark import remote_health
from superindividual.model import PRIMARY, BACKUP, ChatModel, read_stream
from superindividual.node import focused_history, user_message
from superindividual.scale import cut


class DistrictTests(unittest.TestCase):
    data = Path("research/district-data")

    @unittest.skipUnless(Path("research/district-data").is_dir(), "requires local frozen benchmark")
    def test_nested_runs_use_frozen_trace_numbers(self):
        _, _, small = cut(self.data, 12, 7, None)
        _, checks, large = cut(self.data, 260, 28, None)
        self.assertEqual(len(large), 5463)
        self.assertEqual(len(checks), 996)
        self.assertTrue(all(large[key] == value for key, value in small.items()))
        for card in checks:
            self.assertTrue(all(ref in large for ref in [card["trace"], *card["sources"]]))

    @unittest.skipUnless(Path("research/district-data").is_dir(), "requires local frozen benchmark")
    def test_frozen_datasets_regenerate(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            main = folder / "district"
            generate(main)
            for source in main.rglob("*"):
                if source.is_file():
                    self.assertEqual(source.read_bytes(), (self.data / source.relative_to(main)).read_bytes())
            for count, name, options in [(60, "district-pressure", {}), (260, "district-capacity", {}),
                                         (260, "district-double", {"double": True}),
                                         (260, "district-overload", {"quadruple": True})]:
                built = folder / name
                build(main, built, count=count, **options)
                for source in built.rglob("*"):
                    if source.is_file():
                        self.assertEqual(source.read_bytes(), (Path("research") / name / source.relative_to(built)).read_bytes())

    @unittest.skipUnless(Path("research/district-data").is_dir(), "requires local frozen benchmark")
    def test_spacing_keeps_payloads_and_relative_deadlines(self):
        source = Path("research/district-double")
        _, burst, burst_inputs = cut(source, 260, 7, None)
        _, paced, paced_inputs = cut(source, 260, 7, None, stagger=48)
        self.assertEqual(len(paced), 520)
        self.assertEqual(len(paced_inputs), len(burst_inputs))
        for fast, slow in zip(burst, paced, strict=True):
            trace = fast["trace"]
            self.assertEqual(slow["trace"], trace)
            self.assertEqual(slow["by"] - slow["from"], fast["by"] - fast["from"])
            self.assertEqual({**burst_inputs[trace], "at": slow["from"]}, paced_inputs[trace])
        self.assertEqual(max(slow["from"] - fast["from"] for fast, slow in zip(burst, paced, strict=True)), 450)

    def test_image_binds_to_corresponding_user_line(self):
        message = user_message([
            {"at": 0, "entity": 2, "trace": 4, "content": "看照片", "image": "data:image/png;base64,AA=="},
            {"at": 0, "entity": 3, "trace": 5, "content": "另一条话"},
        ], 1970)
        self.assertEqual(message["role"], "user")
        self.assertEqual([part["type"] for part in message["content"]], ["text", "image_url", "text"])
        self.assertIn("trace 4", message["content"][0]["text"])
        self.assertIn("trace 5", message["content"][2]["text"])

    def test_focus_keeps_roles_and_relevant_old_memories(self):
        old = [
            {"role": "user", "content": "trace 1 05-11 00:00:00 2 says: 河东的便道"},
            {"role": "assistant", "tool_calls": [{"id": "sample"}], "content": None},
            {"role": "tool", "tool_call_id": "sample", "content": "old evidence"},
        ]
        extra = [[{"role": "user", "content": f"trace {i} 05-12 00:00:00 3 says: " + "另外的" * 80}]
                 for i in range(2, 13)]
        kept = focused_history([old, *extra], [{"entity": 2, "content": "那条河东便道呢"}], 5000)
        self.assertIn(old, kept)
        self.assertEqual([m["role"] for m in old], ["user", "assistant", "tool"])
        self.assertIn(extra[-1], kept)

    def test_stream_preserves_reasoning_usage_and_tool_arguments(self):
        chunks = BytesIO(b"""data: {"choices":[{"delta":{"reasoning_content":"reason"}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"read","arguments":"{\\"pa"}}]}}]}
data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"th\\":\\"a\\"}"}}]},"finish_reason":"tool_calls"}]}
data: {"usage":{"prompt_tokens":3},"choices":[]}
data: [DONE]
""")
        result, times = read_stream(chunks, perf_counter())
        message = result["choices"][0]["message"]
        self.assertEqual(message["reasoning_content"], "reason")
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"], '{"path":"a"}')
        self.assertEqual(result["usage"]["prompt_tokens"], 3)
        self.assertIn("ttft_reasoning", times)
        self.assertIn("ttft_tool", times)
        self.assertNotIn("ttft_text", times)

    def test_interrupted_stream_preserves_partial_provider_text(self):
        def chunks():
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n'
            raise IncompleteRead(b"")

        result, times = read_stream(chunks(), perf_counter())
        choice = result["choices"][0]
        self.assertEqual(choice["message"]["content"], "partial")
        self.assertEqual(choice["finish_reason"], "incomplete_stream")
        self.assertIn("stream_error", times)

    def test_remote_compatibility_allows_larger_context_but_requires_same_generation_params(self):
        def props(context, temperature):
            return {"chat_template": "template", "chat_template_caps": {},
                    "default_generation_settings": {"n_ctx": context, "params": {"temperature": temperature}}}

        local = props(100, 0.6)
        models = b'{"data":[{"id":"qwen","meta":{"n_ctx":200}}]}'
        for temperature, expected in ((0.6, "ready"), (0.7, "incompatible")):
            remote = BytesIO(dumps(props(200, temperature)).encode())
            opener = Mock()
            opener.open.side_effect = [BytesIO(models), remote]
            with patch("superindividual.local_benchmark.direct_opener", return_value=opener):
                self.assertEqual(remote_health("qwen", 100, local, {}), expected)

        runtime = {"quant": "NVFP4", "kv": "q4_0"}
        for remote_runtime, expected in ((runtime, "ready"),
                                         ({**runtime, "kv": "int8"}, "incompatible"),
                                         ({"quant": "NVFP4"}, "incompatible")):
            opener = Mock()
            opener.open.side_effect = [BytesIO(models), BytesIO(dumps(props(200, 0.6)).encode()),
                                       BytesIO(dumps({"engine": remote_runtime}).encode())]
            with patch("superindividual.local_benchmark.direct_opener", return_value=opener):
                self.assertEqual(remote_health("qwen", 100, local, {}, runtime), expected)

    def test_remote_stream_failure_falls_back_and_records_attempt(self):
        for remote_body in (b'data: {"choices":[]}\n', b'data: {"choices":\n'):
            with self.subTest(remote_body=remote_body):
                model = ChatModel("", stream=True)
                local_body = (b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n'
                              b'data: [DONE]\n')
                opener = Mock()
                opener.open.side_effect = [BytesIO(remote_body), BytesIO(local_body)]
                events = []
                with patch("superindividual.model.direct_opener", return_value=opener):
                    reply = model.request(model.payload([]), observe=events.append)
                self.assertEqual(reply["endpoint"], BACKUP)
                self.assertEqual(reply["attempts"], 2)
                self.assertEqual(reply["body"]["choices"][0]["message"]["content"], "ok")
                self.assertEqual(events[0]["endpoint"], PRIMARY)

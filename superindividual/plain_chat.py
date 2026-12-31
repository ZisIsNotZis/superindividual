"""Ordinary chat completions for the benchmark control."""

from http.client import HTTPException
from time import time
from urllib.error import URLError

from .node import Node


class PlainChat(Node):
    """Reuse the replay journal while keeping the model input to ordinary chat history."""

    def __init__(self, path, entity, *, tokens_per_second=None):
        super().__init__(path, entity, grace=0, version=2, tokens_per_second=tokens_per_second)

    def next_due(self):
        first = next(iter(self.state().pending.values()), None)
        return first["at"] if first else None

    def step(self, model, *, now):
        state = self.state()
        event = next(iter(state.pending.values()), None)
        if event is None or now < event["at"]:
            return None

        scope, trace = event["scope"], event["trace"]
        base = {"at": now, "scope": scope, "traces": [trace]}
        view = state.views.get(scope)
        history = [message for turn in view.turns for message in turn] if view else []
        content = event["content"]
        if "image" in event:
            content = [{"type": "text", "text": content},
                       {"type": "image_url", "image_url": {"url": event["image"]}}]
        turn = [{"role": "user", "content": content}]
        self.journal.append({"type": "batch", **base, "quiet_until": event["at"]})
        started = time()
        delivered, rejected = [], []
        try:
            choice, _, response = self.complete(model, base, history + turn, None, started, include_metrics=True)
        except (URLError, HTTPException, ConnectionError, TimeoutError) as error:
            self.journal.append({"type": "request_failed", **base, "wall_at": time(), "error": str(error)})
            rejected.append("provider_failure")
        else:
            text = choice["message"].get("content") or ""
            if self.tokens_per_second is None:
                elapsed = time() - started
                first_text = response.get("ttft_text")
                if first_text is not None:
                    first_text += max(0, elapsed - response["seconds"])
                first_text_offset = min(first_text, elapsed) if first_text is not None else elapsed
            else:
                usage = response.get("body", {}).get("usage") or {}
                generated = usage.get("completion_tokens")
                if not isinstance(generated, int):
                    from . import node_context
                    generated = node_context.tokens(text)
                details = usage.get("completion_tokens_details") or {}
                reasoning = details.get("reasoning_tokens", 0) or 0
                elapsed = generated / self.tokens_per_second
                first_text_offset = min(elapsed, (reasoning + 1) / self.tokens_per_second)
            finish = choice["finish_reason"]
            if text.strip():
                turn.append({"role": "assistant", "content": text})
                delivered.append({
                    "role": "assistant", "trace": trace, "to": event["entity"], "name": event["name"],
                    "scope": scope, "at": now + elapsed,
                    "first_visible_at": now + first_text_offset,
                    "content": text,
                })
            if finish != "stop":
                rejected.append(f"finish:{finish}")
        if self.tokens_per_second is None or "provider_failure" in rejected:
            elapsed = time() - started if self.tokens_per_second is None else 0
        result = {
            "type": "commit", **base, "snapshot_traces": [trace], "turn": turn, "writes": {}, "compact": None,
            "deliveries": delivered, "rejected": rejected, "pressure_notice": 0, "input_token_estimate": 0,
            "generation_end": now + elapsed, "duration": elapsed,
        }
        self.journal.commit(result)
        return result

"""Single-server chat completions with network failover."""

from dataclasses import dataclass, field
from http.client import HTTPException
import json
import os

PRIMARY = "http://127.0.0.1:8080/v1"
BACKUP = "http://localhost:8080/v1"
MODEL = "default"
from pathlib import Path
from time import perf_counter, sleep
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


@dataclass(frozen=True)
class Completion:
    raw: str
    finish: str
    prompt_tokens: int | None
    output_tokens: int | None
    seconds: float
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None
    model: str | None = None
    fingerprint: str | None = None
    attempts: int = 1


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def direct_opener():
    return build_opener(ProxyHandler({}), NoRedirect())


@dataclass(frozen=True)
class ChatModel:
    api_key: str = field(repr=False)
    max_tokens: int = 2048
    json_mode: bool = True
    model_name: str = MODEL
    reasoning_effort: str = "low"
    stream: bool = False
    thinking: bool = True
    base_url: str | None = PRIMARY
    local_reasoning_effort: str | None = None

    @classmethod
    def from_pi(cls, path: Path, **options):
        return cls(os.environ["SUPERINDIVIDUAL_LOCAL_API_KEY"], **options)

    def payload(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        body = {
            "model": self.model_name,
            "messages": messages,
            "thinking": {"type": "enabled" if self.thinking else "disabled"},
            "reasoning_effort": self.reasoning_effort,
            "max_tokens": self.max_tokens,
        }
        if self.base_url:
            body.pop("thinking")
            body.pop("reasoning_effort")
            if self.local_reasoning_effort is not None:
                body["reasoning_effort"] = self.local_reasoning_effort
        if self.json_mode:
            body["response_format"] = {"type": "json_object"}
        if tools:
            body["tools"] = tools
        if self.stream:
            body.update(stream=True, stream_options={"include_usage": True})
        return body

    def request(self, body: dict, observe=None) -> dict:
        endpoint = (self.base_url or PRIMARY).rstrip("/")
        if endpoint not in (PRIMARY, BACKUP) or body.get("model", MODEL) != MODEL:
            raise ValueError("Only the configured default deployment is supported")
        body = {"model": MODEL, **body}
        elapsed = tokens = None
        data = json.dumps(body).encode()
        headers = {"Content-Type": "application/json",
                   **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})}
        start = attempt_start = perf_counter()
        opener = direct_opener()
        max_attempts = 6
        for attempt in range(1, max_attempts + 1):
            failover = True
            timing = {}
            request = Request(endpoint + "/chat/completions", data=data, headers=headers)
            endpoint_info = {"endpoint": endpoint}
            try:
                with opener.open(request, timeout=600) as response:
                    if body.get("stream"):
                        result, timing = read_stream(response, start)
                    else:
                        result = json.load(response)
                if not timing.get("stream_error") or attempt == max_attempts:
                    break
                if observe:
                    observe({"body": result, **timing, **endpoint_info})
            except HTTPError as error:
                failover = error.code in {502, 503, 504}
                if observe:
                    observe({"status": error.code, "body": error.read().decode("utf-8", "replace"), **endpoint_info})
                # Retry the original endpoint. Never carry the API credential to a redirect target.
                if (error.code not in {301, 302, 307, 308, 408, 429, 500, 502, 503, 504}) or attempt == max_attempts:
                    raise
            except (URLError, HTTPException, ConnectionError, TimeoutError, json.JSONDecodeError) as error:
                if observe:
                    observe({"error": str(error), **endpoint_info})
                if attempt == max_attempts:
                    raise
            if failover and endpoint == PRIMARY:
                endpoint = BACKUP
                attempt_start = perf_counter()
            else:
                sleep(min(20, 2 ** attempt))
        elapsed = perf_counter()
        usage = result.get("usage") or {}
        tokens = usage.get("completion_tokens") if not timing.get("stream_error") else None
        return {"body": result, "seconds": elapsed - start, "attempts": attempt, **timing, **endpoint_info}

    def __call__(self, messages: list[dict]) -> Completion:
        response = self.request(self.payload(messages))
        result = response["body"]
        choice = result["choices"][0]
        usage = result.get("usage") or {}
        output_usage = usage.get("completion_tokens_details") or {}
        return Completion(
            choice["message"].get("content") or "",
            choice["finish_reason"],
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            response["seconds"],
            reasoning_tokens=output_usage.get("reasoning_tokens"),
            cached_tokens=usage.get("prompt_cache_hit_tokens"),
            model=result.get("model"),
            fingerprint=result.get("system_fingerprint"),
            attempts=response["attempts"],
        )


def stream_lines(response, timing):
    try:
        yield from response
    except (HTTPException, ConnectionError, TimeoutError) as error:
        timing["stream_error"] = str(error)


def read_stream(response, started):
    message = {"role": "assistant", "content": ""}
    parts = {}
    meta = {}
    timing = {}
    finish = None
    done = False
    line_times = []
    for line in stream_lines(response, timing):
        if not line.startswith(b"data:"):
            continue
        raw = line[5:].strip()
        if raw == b"[DONE]":
            done = True
            break
        chunk = json.loads(raw)
        for key in ("id", "model", "system_fingerprint", "created", "usage"):
            if chunk.get(key) is not None:
                meta[key] = chunk[key]
        for choice in chunk.get("choices", []):
            delta = choice.get("delta", {})
            finish = choice.get("finish_reason") or finish
            for field, timer in (("reasoning_content", "ttft_reasoning"), ("content", "ttft_text")):
                if text := delta.get(field):
                    elapsed = perf_counter() - started
                    timing.setdefault(timer, elapsed)
                    message[field] = message.get(field, "") + text
                    if field == "content":
                        line_times.extend([elapsed] * text.count("\n"))
            for tool in delta.get("tool_calls") or []:
                timing.setdefault("ttft_tool", perf_counter() - started)
                part = parts.setdefault(tool["index"], {"type": "function", "function": {}})
                if tool.get("id"):
                    part["id"] = tool["id"]
                for key, value in tool.get("function", {}).items():
                    if value is not None:
                        part["function"][key] = part["function"].get(key, "") + value
    if parts:
        message["tool_calls"] = [parts[i] for i in sorted(parts)]
    if not done or not finish:
        finish = "incomplete_stream"
        timing.setdefault("stream_error", "Completion stream ended before its final marker")
    if message["content"]:
        if not message["content"].endswith("\n"):
            line_times.append(perf_counter() - started)
        timing["line_times"] = line_times
    return {**meta, "choices": [{"message": message, "finish_reason": finish}]}, timing

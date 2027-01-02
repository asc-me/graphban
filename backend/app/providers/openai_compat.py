"""OpenAI-compatible chat adapter — one adapter for every provider that speaks the
OpenAI `/chat/completions` shape (OpenAI, Groq, DeepSeek, Mistral, xAI, Gemini's compat
endpoint). Parameterized by base_url + api_key + model; plain httpx, no SDK dependency.
"""
from __future__ import annotations

import json
import time

import httpx

from app import errors

from app.config import settings
from app.providers.base import (
    _tagged,
    check_model_deadline,
    iter_lines_until,
    model_call_limit,
    require_answer,
)
from app.providers.toolcall import ToolCall, ToolResult, ToolSpec, ToolTurn


def _timeout(seconds: float | None = None) -> httpx.Timeout:
    limit = float(settings.llm_timeout_seconds if seconds is None else seconds)
    return httpx.Timeout(limit, connect=min(5.0, limit))


def _check_deadline(deadline: float, *, endpoint: str, model: str) -> None:
    """Enforce `llm_timeout_seconds` as a WALL-CLOCK budget across a whole streamed call.

    httpx's timeout is per-read, so a stream that keeps sending tokens resets it on every
    chunk and one call ran 365s while the span said ok. A partial answer is never returned
    as ok: this raises the same retryable error a read timeout becomes, so the span records
    ok=false and the failover/retry path runs."""
    check_model_deadline(
        deadline, provider=endpoint or "openai-compat", model=model,
        request_limited=False, seconds=float(settings.llm_timeout_seconds))


def _messages(system: str, context: str, question: str) -> list[dict]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"Project context:\n{context}\n\nQuestion: {question}"},
    ]


class OpenAICompatChat:
    def __init__(self, base_url: str, api_key: str, model: str,
                 extra_body: dict | None = None):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model
        #: Provider-specific request fields from the registry (e.g. DashScope's
        #: `enable_thinking: false`), merged into every chat body.
        self.extra_body = dict(extra_body or {})

    def _headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    def chat(self, *, system: str, context: str, question: str,
             temperature: float | None = None) -> str:
        """Full completion as a string — assembled from the STREAM, not a blocking POST.

        A non-streaming completion returns nothing until the whole generation finishes,
        so time-to-first-byte equals total generation time. Behind an edge proxy that
        caps TTFB (~100s on Cloudflare) a long answer — the PRD rewrite in
        `grill_apply` is the worst case — gets severed mid-thought. Streaming makes the
        first byte immediate, so only the *total* duration matters, while callers keep
        the identical `-> str` contract."""
        text = "".join(self.stream(system=system, context=context, question=question,
                                   temperature=temperature))
        # Blank is a failure, not an answer (see `EmptyAnswer`). Whether the stream reached
        # `[DONE]` is the one fact that separates "the model said nothing" from "something
        # upstream cut the stream" — the live case was the latter.
        return require_answer(
            text, "openai-compat", model=self.model, endpoint=self.base_url,
            detail="" if self.last_stream_complete else "the stream ended without [DONE]",
        )

    #: Whether the most recent `stream()` saw the `[DONE]` sentinel. Read by `chat()` to say
    #: WHY an answer was empty; a generator cannot return that alongside its chunks.
    last_stream_complete: bool = False

    def stream(self, *, system: str, context: str, question: str,
               temperature: float | None = None):
        self.last_stream_complete = False
        limit = model_call_limit(provider=self.base_url or "openai-compat", model=self.model)
        # include_usage was already the tool-session convention (AL-179); the plain
        # stream is where most spend happens, and the tail chunk costs nothing extra.
        # A compat endpoint that rejects the field would surface here as a provider
        # error, not as silently-metered traffic (GRPH-225).
        with httpx.stream(
            "POST",
            f"{self.base_url}/chat/completions",
            headers=self._headers(),
            json={"model": self.model, "messages": _messages(system, context, question),
                  "stream": True, "stream_options": {"include_usage": True},
                  **({"temperature": temperature} if temperature is not None else {}),
                  **self.extra_body},
            timeout=_timeout(limit.seconds),
        ) as r:
            r.raise_for_status()
            lines = iter_lines_until(
                r.iter_lines(), deadline=limit.deadline,
                provider=self.base_url or "openai-compat", model=self.model,
                request_limited=limit.request_limited, seconds=limit.seconds)
            for line in lines:
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    self.last_stream_complete = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):  # the usage-only tail chunk (no choices)
                    from app.providers import llm_meter

                    u = chunk["usage"]
                    llm_meter.record_usage(input=u.get("prompt_tokens"),
                                           output=u.get("completion_tokens"))
                try:
                    delta = chunk["choices"][0]["delta"].get("content")
                except (KeyError, IndexError):
                    continue
                if delta:
                    yield delta

    def _tool_defs(self, tools: list[ToolSpec]) -> list[dict]:
        return [
            {"type": "function",
             "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
            for t in tools
        ]

    def _complete(self, messages: list[dict], tools: list[ToolSpec]) -> dict:
        """Non-streaming completion advertising `tools` — the tool-call turn (AL-172).
        Buffered on purpose: OpenAI streams tool-call arguments as partial fragments,
        so parity with Anthropic is simpler off the stream."""
        body: dict = {"model": self.model, "messages": messages, **self.extra_body}
        if tools:
            body["tools"] = self._tool_defs(tools)
        limit = model_call_limit(provider=self.base_url or "openai-compat", model=self.model)
        r = httpx.post(f"{self.base_url}/chat/completions", headers=self._headers(),
                       json=body, timeout=_timeout(limit.seconds))
        r.raise_for_status()
        check_model_deadline(
            limit.deadline, provider=self.base_url or "openai-compat", model=self.model,
            request_limited=limit.request_limited, seconds=limit.seconds)
        return r.json()

    def _stream_body(self, messages: list[dict], tools: list[ToolSpec]) -> dict:
        # include_usage asks for a final usage-only chunk (AL-179 token metering while streaming).
        body: dict = {"model": self.model, "messages": messages, "stream": True,
                      "stream_options": {"include_usage": True}, **self.extra_body}
        if tools:
            body["tools"] = self._tool_defs(tools)
        return body

    def tool_session(self, *, system: str, context: str, question: str) -> "OpenAICompatToolSession":
        return OpenAICompatToolSession(self, system, context, question)


class OpenAICompatToolSession:
    """Owns the OpenAI-format message history for one tool-calling conversation."""

    def __init__(self, chat: OpenAICompatChat, system: str, context: str, question: str):
        self._chat = chat
        self.messages: list[dict] = _messages(system, context, question)

    def run_turn(self, tools: list[ToolSpec]) -> ToolTurn:
        resp = self._chat._complete(self.messages, tools)
        choice = resp["choices"][0]
        msg = choice.get("message", {})
        self.messages.append(msg)  # echo the assistant turn verbatim (keeps its tool_calls)
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function", {})
            try:  # arguments is a JSON *string* — decode at the boundary
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=tc.get("id", ""), name=fn.get("name", ""), input=args))
        u = resp.get("usage") or {}
        return ToolTurn(text=msg.get("content") or "", tool_calls=calls,
                        wants_tools=choice.get("finish_reason") == "tool_calls",
                        usage={"input": u.get("prompt_tokens", 0), "output": u.get("completion_tokens", 0)}
                        if u else None)

    def stream_turn(self, tools: list[ToolSpec]):
        """Streaming run_turn (AL-183): yield content deltas; assemble fragmented
        tool_call arguments by index and decode ONLY once fully buffered — so the
        text streams token-level while tool-call parsing keeps AL-180 parity."""
        text_parts: list[str] = []
        frags: dict[int, dict] = {}  # index -> {id, name, args}
        usage, finish = None, None
        limit = model_call_limit(provider=self._chat.base_url or "openai-compat",
                                 model=self._chat.model)
        with httpx.stream("POST", f"{self._chat.base_url}/chat/completions",
                          headers=self._chat._headers(),
                          json=self._chat._stream_body(self.messages, tools),
                          timeout=_timeout(limit.seconds)) as r:
            r.raise_for_status()
            lines = iter_lines_until(
                r.iter_lines(), deadline=limit.deadline,
                provider=self._chat.base_url or "openai-compat", model=self._chat.model,
                request_limited=limit.request_limited, seconds=limit.seconds)
            for line in lines:
                if not line or not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):  # the include_usage tail chunk (choices empty)
                    usage = chunk["usage"]
                if not (chunk.get("choices") or []):
                    continue
                choice = chunk["choices"][0]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    text_parts.append(delta["content"])
                    yield delta["content"]
                for tc in delta.get("tool_calls") or []:
                    frag = frags.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        frag["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        frag["name"] = fn["name"]
                    if fn.get("arguments"):
                        frag["args"] += fn["arguments"]  # partial fragments — concatenate
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
        # Echo the assembled assistant turn into history (OpenAI needs its tool_calls back).
        assembled = [{"id": f["id"], "type": "function",
                      "function": {"name": f["name"], "arguments": f["args"]}}
                     for _, f in sorted(frags.items())]
        msg: dict = {"role": "assistant", "content": "".join(text_parts) or None}
        if assembled:
            msg["tool_calls"] = assembled
        self.messages.append(msg)
        calls = []
        for f in assembled:
            try:  # arguments is a JSON *string* — decode once whole
                args = json.loads(f["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(ToolCall(id=f["id"], name=f["function"]["name"], input=args))
        return ToolTurn(text="".join(text_parts), tool_calls=calls,
                        wants_tools=finish == "tool_calls",
                        usage={"input": usage.get("prompt_tokens", 0), "output": usage.get("completion_tokens", 0)}
                        if usage else None)

    def add_results(self, results: list[ToolResult]) -> None:
        for r in results:
            # OpenAI: one role:"tool" message per result. No error flag — mark it in text.
            content = f"ERROR: {r.content}" if r.is_error else r.content
            self.messages.append({"role": "tool", "tool_call_id": r.id, "content": content})


class OpenAICompatExtractor:
    def __init__(self, base_url: str, api_key: str, model: str,
                 extra_body: dict | None = None):
        # The registry's per-provider body fields (e.g. qwen's thinking switch) apply
        # to extraction too — it is a chat call underneath (GRPH-1357).
        self._chat = OpenAICompatChat(base_url, api_key, model, extra_body)

    def extract(self, *, title: str, description: str) -> list[str]:
        system = (
            "You distill a completed dev task into 1-3 durable, reusable memory shards "
            "(decisions, learnings, conventions). Reply with one shard per line, no numbering."
        )
        out = self._chat.chat(system=system, context="", question=f"Task: {title}\n\nDetails: {description}")
        return [ln.strip("-• ").strip() for ln in out.splitlines() if ln.strip()][:3]


def chat(base_url: str, api_key: str, model: str,
         extra_body: dict | None = None) -> OpenAICompatChat:
    return OpenAICompatChat(base_url, api_key, model, extra_body)


def extractor(base_url: str, api_key: str, model: str,
              extra_body: dict | None = None) -> OpenAICompatExtractor:
    return OpenAICompatExtractor(base_url, api_key, model, extra_body)

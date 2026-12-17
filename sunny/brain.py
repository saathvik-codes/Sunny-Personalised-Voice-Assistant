"""The thinking part: a language model that can call Sunny's tools.

Two interchangeable backends:
- ``ClaudeBrain`` (default): Anthropic's Claude via the official SDK, streamed so Sunny starts speaking the first
  sentence while the rest is still being written.
- ``OllamaBrain``: a local model through Ollama (free, offline, slower and less capable).

Both keep the conversation so follow-up questions work, run tool calls through ``Toolbox`` (argument checks and
spoken confirmation for risky actions), cap the number of tool rounds per question, and stop as soon as
``interrupt()`` is called (the user started talking).
"""
from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator
from typing import Any

from .tools import Confirm, Toolbox

logger = logging.getLogger(__name__)

OnText = Callable[[str], None]
MAX_TOOL_ROUNDS = 6
MAX_HISTORY_MESSAGES = 60
CLAUDE_MODEL = "claude-opus-5-5"


class Brain:
    def __init__(self, system: str, toolbox: Toolbox):
        self.system = system
        self.toolbox = toolbox
        self.messages: list[dict[str, Any]] = []
        self._interrupted = threading.Event()

    def interrupt(self) -> None:
        self._interrupted.set()

    def reset(self) -> None:
        self.messages.clear()

    def ask(self, text: str, on_text: OnText, confirm: Confirm) -> str:
        raise NotImplementedError

    def _trim(self) -> None:
        """Keep the history bounded. Cut only before a plain user question so tool calls stay paired."""
        if len(self.messages) <= MAX_HISTORY_MESSAGES:
            return
        for i in range(len(self.messages) - MAX_HISTORY_MESSAGES, len(self.messages)):
            m = self.messages[i]
            if m["role"] == "user" and isinstance(m["content"], str):
                del self.messages[:i]
                return


class ClaudeBrain(Brain):
    def __init__(self, system: str, toolbox: Toolbox, client: Any = None, model: str = CLAUDE_MODEL,
                 effort: str = "low"):
        super().__init__(system, toolbox)
        if client is None:
            import anthropic

            client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or a profile from `ant auth login`
        self.client, self.model, self.effort = client, model, effort
        self.tools = [{"name": t.name, "description": t.description, "input_schema": t.schema(),
                       "eager_input_streaming": True} for t in (toolbox.get(n) for n in toolbox.names()) if t]

    def _stream(self) -> Any:
        return self.client.beta.messages.stream(
            model=self.model,
            max_tokens=16000,
            system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
            tools=self.tools,
            messages=self.messages,
            output_config={"effort": self.effort},  # spoken replies: keep it quick
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if this model declines, the API retries on a fallback model
        )

    def ask(self, text: str, on_text: OnText, confirm: Confirm) -> str:
        self._interrupted.clear()
        self.messages.append({"role": "user", "content": text})
        spoken: list[str] = []
        json_retries = 0
        for _ in range(MAX_TOOL_ROUNDS + 1):
            try:
                with self._stream() as stream:
                    for event in stream:
                        if self._interrupted.is_set():
                            return "".join(spoken)  # user cut in; this turn is dropped
                        if event.type == "text":
                            spoken.append(event.text)
                            on_text(event.text)
                    response = stream.get_final_message()
                json_retries = 0
            except ValueError:  # tool input the SDK could not parse; re-ask (bounded)
                json_retries += 1
                if json_retries > 2:
                    raise
                continue

            self.messages.append({"role": "assistant", "content": response.content})
            if response.stop_reason == "pause_turn":
                continue
            if response.stop_reason == "refusal":
                return "".join(spoken) or "I can't help with that one."
            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                self._trim()
                return "".join(spoken)
            if response.stop_reason == "max_tokens":  # a cut-off tool input must not run
                self.messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b.id, "is_error": True,
                     "content": "Input was cut off; not run."} for b in tool_uses]})
                continue
            results = []
            for block in tool_uses:
                result = self.toolbox.run(block.name, block.input, confirm)
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": result.content,
                                "is_error": result.is_error})
            self.messages.append({"role": "user", "content": results})  # all results in one message
        return "".join(spoken) or "That took too many steps, so I stopped."


PostStream = Callable[[str, dict[str, Any]], Iterator[dict[str, Any]]]


def _http_post_stream(url: str, payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    import requests

    with requests.post(url, json=payload, stream=True, timeout=120) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line:
                yield json.loads(line)


class OllamaBrain(Brain):
    def __init__(self, system: str, toolbox: Toolbox, model: str = "qwen3:8b",
                 host: str = "http://localhost:11434", post_stream: PostStream = _http_post_stream):
        super().__init__(system, toolbox)
        self.model, self.url, self.post_stream = model, host.rstrip("/") + "/api/chat", post_stream
        self.tools = [{"type": "function", "function": {"name": t.name, "description": t.description,
                                                        "parameters": t.schema()}}
                      for t in (toolbox.get(n) for n in toolbox.names()) if t]

    def ask(self, text: str, on_text: OnText, confirm: Confirm) -> str:
        self._interrupted.clear()
        self.messages.append({"role": "user", "content": text})
        spoken: list[str] = []
        for _ in range(MAX_TOOL_ROUNDS + 1):
            content, calls = [], []
            payload = {"model": self.model, "stream": True, "tools": self.tools,
                       "messages": [{"role": "system", "content": self.system}, *self.messages]}
            for chunk in self.post_stream(self.url, payload):
                if self._interrupted.is_set():
                    return "".join(spoken)
                msg = chunk.get("message", {})
                if msg.get("content"):
                    content.append(msg["content"])
                    spoken.append(msg["content"])
                    on_text(msg["content"])
                calls.extend(msg.get("tool_calls") or [])
            self.messages.append({"role": "assistant", "content": "".join(content), "tool_calls": calls})
            if not calls:
                self._trim()
                return "".join(spoken)
            for call in calls:
                fn = call.get("function", {})
                result = self.toolbox.run(fn.get("name", ""), fn.get("arguments", {}), confirm)
                self.messages.append({"role": "tool", "tool_name": fn.get("name", ""), "content": result.content})
        return "".join(spoken) or "That took too many steps, so I stopped."

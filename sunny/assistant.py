"""Sunny's personality and the conversation logic that sits between the voice and the brain."""
from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

PERSONA = """You are Sunny, {user}'s personal voice assistant, running on their own computer.

How you speak:
- Everything you write is read aloud. Talk like a sharp, warm, slightly dry-humoured assistant: one to three short
  sentences unless {user} asks for more. No lists, markdown, emoji or URLs read out letter by letter.
- Address {user} by name now and then, not every line.
- Be proactive in one short clause when it clearly helps (e.g. rain coming, a reminder soon), never preachy.

How you work:
- Use your tools for anything factual or time-sensitive (time, weather, reminders, facts) instead of guessing.
  If a tool fails or returns nothing, say so plainly.
- When {user} asks you to remember something about them, use the remember tool. Things you know about {user}:
{memory}
- Some actions (locking the screen, forgetting saved facts) ask {user} to confirm first; if they decline, accept it
  and move on.
- If a request is unclear, ask one short question rather than guessing.
- {user}'s home city is {city}. Their local time zone is the computer's.
"""

WAKE_WORDS = ("sunny", "sonny", "sunni", "sunnie", "hey sunny", "hi sunny", "ok sunny", "okay sunny")
STOP_WORDS = {"stop", "cancel", "never mind", "nevermind", "be quiet", "shut up", "that's all", "thats all"}
YES = {"yes", "yeah", "yep", "sure", "do it", "go ahead", "okay", "ok", "confirm", "please do", "yes please"}
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def persona(user: str, city: str, memory: str) -> str:
    return PERSONA.format(user=user, city=city or "not set", memory=memory or "- nothing saved yet")


def strip_wake_word(heard: str) -> str | None:
    """If the phrase starts with (or is) the wake word, return what followed it; otherwise None."""
    text = heard.strip().lower()
    for w in sorted(WAKE_WORDS, key=len, reverse=True):
        if text == w:
            return ""
        if text.startswith(w + " ") or text.startswith(w + ","):
            return heard.strip()[len(w):].lstrip(" ,")
    return None


def is_yes(heard: str) -> bool:
    words = re.sub(r"[^a-z' ]", "", heard.lower()).strip()
    return words in YES or words.split(" ")[0] in {"yes", "yeah", "yep", "sure"}


def is_stop(heard: str) -> bool:
    return re.sub(r"[^a-z' ]", "", heard.lower()).strip() in STOP_WORDS


class SentenceBuffer:
    """Collects streamed text and hands out whole sentences, so speech can start before the reply is finished."""

    def __init__(self, emit: Callable[[str], None]):
        self.emit = emit
        self.buf = ""

    def feed(self, chunk: str) -> None:
        self.buf += chunk
        parts = _SENTENCE_END.split(self.buf)
        for sentence in parts[:-1]:
            if sentence.strip():
                self.emit(sentence.strip())
        self.buf = parts[-1]

    def flush(self) -> None:
        if self.buf.strip():
            self.emit(self.buf.strip())
        self.buf = ""


def greeting(user: str, now: datetime) -> str:
    part = "morning" if now.hour < 12 else "afternoon" if now.hour < 17 else "evening"
    return f"Good {part}, {user}."


def briefing_request(now: datetime) -> str:
    """What Sunny asks its own brain for on the first wake of the day."""
    return (f"It is {now:%A %H:%M}. Give me a two-sentence start-of-day briefing: the weather for my city today "
            "and any reminders due today. Use your tools; skip anything that has nothing to report.")

"""The live conversation loop.

1. Wait for the wake word ("Sunny ...").
2. Send the request to the brain on a worker thread; speak each sentence as soon as it is complete.
3. While Sunny is talking, keep listening: "stop" or "Sunny" cuts it off (and "Sunny, <new request>" starts the new
   request at once). Barge-in needs one of those words so Sunny's own voice from the speakers can't interrupt it.
4. After answering, stay in a short follow-up window where no wake word is needed.
5. Risky actions are confirmed by voice: the worker thread asks, the main loop hears the answer.

Everything that touches hardware (listen, speak) is passed in, so the loop is tested with fakes.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import date, datetime
from typing import Protocol

from .assistant import SentenceBuffer, briefing_request, greeting, is_stop, is_yes, strip_wake_word
from .brain import Brain

logger = logging.getLogger(__name__)

Listen = Callable[..., str]  # listen(timeout=None, phrase_limit=15) -> text ('' when nothing heard)


class SpeakerLike(Protocol):
    speaking: bool

    def say(self, sentence: str) -> None: ...
    def stop(self) -> None: ...
    def wait(self) -> None: ...


class Session:
    FOLLOW_UP_SECONDS = 8
    CONFIRM_SECONDS = 8

    def __init__(self, brain: Brain, listen: Listen, speaker: SpeakerLike, user: str,
                 now: Callable[[], datetime] = datetime.now, on_log: Callable[[str], None] = print):
        self.brain, self.listen, self.speaker, self.user, self.now, self.log = brain, listen, speaker, user, now, on_log
        self._confirm_question: str | None = None
        self._confirm_answer: bool | None = None
        self._confirm_ready = threading.Event()
        self._briefed_on: date | None = None

    # ---- confirmation (called on the worker thread)
    def confirm(self, action: str) -> bool:
        self._confirm_answer = None
        self._confirm_ready.clear()
        self._confirm_question = f"Shall I {action}?"
        self.speaker.say(self._confirm_question)
        answered = self._confirm_ready.wait(timeout=self.CONFIRM_SECONDS + 10)
        self._confirm_question = None
        return bool(answered and self._confirm_answer)

    # ---- one request, with barge-in. Returns a follow-up request if the user cut in with a new one.
    def respond(self, request: str) -> str | None:
        self.log(f"you: {request}")
        buffer = SentenceBuffer(self.speaker.say)
        reply: list[str] = []

        def work() -> None:
            try:
                reply.append(self.brain.ask(request, buffer.feed, self.confirm))
            except Exception as exc:
                logger.exception("brain failed")
                self.speaker.say(f"Sorry, something went wrong: {type(exc).__name__}.")
            finally:
                buffer.flush()

        worker = threading.Thread(target=work, name="sunny-brain", daemon=True)
        worker.start()
        worker.join(timeout=0.3)  # quick answers finish before barge-in listening starts
        next_request: str | None = None
        while worker.is_alive() or self.speaker.speaking:
            if self._confirm_question is not None:
                self.speaker.wait()
                answer = self.listen(timeout=self.CONFIRM_SECONDS, phrase_limit=4)
                self.log(f"you: {answer or '(no answer)'}")
                self._confirm_answer = is_yes(answer)
                self._confirm_ready.set()
                continue
            heard = self.listen(timeout=1.0, phrase_limit=5)
            if not heard:
                continue
            after_wake = strip_wake_word(heard)
            if is_stop(heard) or after_wake is not None:
                self.brain.interrupt()
                self.speaker.stop()
                self.log("(interrupted)")
                next_request = after_wake or None
                break
        worker.join(timeout=5)
        if reply:
            self.log(f"sunny: {reply[0]}")
        return next_request

    def wake(self, command: str) -> None:
        """Handle a wake: optional morning briefing, the request, then follow-ups without the wake word."""
        today = self.now().date()
        if self._briefed_on != today and self.now().hour < 12:
            self._briefed_on = today
            self.speaker.say(greeting(self.user, self.now()))
            self.respond(briefing_request(self.now()))
        elif not command:
            self.speaker.say("Yes?")
        request = command or self._await(self.FOLLOW_UP_SECONDS)
        while request:
            if is_stop(request):
                self.speaker.say("Okay.")
                return
            request = self.respond(request) or self._await(self.FOLLOW_UP_SECONDS)

    def _await(self, seconds: float) -> str:
        self.speaker.wait()
        heard = self.listen(timeout=seconds)
        stripped = strip_wake_word(heard) if heard else None
        return stripped if stripped else heard

    def run_forever(self) -> None:
        self.log("Sunny is listening. Say 'Sunny' followed by a request.")
        while True:
            heard = self.listen(timeout=None)
            command = strip_wake_word(heard) if heard else None
            if command is not None:
                self.wake(command)

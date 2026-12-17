import threading
import time
from datetime import datetime

from sunny.session import Session


class FakeSpeaker:
    def __init__(self):
        self.said, self.stopped = [], 0
        self.speaking = False

    def say(self, sentence):
        self.said.append(sentence)

    def stop(self):
        self.stopped += 1

    def wait(self):
        pass


class ScriptedListen:
    """Returns scripted phrases in order; '' (silence) afterwards. Optional delay lets the brain thread start."""

    def __init__(self, phrases, delay=0.02):
        self.phrases, self.delay, self.calls = list(phrases), delay, []

    def __call__(self, timeout=None, phrase_limit=15):
        time.sleep(self.delay)
        self.calls.append(timeout)
        return self.phrases.pop(0) if self.phrases else ""


class FakeBrain:
    def __init__(self, reply="Done.", risky=False, slow=0.0):
        self.reply, self.risky, self.slow = reply, risky, slow
        self.asked, self.confirmed = [], None
        self.interrupted = threading.Event()

    def ask(self, text, on_text, confirm):
        self.asked.append(text)
        if self.risky:
            self.confirmed = confirm("lock screen")
        end = time.monotonic() + self.slow
        while time.monotonic() < end and not self.interrupted.is_set():
            time.sleep(0.01)
        if self.interrupted.is_set():
            return ""
        on_text(self.reply)
        return self.reply

    def interrupt(self):
        self.interrupted.set()


EVENING = lambda: datetime(2026, 12, 17, 19, 0)  # noqa: E731
MORNING = lambda: datetime(2026, 12, 17, 8, 0)  # noqa: E731


def session(brain, phrases, now=EVENING):
    speaker = FakeSpeaker()
    return Session(brain, ScriptedListen(phrases), speaker, "Saathvik", now=now, on_log=lambda _: None), speaker


def test_request_answered_then_follow_up_without_wake_word():
    brain = FakeBrain("It is seven.")
    s, speaker = session(brain, ["and tomorrow?"])
    s.wake("what time is it")
    assert brain.asked == ["what time is it", "and tomorrow?"]
    assert speaker.said.count("It is seven.") == 2


def test_bare_wake_word_asks_what_you_need():
    brain = FakeBrain()
    s, speaker = session(brain, ["open notepad"])
    s.wake("")
    assert speaker.said[0] == "Yes?" and brain.asked == ["open notepad"]


def test_spoken_confirmation_yes_and_no():
    for answer, expected in (("yes do it", True), ("no thanks", False)):
        brain = FakeBrain(risky=True)
        s, speaker = session(brain, [answer])
        s.respond("lock my computer")
        assert brain.confirmed is expected
        assert "Shall I lock screen?" in speaker.said


def test_saying_stop_interrupts_a_long_answer():
    brain = FakeBrain(slow=2.0)
    s, speaker = session(brain, ["stop"])
    started = time.monotonic()
    assert s.respond("tell me a long story") is None
    assert time.monotonic() - started < 1.5
    assert brain.interrupted.is_set() and speaker.stopped == 1


def test_cutting_in_with_a_new_request():
    brain = FakeBrain(slow=2.0)
    s, _ = session(brain, ["sunny what's the weather"])
    assert s.respond("tell me a long story") == "what's the weather"


def test_background_chatter_does_not_interrupt():
    brain = FakeBrain(slow=0.3)
    s, speaker = session(brain, ["the tv is on"])
    s.respond("question")
    assert not brain.interrupted.is_set() and speaker.stopped == 0


def test_morning_briefing_once_per_day():
    brain = FakeBrain("Sunny and 24 degrees.")
    s, speaker = session(brain, [], now=MORNING)
    s.wake("")
    s.wake("")
    assert speaker.said[0] == "Good morning, Saathvik."
    assert sum("start-of-day briefing" in a for a in brain.asked) == 1


def test_stop_word_ends_the_conversation():
    brain = FakeBrain()
    s, speaker = session(brain, [])
    s.wake("never mind")
    assert brain.asked == [] and speaker.said == ["Okay."]

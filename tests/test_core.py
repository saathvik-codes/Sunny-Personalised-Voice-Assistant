from datetime import datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from sunny.assistant import SentenceBuffer, is_stop, is_yes, persona, strip_wake_word
from sunny.brain import MAX_TOOL_ROUNDS, ClaudeBrain, OllamaBrain
from sunny.skills import Computer, Memory, Scheduler, Web, build_tools, parse_when
from sunny.tools import Tool, Toolbox

YES = lambda _: True  # noqa: E731
NO = lambda _: False  # noqa: E731


# ------------------------------------------------------------------ tools

def make_box(calls=None):
    calls = calls if calls is not None else []
    return Toolbox([
        Tool("add", "add numbers", {"a": {"type": "integer"}, "b": {"type": "integer", "minimum": 0}},
             lambda a, b=0: a + b, ["a"]),
        Tool("mode", "pick", {"m": {"type": "string", "enum": ["x", "y"]}}, lambda m: m, ["m"]),
        Tool("nuke", "risky", {}, lambda: calls.append("nuked") or "done", risky=True),
        Tool("boom", "fails", {}, lambda: 1 / 0),
    ])


@pytest.mark.parametrize("args, problem", [
    ({}, "missing required argument 'a'"), ({"a": 1, "z": 2}, "unknown argument 'z'"),
    ({"a": "1"}, "should be integer"), ({"a": True}, "should be integer"), ({"a": 1, "b": -1}, "out of range"),
    ("not a dict", "must be an object"),
])
def test_tool_arguments_are_validated(args, problem):
    result = make_box().run("add", args, YES)
    assert result.is_error and problem in result.content


def test_enum_and_success():
    box = make_box()
    assert box.run("mode", {"m": "z"}, YES).is_error
    assert box.run("add", {"a": 2, "b": 3}, YES).content == "5"


def test_risky_tool_needs_confirmation():
    calls = []
    box = make_box(calls)
    assert box.run("nuke", {}, NO).is_error and calls == []
    assert box.run("nuke", {}, YES).content == "done" and calls == ["nuked"]


def test_tool_exception_and_unknown_tool_become_error_results():
    box = make_box()
    assert "failed" in box.run("boom", {}, YES).content
    assert box.run("missing", {}, YES).is_error


# ------------------------------------------------------------------ Claude brain with a fake streaming client

def text(t):
    return NS(type="text", text=t)


def tool_use(i, name, args):
    return NS(type="tool_use", id=i, name=name, input=args)


class FakeStream:
    def __init__(self, blocks, stop_reason, brain=None, interrupt_after=None):
        self.blocks, self.stop_reason, self.brain, self.interrupt_after = blocks, stop_reason, brain, interrupt_after

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for n, b in enumerate(self.blocks):
            if self.interrupt_after is not None and n == self.interrupt_after:
                self.brain.interrupt()
            if b.type == "text":
                yield NS(type="text", text=b.text)

    def get_final_message(self):
        return NS(content=self.blocks, stop_reason=self.stop_reason)


class FakeClient:
    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.beta = NS(messages=NS(stream=self._stream))

    def _stream(self, **kwargs):
        self.requests.append({**kwargs, "messages": [dict(m) for m in kwargs["messages"]]})
        return self.script.pop(0)


def claude(script, box=None):
    client = FakeClient(script)
    return ClaudeBrain("You are Sunny.", box or make_box(), client=client), client


def test_claude_streams_text_and_sends_the_right_request():
    brain, client = claude([FakeStream([text("Hello "), text("there.")], "end_turn")])
    heard = []
    assert brain.ask("hi", heard.append, YES) == "Hello there."
    assert heard == ["Hello ", "there."]
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["output_config"] == {"effort": "low"}
    assert req["fallbacks"] == "default" and req["betas"] == ["server-side-fallback-2026-07-01"]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert all(t["eager_input_streaming"] for t in req["tools"])


def test_claude_runs_tools_and_returns_all_results_in_one_message():
    brain, client = claude([
        FakeStream([tool_use("t1", "add", {"a": 2, "b": 2}), tool_use("t2", "mode", {"m": "bad"})], "tool_use"),
        FakeStream([text("Four.")], "end_turn"),
    ])
    assert brain.ask("2+2?", lambda _: None, YES) == "Four."
    results = client.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    assert results[0]["content"] == "4" and not results[0]["is_error"]
    assert results[1]["is_error"]


def test_claude_refusal_and_truncated_tool_input():
    brain, _ = claude([FakeStream([], "refusal")])
    assert brain.ask("x", lambda _: None, YES) == "I can't help with that one."
    calls = []
    brain, client = claude([FakeStream([tool_use("t1", "nuke", {})], "max_tokens"),
                            FakeStream([text("Ok.")], "end_turn")], make_box(calls))
    brain.ask("do it", lambda _: None, YES)
    assert calls == []  # the cut-off call never ran
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"]


def test_claude_stops_after_too_many_tool_rounds():
    script = [FakeStream([tool_use(f"t{i}", "add", {"a": 1})], "tool_use") for i in range(MAX_TOOL_ROUNDS + 1)]
    brain, _ = claude(script)
    assert "too many steps" in brain.ask("loop", lambda _: None, YES)


def test_interrupt_stops_streaming():
    brain, _ = claude([])
    brain.client.script.append(FakeStream([text("One. "), text("Two. "), text("Three.")], "end_turn", brain, 1))
    heard = []
    assert brain.ask("count", heard.append, YES) == "One. "
    assert heard == ["One. "]


def test_history_is_trimmed_at_a_question_boundary():
    brain, _ = claude([FakeStream([text("ok")], "end_turn") for _ in range(40)])
    for i in range(40):
        brain.ask(f"q{i}", lambda _: None, YES)
    assert len(brain.messages) <= 60
    assert brain.messages[0]["role"] == "user" and isinstance(brain.messages[0]["content"], str)


def test_ollama_brain_tool_round_trip():
    seen = []

    def post_stream(url, payload):
        seen.append(payload)
        if len(seen) == 1:
            yield {"message": {"content": "", "tool_calls": [{"function": {"name": "add", "arguments": {"a": 3}}}]}}
        else:
            yield {"message": {"content": "Three."}}
            yield {"done": True, "message": {"content": ""}}

    brain = OllamaBrain("sys", make_box(), post_stream=post_stream)
    assert brain.ask("3?", lambda _: None, YES) == "Three."
    assert seen[1]["messages"][-1] == {"role": "tool", "tool_name": "add", "content": "3"}
    assert seen[0]["messages"][0] == {"role": "system", "content": "sys"}


# ------------------------------------------------------------------ skills

def fake_get(url, params=None, timeout=8):
    if "geocoding" in url:
        return {"results": [{"name": "Hyderabad", "country": "India", "latitude": 17.4, "longitude": 78.5}]}
    if "forecast" in url:
        return {"current": {"temperature_2m": 24.0, "apparent_temperature": 25.0, "relative_humidity_2m": 40,
                            "wind_speed_10m": 9.0, "weather_code": 1},
                "daily": {"temperature_2m_max": [30, 31], "temperature_2m_min": [18, 19],
                          "precipitation_probability_max": [5, 60], "weather_code": [1, 61]}}
    if "opensearch" in str(params):
        return ["q", ["Charminar"], [""], [""]]
    return {"title": "Charminar", "extract": "A monument in Hyderabad.",
            "content_urls": {"desktop": {"page": "https://en.wikipedia.org/wiki/Charminar"}}}


def test_weather_and_wikipedia():
    web = Web(get=fake_get, home_city="Hyderabad")
    w = web.weather()
    assert w["place"] == "Hyderabad, India" and w["now"]["sky"] == "mostly clear"
    assert w["tomorrow"]["rain_chance_pct"] == 60 and w["tomorrow"]["sky"] == "light rain"
    assert Web(get=fake_get).weather()["error"].startswith("No city")
    assert web.wikipedia("charminar")["summary"] == "A monument in Hyderabad."


def test_memory_persists_recalls_and_forgets(tmp_path):
    m = Memory(tmp_path / "m.json")
    m.remember("My sister's name is Priya")
    assert m.remember("my sister's name is priya") == "I already knew that."
    m.remember("I prefer tea over coffee")
    again = Memory(tmp_path / "m.json")
    assert again.recall("what is my sister called") == ["My sister's name is Priya"]
    assert again.forget("tea") == "Forgot 1 item(s)."
    assert "tea" not in again.as_prompt()


def test_scheduler_fires_due_items_and_persists(tmp_path):
    clock = [datetime(2026, 12, 17, 9, 0)]
    said = []
    s = Scheduler(said.append, tmp_path / "r.json", now=lambda: clock[0])
    s.add(clock[0] + timedelta(minutes=5), "Tea is ready.")
    rid = s.add(clock[0] + timedelta(hours=2), "Call mom.")
    assert s.fire_due() == 0
    reloaded = Scheduler(said.append, tmp_path / "r.json", now=lambda: clock[0])
    assert [p["text"] for p in reloaded.pending()] == ["Tea is ready.", "Call mom."]
    clock[0] += timedelta(minutes=6)
    assert s.fire_due() == 1 and said == ["Tea is ready."]
    assert s.cancel(rid) and s.pending() == []


def test_parse_when_rolls_past_times_to_tomorrow():
    now = datetime(2026, 12, 17, 20, 0)
    assert parse_when("21:15", now) == datetime(2026, 12, 17, 21, 15)
    assert parse_when("7 am", now) == datetime(2026, 12, 18, 7, 0)
    assert parse_when("2026-12-25 09:00", now) == datetime(2026, 12, 25, 9, 0)


def test_computer_only_opens_web_urls_and_known_apps():
    opened, ran = [], []
    pc = Computer(run=ran.append, open_url=opened.append, apps={"notepad": ["notepad"]})
    assert pc.open_website("github.com") == "Opened github.com." and opened == ["https://github.com"]
    assert pc.open_website("file:///C:/Windows") == "Opened ."  or opened[-1].startswith("https://")
    assert pc.open_app("Notepad") == "Opening Notepad." and ran == [["notepad"]]
    assert pc.open_app("regedit").startswith("I can open")
    pc.play_on_youtube("lofi beats")
    assert opened[-1].endswith("search_query=lofi+beats")


def test_all_built_in_tools_have_valid_schemas(tmp_path):
    clock = lambda: datetime(2026, 12, 17, 9, 0)  # noqa: E731
    tools = build_tools(Web(get=fake_get), Memory(tmp_path / "m.json"), Scheduler(print, now=clock),
                        Computer(run=print, open_url=print, apps={}), tmp_path / "notes.md", now=clock)
    box = Toolbox(tools)
    assert len(box.names()) == len(tools)
    for t in tools:
        assert set(t.required) <= set(t.parameters)
    assert {t.name for t in tools if t.risky} == {"forget", "lock_screen"}
    assert box.run("set_timer", {"minutes": 10, "label": "Pasta"}, YES).content == "Timer 1 set for 10 minutes."
    assert box.run("get_datetime", {}, YES).content == "Thursday 17 December 2026, 09:00"
    box.run("take_note", {"text": "buy milk"}, YES)
    assert "buy milk" in (tmp_path / "notes.md").read_text()


# ------------------------------------------------------------------ conversation helpers

@pytest.mark.parametrize("heard, rest", [
    ("Sunny what's the time", "what's the time"), ("hey sunny, open notepad", "open notepad"),
    ("Sunny", ""), ("sonny set a timer", "set a timer"), ("it's sunny outside", None), ("hello", None),
])
def test_wake_word(heard, rest):
    assert strip_wake_word(heard) == rest


def test_yes_and_stop():
    assert is_yes("Yes please") and is_yes("yeah go ahead") and not is_yes("no") and not is_yes("")
    assert is_stop("Stop!") and is_stop("never mind") and not is_stop("stop the timer at five")


def test_sentence_buffer_emits_whole_sentences():
    out = []
    b = SentenceBuffer(out.append)
    for chunk in ["It is 24 degr", "ees. Rain is ", "likely tomorrow! Take an", " umbrella"]:
        b.feed(chunk)
    assert out == ["It is 24 degrees.", "Rain is likely tomorrow!"]
    b.flush()
    assert out[-1] == "Take an umbrella"


def test_persona_includes_memory_and_city():
    p = persona("Saathvik", "Hyderabad", "- likes tea")
    assert "Saathvik" in p and "Hyderabad" in p and "likes tea" in p

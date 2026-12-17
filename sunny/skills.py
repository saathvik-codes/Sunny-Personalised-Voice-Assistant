"""Sunny's built-in skills. None of them needs an API key.

- weather: Open-Meteo (free, no key)
- facts: Wikipedia summaries
- memory: facts about the user, kept in a local JSON file
- reminders and timers: a background scheduler that speaks when they are due
- notes, opening websites and allow-listed apps, volume, brightness, locking the screen
"""
from __future__ import annotations

import heapq
import itertools
import json
import os
import platform
import re
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .tools import Tool

HttpGet = Callable[..., Any]
USER_AGENT = "SunnyAssistant/2.0 (personal voice assistant)"

WEATHER_CODES = {
    0: "clear sky", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 80: "rain showers", 81: "heavy rain showers",
    82: "violent rain showers", 95: "thunderstorm", 96: "thunderstorm with hail", 99: "severe thunderstorm with hail",
}


def _requests_get(url: str, params: dict | None = None, timeout: float = 8) -> Any:
    import requests

    r = requests.get(url, params=params, timeout=timeout, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------- weather and facts

class Web:
    def __init__(self, get: HttpGet = _requests_get, home_city: str = ""):
        self.get = get
        self.home_city = home_city

    def weather(self, city: str = "") -> dict[str, Any]:
        city = city or self.home_city
        if not city:
            return {"error": "No city given and no home city set (SUNNY_CITY)."}
        geo = self.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": city, "count": 1})
        if not geo.get("results"):
            return {"error": f"Could not find a place called {city}."}
        place = geo["results"][0]
        data = self.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": place["latitude"], "longitude": place["longitude"], "timezone": "auto", "forecast_days": 2,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
        })
        cur, day = data["current"], data["daily"]
        return {
            "place": f"{place['name']}, {place.get('country', '')}".strip(", "),
            "now": {"temp_c": cur["temperature_2m"], "feels_like_c": cur["apparent_temperature"],
                    "humidity_pct": cur["relative_humidity_2m"], "wind_kmh": cur["wind_speed_10m"],
                    "sky": WEATHER_CODES.get(cur["weather_code"], "unknown")},
            "today": {"high_c": day["temperature_2m_max"][0], "low_c": day["temperature_2m_min"][0],
                      "rain_chance_pct": day["precipitation_probability_max"][0]},
            "tomorrow": {"high_c": day["temperature_2m_max"][1], "low_c": day["temperature_2m_min"][1],
                         "rain_chance_pct": day["precipitation_probability_max"][1],
                         "sky": WEATHER_CODES.get(day["weather_code"][1], "unknown")},
        }

    def wikipedia(self, topic: str) -> dict[str, Any]:
        hits = self.get("https://en.wikipedia.org/w/api.php",
                        params={"action": "opensearch", "search": topic, "limit": 1, "format": "json"})
        if len(hits) < 2 or not hits[1]:
            return {"error": f"No Wikipedia article found for {topic}."}
        title = hits[1][0]
        page = self.get("https://en.wikipedia.org/api/rest_v1/page/summary/" + urllib.parse.quote(title))
        return {"title": page.get("title", title), "summary": page.get("extract", ""),
                "url": page.get("content_urls", {}).get("desktop", {}).get("page", "")}


_FILLER = {"what", "who", "where", "when", "how", "is", "are", "my", "the", "a", "an", "do", "does", "you", "i", "me",
           "about", "called", "name", "know", "tell", "remember", "of", "to", "and", "for", "on", "in"}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", text.lower().replace("'s", "")) if w not in _FILLER and len(w) > 1}


# ---------------------------------------------------------------- long-term memory and notes

class Memory:
    """Facts the user asked Sunny to remember. Stored as JSON so they survive restarts."""

    def __init__(self, path: Path):
        self.path = path
        self.facts: list[dict[str, str]] = json.loads(path.read_text("utf-8")) if path.exists() else []

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.facts, indent=2, ensure_ascii=False), "utf-8")
        os.replace(tmp, self.path)

    def remember(self, fact: str) -> str:
        fact = fact.strip()
        if any(f["fact"].lower() == fact.lower() for f in self.facts):
            return "I already knew that."
        self.facts.append({"fact": fact, "saved": datetime.now().isoformat(timespec="minutes")})
        self._save()
        return "Noted."

    def recall(self, query: str = "") -> list[str]:
        """Facts sharing a meaningful word with the query; all facts if nothing matches."""
        words = _words(query)
        facts = [f["fact"] for f in self.facts]
        return [f for f in facts if not words or words & _words(f)] or facts

    def forget(self, fact: str) -> str:
        before = len(self.facts)
        self.facts = [f for f in self.facts if fact.lower() not in f["fact"].lower()]
        self._save()
        return f"Forgot {before - len(self.facts)} item(s)."

    def as_prompt(self) -> str:
        return "\n".join(f"- {f['fact']}" for f in self.facts[-50:])


def take_note(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"- {datetime.now():%Y-%m-%d %H:%M} {text.strip()}\n")
    return "Saved to your notes."


# ---------------------------------------------------------------- reminders and timers

class Scheduler:
    """Reminders that fire on a background thread. ``now`` and ``sleep`` are injectable for tests."""

    def __init__(self, on_due: Callable[[str], None], path: Path | None = None,
                 now: Callable[[], datetime] = datetime.now):
        self.on_due, self.path, self.now = on_due, path, now
        self._heap: list[tuple[datetime, int, str]] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        if path and path.exists():
            for item in json.loads(path.read_text("utf-8")):
                due = datetime.fromisoformat(item["due"])
                if due > self.now():
                    heapq.heappush(self._heap, (due, next(self._ids), item["text"]))

    def _save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps([{"due": d.isoformat(), "text": t} for d, _, t in sorted(self._heap)]),
                                 "utf-8")

    def add(self, due: datetime, text: str) -> int:
        with self._lock:
            rid = next(self._ids)
            heapq.heappush(self._heap, (due, rid, text))
            self._save()
        self._wake.set()
        return rid

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"id": i, "due": d.strftime("%a %H:%M"), "text": t} for d, i, t in sorted(self._heap)]

    def cancel(self, rid: int) -> bool:
        with self._lock:
            kept = [e for e in self._heap if e[1] != rid]
            found = len(kept) != len(self._heap)
            self._heap = kept
            heapq.heapify(self._heap)
            self._save()
        return found

    def fire_due(self) -> int:
        """Speak everything that is due. Returns how many fired."""
        fired = []
        with self._lock:
            while self._heap and self._heap[0][0] <= self.now():
                fired.append(heapq.heappop(self._heap)[2])
            if fired:
                self._save()
        for text in fired:
            self.on_due(text)
        return len(fired)

    def run_forever(self) -> None:
        while not self._stop:
            self.fire_due()
            with self._lock:
                wait = (self._heap[0][0] - self.now()).total_seconds() if self._heap else 60
            self._wake.wait(timeout=max(0.2, min(wait, 60)))
            self._wake.clear()

    def start(self) -> None:
        threading.Thread(target=self.run_forever, name="sunny-scheduler", daemon=True).start()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()


def parse_when(when: str, now: datetime) -> datetime:
    """Accept '14:30', '2:30 pm', '2026-12-18 09:00' or an ISO time. Past clock times roll to tomorrow."""
    text = when.strip().lower()
    for fmt in ("%H:%M", "%I:%M %p", "%I %p", "%I:%M%p", "%I%p"):
        try:
            t = datetime.strptime(text, fmt)
        except ValueError:
            continue
        due = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        return due if due > now else due + timedelta(days=1)
    return datetime.fromisoformat(when.strip())


# ---------------------------------------------------------------- the computer

APPS_WINDOWS = {
    "notepad": ["notepad"], "calculator": ["calc"], "file explorer": ["explorer"], "paint": ["mspaint"],
    "task manager": ["taskmgr"], "settings": ["cmd", "/c", "start", "ms-settings:"],
    "chrome": ["cmd", "/c", "start", "chrome"], "edge": ["cmd", "/c", "start", "msedge"],
    "vs code": ["cmd", "/c", "code"], "spotify": ["cmd", "/c", "start", "spotify:"],
}


class Computer:
    def __init__(self, run: Callable[[list[str]], Any] = subprocess.Popen,
                 open_url: Callable[[str], Any] = webbrowser.open,
                 apps: dict[str, list[str]] | None = None):
        self.run, self.open_url = run, open_url
        self.apps = apps if apps is not None else (APPS_WINDOWS if platform.system() == "Windows" else {})

    def open_website(self, url: str) -> str:
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        scheme = urllib.parse.urlparse(url).scheme
        if scheme not in ("http", "https"):
            return "Only web addresses can be opened."
        self.open_url(url)
        return f"Opened {urllib.parse.urlparse(url).netloc}."

    def play_on_youtube(self, query: str) -> str:
        self.open_url("https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query))
        return f"Opened YouTube results for {query}."

    def open_app(self, name: str) -> str:
        cmd = self.apps.get(name.lower().strip())
        if cmd is None:
            return f"I can open: {', '.join(sorted(self.apps)) or 'nothing on this system'}."
        self.run(cmd)
        return f"Opening {name}."

    def set_brightness(self, percent: int) -> str:
        import screen_brightness_control as sbc

        sbc.set_brightness(percent)
        return f"Brightness set to {percent} percent."

    def set_volume(self, percent: int) -> str:
        from ctypes import POINTER, cast

        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        device = AudioUtilities.GetSpeakers()
        volume = cast(device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None), POINTER(IAudioEndpointVolume))
        volume.SetMasterVolumeLevelScalar(percent / 100, None)
        return f"Volume set to {percent} percent."

    def lock_screen(self) -> str:
        self.run(["rundll32.exe", "user32.dll,LockWorkStation"])
        return "Locking the screen."


# ---------------------------------------------------------------- wiring

def build_tools(web: Web, memory: Memory, scheduler: Scheduler, computer: Computer, notes_path: Path,
                now: Callable[[], datetime] = datetime.now) -> list[Tool]:
    def get_datetime() -> str:
        return now().strftime("%A %d %B %Y, %H:%M")

    def set_timer(minutes: float, label: str = "Timer") -> str:
        rid = scheduler.add(now() + timedelta(minutes=minutes), f"{label} is done.")
        return f"Timer {rid} set for {minutes:g} minutes."

    def set_reminder(when: str, text: str) -> str:
        due = parse_when(when, now())
        rid = scheduler.add(due, f"Reminder: {text}")
        return f"Reminder {rid} set for {due:%a %H:%M}."

    def cancel_reminder(reminder_id: int) -> str:
        return "Cancelled." if scheduler.cancel(reminder_id) else "No reminder with that number."

    s = {"type": "string"}
    pct = {"type": "integer", "minimum": 0, "maximum": 100}
    return [
        Tool("get_datetime", "Current local date and time.", {}, get_datetime),
        Tool("get_weather", "Current weather and today/tomorrow forecast. Leave city empty for the user's home city.",
             {"city": s}, web.weather),
        Tool("lookup_wikipedia", "Short Wikipedia summary of a person, place or topic, for factual questions.",
             {"topic": s}, web.wikipedia, ["topic"]),
        Tool("remember", "Save a lasting fact about the user (preferences, names, plans) when asked to remember it.",
             {"fact": s}, memory.remember, ["fact"]),
        Tool("recall", "Look up saved facts about the user.", {"query": s}, memory.recall),
        Tool("forget", "Delete saved facts that contain the given text.", {"fact": s}, memory.forget, ["fact"],
             risky=True),
        Tool("take_note", "Append a note to the user's notes file.", {"text": s},
             lambda text: take_note(notes_path, text), ["text"]),
        Tool("set_timer", "Start a countdown timer.", {"minutes": {"type": "number", "minimum": 0.1, "maximum": 1440},
                                                       "label": s}, set_timer, ["minutes"]),
        Tool("set_reminder", "Remind the user at a clock time, e.g. '18:30' or '7 am'.", {"when": s, "text": s},
             set_reminder, ["when", "text"]),
        Tool("list_reminders", "List pending reminders and timers.", {}, scheduler.pending),
        Tool("cancel_reminder", "Cancel a reminder or timer by its number.", {"reminder_id": {"type": "integer"}},
             cancel_reminder, ["reminder_id"]),
        Tool("open_website", "Open a website in the browser.", {"url": s}, computer.open_website, ["url"]),
        Tool("play_on_youtube", "Search YouTube for a song or video and open the results.", {"query": s},
             computer.play_on_youtube, ["query"]),
        Tool("open_app", "Open an installed app by name.", {"name": s}, computer.open_app, ["name"]),
        Tool("set_volume", "Set the speaker volume (0-100).", {"percent": pct}, computer.set_volume, ["percent"]),
        Tool("set_brightness", "Set the screen brightness (0-100).", {"percent": pct}, computer.set_brightness,
             ["percent"]),
        Tool("lock_screen", "Lock the computer.", {}, computer.lock_screen, risky=True),
    ]


def wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> bool:
    """Small helper for tests and startup checks."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()

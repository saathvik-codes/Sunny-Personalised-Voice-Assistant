# Sunny: a live voice assistant

Sunny is a voice assistant for a Windows laptop. Say "Sunny" and talk normally. It answers while it is still
thinking, uses tools on your computer, remembers what you tell it, and stops talking the moment you say "stop".

Version 2 is a rewrite. Version 1 was a long chain of `if "keyword" in query` checks with API keys in the source.
Version 2 hands each request to a language model, which chooses from a set of typed tools. Every tool's
arguments are checked against its schema before anything runs, and the risky tools ask you first.

## What it does

- **Talks back while it thinks.** Replies stream sentence by sentence into the speech queue, so Sunny starts
  speaking after the first sentence, not after the whole answer.
- **Lets you interrupt.** While Sunny is talking, saying "stop" or "Sunny" cuts it off. A new request then
  replaces the old one. Other speech is ignored, so Sunny's own voice coming back through the microphone does not
  interrupt it.
- **Keeps the conversation going.** After an answer, Sunny listens for 8 seconds without needing the wake word
  again ("and tomorrow?").
- **Asks before risky actions.** Locking the screen and deleting memories need a spoken "yes".
- **Remembers.** "Remember that my sister's birthday is 4 March" is saved to disk and fed into later
  conversations.
- **Gives a morning briefing.** The first time you wake Sunny before noon each day, it gives you the date, the
  weather and today's reminders.

| Tool | What it does |
|---|---|
| `get_datetime` | Local date and time |
| `get_weather` | Current weather and forecast ([Open-Meteo](https://open-meteo.com), no key needed) |
| `lookup_wikipedia` | Short summary for factual questions |
| `remember` / `recall` / `forget` | Long-term facts about you (`forget` asks first) |
| `take_note` | Appends to `notes.md` |
| `set_timer` / `set_reminder` / `list_reminders` / `cancel_reminder` | Saved timers and reminders; they survive a restart |
| `open_website` | Opens web addresses only (http or https), never local files or other schemes |
| `play_on_youtube` | Opens YouTube search results |
| `open_app` | Opens apps from an allowlist (notepad, calculator, VS Code, Spotify, …), never an arbitrary command |
| `set_volume` / `set_brightness` | Windows speaker volume and screen brightness |
| `lock_screen` | Locks Windows (asks first) |

## Brains

| `SUNNY_BRAIN` | Model | Notes |
|---|---|---|
| `claude` (default) | `claude-opus-5-5` | Streams replies, caches the system prompt, and uses server-side refusal fallback |
| `ollama` | `qwen3:8b` (any model with tool calling) | Free, offline, and private; runs on your own machine |

## Setup

```bash
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env          # then edit your name, city and voice
ant auth login                  # or set ANTHROPIC_API_KEY in .env
python -m sunny                 # voice
python -m sunny --text          # type instead, no microphone needed
```

To run it fully offline, set `SUNNY_BRAIN=ollama` and run `ollama pull qwen3:8b`.

With faster-whisper installed, speech is recognised on your laptop. Without it, Sunny falls back to Google's free
recogniser, which sends the audio to Google. Edge neural voices need internet; without it, Sunny uses the offline
Windows voice (pyttsx3).

Memory, reminders and notes are stored in `~/.sunny` (change it with `SUNNY_HOME`).

## Layout

```
sunny/
  brain.py      ClaudeBrain and OllamaBrain: streaming tool loop, history trimming, interrupt
  tools.py      Tool, Toolbox: schema, argument validation, confirmation for risky tools
  skills.py     Web, Memory, Scheduler, Computer and the tool definitions
  session.py    The voice loop: wake, respond with barge-in, follow-up, confirmations
  voice.py      Listener (faster-whisper or Google) and Speaker (edge-tts and pygame, or pyttsx3)
  assistant.py  Persona, wake and stop words, sentence splitting
tests/          39 tests; they use fake models, a fake microphone and a fake speaker, so no network is needed
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q && ruff check .
```

CI runs on Ubuntu and Windows with Python 3.11 and 3.13.

## Limits

- Wake-word detection runs on recognised speech, so a noisy room can miss "Sunny" or mishear it.
- Volume and brightness controls work on Windows only. On other systems those tools fail and Sunny says so.
- `play_on_youtube` opens the search results; it does not choose and play a video by itself.

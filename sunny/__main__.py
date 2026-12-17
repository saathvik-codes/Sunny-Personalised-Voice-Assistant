"""Start Sunny.

    python -m sunny            # voice: say "Sunny, ..."
    python -m sunny --text     # type instead of talking (no microphone needed)

Settings come from environment variables or a .env file (see .env.example).
"""
from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path

from .assistant import SentenceBuffer, persona
from .brain import ClaudeBrain, OllamaBrain
from .skills import Computer, Memory, Scheduler, Web, build_tools
from .tools import Toolbox


def data_dir() -> Path:
    return Path(os.getenv("SUNNY_HOME", Path.home() / ".sunny"))


def build(say) -> tuple[ClaudeBrain | OllamaBrain, Scheduler]:
    home = data_dir()
    user, city = os.getenv("SUNNY_USER", "there"), os.getenv("SUNNY_CITY", "")
    memory = Memory(home / "memory.json")
    scheduler = Scheduler(on_due=say, path=home / "reminders.json")
    tools = Toolbox(build_tools(Web(home_city=city), memory, scheduler, Computer(), home / "notes.md"))
    system = persona(user, city, memory.as_prompt())
    if os.getenv("SUNNY_BRAIN", "claude").lower() == "ollama":
        brain = OllamaBrain(system, tools, model=os.getenv("OLLAMA_MODEL", "qwen3:8b"),
                            host=os.getenv("OLLAMA_HOST", "http://localhost:11434"))
    else:
        brain = ClaudeBrain(system, tools, model=os.getenv("SUNNY_MODEL", "claude-opus-5-5"))
    return brain, scheduler


def text_mode() -> None:
    brain, scheduler = build(lambda text: print(f"\n[sunny] {text}"))
    scheduler.start()
    print("Sunny (text mode). Type 'quit' to leave.")
    while True:
        try:
            line = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if line.lower() in {"quit", "exit"}:
            break
        if not line:
            continue
        print("sunny> ", end="", flush=True)
        out = SentenceBuffer(lambda s: print(s, end=" ", flush=True))
        brain.ask(line, out.feed, lambda action: input(f"\n  Shall I {action}? [y/N] ").strip().lower() == "y")
        out.flush()
        print()
    scheduler.stop()


def voice_mode() -> None:
    from .session import Session
    from .voice import Listener, Speaker

    speaker = Speaker(voice=os.getenv("SUNNY_VOICE", "en-GB-RyanNeural"))
    brain, scheduler = build(speaker.say)
    scheduler.start()
    listener = Listener(whisper_model=os.getenv("SUNNY_WHISPER", "base.en"))
    Session(brain, listener.listen, speaker, user=os.getenv("SUNNY_USER", "there")).run_forever()


def main() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    parser = argparse.ArgumentParser(prog="sunny")
    parser.add_argument("--text", action="store_true", help="type instead of speaking")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    text_mode() if args.text else voice_mode()


if __name__ == "__main__":
    main()

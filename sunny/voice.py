"""Microphone in, speech out.

Listening: ``speech_recognition`` captures a phrase; it is transcribed locally with faster-whisper when installed
(private, works offline), otherwise with Google's free web recogniser.

Speaking: Microsoft Edge neural voices through ``edge-tts`` (natural, needs internet), played with pygame so playback
can be stopped mid-sentence; ``pyttsx3`` (offline, robotic) is the fallback. Sentences are spoken from a queue, so
the first one plays while the model is still writing the rest.
"""
from __future__ import annotations

import logging
import os
import queue
import tempfile
import threading

logger = logging.getLogger(__name__)


class Listener:
    def __init__(self, whisper_model: str = "base.en", energy_threshold: int = 300):
        import speech_recognition as sr

        self.sr = sr
        self.recognizer = sr.Recognizer()
        self.recognizer.energy_threshold = energy_threshold
        self.recognizer.dynamic_energy_threshold = True
        self.recognizer.pause_threshold = 0.7
        self.mic = sr.Microphone()
        with self.mic as source:
            self.recognizer.adjust_for_ambient_noise(source, duration=0.8)
        self.whisper = None
        try:
            from faster_whisper import WhisperModel

            self.whisper = WhisperModel(whisper_model, device="cpu", compute_type="int8")
            logger.info("speech recognition: faster-whisper %s (local)", whisper_model)
        except ImportError:
            logger.info("speech recognition: Google web recogniser (install faster-whisper for local)")

    def listen(self, timeout: float | None = None, phrase_limit: float = 15) -> str:
        """Return the next phrase heard, or '' if nothing was said before ``timeout``."""
        try:
            with self.mic as source:
                audio = self.recognizer.listen(source, timeout=timeout, phrase_time_limit=phrase_limit)
        except self.sr.WaitTimeoutError:
            return ""
        return self._transcribe(audio)

    def _transcribe(self, audio) -> str:
        if self.whisper is not None:
            fd, path = tempfile.mkstemp(suffix=".wav")
            os.close(fd)
            try:
                with open(path, "wb") as fh:
                    fh.write(audio.get_wav_data(convert_rate=16000))
                segments, _ = self.whisper.transcribe(path, language="en", vad_filter=True, beam_size=1)
                return " ".join(s.text.strip() for s in segments).strip()
            finally:
                os.unlink(path)
        try:
            return self.recognizer.recognize_google(audio)
        except (self.sr.UnknownValueError, self.sr.RequestError):
            return ""


class Speaker:
    """Speaks queued sentences on a background thread; ``stop()`` cuts off speech immediately."""

    def __init__(self, voice: str = "en-GB-RyanNeural", rate: str = "+8%"):
        self.voice, self.rate = voice, rate
        self._q: queue.Queue[str | None] = queue.Queue()
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._engine = None
        try:
            import edge_tts  # noqa: F401
            import pygame

            pygame.mixer.init()
            self._pygame = pygame
        except Exception as exc:  # no neural voice available: fall back to the offline engine
            logger.info("neural voice unavailable (%s); using pyttsx3", exc)
            self._pygame = None
            import pyttsx3

            self._engine = pyttsx3.init()
            self._engine.setProperty("rate", 185)
        threading.Thread(target=self._run, name="sunny-speaker", daemon=True).start()

    @property
    def speaking(self) -> bool:
        return not self._idle.is_set()

    def say(self, sentence: str) -> None:
        self._stop.clear()
        self._idle.clear()
        self._q.put(sentence)

    def wait(self) -> None:
        self._q.join()

    def stop(self) -> None:
        self._stop.set()
        try:
            while True:
                self._q.get_nowait()
                self._q.task_done()
        except queue.Empty:
            pass
        if self._pygame:
            self._pygame.mixer.music.stop()
        elif self._engine:
            self._engine.stop()

    def _run(self) -> None:
        while True:
            sentence = self._q.get()
            try:
                if sentence and not self._stop.is_set():
                    self._speak(sentence)
            except Exception:
                logger.exception("speech failed")
            finally:
                self._q.task_done()
                if self._q.empty():
                    self._idle.set()

    def _speak(self, sentence: str) -> None:
        if self._pygame is None:
            self._engine.say(sentence)
            self._engine.runAndWait()
            return
        import asyncio

        import edge_tts

        fd, path = tempfile.mkstemp(suffix=".mp3")
        os.close(fd)
        try:
            asyncio.run(edge_tts.Communicate(sentence, self.voice, rate=self.rate).save(path))
            music = self._pygame.mixer.music
            music.load(path)
            music.play()
            while music.get_busy() and not self._stop.is_set():
                self._pygame.time.wait(30)
            music.stop()
            music.unload()
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

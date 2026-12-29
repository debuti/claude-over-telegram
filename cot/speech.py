"""Speech to text (Whisper) and text to speech (Piper), on this machine: no audio leaves it.

The models run in a process of their own (`python -m cot.speech`, JSON lines both ways), started
when first needed and ended after a while without use: they take over 1 GB, and a crash in them
must not take the bot down. The packages are optional (requirements-voice.txt).
"""

import asyncio
import importlib.util
import json
import logging
import subprocess
import sys
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

IDLE = 15 * 60  # seconds without use before the models leave memory
TIMEOUT = 300  # one transcription or synthesis; the first ones also download their model
VOICES = {"es": "es_ES-davefx-medium", "en": "en_US-lessac-medium"}
RATE = 16000
# What Whisper makes up out of noise: subtitle credits of the videos it learnt from.
MADE_UP = ("amara.org", "subtítulos", "subtitulado por", "thanks for watching", "suscríbete")


def available() -> bool:
    return all(importlib.util.find_spec(name) for name in ("faster_whisper", "piper_tts"))


class Speech:
    """The bot's side: starts the process, one request at a time."""

    def __init__(self, folder: Path, model: str):
        self._folder, self._model = folder, model
        self._process: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._idle: asyncio.TimerHandle | None = None

    async def transcribe(self, audio: Path, hint: str = "") -> tuple[str, str]:
        """(what it says, its language); the text is empty when nobody speaks in it."""
        answer = await self._ask({"op": "stt", "path": str(audio), "hint": hint})
        return answer["text"], answer["lang"]

    async def speak(self, text: str, lang: str) -> bytes:
        """The text read aloud, as OGG/Opus: what Telegram shows as a voice message."""
        with tempfile.TemporaryDirectory(prefix="cot-voice-") as tmp:
            path = Path(tmp) / "voice.ogg"
            await self._ask({"op": "tts", "path": str(path), "text": text, "lang": lang})
            return path.read_bytes()

    async def _ask(self, request: dict) -> dict:
        async with self._lock:
            if self._idle:
                self._idle.cancel()
            try:
                if self._process is None or self._process.returncode is not None:
                    self._folder.mkdir(parents=True, exist_ok=True)
                    self._process = await asyncio.create_subprocess_exec(
                        "nice", "-n", "5", sys.executable, "-m", "cot.speech", str(self._folder), self._model,
                        cwd=Path(__file__).resolve().parent.parent,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    )
                self._process.stdin.write(json.dumps(request).encode() + b"\n")
                await self._process.stdin.drain()
                line = await asyncio.wait_for(self._process.stdout.readline(), TIMEOUT)
                if not line:
                    raise RuntimeError("the speech process ended")
            except BaseException:  # cancelled halfway too: its late answer would pass for the next one's
                self.close()
                raise
            self._idle = asyncio.get_running_loop().call_later(IDLE, self.close)
        answer = json.loads(line)
        if "error" in answer:
            raise RuntimeError(answer["error"])
        return answer

    def close(self) -> None:
        process, self._process = self._process, None
        if process and process.returncode is None:
            process.kill()


# --- the process ----------------------------------------------------------------


class _Models:
    def __init__(self, folder: Path, model: str):
        self.folder, self.model = folder, model
        self.whisper = None
        self.voices: dict[str, object] = {}

    def stt(self, path: str, hint: str) -> dict:
        import numpy as np
        from faster_whisper import WhisperModel

        if self.whisper is None:
            self.whisper = WhisperModel(
                self.model, device="cpu", compute_type="int8", cpu_threads=4, download_root=str(self.folder)
            )
        raw = subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-i", path, "-f", "f32le", "-ac", "1", "-ar", str(RATE), "-"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True,
        ).stdout
        audio = np.frombuffer(raw, np.float32)
        options = {
            "beam_size": 5, "vad_filter": True, "initial_prompt": hint or None, "condition_on_previous_text": False,
        }
        segments, info = self.whisper.transcribe(audio, **options)
        if info.language not in VOICES:  # a short clip often passes for Finnish or the like
            odds = dict(info.all_language_probs or [])
            language = max(VOICES, key=lambda lang: odds.get(lang, 0))
            segments, info = self.whisper.transcribe(audio, language=language, **options)
        said = [
            s.text.strip() for s in segments
            if not (s.no_speech_prob > 0.6 and s.avg_logprob < -0.8)
            and not any(m in s.text.lower() for m in MADE_UP)
        ]
        return {"text": " ".join(said).strip(), "lang": info.language}

    def tts(self, path: str, text: str, lang: str) -> dict:
        import io
        import wave

        from piper_tts import PiperVoice
        from piper_tts.download_voices import download_voice

        name = VOICES.get(lang, VOICES["en"])
        if name not in self.voices:
            if not (self.folder / f"{name}.onnx.json").exists():
                download_voice(name, self.folder)
            self.voices[name] = PiperVoice.load(self.folder / f"{name}.onnx")
        wav = io.BytesIO()
        with wave.open(wav, "wb") as out:
            self.voices[name].synthesize_wav(text, out)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", "-", "-c:a", "libopus", "-b:a", "32k", path],
            input=wav.getvalue(), check=True,
        )
        return {}


def main() -> None:
    import os

    # Answers go to the real stdout; whatever the libraries print goes to stderr.
    answers = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    models = _Models(Path(sys.argv[1]), sys.argv[2])
    for line in sys.stdin:
        request = json.loads(line)
        op = request.pop("op")
        try:
            answer = {"stt": models.stt, "tts": models.tts}[op](**request)
        except Exception as e:
            answer = {"error": f"{type(e).__name__}: {e}"}
        print(json.dumps(answer), file=answers, flush=True)


if __name__ == "__main__":
    main()

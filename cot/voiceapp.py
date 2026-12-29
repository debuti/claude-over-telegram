"""The hands-free Android app's end: one WebSocket, at /voice, behind a secret token.

The phone sends each thing said as a sound clip, and gets back text its own voice reads. It
loses its connection often (tunnels, dead zones), so both ways are numbered and acknowledged:
clips come again until taken, and what is to be said waits here until the phone has it.

It listens on localhost: a reverse proxy or tunnel with HTTPS goes in front (VOICE_URL).

Phone to bot: {"t": "project", "name"}, {"t": "ack", "n"}, {"t": "stop"}, {"t": "bye"}, and clips
as binary: 16 bytes of id, then 16 kHz mono 16-bit PCM.
Bot to phone: {"t": "projects", "names", "current"}, {"t": "say", "n", "text", "lang"},
{"t": "got", "id"}, {"t": "heard", "text"}, {"t": "ignored"}, {"t": "state", "state", "project"}.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import tempfile
import time
import wave
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import WSCloseCode, WSMsgType, web

if TYPE_CHECKING:
    from .voice import Voice

log = logging.getLogger(__name__)

MAX_CLIP = 4 * 1024 * 1024  # two minutes of sound
KEEP = 3600  # seconds something to say waits for the phone
KEEP_MAX = 30


class VoiceApp:
    def __init__(self, voice: "Voice", path: Path, listen: str, url: str):
        self._voice, self._path, self._listen, self.url = voice, path, listen, url
        try:
            self._data = json.loads(path.read_text())
        except (OSError, ValueError):
            self._data = {}
        self.project: str = self._data.get("project", "")
        self._ws: web.WebSocketResponse | None = None
        self._runner: web.AppRunner | None = None
        self._outbox: OrderedDict[int, tuple[float, dict]] = OrderedDict()
        self._n = time.time_ns() // 1_000_000  # goes on growing across restarts
        self._taken: OrderedDict[bytes, None] = OrderedDict()  # ids of the latest clips
        self._clips: asyncio.Queue[Path] = asyncio.Queue()
        self._tasks: list[asyncio.Task] = []
        self._shown: dict | None = None

    # --- pairing -----------------------------------------------------------------

    @property
    def paired(self) -> bool:
        return bool(self._data.get("token"))

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    @property
    def chat_id(self) -> int:
        return self._data["chat"]

    async def pair(self, chat_id: int) -> str:
        """A new code for the app, for this chat's projects; the one before stops working."""
        token = secrets.token_urlsafe(32)
        self._data = {"token": hashlib.sha256(token.encode()).hexdigest(), "chat": chat_id, "project": self.project}
        self._save()
        await self._drop()
        await self.start()
        return f"{self.url}|{token}"

    async def unpair(self) -> None:
        if self.project and self.paired:
            self._voice.left(self.chat_id, self.project)
        self._data = {}
        self._save()
        self._outbox.clear()
        await self.stop()

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(self._data, f)
        tmp.replace(self._path)

    def _allowed(self, request: web.Request) -> bool:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        given = hashlib.sha256(token.encode()).hexdigest()
        return self.paired and hmac.compare_digest(given, self._data["token"])

    # --- server --------------------------------------------------------------------

    async def start(self) -> None:
        """Listens, once there is a paired phone to listen to."""
        if self._runner or not self.paired:
            return
        app = web.Application()
        app.router.add_get("/voice", self._serve)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        host, _, port = self._listen.rpartition(":")
        try:
            await web.TCPSite(runner, host or "127.0.0.1", int(port)).start()
        except OSError:
            await runner.cleanup()
            raise
        self._runner = runner
        self._tasks = [asyncio.create_task(self._work()), asyncio.create_task(self._watch())]
        log.info("the voice app's server listens on %s", self._listen)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        await self._drop()
        runner, self._runner = self._runner, None
        if runner:
            await runner.cleanup()

    async def _drop(self) -> None:
        ws, self._ws = self._ws, None
        if ws and not ws.closed:
            await ws.close(code=WSCloseCode.GOING_AWAY)

    async def _serve(self, request: web.Request) -> web.StreamResponse:
        if not self._allowed(request):
            log.warning("the voice app's server turned down a connection without the token")
            await asyncio.sleep(1)
            raise web.HTTPUnauthorized
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=MAX_CLIP + 16)
        await ws.prepare(request)
        await self._drop()  # the same phone, back before its old connection was given up
        self._ws, self._shown = ws, None
        log.info("the voice app connected")
        await self._send({"t": "projects", "names": self._voice.bot._subdirs(), "current": self.project})
        now = time.time()
        for n, (at, msg) in list(self._outbox.items()):
            if now - at > KEEP:
                del self._outbox[n]
            else:
                await self._send(msg)
        async for msg in ws:
            try:
                if msg.type == WSMsgType.BINARY:
                    await self._clip(msg.data)
                elif msg.type == WSMsgType.TEXT:
                    await self._message(json.loads(msg.data))
            except Exception:
                log.exception("a message of the voice app failed")
        if self._ws is ws:
            self._ws = None
        log.info("the voice app disconnected")
        return ws

    async def _send(self, msg: dict) -> None:
        if self.connected:
            try:
                await self._ws.send_json(msg)
            except (ConnectionError, RuntimeError) as e:  # it went meanwhile: it asks again on its return
                log.debug("could not send to the voice app: %s", e)

    def _post(self, msg: dict) -> None:
        task = asyncio.create_task(self._send(msg))
        self._tasks.append(task)
        task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

    async def _message(self, msg: dict) -> None:
        kind = msg.get("t")
        if kind == "ack":
            self._outbox.pop(msg.get("n"), None)
        elif kind == "project" and msg.get("name") in self._voice.bot._subdirs():
            self.enter(msg["name"])
        elif kind == "stop" and self.project and (key := self._voice.topic(self.chat_id, self.project)):
            await self._voice.bot._stop(key)
        elif kind == "bye":  # turned off by hand: its project goes back to text
            self._outbox.clear()
            if self.project:
                self._voice.left(self.chat_id, self.project)

    def enter(self, name: str) -> None:
        if self.project and self.project != name:
            self._voice.left(self.chat_id, self.project)
        self.project = self._data["project"] = name
        self._save()
        self._voice.entered(self.chat_id, name)

    # --- what the phone hears ----------------------------------------------------------

    async def _clip(self, data: bytes) -> None:
        clip_id, pcm = data[:16], data[16:]
        if clip_id not in self._taken and pcm:
            handle, name = tempfile.mkstemp(prefix="cot-heard-", suffix=".wav")
            with os.fdopen(handle, "wb") as f, wave.open(f, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes(pcm[: len(pcm) // 2 * 2])
            self._taken[clip_id] = None
            while len(self._taken) > 200:
                self._taken.popitem(last=False)
            self._clips.put_nowait(Path(name))
        await self._send({"t": "got", "id": clip_id.hex()})

    async def _work(self) -> None:
        """One clip at a time, in order."""
        while True:
            path = await self._clips.get()
            try:
                if target := await self._voice.on_app(self.chat_id, self.project, path):
                    self.enter(target)
            except Exception:
                log.exception("could not handle what the voice app heard")
            finally:
                path.unlink(missing_ok=True)

    # --- what it is told ------------------------------------------------------------------

    def say(self, text: str, lang: str) -> None:
        self._n += 1
        msg = {"t": "say", "n": self._n, "text": text, "lang": lang}
        self._outbox[self._n] = (time.time(), msg)
        while len(self._outbox) > KEEP_MAX:
            self._outbox.popitem(last=False)
        self._post(msg)

    def heard(self, text: str) -> None:
        self._post({"t": "heard", "text": text})

    def ignored(self) -> None:
        self._post({"t": "ignored"})

    async def _watch(self) -> None:
        """Tells the phone when Claude starts or stops working."""
        while True:
            await asyncio.sleep(1)
            if not self.connected:
                continue
            try:
                state = self._voice.state(self.chat_id, self.project)
                msg = {"t": "state", "state": state, "project": self.project}
                if msg != self._shown:
                    self._shown = msg
                    await self._send(msg)
            except Exception:
                log.exception("could not tell the voice app how things stand")

"""Voice: what is said aloud, spoken answers to prompts, and the hands-free app's connection."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from cot import permissions, uploads, voice
from cot.bot import Bot
from cot.output import TelegramOutput
from cot.store import ConvState, Store
from cot.voice import APP, NOTE, Voice, clip, find_project, norm, speakable, split_spoken, yes_or_no

KEY = (1, 7)


def test_split_spoken():
    md = "Hecho en `a.py`.\n\n<spoken>\nYa está, **todo** pasa.\n</spoken>\n\n- uno"
    assert split_spoken(md) == ("Hecho en `a.py`.\n\n- uno", "Ya está, todo pasa.")
    assert split_spoken("nada")[1] == ""
    assert split_spoken("dice `<spoken>x</spoken>` en medio") == ("dice `<spoken>x</spoken>` en medio", "")


def test_speakable():
    md = "# Listo ✅\nMira [la guía](https://x.y/z) y `foo_bar`\n```py\ncode()\n```\n| a | b |\n- fin"
    assert speakable(md) == "Listo. Mira la guía y foo_bar. fin."
    assert clip("Una frase bastante larga para el corte. " * 5, 100).endswith("corte.")


@pytest.mark.parametrize("said, answer", [
    ("Sí.", True), ("Vale, adelante", True), ("No.", False), ("No, gracias", False), ("Yes!", True),
    ("Sí, pero antes pasa los tests otra vez", None), ("Mira el log", None), ("Nota eso", None),
])
def test_yes_or_no(said, answer):
    assert yes_or_no(norm(said)) is answer


def test_find_project():
    names = ["claude-over-telegram", "wallmpop", "chainsout"]
    assert find_project("claude over telegram por favor", names) == "claude-over-telegram"
    assert find_project("wall pop", names) == "wallmpop"
    assert find_project("chains out", names) == "chainsout"
    assert find_project("el tiempo de manana", names) is None


def test_path_in():
    assert uploads.path_in("[The user sent a file: .tg-uploads/v (1).ogg (audio/ogg, 3 KB)]") == ".tg-uploads/v (1).ogg"


class Telegram:
    def __init__(self):
        self.sent, self.voices, self.edits, self.topics = [], [], [], []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def send_voice(self, chat_id, voice, **kwargs):
        self.voices.append(voice.decode())

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(text)

    async def edit_message_reply_markup(self, *args, **kwargs):
        pass

    async def create_forum_topic(self, chat_id, name):
        self.topics.append(name)
        return SimpleNamespace(message_thread_id=50 + len(self.topics))


class Phone:
    """The app's server, without the network."""

    def __init__(self):
        self.said, self.texts, self.skipped = [], [], 0

    def say(self, text, lang):
        self.said.append((text, lang))

    def heard(self, text):
        self.texts.append(text)

    def ignored(self):
        self.skipped += 1


@pytest.fixture
def bot(tmp_path, monkeypatch):
    b = object.__new__(Bot)
    b.cfg = SimpleNamespace(workdir=tmp_path, docker=False)
    b.store = Store(tmp_path / "state.json")
    for name in ("alpha", "wallmpop"):
        (tmp_path / name).mkdir()
    b.store.put(KEY, ConvState(cwd=str(tmp_path / "alpha")))
    b.sessions, b.no_folder = {}, {}
    b.tg = Telegram()
    b.app = SimpleNamespace(bot=b.tg)
    b.submitted = []

    async def submit(key, text, ids=None):
        b.submitted.append((key, text, ids))

    b._submit = submit
    b.voice = Voice(b, tmp_path / "voice", "small")
    b.hears = ("", "es")

    async def transcribe(path, hint=""):
        return b.hears

    async def speak(text, lang):
        return f"{lang}: {text}".encode()

    monkeypatch.setattr(b.voice.speech, "transcribe", transcribe)
    monkeypatch.setattr(b.voice.speech, "speak", speak)
    return b


async def note(bot, text, lang="es"):
    bot.hears = (text, lang)
    return await bot.voice.on_note(KEY, None, 9)


async def app(bot, text, lang="es", project="alpha"):
    bot.hears = (text, lang)
    return await bot.voice.on_app(1, project, None)


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_a_voice_note_is_answered_with_another(bot):
    assert await note(bot, "¿Pasan los tests de este proyecto?")
    key, text, ids = bot.submitted[0]
    assert (key, ids) == (KEY, [9]) and text.startswith("¿Pasan los tests") and "<spoken>" in text
    out = bot._output(KEY)
    await out.text("Todo en `verde`.\n\n<spoken>Sí, pasan todos.</spoken>")
    await out.end_turn()
    await settle()
    assert bot.tg.voices == ["es: Sí, pasan todos."]
    assert "spoken" not in bot.tg.sent[-1]


async def test_an_answer_without_its_spoken_part_is_read_and_typing_goes_back_to_text(bot):
    await note(bot, "¿Pasan los tests de este proyecto?")
    out = bot._output(KEY)
    await out.text("Miro.")
    await out.text("Pasan **todos**")
    await out.end_turn()
    await settle()
    assert bot.tg.voices == ["es: Pasan todos."]
    bot.voice.typed(KEY)
    await out.text("Otra cosa")
    await out.end_turn()
    await settle()
    assert len(bot.tg.voices) == 1


async def test_text_conversations_are_left_alone(bot):
    out = bot._output(KEY)
    await out.text("<spoken>literal</spoken>")
    await out.end_turn()
    assert "literal" in bot.tg.sent[0] and "spoken" in bot.tg.sent[0]
    assert bot.tg.voices == []


async def ask(bot, html):
    task = asyncio.create_task(permissions.ask(bot._output(KEY), html, lambda waiting: None))
    await settle()
    return task


async def test_permission_answered_by_voice(bot):
    bot.voice.modes[KEY] = NOTE
    task = await ask(bot, "🔐 <b>Claude wants to run:</b>\n💻 Bash\n<pre>ls -la</pre>\n<i>List files</i>")
    assert bot.tg.voices == ["es: Claude quiere ejecutar: List files: ls -la. ¿Sí o no?"]
    await note(bot, "Sí")
    assert await task == permissions.ALLOW and bot.submitted == []


async def test_a_delicate_permission_needs_confirming(bot):
    bot.voice.modes[KEY] = NOTE
    task = await ask(bot, "🔐 <b>Claude wants to run:</b>\n💻 Bash\n<pre>git push --force</pre>")
    await note(bot, "Sí")
    await settle()
    assert not task.done() and "confirmo" in bot.tg.voices[-1]
    await note(bot, "Vale")
    await settle()
    assert not task.done()
    await note(bot, "Confirmo.")
    assert await task == permissions.ALLOW


async def test_a_no_with_a_reason_denies_and_reaches_claude(bot):
    bot.voice.modes[KEY] = NOTE
    task = await ask(bot, "🔐 <b>Claude wants to run:</b>\n💻 Bash\n<pre>git push</pre>")
    await note(bot, "No, mejor en una rama nueva y sin tocar main")
    assert await task == permissions.DENY
    assert bot.submitted[0][1].startswith("No, mejor en una rama")


async def test_other_talk_leaves_the_permission_pending(bot):
    task = await ask(bot, "🔐 <b>Claude wants to run:</b>\n💻 Bash\n<pre>ls</pre>")
    await note(bot, "¿Qué hace exactamente ese comando de antes?")
    await settle()
    assert not task.done() and len(bot.submitted) == 1 and "pendiente" in bot.tg.voices[-1]
    await permissions.cancel_for(next(iter(permissions.PENDING.values())).out)
    await task
    await note(bot, "Sí")  # gone: it's just a message
    assert len(bot.submitted) == 2


async def test_cold_conversation_by_voice(bot):
    pressed = []

    async def on_guard(key, query, rest):
        pressed.append(rest)

    bot._on_guard = on_guard
    state = bot._state(KEY)
    state.prompt = {"nonce": "abc", "msg_id": 5, "kind": "wake"}
    bot.store.put(KEY, state)
    rows = [[InlineKeyboardButton(a, callback_data=f"guard:abc:{a}") for a in ("r:123", "continue", "new", "compact")]]
    bot.voice.modes[KEY] = APP
    bot.voice.app = Phone()
    await bot._output(KEY).send_html("asleep", reply_markup=InlineKeyboardMarkup(rows))
    assert "dormida" in bot.voice.app.said[-1][0]
    await app(bot, "Compactar.")
    assert pressed == ["abc:compact"] and bot.submitted == []


async def test_app_talks_to_its_project_and_changes_it(bot):
    bot.voice.app = phone = Phone()
    bot.voice.entered(1, "alpha")
    assert phone.said == [("Estamos en alpha.", "es")]
    assert await app(bot, "Pasa los tests del proyecto") is None  # about the project, not a change
    assert bot.submitted[-1][0] == KEY and "driving" in bot.submitted[-1][1]
    assert await app(bot, "Cambia al proyecto Wall Pop") == "wallmpop"
    assert len(bot.submitted) == 1
    await app(bot, "¿Qué proyectos hay?")
    assert phone.said[-1][0] == "Los proyectos son: alpha, wallmpop."


async def test_app_answers_to_its_name_after_a_silence(bot):
    bot.voice.app = phone = Phone()
    bot.voice.entered(1, "alpha")
    await app(bot, "Silencio")
    await app(bot, "Gira a la derecha en la rotonda")
    assert bot.submitted == [] and phone.skipped == 1 and len(phone.texts) == 1
    await app(bot, "Oye Cloud, pasa los tests")
    assert len(bot.submitted) == 1
    bot.voice._heard_at -= voice.QUIET + 1
    await app(bot, "Y luego compramos el pan")
    assert len(bot.submitted) == 1 and phone.skipped == 2


async def test_the_app_connection(bot, tmp_path):
    aiohttp = pytest.importorskip("aiohttp")
    from cot.voiceapp import VoiceApp

    def server():
        return VoiceApp(bot.voice, tmp_path / "app.json", "127.0.0.1:18790", "wss://example.org")

    bot.voice.app = served = server()
    await served.start()
    assert served._runner is None  # nobody paired: it doesn't listen
    url, _, token = (await served.pair(1)).partition("|")
    assert url == "wss://example.org" and token not in (tmp_path / "app.json").read_text()
    address, auth = "http://127.0.0.1:18790/voice", {"Authorization": f"Bearer {token}"}

    async def until(ws, kind):
        while True:
            msg = json.loads((await ws.receive(timeout=5)).data)
            if msg["t"] == kind:
                return msg

    async with aiohttp.ClientSession() as http:
        with pytest.raises(aiohttp.WSServerHandshakeError):
            await http.ws_connect(address, headers={"Authorization": "Bearer nope"})
        async with http.ws_connect(address, headers=auth) as ws:
            assert (await until(ws, "projects"))["names"] == ["alpha", "wallmpop"]
            await ws.send_json({"t": "project", "name": "alpha"})
            said = await until(ws, "say")
            assert said["text"] == "Estamos en alpha."
            bot.hears = ("Pasa los tests ahora", "es")
            for _ in range(2):  # sent again after a cut: taken once
                await ws.send_bytes(b"i" * 16 + b"\0\0" * 1600)
                await until(ws, "got")
            await asyncio.sleep(0.1)
            assert len(bot.submitted) == 1
        # Not acknowledged, it comes again on the next connection, and then no more.
        async with http.ws_connect(address, headers=auth) as ws:
            again = await until(ws, "say")
            assert again == said
            await ws.send_json({"t": "ack", "n": again["n"]})
            await asyncio.sleep(0.1)
        assert not served._outbox
        await served.unpair()
        with pytest.raises(aiohttp.ClientError):
            await http.ws_connect(address, headers=auth)


async def test_output_sends_voice(bot, tmp_path):
    await TelegramOutput(bot.tg, 1, 7, tmp_path).send_voice(b"ogg")
    assert bot.tg.voices == ["ogg"]

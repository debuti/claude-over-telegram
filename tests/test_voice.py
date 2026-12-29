"""Voice: what is said aloud, spoken answers to prompts, and the hands-free app's messages."""

import asyncio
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
        self.captions, self.deleted = [], []  # of the voices, with their topic

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def send_voice(self, chat_id, voice, caption=None, message_thread_id=None, disable_notification=False):
        self.voices.append(voice.decode())
        self.captions.append((message_thread_id, caption))
        assert disable_notification == bool(caption)  # the app plays it: Telegram needn't ring too

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)

    async def edit_message_text(self, text, **kwargs):
        self.edits.append(text)

    async def edit_message_reply_markup(self, *args, **kwargs):
        pass

    async def create_forum_topic(self, chat_id, name):
        self.topics.append(name)
        return SimpleNamespace(message_thread_id=50 + len(self.topics))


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


async def app(bot, text, caption=voice.MARK, key=KEY):
    bot.hears = (text, "es")
    clip = bot.cfg.workdir / "clip.ogg"
    clip.touch()
    assert await bot.voice.on_note(key, clip, 9, caption)
    await settle()
    return clip.exists()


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
    await bot._output(KEY).send_html("asleep", reply_markup=InlineKeyboardMarkup(rows))
    await settle()
    assert "dormida" in bot.tg.voices[-1]
    await app(bot, "Compactar.")
    assert pressed == ["abc:compact"] and bot.submitted == []


async def test_the_app_talks_and_changes_project(bot):
    await app(bot, "Pasa los tests del proyecto")  # about the project, not a change
    assert bot.submitted[-1][0] == KEY and "driving" in bot.submitted[-1][1]
    assert bot.tg.sent[-1].startswith("🎙 ")  # what tells the app it was heard
    await app(bot, "¿Qué proyectos hay?")
    assert bot.tg.voices[-1] == "es: Los proyectos son: alpha, wallmpop."
    assert bot.tg.captions[-1] == (7, voice.MARK)
    await app(bot, "Cambia al proyecto Tetris")
    assert "No encuentro" in bot.tg.voices[-1]
    bot.store.put((1, 8), ConvState(cwd=str(bot.cfg.workdir / "wallmpop")))
    await app(bot, "Cambia al proyecto Wall Pop")
    assert bot.tg.voices[-1] == "es: Estamos en wallmpop." and bot.tg.captions[-1] == (8, voice.HERE)
    assert KEY not in bot.voice.modes and bot.voice.modes[(1, 8)] == APP
    assert len(bot.submitted) == 1


async def test_the_app_is_told_the_question_waiting_in_the_project_it_goes_to(bot):
    await app(bot, "Cambia al proyecto alpha", key=(1, 8))
    task = await ask(bot, "🔐 <b>Claude wants to run:</b>\n💻 Bash\n<pre>ls</pre>")
    await app(bot, "Cambia al proyecto alpha")
    assert ["Estamos en alpha" in bot.tg.voices[-2], "ejecutar: ls" in bot.tg.voices[-1]] == [True, True]
    await app(bot, "Sí", voice.UNSURE)  # it was asked: no need to call Claude by name
    assert await task == permissions.ALLOW


async def test_the_app_answers_to_its_name_after_a_silence(bot):
    assert not await app(bot, "Gira a la derecha en la rotonda", voice.UNSURE)
    assert not await app(bot, "")  # a noise
    assert bot.submitted == [] and bot.tg.sent == [] and bot.tg.voices == [] and bot.tg.deleted == [9, 9]
    assert await app(bot, "Oye Cloud, pasa los tests", voice.UNSURE)
    assert len(bot.submitted) == 1
    await app(bot, "Oye Claude")
    assert bot.tg.voices[-1] == "es: Dime."
    await app(bot, "Silencio")
    assert bot.tg.captions[-1] == (7, voice.HUSHED)
    bot.sessions[KEY] = SimpleNamespace(busy=True, waiting=False, out=bot._output(KEY))
    await app(bot, "Y luego compramos el pan", voice.QUIET)
    assert len(bot.submitted) == 1
    await app(bot, "Y luego mira el log", voice.UNSURE)  # Claude is on it: this may well be for it
    assert len(bot.submitted) == 2


async def test_output_sends_voice(bot, tmp_path):
    await TelegramOutput(bot.tg, 1, 7, tmp_path).send_voice(b"ogg")
    assert bot.tg.voices == ["ogg"]

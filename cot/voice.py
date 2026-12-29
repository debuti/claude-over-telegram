"""Talking with Claude: what is said reaches it as a message, and its answers are read aloud.

Two ways in: voice messages in a Telegram topic, answered with voice messages, and the hands-free
Android app (voiceapp.py), which talks to one project at a time and is also written down in its
topic. While a conversation goes by voice, Claude is asked to say what matters in a <spoken>
block, and prompts with buttons (permissions, alarms, a cold conversation) take a spoken answer.
Typing in the topic brings it back to text.
"""

import asyncio
import difflib
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from telegram import InlineKeyboardMarkup
from telegram.error import TelegramError

from . import permissions
from .render import esc, html_to_plain
from .speech import Speech
from .store import Key

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)

NOTE, APP = "note", "app"
SPOKEN = re.compile(r"^[ \t]*<spoken>(.*?)</spoken>[ \t]*$", re.S | re.M)
SAY_LIMIT = 600  # characters read aloud of an answer that came without its <spoken>
QUIET = 120  # seconds of silence after which the app must be called by name

# Goes after the words, so previews of waiting messages show these.
HINT = (
    "\n\n[Dictated and transcribed by a machine: expect misheard words, and ask before anything hard to undo that "
    "hangs on one. Your answer is read aloud{app}: include one <spoken>…</spoken> block, on lines of its own, with "
    "what to say in the user's language: conversational, a few sentences, no code, paths, links or Markdown. "
    "The rest is only shown as text.]"
)
HINT_APP = (
    " to someone who is probably driving and can't look at a screen (never ask them to; before long work, "
    "say in another block what you are about to do)"
)

TEXTS = {
    "es": {
        "run": "Claude quiere ejecutar: {what}. ¿Sí o no?",
        "run_long": "Claude quiere ejecutar un comando largo, que tienes en Telegram: {what}. ¿Sí o no?",
        "perm": "Claude pide permiso: {what}. ¿Sí o no?",
        "plan": "Claude tiene un plan, lo tienes en Telegram. ¿Lo apruebas?",
        "agent": "{what}. ¿Lo envío?",
        "wakeup": "Claude pide una alarma: {what}. ¿Sí o no?",
        "wake": "La conversación estaba dormida. Di continuar, compactar o nueva.",
        "limit": "El límite del plan ha terminado. Di continuar o descartar.",
        "other": "El bot pregunta algo que hay que contestar en Telegram.",
        "confirm": "Es una acción delicada. Para hacerla, di: confirmo.",
        "yes": "Permitido.", "no": "Denegado.", "ok": "De acuerdo.",
        "gone": "Eso ya no está pendiente.",
        "pending": "Sigue pendiente la pregunta anterior.",
        "project": "Estamos en {name}.", "no_project": "No encuentro ese proyecto.",
        "projects": "Los proyectos son: {names}.",
        "stopped": "Parado.", "nothing": "No había nada en marcha.",
        "working": "Sigo trabajando.", "waiting": "Estoy esperando tu respuesta.", "idle": "No estoy haciendo nada.",
        "new": "Conversación nueva.", "asleep": "Vale, me callo. Di: oye Claude, para seguir.",
        "awake": "Dime.", "failed": "No he podido entender el audio.",
    },
    "en": {
        "run": "Claude wants to run: {what}. Yes or no?",
        "run_long": "Claude wants to run a long command, shown in Telegram: {what}. Yes or no?",
        "perm": "Claude asks for permission: {what}. Yes or no?",
        "plan": "Claude has a plan, shown in Telegram. Do you approve it?",
        "agent": "{what}. Shall I send it?",
        "wakeup": "Claude asks for an alarm: {what}. Yes or no?",
        "wake": "The conversation was asleep. Say continue, compact or new.",
        "limit": "The plan limit has lifted. Say continue or drop.",
        "other": "The bot asks something you have to answer in Telegram.",
        "confirm": "This one is delicate. To do it, say: I confirm.",
        "yes": "Allowed.", "no": "Denied.", "ok": "All right.",
        "gone": "That is no longer pending.",
        "pending": "The question before is still pending.",
        "project": "We are in {name}.", "no_project": "I can't find that project.",
        "projects": "The projects are: {names}.",
        "stopped": "Stopped.", "nothing": "Nothing was running.",
        "working": "Still working.", "waiting": "I'm waiting for your answer.", "idle": "I'm not doing anything.",
        "new": "New conversation.", "asleep": "All right, I'll be quiet. Say: hey Claude, to go on.",
        "awake": "Go ahead.", "failed": "I couldn't understand the audio.",
    },
}

YES = ("si", "vale", "adelante", "claro", "ok", "okay", "permitelo", "permitir", "hazlo", "apruebo", "aprobado",
       "yes", "yeah", "sure", "allow", "go ahead", "approve", "confirmo", "i confirm")
NO = ("no", "deniega", "denegar", "denegado", "niegalo", "cancela", "cancelalo", "deny", "nope", "don t", "cancel")
CONFIRM = ("confirmo", "si confirmo", "lo confirmo", "i confirm", "yes i confirm", "confirm")
# What picks each button of the bot's own prompts, by its action.
WORDS = {
    "continue": ("continuar", "continua", "sigue", "seguir", "continue", "go on"),
    "send": ("continuar", "continua", "sigue", "seguir", "envia", "enviar", "envialo", "continue", "send"),
    "new": ("nueva", "nuevo", "una nueva", "conversacion nueva", "new", "new one"),
    "compact": ("compactar", "compacta", "compactala", "compact"),
    "drop": ("descartar", "descarta", "descartalo", "dejalo", "drop", "drop it", "leave it"),
}
# Commands whose slip can't be undone, or reaches others: a plain yes, easy to mishear, isn't enough.
DELICATE = re.compile(
    r"\brm\b|\bsudo\b|--force|\bpush\b|reset --hard|\bclean -|\bdrop\b|\bdelete\b|\btruncate\b|\bdeploy\b|\bpublish\b"
    r"|\bmkfs|\bdd\b|\|\s*(ba|z)?sh\b|\bkill|\bshutdown\b|\breboot\b|\bmerge\b|\brelease\b",
    re.I,
)

COMMANDS = [
    ("projects", re.compile(r"(que|cuales son los|lista de|lista los) proyectos( hay| tengo)?"
                            r"|(which|list) projects.*")),
    ("project", re.compile(r"(?:\S+ ){0,4}?(?:proyecto|project) (?P<name>(?:\S+ ?){1,5})")),
    ("stop", re.compile(r"(para|deten|cancela|interrumpe) (la tarea|todo|lo que estas haciendo)"
                        r"|stop (the task|everything)")),
    ("repeat", re.compile(r"repite(lo|melo)?( por favor)?|que has dicho|(repeat|say) that( again)?|repeat")),
    ("status", re.compile(r"como vas|sigues ahi|que estas haciendo|are you there|what are you doing")),
    ("new", re.compile(r"(empieza una |abre una )?(nueva conversacion|conversacion nueva)"
                       r"|(start a )?new conversation")),
    ("quiet", re.compile(r"(callate|silencio|deja de escuchar|no escuches|pausa|stop listening|be quiet|pause)"
                         r"( claude)?( por favor| please)?")),
]
# "project" alone would take over sentences about one ("mira si el proyecto compila").
GO = re.compile(r"(?:\S+ )?(cambia|cambiate|cambiar|pasa|pasate|ve|vete|vamos|abre|switch|go|open|proyecto|project)\b")
# Whisper writes Claude's name in several ways.
CALLED = re.compile(r"^(?:(?:oye|hola|eh|hey|ok|okay|hi) )?(?:claude|claud|cloud|clod|clau|clode)\b ?")


def norm(text: str) -> str:
    """Lowercase words without accents or punctuation."""
    text = unicodedata.normalize("NFD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def split_spoken(md: str) -> tuple[str, str]:
    """(what to show, what to say) of an answer."""
    said = " ".join(m.strip() for m in SPOKEN.findall(md))
    return re.sub(r"\n{3,}", "\n\n", SPOKEN.sub("", md)).strip(), speakable(said)


def speakable(md: str) -> str:
    """Markdown as it can be read aloud."""
    text = re.sub(r"```.*?(```|\Z)", " ", md, flags=re.S)
    text = re.sub(r"^\s*\|.*$", "", text, flags=re.M)  # tables
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"^\s*(#+|[-*+]|\d+[.)]|>)\s+", "", text, flags=re.M)
    text = re.sub(r"[*`~]|(?<!\w)_|_(?!\w)", "", text)
    text = "".join(c for c in text if unicodedata.category(c) not in ("So", "Cs", "Co") and c != "\ufe0f")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " ".join(line if line[-1] in ".,:;?!…" else line + "." for line in lines)


def clip(text: str, limit: int = SAY_LIMIT) -> str:
    """Its first sentences, whole ones if possible."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(p) for p in (". ", "? ", "! "))
    return cut[: end + 1] if end > limit // 3 else cut.rsplit(" ", 1)[0] + "…"


def yes_or_no(said: str) -> bool | None:
    """Only short, plain answers count: "sí, pero antes…" is a message, not a yes."""
    if len(said.split()) > 4:
        return None
    for words, value in ((NO, False), (YES, True)):
        if any(said == w or said.startswith(w + " ") for w in words):
            return value
    return None


def find_project(said: str, names: list[str]) -> str | None:
    """The project whose name sounds closest to what was heard."""
    def key(text: str) -> str:
        return norm(text.replace("_", " ")).replace(" ", "")

    by_key = {key(n): n for n in names}
    words = said.split()
    for n in range(len(words), 0, -1):  # the name may be followed by "por favor"
        close = difflib.get_close_matches(key(" ".join(words[:n])), by_key, 1, 0.72)
        if close:
            return by_key[close[0]]
    return None


@dataclass
class Ask:
    """A message with buttons that a spoken answer can press."""

    msg_id: int
    html: str
    kind: str  # perm | agent | wakeup | guard
    actions: dict[str, str]  # action -> callback data
    markup: InlineKeyboardMarkup
    confirm: bool = False  # a yes was heard; it waits for the "confirmo"

    @property
    def delicate(self) -> bool:
        if self.kind != "perm":
            return False
        text = html_to_plain(self.html)
        return bool(DELICATE.search(text)) or len(self._command()) > 120

    def _command(self) -> str:
        found = re.search(r"<pre>(.*?)</pre>", self.html, re.S)
        return html_to_plain(found[1]).strip() if found else ""

    def question(self, t: dict[str, str]) -> str:
        if self.kind == "guard":
            key = "wake" if "new" in self.actions else "limit" if "drop" in self.actions else "other"
            return t[key]
        command = self._command()
        if self.kind == "wakeup":
            return t["wakeup"].format(what=clip(command, 200))
        plain = " ".join(html_to_plain(self.html).split())
        if self.kind == "agent":
            return t["agent"].format(what=clip(speakable(plain), 400))
        if "📋" in self.html:
            return t["plan"]
        if "💻 Bash" in self.html:
            about = re.search(r"<i>(.*?)</i>", self.html, re.S)
            what = html_to_plain(about[1]).strip() if about else ""
            if len(command) <= 80:  # the command is the truth; its description, only Claude's word
                return t["run"].format(what=f"{what}: {command}" if what else command)
            return t["run_long"].format(what=what or clip(command, 80))
        return t["perm"].format(what=clip(speakable(plain), 200))


class Tap:
    """Stands for Telegram's callback query, for a button pressed by voice."""

    def __init__(self, bot, key: Key, ask: Ask, data: str):
        self._bot, self._key, self._ask, self.data = bot, key, ask, data
        self.message = SimpleNamespace(reply_markup=ask.markup, text_html=ask.html)

    async def answer(self, text: str | None = None) -> None:
        pass

    async def edit_message_reply_markup(self, reply_markup=None) -> None:
        await self._bot.edit_message_reply_markup(self._key[0], self._ask.msg_id, reply_markup=reply_markup)

    async def edit_message_text(self, text: str, **kwargs) -> None:
        await self._bot.edit_message_text(text, chat_id=self._key[0], message_id=self._ask.msg_id, **kwargs)


class Listener:
    """What one conversation's TelegramOutput tells the voice side."""

    def __init__(self, voice: "Voice", key: Key):
        self._voice, self._key = voice, key

    async def text(self, md: str) -> str:
        return self._voice.answered(self._key, md)

    def notice(self, text: str) -> None:
        self._voice.noticed(self._key, text)

    def buttons(self, msg_id: int, html: str, markup: InlineKeyboardMarkup) -> None:
        self._voice.asked(self._key, msg_id, html, markup)

    def end_turn(self) -> None:
        self._voice.turn_ended(self._key)


class Voice:
    def __init__(self, bot: "Bot", folder: Path, model: str):
        self.bot = bot
        self.speech = Speech(folder, model)
        self.app = None  # voiceapp.VoiceApp, when it is set up
        self.modes: dict[Key, str] = {}  # conversations going by voice now
        self._ever: set[Key] = set()  # those that did: a late <spoken> is still not for showing
        self.langs: dict[Key, str] = {}
        self.asks: dict[Key, Ask] = {}
        self._unsaid: dict[Key, str] = {}  # the turn's last answer, while nothing of it was spoken
        self._last: dict[Key, str] = {}  # the last thing said, to repeat it
        self._speaking: dict[Key, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._quiet = False  # the app waits to be called by name
        self._heard_at = 0.0

    def listener(self, key: Key) -> Listener:
        return Listener(self, key)

    def _t(self, key: Key) -> dict[str, str]:
        return TEXTS.get(self.langs.get(key, "es"), TEXTS["en"])

    def _say(self, key: Key, what: str, **kwargs) -> None:
        self.say(key, self._t(key)[what].format(**kwargs))

    # --- from Claude and the bot to the user ------------------------------------

    def answered(self, key: Key, md: str) -> str:
        """Takes what is to be said out of an answer; returns what is to be shown."""
        if key not in self._ever:
            return md
        shown, spoken = split_spoken(md)
        if key in self.modes:
            if spoken:
                self._unsaid.pop(key, None)
                self.say(key, spoken)
            else:
                self._unsaid[key] = md
        return shown or spoken  # an answer that is all spoken shows too

    def turn_ended(self, key: Key) -> None:
        """An answer that forgot its <spoken> is read from the start."""
        if (md := self._unsaid.pop(key, "")) and key in self.modes and (text := clip(speakable(md))):
            self.say(key, text)

    def noticed(self, key: Key, text: str) -> None:
        # The bot's own lines (errors, limits) are in English. Only the app needs them said: a
        # Telegram user has the chat in front.
        if self.modes.get(key) == APP and (text := clip(speakable(text), 200)):
            self.say(key, text, "en")

    def asked(self, key: Key, msg_id: int, html: str, markup: InlineKeyboardMarkup) -> None:
        actions, kind = {}, ""
        for button in (b for row in markup.inline_keyboard for b in row):
            kind, _, rest = str(button.callback_data or "").partition(":")
            if kind not in ("perm", "agent", "wakeup", "guard"):
                return
            actions[rest.partition(":")[2]] = button.callback_data
        if not actions or set(actions) == {"cancel"}:
            return
        self.asks[key] = ask = Ask(msg_id, html, kind, actions, markup)
        if key in self.modes:
            self.say(key, ask.question(self._t(key)))

    def say(self, key: Key, text: str, lang: str | None = None) -> None:
        lang = lang or self.langs.get(key, "es")
        self._last[key] = text
        if self.modes.get(key) == APP and self.app:
            self._heard_at = time.monotonic()
            self.app.say(text, lang)
            return
        task = asyncio.create_task(self._send_note(key, text, lang))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _send_note(self, key: Key, text: str, lang: str) -> None:
        async with self._speaking.setdefault(key, asyncio.Lock()):  # in order
            try:
                audio = await self.speech.speak(text, lang)
                await self.bot._output(key).send_voice(audio)
            except Exception:
                log.exception("could not answer with a voice message")

    # --- from the user ------------------------------------------------------------

    def typed(self, key: Key) -> None:
        """Back to text."""
        self.modes.pop(key, None)
        self._unsaid.pop(key, None)

    def vocabulary(self) -> str:
        """Leads Whisper to the words it would otherwise mishear."""
        names = ", ".join(self.bot._subdirs()[:40])
        return f"Oye Claude, haz commit y push, mira el deploy, los tests, el bug, la rama main. Proyectos: {names}."

    async def on_note(self, key: Key, path: Path, msg_id: int) -> bool:
        """A voice message in the topic; False if it could not be understood."""
        try:
            text, lang = await self.speech.transcribe(path, self.vocabulary())
        except Exception:
            log.exception("transcription failed")
            return False
        if not text:
            return False
        await self.bot._output(key).send_html(f"🎙 <i>{esc(text)}</i>", silent=True)
        await self.heard(key, text, lang, [msg_id], NOTE)
        return True

    async def heard(self, key: Key, text: str, lang: str, ids: list[int], mode: str) -> None:
        self.modes[key] = mode
        self._ever.add(key)
        if len(text.split()) > 2 or key not in self.langs:  # too little to tell the language by
            self.langs[key] = lang
        rest = await self._reply(key, text)
        if rest is None:
            return
        hint = HINT.format(app=HINT_APP if mode == APP else "")
        await self.bot._submit(key, rest + hint, ids)

    async def _reply(self, key: Key, text: str) -> str | None:
        """Presses the button a pending question asks for. Returns what is left for Claude, if any."""
        ask = self.asks.get(key)
        if not ask:
            return text
        if not self._live(key, ask):
            del self.asks[key]
            return text
        said, t = norm(text), self._t(key)
        answer = yes_or_no(said)
        if ask.kind == "guard":
            action = next((a for a in ask.actions if said in WORDS.get(a, ())), None)
            if action is None and answer and "send" in ask.actions:
                action = "send"
            if action is None:
                if "new" in ask.actions or "drop" in ask.actions:
                    self.say(key, f"{t['pending']} {ask.question(t)}")
                return text  # it waits with the others
            await self._press(key, ask, action)
            self.say(key, t["ok"])
            return None
        if ask.confirm:
            if said in CONFIRM:
                await self._press(key, ask, permissions.ALLOW)
                self.say(key, t["yes"])
                return None
            ask.confirm = False
            if answer:
                ask.confirm = True
                self.say(key, t["confirm"])
                return None
        if answer is None and said.startswith("no "):  # "no, mejor en otra rama": a no, and why
            await self._press(key, ask, permissions.DENY)
            return text
        if answer is None:
            self.say(key, f"{t['pending']} {ask.question(t)}")
            return text
        if answer and ask.delicate:
            ask.confirm = True
            self.say(key, t["confirm"])
            return None
        await self._press(key, ask, permissions.ALLOW if answer else permissions.DENY)
        self.say(key, t["yes" if answer else "no"])
        return None

    def _live(self, key: Key, ask: Ask) -> bool:
        item = next(iter(ask.actions.values())).split(":")[1]
        state = self.bot._state(key)
        if ask.kind == "perm":
            return item in permissions.PENDING
        if ask.kind == "agent":
            return any(i["id"] == item for i in state.agent_sends)
        if ask.kind == "wakeup":
            return any(i["id"] == item and not i.get("at") for i in state.wakeups)
        return bool(state.prompt and state.prompt["nonce"] == item)

    async def _press(self, key: Key, ask: Ask, action: str) -> None:
        self.asks.pop(key, None)
        data = ask.actions[action]
        kind, _, rest = data.partition(":")
        tap = Tap(self.bot.app.bot, key, ask, data)
        if kind == "perm":
            req_id, _, choice = rest.partition(":")
            if not await permissions.resolve(self.bot._output(key), req_id, choice):
                self._say(key, "gone")
        elif kind == "agent":
            await self.bot._on_agent_send(key, tap, rest)
        elif kind == "wakeup":
            await self.bot._on_wakeup(key, tap, rest)
        else:
            await self.bot._on_guard(key, tap, rest)

    # --- the app --------------------------------------------------------------------

    def topic(self, chat_id: int, name: str) -> Key | None:
        """The topic that speaks for a project in the chat: its latest active."""
        found = [
            (state.last_active, key) for key, state in self.bot.store.items()
            if key[0] == chat_id and key[1]
            and Path(state.cwd).name == name and self.bot._valid_cwd(key, Path(state.cwd))
        ]
        return max(found, key=lambda f: f[0])[1] if found else None

    async def open_topic(self, chat_id: int, name: str) -> Key:
        if key := self.topic(chat_id, name):
            return key
        created = await self.bot.app.bot.create_forum_topic(chat_id, name)
        key = (chat_id, created.message_thread_id)
        self.bot._set_title(key, name)
        await self.bot._set_cwd(key, name)
        return key

    async def on_app(self, chat_id: int, project: str, path: Path) -> str | None:
        """Something said to the app. Returns the project to go to, when that is what it asks for."""
        key = self.topic(chat_id, project) if project else None
        try:
            text, lang = await self.speech.transcribe(path, self.vocabulary())
        except Exception:
            log.exception("transcription failed")
            self.app.say(TEXTS["es"]["failed"], "es")
            return None
        said = norm(text)
        if not said:
            return None
        t = TEXTS.get(lang if len(said.split()) > 2 else self.langs.get(key, lang), TEXTS["en"])
        # Passengers and the radio also talk: after a silence it answers only to its name.
        called = CALLED.match(said)
        busy = key is not None and ((s := self.bot.sessions.get(key)) and s.busy or key in self.asks)
        asleep = self._quiet or (time.monotonic() - self._heard_at > QUIET and not busy)
        if asleep and not called:
            log.info("the app heard something not meant for it")
            self.app.ignored()
            return None
        self._quiet, self._heard_at = False, time.monotonic()
        self.app.heard(text)
        if called and called.end() >= len(said):
            self.app.say(t["awake"], lang)
            return None
        command = said[called.end():] if called else said
        for name, pattern in COMMANDS:
            found = pattern.fullmatch(command)
            if not found or (name == "project" and not GO.match(command)):
                continue
            if name == "project":
                target = find_project(found["name"], self.bot._subdirs())
                if not target:
                    self.app.say(t["no_project"], lang)
                return target
            await self._command(name, key, t, lang)
            return None
        if key is None:
            if not project:
                self.app.say(t["no_project"], lang)
                return None
            key = await self.open_topic(chat_id, project)
        msg_id = await self.bot._output(key).send_html(f"🎙 <b>{esc(text)}</b>", silent=True)
        await self.heard(key, text, lang, [msg_id] if msg_id else [], APP)
        return None

    async def _command(self, name: str, key: Key | None, t: dict[str, str], lang: str) -> None:
        sess = self.bot.sessions.get(key) if key else None
        if name == "projects":
            answer = t["projects"].format(names=", ".join(self.bot._subdirs()))
        elif name == "quiet":
            answer, self._quiet = t["asleep"], True
        elif name == "repeat":
            answer = self._last.get(key) or t["idle"]
        elif name == "stop":
            answer = t["stopped" if key and await self.bot._stop(key) else "nothing"]
        elif name == "new":
            if key:
                await self.bot._new(key)
            answer = t["new"]
        else:
            answer = t["waiting" if sess and sess.waiting else "working" if sess and sess.busy else "idle"]
        self.app.say(answer, lang)

    def entered(self, chat_id: int, project: str) -> None:
        """The app is now in this project: it says so, and the question waiting there, if any."""
        self._heard_at = time.monotonic()
        key = self.topic(chat_id, project)
        t = TEXTS.get(self.langs.get(key, "es"), TEXTS["en"])
        self.app.say(t["project"].format(name=project), self.langs.get(key, "es"))
        if key is None:
            return
        self.modes[key] = APP
        self._ever.add(key)
        if (ask := self.asks.get(key)) and self._live(key, ask):
            self.say(key, ask.question(t))

    def left(self, chat_id: int, project: str) -> None:
        """The app went to another project, or was turned off."""
        if (key := self.topic(chat_id, project)) and self.modes.get(key) == APP:
            self.typed(key)

    def state(self, chat_id: int, project: str) -> str:
        key = self.topic(chat_id, project) if project else None
        sess = self.bot.sessions.get(key) if key else None
        if key in self.asks and self._live(key, self.asks[key]) or (sess and sess.waiting):
            return "waiting"
        return "working" if sess and sess.busy else "quiet" if self._quiet else "idle"

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        self.speech.close()
        if self.app:
            try:
                await self.app.stop()
            except (OSError, TelegramError):
                log.exception("stopping the app's server failed")

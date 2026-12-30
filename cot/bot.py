"""Telegram side: authorization, commands and routing messages to sessions."""

import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from . import (
    __version__,
    container,
    costguard,
    history,
    login,
    outages,
    permissions,
    server,
    speech,
    tg_tools,
    titles,
    triage,
    uploads,
    usage,
    usagehist,
    usagelog,
    voice,
)
from .config import REPO_DIR, Config
from .output import TelegramOutput
from .render import esc
from .session import Session, transcript_context, transcript_cost
from .store import ConvState, Key, Store

log = logging.getLogger(__name__)

MODES = {
    "default": "ask before edits and commands",
    "acceptEdits": "edit files freely, ask for commands",
    "plan": "read and plan only, no changes",
    "auto": "a classifier approves or denies each call",
    "bypassPermissions": "never ask (Bash is not confined!)",
}

TOOL_LEVELS = {
    "hidden": "🔇 only Claude's replies",
    "calls": "🔧 tool calls (and errors)",
    "full": "🔍 tool calls and their output",
}

COMMANDS = [
    ("menu", "settings and commands with buttons"),
    ("help", "list commands"),
    ("new", "start a fresh conversation"),
    ("sleep", "let this conversation sleep: no cache warnings or keep-alives"),
    ("wake", "ring its alarm now, with the messages waiting for it"),
    ("alarm", "set an alarm that tells Claude something later, once or again and again"),
    ("alarms", "the alarms set here, to cancel them"),
    ("list", "recent conversations in this folder"),
    ("older", "older conversations in this folder"),
    ("resume", "go back to a past conversation"),
    ("stop", "interrupt Claude and drop queued messages"),
    ("cwd", "directory this conversation works in"),
    ("image", "the container image this folder runs in (basic or Android)"),
    ("tools", "how much tool activity to show"),
    ("mode", "permission mode"),
    ("model", "switch model"),
    ("catchup", "go on by itself when a plan limit lifts"),
    ("advanced", "effort, thinking, fallback model, advisor, limits, blocked tools"),
    ("status", "what's going on"),
    ("tldr", "what this project is and what each part does"),
    ("cost", "estimated cost of this conversation"),
    ("usage", "plan usage limits (5-hour and weekly)"),
    ("usagechart", "weekly limits week by week, as a chart (/usagechart session: the 5-hour one)"),
    ("voice", "talk instead of typing: voice messages and the hands-free app"),
    ("login", "renew Claude's login from here"),
    ("server", "load of the machine the bot runs on"),
    ("restart", "restart the bot (takes up a git pull); /restart idle: once no Claude is working or talked to"),
]

# Marks General's name: the conversation of the whole workdir, not of one project.
HOME = "🏠"

# Which image each folder's containers run (see container.IMAGES), in the state dir.
IMAGES_FILE = "images.json"
IMAGE_LABELS = {"basic": "🧱 Basic", "android": "🤖 Android (SDK, emulator, KVM)"}

# /tldr: the summary Claude keeps at the root of each project, and how much of it fits a message.
TLDR_FILE = "TLDR.md"
TLDR_MAX = 3500

# What the CLI keeps between its auto-compact window and the size it compacts at: room for
# the summary (min(max output, 20k)) plus 13k; checked with get_context_usage on 0.2.168.
COMPACT_BUFFER = 33_000

# A plan limit that doesn't say when it resets: seconds until the bot looks again.
LIMIT_RETRY = 5 * 60

# How a message from another conversation's agent reaches Claude; never as a bare text, which could be a /command.
AGENT_MESSAGE = (
    "[From the agent of the project {sender}, through the Telegram bot. The user let it through but didn't "
    "write it. To answer: send_to_agents to {sender}.]\n\n{text}"
)
AGENT_SEND_OUTCOME = "[From the Telegram bot, about your message to other agents: {outcome}. It said:]\n\n{text}"
AGENT_TEXT_LIMIT = 3000  # with the prompt around it, what fits in a Telegram message once escaped
# What an alarm Claude asked for (set_alarm) brings it when it rings.
WAKEUP_MESSAGE = "[From the Telegram bot: the alarm you asked for {when} ago rang. You set it to: {reason}]"
# The same alarm, rung early by the user with /wake.
WAKEUP_FORCED = (
    "[From the Telegram bot: the user woke you {when} after you asked for an alarm, before it rang. "
    "You set it to: {reason}]"
)
# A recurring alarm ringing: the n-th time, and whether more will come.
WAKEUP_RECURRING = (
    "[From the Telegram bot: your recurring alarm (every {every}) rang, {n} time(s) so far{more}. "
    "You set it to: {reason}]"
)
# Keep-alives for an alarm keep the cache this long past it: the alarm loop looks every 15 s.
WAKEUP_SLACK = 2 * 60
USAGE_FRESH = 30  # seconds a plan-usage reading still does for /usage
WAKEUPS_MAX = 30  # asked for by Claude or set at once, per conversation
USER_ALARMS_MAX = 10  # set with /alarm, per conversation
# An alarm the user set with /alarm, ringing.
USER_ALARM = "[From the Telegram bot: an alarm the user set with /alarm rang{repeat}. They wrote:]\n\n{reason}"
ALARM_USAGE = (
    "/alarm <when> [every <interval> | daily] <what to tell Claude>\n"
    "when: minutes (90), 45m, 2h, 1d, 1h30m, or a time (09:00, the next one)\n"
    "e.g. /alarm 09:00 daily summarise yesterday's errors in app.log"
)
RESERVE_NAMES = {"session": "5-hour", "weekly_all": "weekly"}
RESTART_FILE = "restarted"  # in the state dir: the topic a /restart came from, told when the bot is back
# In the state dir: restart as soon as no Claude is working (/restart idle; or touched by hand, to deploy).
RESTART_IDLE_FILE = "restart-when-idle"
# ...and only once no conversation has been used for this long, or it cuts a chat between two turns.
RESTART_QUIET = 10 * 60
SUGGESTED_FILE = "suggested_models.json"  # model changes already suggested, so each is suggested once
UPGRADE_FILE = "upgrade_models.json"  # {"old model": "new model"}: changes to make at the next start
VERSION_NOTICE_TRIES = 3  # conversations to try the "new version" notice in

# What goes to Claude, ahead of any waiting messages, to carry on with a turn a lost login cut short.
REFUSED_CONTINUE_PROMPT = (
    "[From the Telegram bot: an error reaching Anthropic's servers cut your last turn short. "
    "Carry on with what you were doing.]"
)
# Waits before trying again after an "authentication failed" with a login that looks fine; then it's /login.
REFUSED_RETRIES = (120, 300, 600, 900, 1800, 1800)  # about 1h30 in all: an outage of the login servers
LOGIN_CONTINUE_PROMPT = (
    "[From the Telegram bot: your login expired in the middle of your last turn and has now been renewed. "
    "Carry on with what you were doing.]"
)

# Texts of the latest messages, to tell an edit that changed nothing.
KEEP_TEXTS = 500

# What goes to Claude, ahead of any waiting messages, to carry on with a turn a limit cut short.
CONTINUE_PROMPT = (
    "[From the Telegram bot: a plan limit cut your last turn short and has now lifted. "
    "Carry on with what you were doing.]"
)

# /catchup's choices, as stored in ConvState.catchup.
CATCHUP = {
    "": "ask before going on",
    "send": "go on by itself",
    "compact": "compact, then go on by itself",
}
CATCHUP_BUTTONS = {"send": "⏰ Go on by itself", "compact": "🗜 Compact, then go on", "": "❓ Ask me"}
CATCHUP_ARGS = {"auto": "send", "compact": "compact", "ask": ""}

# /menu's buttons that run a command, as (label, command); the settings come before them.
MENU_COMMANDS = {
    "status": "status",
    "cost": "cost",
    "usage": "usage",
    "new": "new",
    "sleep": "sleep",
    "list": "resume",
    "server": "server",
    "stop": "stop",
    "help": "help",
    "tldr": "tldr",
}
MENU_ACTIONS = [
    [("📊 Status", "status"), ("💰 Cost", "cost"), ("📈 Usage", "usage")],
    [("📝 TLDR", "tldr"), ("🆕 New", "new"), ("📜 Past", "list"), ("😴 Sleep", "sleep")],
    [("🖥 Server", "server"), ("❔ Help", "help"), ("🛑 Stop", "stop"), ("✖️ Close", "close")],
]

MODELS = {
    "claude-fable-5-2": "Fable 5.2",
    "claude-fable-5-1": "Fable 5.1",
    "claude-opus-5-6": "Opus 5.6",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-6": "Sonnet 5.6",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
}

# /advanced: each setting's icon, name and choices (value, label); "-" is Claude Code's default.
# "block" toggles each tool in or out of the list.
ADVANCED = {
    "effort": (
        "🎚",
        "Effort",
        [("-", "Default"), ("low", "Low"), ("medium", "Medium"), ("high", "High"), ("xhigh", "Extra high"),
         ("max", "Max")],
    ),
    "thinking": ("💭", "Thinking", [("-", "Default"), ("adaptive", "Adaptive"), ("off", "Off")]),
    "fallback": ("🪂", "Fallback model", [("-", "None"), *MODELS.items()]),
    # On /menu's main page, next to the model, not on the advanced one.
    "advisor": ("🧑‍🏫", "Advisor", [("-", "None"), *MODELS.items()]),
    "turns": ("🔁", "Max turns per message", [("-", "No limit"), *((n, n) for n in ("10", "25", "50", "100"))]),
    "budget": (
        "💵",
        "Budget per Claude process",
        [("-", "No limit"), *((v, f"${v}") for v in ("0.5", "1", "2", "5", "10"))],
    ),
    "block": ("🚫", "Blocked tools", [("-", "None"), *((t, t) for t in ("WebSearch", "WebFetch", "Bash", "Agent"))]),
}


def _span(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    return " ".join(part for part in (f"{hours} h" * bool(hours), f"{mins} min" * bool(mins)) if part)


def _clock(at: float) -> str:
    """The time, and the day too unless it's today, with its month once the day alone could be another's."""
    then = time.localtime(at)
    if then[:3] == time.localtime()[:3]:
        return time.strftime("%H:%M", then)
    return time.strftime("%a %d %b %H:%M" if at - time.time() > 27 * 86400 else "%a %d %H:%M", then)


def _duration(text: str) -> int | None:
    """Minutes in "90", "45m", "2h", "1d" or "1h30m"; None if it isn't one."""
    if text.isdigit():
        return int(text)
    m = re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m(?:in)?)?", text.lower())
    if not m or not any(m.groups()):
        return None
    days, hours, mins = (int(g or 0) for g in m.groups())
    return days * 1440 + hours * 60 + mins


def _parse_alarm(args: list[str], now: float) -> tuple[float, int | None, str]:
    """/alarm's arguments: when it first rings (epoch seconds), how often after (minutes) and the text."""
    if not args:
        raise ValueError(ALARM_USAGE)
    first, rest = args[0], args[1:]
    if m := re.fullmatch(r"(\d{1,2})[:.h](\d{2})", first):
        hour, minute = int(m[1]), int(m[2])
        if hour > 23 or minute > 59:
            raise ValueError(f"No such time: {first}")
        t = time.localtime(now)
        at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1))
        if at <= now:
            at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, hour, minute, 0, 0, 0, -1))
    elif (minutes := _duration(first)) and minutes <= tg_tools.ALARM_MAX_MINUTES:
        at = now + minutes * 60
    else:
        days = tg_tools.ALARM_MAX_MINUTES // 1440
        raise ValueError(f"When? {first} isn't a time or a duration up to {days} days.\n\n{ALARM_USAGE}")
    every = None
    if rest and rest[0].lower() == "daily":
        every, rest = 1440, rest[1:]
    elif len(rest) >= 2 and rest[0].lower() == "every":
        every, rest = _duration(rest[1]), rest[2:]
        if not every or not tg_tools.ALARM_EVERY_MIN <= every <= tg_tools.ALARM_EVERY_MAX:
            days = tg_tools.ALARM_EVERY_MAX // 1440
            raise ValueError(f"every: from {tg_tools.ALARM_EVERY_MIN} min to {days} days, e.g. every 2h")
    reason = " ".join(rest).strip()
    if not reason:
        raise ValueError(f"What should Claude do then?\n\n{ALARM_USAGE}")
    return at, every, reason


def _repeats(item: dict) -> str:
    """How a recurring alarm repeats ("every 1 h, 3 times"), or "" for one that rings once."""
    if not item.get("every"):
        return ""
    times = item.get("times")
    return f"every {_span(item['every'])}" + (f", {times} times" if times else "")


def _inside(path: str, root: Path) -> bool:
    try:
        return Path(path).resolve().is_relative_to(root)
    except OSError:
        return False


def model_version(model: str) -> tuple[str, tuple[int, ...]] | None:
    """The family and version of a model id: "claude-opus-5-6" is ("opus", (5, 6)); None for an alias."""
    m = re.fullmatch(r"claude-([a-z]+)((?:-\d{1,2})+)(?:-\d{8})?", model.removesuffix("[1m]"))
    return (m[1], tuple(map(int, m[2][1:].split("-")))) if m else None


def newer_model(model: str) -> str | None:
    """The newest model of the same family, if it is newer than this one."""
    known = model_version(model)
    if not known:
        return None
    newest = max((m for m in MODELS if model_version(m)[0] == known[0]), key=model_version, default=None)
    if not newest or model_version(newest) <= known:
        return None
    return newest + "[1m]" * model.endswith("[1m]")


def newer_version(repo: Path) -> str | None:
    """The checkout's version if it isn't the one running and it is all committed: not half-way through a change."""
    try:
        found = re.search(r'__version__ = "(.+)"', (repo / "cot" / "__init__.py").read_text())
        if not found or found[1] == __version__:
            return None
        status = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return found[1] if status.returncode == 0 and not status.stdout.strip() else None


class Bot:
    voice: "voice.Voice | None" = None  # None: the speech packages aren't installed

    def __init__(self, cfg: Config, cli_path: str | None, cli_env: dict[str, str], images: dict[str, str]):
        self.cfg = cfg
        self.cli_path = cli_path
        self.cli_env = cli_env
        self.images = images  # kind -> docker image
        # Each folder's image kind, picked when a topic first works there (/image changes it).
        self.folder_images_path = cfg.state_dir / IMAGES_FILE
        try:
            self.folder_images: dict[str, str] = json.loads(self.folder_images_path.read_text())
        except (OSError, ValueError):
            self.folder_images = {}
        self.store = Store(cfg.state_dir / "sessions.json")
        usage.history = cfg.state_dir / "usage_history.jsonl"
        self.sessions: dict[Key, Session] = {}
        self.typing: dict[Key, asyncio.Task] = {}
        self.seen: dict[Key, list[int]] = {}  # messages wearing 👀, until Claude stops working
        self.albums: dict[str, uploads.AlbumCollector] = {}
        # Messages sent to a topic before it has a folder; delivered once one is picked.
        self.no_folder: dict[Key, list[tuple[str, list[int]]]] = {}
        self.texts: dict[tuple[int, int], str] = {}
        self.login: login.Login | None = None
        self.ttl = costguard.cache_ttl(cfg)
        self._restarting = False
        self._started = time.time()  # a /restart sent before it is one already done
        # The cache alarm last sent per conversation: {"at": last_api_at it counts from, "step", "msg_id"}.
        self.alarms: dict[Key, dict] = {}
        self._alarm_task: asyncio.Task | None = None
        # The plan usage the alarms last fetched: (time, data or None if unavailable).
        self._plan: tuple[float, dict | None] = (0.0, None)
        self._usage_later: dict[Key, asyncio.Task] = {}
        self._plan_lock = asyncio.Lock()  # messages arriving during a fetch keep their order
        self._rates = dict(costguard.PLAN_RATES)  # % of each window per equivalent token
        # The reserve _blocked last saw (None: none due), and the reset whose reserve the user spent.
        self._reserve: costguard.Reserve | None = None
        self._reserve_skip = 0.0
        self._sleeping: set[asyncio.Task] = set()  # Claude processes being ended for an alarm
        self._titles_pause = 0.0  # no renames before this: Telegram asked to slow down
        self.outages = outages.Outages(cfg.state_dir / "outages.json")
        self._outage_task: asyncio.Task | None = None
        self._outage_tried = 0.0
        self.usage_log = usagelog.UsageLog(cfg.state_dir / "usage.jsonl", cfg.cli_path or container.bundled_cli())
        if speech.available():
            self.voice = voice.Voice(self, cfg.state_dir / "voice", cfg.voice_model)
        self.app = (
            Application.builder()
            .token(cfg.telegram_token)
            .concurrent_updates(True)
            # The 5 s defaults time out when the machine is overloaded.
            .request(
                outages.WatchedRequest(
                    self.outages, self._outage_over, connection_pool_size=256,
                    connect_timeout=20, read_timeout=30, write_timeout=30, media_write_timeout=120,
                )
            )
            .get_updates_request(outages.WatchedRequest(self.outages, self._outage_over, connect_timeout=20))
            .post_init(self._post_init)
            .post_shutdown(self._shutdown)
            .build()
        )
        allowed = filters.User(user_id=cfg.allowed_user_ids)
        self.app.add_handler(CommandHandler(["start", "help"], self._cmd_help, filters=allowed))
        self.app.add_handler(CommandHandler("cwd", self._cmd_cwd, filters=allowed))
        self.app.add_handler(
            MessageHandler(allowed & filters.StatusUpdate.FORUM_TOPIC_CREATED, self._on_topic_created)
        )
        self.app.add_handler(
            MessageHandler(allowed & filters.StatusUpdate.FORUM_TOPIC_EDITED, self._on_topic_edited)
        )
        self.app.add_handler(CommandHandler("new", self._cmd_new, filters=allowed))
        self.app.add_handler(CommandHandler("image", self._cmd_image, filters=allowed))
        self.app.add_handler(CommandHandler("sleep", self._cmd_sleep, filters=allowed))
        self.app.add_handler(CommandHandler("wake", self._cmd_wake, filters=allowed))
        self.app.add_handler(CommandHandler("alarms", self._cmd_alarms, filters=allowed))
        self.app.add_handler(CommandHandler("alarm", self._cmd_alarm, filters=allowed))
        self.app.add_handler(CommandHandler("restart", self._cmd_restart, filters=allowed))
        self.app.add_handler(CommandHandler(["list", "older", "resume"], self._cmd_resume, filters=allowed))
        self.app.add_handler(CommandHandler("menu", self._cmd_menu, filters=allowed))
        self.app.add_handler(CommandHandler("tools", self._cmd_tools, filters=allowed))
        self.app.add_handler(CommandHandler("mode", self._cmd_mode, filters=allowed))
        self.app.add_handler(CommandHandler("stop", self._cmd_stop, filters=allowed))
        self.app.add_handler(CommandHandler("model", self._cmd_model, filters=allowed))
        self.app.add_handler(CommandHandler("catchup", self._cmd_catchup, filters=allowed))
        self.app.add_handler(CommandHandler("advanced", self._cmd_advanced, filters=allowed))
        self.app.add_handler(CommandHandler("status", self._cmd_status, filters=allowed))
        self.app.add_handler(CommandHandler("cost", self._cmd_cost, filters=allowed))
        self.app.add_handler(CommandHandler("tldr", self._cmd_tldr, filters=allowed))
        self.app.add_handler(CommandHandler("usage", self._cmd_usage, filters=allowed))
        self.app.add_handler(CommandHandler("usagechart", self._cmd_usagechart, filters=allowed))
        self.app.add_handler(CommandHandler("voice", self._cmd_voice, filters=allowed))
        self.app.add_handler(CommandHandler("login", self._cmd_login, filters=allowed))
        self.app.add_handler(CommandHandler("server", self._cmd_server, filters=allowed))
        self.app.add_handler(CallbackQueryHandler(self._on_button))
        # Unknown /commands fall through to here and reach Claude (e.g. /compact).
        self.app.add_handler(MessageHandler(allowed & filters.TEXT, self._on_text))
        media = filters.PHOTO | filters.Document.ALL | filters.VIDEO | filters.AUDIO | filters.VOICE
        self.app.add_handler(MessageHandler(allowed & media, self._on_file))
        self.app.add_handler(MessageHandler(~allowed, self._on_stranger))
        self.app.add_error_handler(self._on_error)

    async def _on_error(self, update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        # Telegram not answering is common and the outage watcher reports it: one line, no traceback.
        if isinstance(ctx.error, NetworkError):
            log.warning("Telegram request failed: %s", outages.kind_of(ctx.error))
        else:
            log.error("Unhandled error in an update", exc_info=ctx.error)

    def _outage_over(self) -> None:
        """Telegram answered: tells the user about the outage just over, if there was one to tell."""
        if self._outage_task or not self.outages.report() or time.time() - self._outage_tried < 60:
            return
        self._outage_tried = time.time()
        self._outage_task = asyncio.create_task(self._report_outage())

    async def _report_outage(self) -> None:
        try:
            text = self.outages.report()
            for key in self._bot_topics():
                if await self._output(key).send_html(esc(text)):
                    self.outages.reported()
                    break
        except Exception:
            log.exception("could not report Telegram's outage")
        finally:
            self._outage_task = None

    def run(self) -> None:
        # Retry forever: the bot runs unattended and must survive network blips at startup.
        self.app.run_polling(allowed_updates=Update.ALL_TYPES, bootstrap_retries=-1)
        if self._restarting:
            os.execv(sys.executable, sys.orig_argv)

    @staticmethod
    def _key(update: Update) -> Key:
        msg, chat = update.effective_message, update.effective_chat
        # In groups, message_thread_id also marks reply threads; only forum topics count.
        # Private chats only carry it when the bot has topics (threaded mode) on.
        in_topic = msg and msg.message_thread_id and (msg.is_topic_message or chat.type == chat.PRIVATE)
        return (chat.id, msg.message_thread_id if in_topic else None)

    def _valid_cwd(self, key: Key, path: Path) -> bool:
        """Topics work in a first-level folder of the workdir; the plain chat works in the workdir."""
        if key[1] is None:
            return path == self.cfg.workdir
        return path.is_dir() and path.parent == self.cfg.workdir and not path.name.startswith(".")

    def _assigned(self, key: Key) -> bool:
        if key[1] is None or key in self.sessions:
            return True
        state = self.store.get(key)
        return state is not None and self._valid_cwd(key, Path(state.cwd))

    def _state(self, key: Key) -> ConvState:
        """Stored state for this chat, or a fresh one if its directory is no longer valid."""
        sess = self.sessions.get(key)
        if sess:
            return sess.state
        state = self.store.get(key)
        if state is None or not self._valid_cwd(key, Path(state.cwd)):
            state = ConvState(cwd=str(self.cfg.workdir), title=state and state.title)
        return state

    async def _ready(self, key: Key) -> bool:
        """False (after showing the folder picker) while a topic has no folder yet."""
        if self._assigned(key):
            return True
        await self._folder_picker(key, "This topic has no folder yet. Pick one:")
        return False

    def _output(self, key: Key) -> TelegramOutput:
        sess = self.sessions.get(key)
        if sess:
            return sess.out
        return self._new_output(key, Path(self._state(key).cwd))

    def _new_output(self, key: Key, cwd: Path) -> TelegramOutput:
        out = TelegramOutput(self.app.bot, *key, cwd)
        if self.voice:
            out.listener = self.voice.listener(key)
        return out

    def _where(self, key: Key) -> str:
        return self._rel(self._state(key).cwd) if self._assigned(key) else "no folder yet (/cwd)"

    def _rel(self, cwd: str) -> str:
        rel = Path(cwd).relative_to(self.cfg.workdir)
        return f"{self.cfg.workdir.name}/{rel}" if rel != Path(".") else f"{self.cfg.workdir.name}/"

    def _runner(self, cwd: Path) -> dict:
        """How the conversation's Claude starts: in its container, or on the host for excluded folders."""
        folder = self.cfg.projects.folder(cwd.name)
        if self.cfg.docker and folder.sandbox:
            cpus, memory = folder.cpus, folder.memory
            kind = self.folder_images.get(cwd.name, "basic")
            if kind == "android":  # the emulator and Gradle side by side
                cpus = max(cpus, self.cfg.docker_android[0], key=float)
                memory = max(memory, self.cfg.docker_android[1], key=container.size_bytes)
            env = {**self.cli_env, **container.limits(cpus, memory)}
            env["COT_HOME"] = str(self.cfg.state_dir / "homes" / cwd.name)
            env["COT_IMAGE"] = self.images.get(kind) or self.images["basic"]
            if kind == "android":
                env["COT_KVM"] = "1"  # the emulator, at a usable speed
            if folder.mounts:
                env["COT_MOUNTS"] = "\n".join(folder.mounts)
            if folder.path:
                env["COT_PATH"] = folder.path
            # The wrapper hands these on by name (docker exec -e NAME): their values stay off
            # command lines, and a change applies on Claude's next start, container kept.
            if folder.env:
                env |= folder.env
                env["COT_ENV"] = "\n".join(folder.env)
            return {"cli_path": self.cli_path, "cli_env": {**env, **self._cli_settings()}, "sandbox_bash": False,
                    "connectors": folder.connectors}
        env = {**folder.env, **self._cli_settings()}
        return {"cli_path": self.cfg.cli_path, "cli_env": env, "sandbox_bash": self.cfg.sandbox_bash,
                "connectors": folder.connectors}

    def _cli_settings(self) -> dict[str, str]:
        """Settings the bot shares with the CLI, so both act on the same numbers."""
        env = {}
        # An explicit CACHE_TTL goes to the CLI too, so the bot's estimates match its cache.
        if self.cfg.cache_ttl != "auto":
            env["CLAUDE_CODE_PROMPT_CACHE_TTL"] = self.cfg.cache_ttl
        # Claude compacts by itself only near the model's window (967k of Opus's 1M), so a long
        # turn re-reads an ever larger context on each of its hundreds of calls. The CLI fires at
        # its window minus a buffer: give it the window whose threshold is AUTO_COMPACT_TOKENS.
        if self.cfg.compact_at:
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(self.cfg.compact_at + COMPACT_BUFFER)
        return env

    def _session(self, key: Key) -> Session:
        sess = self.sessions.get(key)
        if sess:
            return sess
        state = self._state(key)
        out = self._new_output(key, Path(state.cwd))
        out.tools = state.tools
        sess = Session(
            state,
            out=out,
            on_state=lambda st: self.store.put(key, st),
            default_mode=self.cfg.permission_mode,
            compact_at=self.cfg.compact_at,
            # With WAKE=ask whether to compact is the user's to say, when they come back.
            compact_asleep=self.cfg.wake_small if self.cfg.compact_at and self.cfg.wake == "auto" else 0,
            ttl=self.ttl,
            **self._runner(Path(state.cwd)),
        )
        sess.on_delivered = lambda ids: self._acknowledge(key, ids)
        sess.on_active = lambda: self._ensure_typing(key, sess)
        sess.on_turn_start = lambda: self.usage_log.turn_started(key)
        sess.on_turn_end = lambda entry: self._log_turn(key, sess, entry)
        sess.on_turn_failed = lambda: self.usage_log.turn_failed(key)
        sess.on_limited = lambda items, resets, cut: self._hit_limit(key, items, resets, cut)
        if not self.cfg.api_key:  # a wrong API key won't come back on its own: its error says so
            sess.on_login_lost = lambda items, cut: self._on_login_lost(key, items, cut)
        sess.agents = tg_tools.Agents(
            overview=lambda: self._list_agents(key),
            send=lambda to, text: self._send_to_agents(key, to, text),
        )
        sess.alarms = tg_tools.Alarms(
            ask=lambda minutes, reason, every, times, hibernate: self._ask_wakeup(
                key, minutes, reason, every, times, hibernate
            ),
            overview=lambda: self._list_wakeups(key),
            cancel=lambda wake_id: self._cancel_wakeup(key, wake_id),
        )
        sess.start()
        self.sessions[key] = sess
        if state.pending:
            self._ensure_typing(key, sess)
        return sess

    async def _log_turn(self, key: Key, sess: Session, entry: dict) -> None:
        parallel = sum(1 for k, s in self.sessions.items() if k != key and s.busy)
        name = sess.state.title or Path(sess.state.cwd).name
        await self.usage_log.turn_ended(key, {"conversation": name, **entry, "parallel": parallel})

    def _ensure_typing(self, key: Key, sess: Session) -> None:
        if key not in self.typing:
            self.typing[key] = asyncio.create_task(self._keep_typing(key, sess))

    async def _acknowledge(self, key: Key, ids: list[int]) -> None:
        """👀 on each message once Claude has it: one without it never arrived.

        Taken off when Claude stops working, so Telegram's unread-reactions button doesn't linger.
        """
        for msg_id in ids:
            try:
                await self.app.bot.set_message_reaction(key[0], msg_id, reaction="👀")
                self.seen.setdefault(key, []).append(msg_id)
            except TelegramError as e:  # reactions off in this chat, message deleted…
                log.debug("reaction failed: %s", e)
        if key in self.sessions:  # the typing loop is what takes them off
            self._ensure_typing(key, self.sessions[key])

    async def _unacknowledge(self, key: Key) -> None:
        for msg_id in self.seen.pop(key, []):
            try:
                await self.app.bot.set_message_reaction(key[0], msg_id, reaction=None)
            except TelegramError as e:
                log.debug("reaction removal failed: %s", e)

    async def _keep_typing(self, key: Key, sess: Session) -> None:
        chat_id, thread_id = key
        while sess.pending:
            if sess.waiting:  # the permission prompt is on screen; Claude isn't "typing"
                await asyncio.sleep(1)
                continue
            try:
                await self.app.bot.send_chat_action(chat_id, ChatAction.TYPING, message_thread_id=thread_id)
            except TelegramError:
                pass
            await asyncio.sleep(4)
        self.typing.pop(key, None)
        await self._unacknowledge(key)

    def _remember(self, key: Key, text: str, ids: list[int] | None) -> None:
        for msg_id in ids or []:
            self.texts[key[0], msg_id] = text
        while len(self.texts) > KEEP_TEXTS:
            del self.texts[next(iter(self.texts))]

    async def _submit(
        self, key: Key, text: str, ids: list[int] | None = None, check: bool = True, hold: bool = True
    ) -> None:
        """Hand a message to the conversation, unless a warning holds it back first.

        check=False delivers without asking: for messages the user already decided about.
        hold=False skips only the wake warning; plan limits still stop it.
        """
        if not self._assigned(key):
            first = key not in self.no_folder
            self.no_folder.setdefault(key, []).append((text, ids or []))
            if first:
                await self._folder_picker(
                    key, "Pick the folder for this topic; your message goes to Claude right after:"
                )
            return
        self._remember(key, text, ids)
        state = self._state(key)
        if state.asleep:  # a message wakes it up
            state.asleep = False
            self.store.put(key, state)
        # Asleep until an approved alarm: messages wait for it (or for /wake), they don't wake it.
        if check and hold and self._alarm_asleep(key):
            state.for_alarm.append({"text": text, "ids": ids or []})
            self.store.put(key, state)
            if len(state.for_alarm) == 1:
                rings = min(
                    w["at"]
                    for w in state.wakeups
                    if w.get("at") and not w.get("every") and not w.get("user") and w.get("hibernate", True)
                )
                await self._output(key).notice(
                    f"⏰ Claude sleeps until its alarm ({_clock(rings)}): your message waits for it. "
                    "/wake to ring it now."
                )
            return
        # A warning or a plan limit is already holding some, or asking about the cut turn: this one waits too.
        if state.held or state.login_lost_at or (state.limit_cut and not state.limit_until):
            state.held.append({"text": text, "ids": ids or []})
            self.store.put(key, state)
            return
        if check and (state.limit_until or await self._blocked()):
            reserve = None if await self._hard_blocked() else self._reserve
            await self._on_limited(key, [{"text": text, "ids": ids or []}], self._plan_resets(), reserve=reserve)
            return
        if check and hold and self._should_hold(key):
            state.held.append({"text": text, "ids": ids or []})
            self.store.put(key, state)
            await self._wake(key)
            return
        sess = self._session(key)
        await sess.send(text, ids)
        self._ensure_typing(key, sess)

    def _agent_topics(self, key: Key) -> dict[str, Key | None]:
        """The other projects, with the topic that speaks for each in this chat: its latest active, or None."""
        topics: dict[str, Key | None] = dict.fromkeys(self._subdirs())
        for other, state in self.store.items():
            name = Path(state.cwd).name
            if other[0] != key[0] or not other[1] or name not in topics or not self._valid_cwd(other, Path(state.cwd)):
                continue
            current = topics[name]
            if current is None or state.last_active >= self._state(current).last_active:
                topics[name] = other
        topics.pop(Path(self._state(key).cwd).name, None)
        return topics

    def _list_agents(self, key: Key) -> str:
        lines = []
        for name, topic in self._agent_topics(key).items():
            if topic is None:
                status = "no topic yet: writing to it creates one"
            elif (sess := self.sessions.get(topic)) and sess.busy:
                status = "working"
            elif self._should_hold(topic):
                status = "asleep: waking it is up to the user"
            else:
                status = "available"
            lines.append(f"{name}: {status}")
        return "\n".join(lines) or "There are no other projects."

    async def _send_to_agents(self, key: Key, to: list[str], text: str) -> str:
        """Puts the send before the user. It waits for the button in the state, so no turn hangs on it."""
        names = list(dict.fromkeys(to))
        topics = self._agent_topics(key)
        unknown = [n for n in names if n not in topics]
        if unknown or not names:
            listed = ", ".join(unknown) or "(none given)"
            raise ValueError(f"Not a project you can write to: {listed}. See list_agents.")
        if not text.strip() or len(esc(text)) > AGENT_TEXT_LIMIT:
            # Not cut to fit: what the user approves has to be all that goes.
            raise ValueError(f"The message must have some text and fit in {AGENT_TEXT_LIMIT} characters.")
        sender = Path(self._state(key).cwd).name
        shown = ", ".join(esc(n) + ("" if topics[n] else " (new topic)") for n in names)
        out = self._output(key)
        await out.flush()
        html = f"📨 <b>{esc(sender)} wants to write to:</b> {shown}\n<pre>{esc(text)}</pre>"
        send_id = secrets.token_hex(6)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Allow", callback_data=f"agent:{send_id}:{permissions.ALLOW}"),
                    InlineKeyboardButton("❌ Deny", callback_data=f"agent:{send_id}:{permissions.DENY}"),
                ]
            ]
        )
        if await out.send_html(html, reply_markup=keyboard) is None:
            raise ValueError("The request couldn't be shown to the user: nothing will be sent.")
        state = self._state(key)
        state.agent_sends.append({"id": send_id, "sender": sender, "to": names, "text": text, "html": html})
        self.store.put(key, state)
        return "Waiting for the user's approval."

    async def _on_agent_send(self, key: Key, query, rest: str) -> None:
        """The button of a send to other agents: it delivers, and tells the sender only what went wrong."""
        send_id, _, choice = rest.partition(":")
        state = self._state(key)
        item = next((i for i in state.agent_sends if i["id"] == send_id), None)
        if item is None:
            await query.answer("This request is no longer active")
            await query.edit_message_reply_markup(None)
            return
        await query.answer()
        state.agent_sends.remove(item)
        self.store.put(key, state)
        names, sender, text = item["to"], item["sender"], item["text"]
        report, failed = [], []
        if choice == permissions.ALLOW:
            topics = self._agent_topics(key)
            for name in names:
                try:
                    if name not in topics:
                        raise ValueError("it can't be written to any more")
                    report.append(f"{name}: {await self._deliver_to_agent(key, name, topics[name], sender, text)}")
                except Exception as e:
                    log.exception("message to the agent of %s failed", name)
                    failed.append(f"{name}: not sent ({e})")
        outcome = f"<b>{permissions.OUTCOME[choice]}</b>"
        lines = "\n".join(report + failed)
        try:
            await query.edit_message_text(
                f"{item['html']}\n\n{outcome}\n{esc(lines)}"[:4096], parse_mode="HTML", reply_markup=None
            )
        except TelegramError as e:
            log.warning("could not update the send's message: %s", e)
        if choice != permissions.ALLOW:
            news = f"the user refused it, nothing was sent to {', '.join(names)}"
        elif failed:
            news = "; ".join(failed)
        else:
            return
        # A conversation moved to another project since isn't the one that wrote it.
        if Path(self._state(key).cwd).name == sender:
            await self._submit(key, AGENT_SEND_OUTCOME.format(outcome=news, text=text))

    async def _deliver_to_agent(self, key: Key, name: str, topic: Key | None, sender: str, text: str) -> str:
        if topic is None:
            created = await self.app.bot.create_forum_topic(key[0], name)
            topic = (key[0], created.message_thread_id)
            self._set_title(topic, name)
            await self._set_cwd(topic, name)
        # Posted first: it's what the user sees of it, and without it (a topic deleted since) nothing goes.
        msg_id = await self._output(topic).send_html(f"📨 <b>From {esc(sender)}</b>\n{esc(text)}")
        if msg_id is None:
            raise ValueError(f"its topic doesn't take messages (deleted? the user can open a new one for {name})")
        await self._submit(topic, AGENT_MESSAGE.format(sender=sender, text=text), [msg_id])
        state = self._state(topic)
        if any(item["ids"] == [msg_id] for item in state.held):
            return "held until the user decides (its conversation is asleep, or a limit stops it)"
        if any(item["ids"] == [msg_id] for item in state.for_alarm):
            return "queued: its agent sleeps until an alarm and gets it when that rings"
        return "delivered"

    async def _ask_wakeup(
        self,
        key: Key,
        minutes: int,
        reason: str,
        every: int | None = None,
        times: int | None = None,
        hibernate: bool = True,
    ) -> str:
        """Puts the alarm before the user; it's set only once they approve it."""
        reason = reason.strip()
        if not 1 <= minutes <= tg_tools.ALARM_MAX_MINUTES:
            raise ValueError(f"minutes must be between 1 and {tg_tools.ALARM_MAX_MINUTES}.")
        if every is not None and not tg_tools.ALARM_EVERY_MIN <= every <= tg_tools.ALARM_EVERY_MAX:
            raise ValueError(
                f"every_minutes must be between {tg_tools.ALARM_EVERY_MIN} and {tg_tools.ALARM_EVERY_MAX}."
            )
        if times is not None and (every is None or not 2 <= times <= tg_tools.ALARM_TIMES_MAX):
            raise ValueError(f"times goes with every_minutes, between 2 and {tg_tools.ALARM_TIMES_MAX}.")
        if not reason or len(esc(reason)) > AGENT_TEXT_LIMIT:
            raise ValueError(f"The reason must have some text and fit in {AGENT_TEXT_LIMIT} characters.")
        state = self._state(key)
        if len([w for w in state.wakeups if not w.get("user")]) >= WAKEUPS_MAX:
            raise ValueError(f"There are already {WAKEUPS_MAX} alarms asked for or set here; wait for one to ring.")
        out = self._output(key)
        await out.flush()
        now = time.time()
        repeats = _repeats({"every": every, "times": times})
        html = (
            f"⏰ <b>Claude asks to be woken up in {_span(minutes)}</b> (at {_clock(now + minutes * 60)})"
            + (f"\n🔁 <b>then {repeats}</b>" if repeats else "")
            + (
                "\n💤 It hibernates meanwhile: your messages wait for the alarm (/wake rings it)"
                if hibernate and not every
                else "\n🔔 It doesn't hibernate: your messages reach it as usual"
            )
            + f"\n<pre>{esc(reason)}</pre>"
        )
        wake_id = secrets.token_hex(6)
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Allow", callback_data=f"wakeup:{wake_id}:{permissions.ALLOW}"),
                    InlineKeyboardButton("❌ Deny", callback_data=f"wakeup:{wake_id}:{permissions.DENY}"),
                ]
            ]
        )
        if await out.send_html(html, reply_markup=keyboard) is None:
            raise ValueError("The request couldn't be shown to the user: no alarm is set.")
        state = self._state(key)
        state.wakeups.append(
            {
                "id": wake_id,
                "reason": reason,
                "minutes": minutes,
                "cwd": state.cwd,
                "asked_at": now,
                "at": 0.0,
                "html": html,
                "hibernate": hibernate,
                **({"every": every, "times": times, "rung": 0} if every else {}),
            }
        )
        self.store.put(key, state)
        if not hibernate:
            return (
                "Asked the user. If they approve it, a message tells you the reason when it rings; meanwhile "
                "you go on as usual. If they refuse it, nothing rings and you aren't told."
            )
        return (
            "Asked the user. If they approve it, the bot ends your process (what isn't detached stops) and "
            "a message wakes you when it rings; if they refuse it, nothing rings and you aren't told. "
            "End your turn now; don't check meanwhile."
        )

    def _list_wakeups(self, key: Key) -> str:
        """The alarms of a conversation, as Claude sees them."""
        lines = []
        for item in sorted(self._state(key).wakeups, key=lambda w: w["at"] or float("inf")):
            when = f"rings at {_clock(item['at'])}" if item["at"] else "waiting for the user's approval"
            repeats = f", {_repeats(item)} (rung {item['rung']})" if item.get("every") else ""
            whose = " (set by the user: only they can cancel it)" if item.get("user") else ""
            lines.append(f"- {item['id']}: {when}{repeats}{whose}: {item['reason'][:300]}")
        return "\n".join(lines) or "No alarms here."

    async def _cancel_wakeup(self, key: Key, wake_id: str) -> str:
        """Claude cancels an alarm it asked for: no button, since it only takes back its own, but the user sees it."""
        state = self._state(key)
        item = next((w for w in state.wakeups if w["id"] == wake_id), None)
        if item is None:
            raise ValueError("No alarm here has that id; see list_alarms.")
        if item.get("user"):
            raise ValueError("The user set that alarm: only they can cancel it, with /alarms.")
        state.wakeups.remove(item)
        self.store.put(key, state)
        when = f"It was to ring at {_clock(item['at'])}" if item["at"] else "It was waiting for your OK"
        out = self._output(key)
        await out.flush()
        await out.send_html(
            f"🔕 <b>Claude cancelled one of its alarms</b>\n{when}"
            f"\n<pre>{esc(item['reason'][:300])}</pre>"
        )
        await self._flush_for_alarm(key)
        return "Cancelled; the user has been told."

    async def _on_wakeup(self, key: Key, query, rest: str) -> None:
        """The buttons of an alarm: allow or deny it while asked, cancel it once set."""
        wake_id, _, choice = rest.partition(":")
        state = self._state(key)
        item = next((i for i in state.wakeups if i["id"] == wake_id), None)
        if item is None:
            await query.answer("This alarm is no longer active")
            await query.edit_message_reply_markup(None)
            return
        await query.answer()
        keyboard, flush = None, False
        if choice == permissions.ALLOW and not item["at"]:
            # Counted from when Claude asked: approved late, it rings at once.
            item["at"] = max(item["asked_at"] + item["minutes"] * 60, time.time())
            # Kept while it's set, even across restarts: the job it waits for may run there.
            sess = self.sessions.get(key)
            label = state.title or Path(state.cwd).name
            item["container"] = sess.container if sess else container.agent_name(label, *key)
            note = f"✅ Allowed: rings at {_clock(item['at'])}"
            keyboard = InlineKeyboardMarkup(
                [[InlineKeyboardButton("🔕 Cancel", callback_data=f"wakeup:{wake_id}:cancel")]]
            )
        elif choice == "cancel":
            state.wakeups.remove(item)
            note = "🔕 Cancelled"
            flush = True
        elif choice == permissions.DENY and not item["at"]:
            state.wakeups.remove(item)
            note = permissions.OUTCOME[permissions.DENY]
        else:
            return
        self.store.put(key, state)
        try:
            await query.edit_message_text(
                f"{item['html']}\n\n<b>{note}</b>"[:4096], parse_mode="HTML", reply_markup=keyboard
            )
        except TelegramError as e:
            log.warning("could not update the alarm's message: %s", e)
        if flush:  # no alarm left to wait for: what waited for it goes now
            await self._flush_for_alarm(key)
        if keyboard and item.get("hibernate", True) and (sess := self.sessions.get(key)) and sess.connected:
            # Not left to Claude: whatever it would keep polling with goes with its process.
            task = asyncio.create_task(self._put_to_sleep(key, sess))
            self._sleeping.add(task)
            task.add_done_callback(self._sleeping.discard)

    async def _put_to_sleep(self, key: Key, sess: Session) -> None:
        try:
            if await sess.sleep():
                await self._output(key).notice("⏰ Claude's process ended until the alarm rings; its container stays")
        except Exception:
            log.exception("putting Claude to sleep for its alarm failed")

    async def _check_wakeups(self, key: Key, state: ConvState) -> None:
        """Rings the approved alarms that are due: each reaches Claude as a message."""
        now = time.time()
        due = [i for i in state.wakeups if i["at"] and i["at"] <= now]
        if not due:
            return

        def moved(item: dict) -> bool:
            return item.get("cwd") != state.cwd or not self._assigned(key)

        # A recurring one stays, for its next ring, unless that was its last.
        again = [i for i in due if i.get("every") and not moved(i) and i["rung"] + 1 != i.get("times")]
        state.wakeups = [i for i in state.wakeups if i not in due or i in again]
        for item in again:
            item["rung"] += 1
            step = item["every"] * 60
            item["at"] = item["at"] + step if not item.pop("forced", None) else now + step
            while item["at"] <= now:  # the bot was down for some rings: they don't all come at once
                item["at"] += step
        self.store.put(key, state)
        for item in due:
            out = self._output(key)
            if moved(item):
                await out.notice(f"🔕 An alarm for {Path(item.get('cwd', '')).name} didn't ring: the topic moved on")
                continue
            forced = item.get("forced")
            markup = None
            if item.get("user"):
                rung = item.get("rung", 0) + (item not in again)
                repeat = f" (every {_span(item['every'])}, {rung} time(s) so far)" if item.get("every") else ""
                title = "⏰ <b>Your alarm</b>" + (f" (next at {_clock(item['at'])})" if item in again else "")
                text = USER_ALARM.format(repeat=repeat, reason=item["reason"])
                if item in again:
                    cancel = InlineKeyboardButton("🔕 Cancel", callback_data=f"wakeup:{item['id']}:cancel")
                    markup = InlineKeyboardMarkup([[cancel]])
            elif item.get("every"):
                rung = item["rung"] + (item not in again)
                more = f", next at {_clock(item['at'])}" if item in again else ", the last one"
                title = f"⏰ <b>Alarm</b> ({_repeats(item)}: {rung}{more})"
                last = "" if item in again else ", the last"
                text = WAKEUP_RECURRING.format(every=_span(item["every"]), n=rung, more=last, reason=item["reason"])
                if item in again:
                    cancel = InlineKeyboardButton("🔕 Cancel", callback_data=f"wakeup:{item['id']}:cancel")
                    markup = InlineKeyboardMarkup([[cancel]])
            else:
                title = f"⏰ <b>{'Woken up' if forced else 'Alarm'}</b>"
                when = _span(max(1, round((now - item["asked_at"]) / 60)))
                text = (WAKEUP_FORCED if forced else WAKEUP_MESSAGE).format(when=when, reason=item["reason"])
            msg_id = await out.send_html(f"{title}\n{esc(item['reason'])}", reply_markup=markup)
            # The user approved waking it: no wake warning, but plan limits still hold it.
            await self._submit(key, text, [msg_id] if msg_id else None, hold=False)
            await self._flush_for_alarm(key, force=True)
        await self._flush_for_alarm(key)

    def _alarm_asleep(self, key: Key) -> bool:
        """Claude's process ended until an approved alarm rings (the topic shows ⏰)."""
        state = self._state(key)
        sess = self.sessions.get(key)
        if sess and (sess.connected or sess.pending):
            return False
        # Not a recurring one: the user's messages don't wait days for it.
        return any(
            w.get("at") and not w.get("every") and not w.get("user") and w.get("hibernate", True)
            for w in state.wakeups
        )

    async def _flush_for_alarm(self, key: Key, force: bool = False) -> None:
        """Hand Claude the messages that waited for its alarm, once it rang (force) or none is left."""
        state = self._state(key)
        if not state.for_alarm or (not force and self._alarm_asleep(key)):
            return
        items, state.for_alarm = state.for_alarm, []
        self.store.put(key, state)
        for item in items:  # waking it was decided: past the wake warning, not past a plan limit
            await self._submit(key, item["text"], item["ids"], hold=False)

    def _should_hold(self, key: Key) -> bool:
        """A conversation asleep with its cache gone: where its next message goes is asked.

        Asleep with the cache still warm (Claude sleeps a few minutes early, to compact first),
        going on with it is the cheap choice, so the message goes straight there.
        """
        state = self._state(key)
        sess = self.sessions.get(key)
        if not state.session_id or (sess and (sess.connected or sess.pending)):
            return False
        return costguard.is_cold(time.time(), state.last_api_at or state.last_active, self.ttl)

    async def _hit_limit(self, key: Key, items: list[dict], resets: float | None, cut: bool = False) -> None:
        """Claude itself ran into a plan limit: with the model it was on, which another may not share."""
        state = self._state(key)
        state.limit_model = state.model or "default"
        await self._on_limited(key, items, resets, cut)

    async def _on_limited(
        self,
        key: Key,
        items: list[dict],
        resets: float | None,
        cut: bool = False,
        reserve: costguard.Reserve | None = None,
    ) -> None:
        """A plan limit stops Claude, or its reserve: messages wait, in order, until _check_limit sees it gone."""
        state = self._state(key)
        state.held = items + state.held
        if not resets and not state.limit_until and state.limit_auto:
            state.limit_auto = ""  # going on by itself hit it again, with no time to wait for
        elif state.catchup and not state.limit_auto:
            state.limit_auto = state.catchup
        state.limit_until = max(state.limit_until, resets or 0.0) or time.time() + LIMIT_RETRY
        state.limit_cut = state.limit_cut or cut
        self.store.put(key, state)
        self._plan = (0.0, None)  # it didn't foresee this, or the next look is near the reset
        n = len(state.held)
        waiting = [f"{n} message{'s' * (n > 1)} waiting"] if n else []
        what = " and ".join((["Claude's work was cut short"] if state.limit_cut else []) + waiting)
        if items or cut:
            when = f", {usage.until(resets)}" if resets else ""
            text = f"⏸ Plan limit reached{when}. {what}"
            if reserve:
                n = len(reserve.contexts)
                text = (
                    f"⏸ Saving the last {reserve.percent:.0f}% of the {RESERVE_NAMES[reserve.kind]} limit to keep "
                    f"{n} conversation{'s' * (n > 1)} warm until it resets{when}: coming back then costs a tenth. "
                    f"{what}"
                )
            if state.limit_auto:
                always = " (as after every limit)" if state.catchup else ""
                text += f"; once it lifts I'll go on, as you asked{always}. /stop drops it."
                rows = [[("❓ Ask me instead", "catchup-ask")]]
            else:
                text += "; once it lifts I'll ask for your OK to go on, unless you choose now. /stop drops it."
                rows = [[("⏰ Go on this time", "send"), ("🔁 After every limit", "catchup-auto")]]
                if state.context_tokens >= self.cfg.wake_small:
                    kilo = costguard.kilo(state.context_tokens)
                    text += f"\n\nIf its cache has expired by then, going on re-sends {kilo} tokens."
                    rows.append([("🗜 Compact this time", "compact"), ("🗜🔁 After every limit", "catchup-compact")])
            if reserve:
                rows.insert(0, [("▶️ Send it anyway", "anyway")])
            await self._prompt(key, "schedule", text, rows)

    async def _on_login_lost(self, key: Key, items: list[dict], cut: bool) -> None:
        """Claude's login is gone: messages wait, in order, until _check_login sees it back."""
        state = self._state(key)
        first = not state.login_lost_at
        if first and time.time() - state.login_retried_at > 3600:  # a new run of failures
            state.login_retries = 0
        # The login looks fine, so it's the request that was turned down (Cloudflare's "Attention Required"):
        # it's tried again a few times before asking for a /login.
        refused = (first or state.login_retry_at) and state.login_retries < len(REFUSED_RETRIES) and usage.login_valid()
        if state.login_retry_at and not refused:
            first = True  # the retries are over: now it's the login
        state.held = items + state.held
        prompt = REFUSED_CONTINUE_PROMPT if refused else LOGIN_CONTINUE_PROMPT
        if cut and not any(m["text"] in (REFUSED_CONTINUE_PROMPT, LOGIN_CONTINUE_PROMPT) for m in state.held):
            state.held.insert(0, {"text": prompt, "ids": []})
        state.login_lost_at = time.time()
        if refused and (first or not state.login_retry_at):
            wait = REFUSED_RETRIES[state.login_retries]
            state.login_retries += 1
            state.login_retry_at = time.time() + wait
            self.store.put(key, state)
            await self._output(key).notice(
                f"🌩 Anthropic's servers turned the request down (often Cloudflare blocking it for a while), "
                f"though Claude's login looks fine. Trying again in {wait // 60} min "
                f"({state.login_retries}/{len(REFUSED_RETRIES)}); /stop drops it."
            )
            return
        if refused:
            self.store.put(key, state)
            return
        state.login_retry_at = 0.0
        self.store.put(key, state)
        if first:
            n = len(state.held) - cut
            waiting = f" {n} message{'s' * (n > 1)} waiting." if n else ""
            work = " Claude's work was cut short." if cut else ""
            await self._output(key).notice(
                f"🔑 Claude's login has expired.{work}{waiting} Send /login to renew it from here; "
                "all this goes on by itself once it's back. /stop drops it."
            )

    async def _check_login(self, key: Key, state: ConvState) -> None:
        """Once Claude has a login again (from /login or on the machine), what waited for it goes."""
        sess = self.sessions.get(key)
        state = sess.state if sess else state
        if not state.login_lost_at:
            return
        if state.login_retry_at and time.time() >= state.login_retry_at:  # turned down a while ago: try again
            state.login_retried_at = time.time()
        elif not usage.renewed_since(state.login_lost_at):
            return
        else:
            state.login_retries = 0
        retry = bool(state.login_retry_at)
        state.login_lost_at = state.login_retry_at = 0.0
        self.store.put(key, state)
        if state.held:
            await self._output(key).notice("🌩 Trying again" if retry else "🔑 Claude's login is back: going on")
            await self._release(key)

    async def _check_limit(self, key: Key, state: ConvState) -> None:
        """Once the plan limit is gone, ask whether the messages that waited for it still go."""
        sess = self.sessions.get(key)
        state = sess.state if sess else state
        if not state.limit_until or await self._blocked():
            return
        if time.time() < state.limit_until and not await self._model_free(state):
            return
        if state.limit_auto and (state.held or state.limit_cut):
            await self._go_on(key, state)
            return
        state.limit_auto = ""
        if (state.held or state.limit_cut) and not await self._prompt(key, "limit", *self._limit_prompt(key, state)):
            return  # looks again in a moment: going on takes the user's OK
        state.limit_until = 0.0
        self.store.put(key, state)

    async def _go_on(self, key: Key, state: ConvState) -> None:
        """The limit lifted and the user had already said what to do. limit_auto stays until a
        turn gets through: if the limit hits again, the next reset goes on too."""
        if state.limit_cut:
            state.limit_cut = False
            state.held.insert(0, {"text": CONTINUE_PROMPT, "ids": []})
        state.limit_until = 0.0
        self.store.put(key, state)
        if state.limit_auto == "compact":
            self._session(key).compact_next = True
        await self._output(key).notice("✅ The plan limit has lifted: going on, as you asked")
        await self._release(key)

    async def _model_free(self, state: ConvState) -> bool:
        """The limit this conversation hit was its old model's own (Fable's weekly one): the model
        it is on now isn't stopped. Tried once: if it hits a limit too, that one becomes limit_model."""
        if (state.model or "default") == state.limit_model:
            return False
        data = await self._plan_data()
        return not data or not usage.model_blocked(data, MODELS.get(state.model) if state.model else None)

    def _limit_prompt(self, key: Key, state: ConvState) -> tuple[str, list[list[tuple[str, str]]]]:
        """The question once the limit is gone. Going on with a cut turn stays in this conversation,
        so what the cold cache costs is decided here, instead of after it."""
        n = len(state.held)
        waiting = f"{n} waiting message{'s' * (n > 1)}"
        previews = "\n".join(f"• <i>{esc(m['text'][:80])}</i>" for m in state.held[:5])
        if not state.limit_cut:
            text = f"✅ The plan limit has lifted. Send {waiting} to Claude?\n\n{previews}"
            return text, [[("▶️ Send", "send"), ("🗑 Drop", "drop")]]
        text = "✅ The plan limit has lifted. It had cut Claude's work short: carry on with it"
        text += f", sending {waiting} too?\n\n{previews}" if n else "?"
        rows = [[("▶️ Continue", "send"), ("🗑 Leave it", "drop")]]
        if self._should_hold(key) and state.context_tokens >= self.cfg.wake_small:
            kilo = costguard.kilo(state.context_tokens)
            text += f"\n\nIts cache expired: continuing re-sends {kilo} tokens, and every later step re-reads them."
            rows.insert(1, [("🗜 Compact it and continue", "compact")])
        return text, rows

    async def _wake(self, key: Key) -> None:
        """Held messages to a conversation whose cache went cold: decide where they go (WAKE=auto)
        and say why, or ask. Haiku decides; if it can't, the user is asked."""
        decided = False
        if self.cfg.wake == "auto":
            try:
                decided = await self._triage(key)
            except Exception:
                log.exception("triage failed")
        if not decided:
            await self._ask_hold(key)

    async def _triage(self, key: Key) -> bool:
        """Small context: just continue. Otherwise compact and continue when the message goes on
        with the conversation, or start a new one when it doesn't. False if Haiku gave no answer."""
        state = self._state(key)
        context = state.context_tokens or (await asyncio.to_thread(transcript_context, state.session_id))[0]
        if context < self.cfg.wake_small:  # re-sending it costs little: no need to decide anything
            await self._release(key)
            return True
        sessions = await history.recent(state.cwd)
        title = next((history.title(s) for s in sessions if s.session_id == state.session_id), "")
        recent = await asyncio.to_thread(triage.excerpt, state.session_id)
        message = "\n".join(m["text"] for m in state.held)
        cli = self.cfg.cli_path or container.bundled_cli()
        verdict = await triage.decide(cli, self.cfg.state_dir, title, recent, message)
        if verdict is None:
            return False
        state = self._state(key)
        if not state.held:  # delivered or dropped meanwhile (/new, /resume, /stop)
            return True
        await self._output(key).send_html(await self._wake_text(state, context, title, verdict))
        if verdict.same:
            self._session(key).compact_next = True
        else:
            await self._new(key)
        await self._release(key)
        return True

    async def _wake_text(self, state: ConvState, context: int, title: str, verdict: triage.Verdict) -> str:
        """Why the message went where it did, with what each way costs."""
        log_path = self.cfg.state_dir / "usage.jsonl"
        calibration = await asyncio.to_thread(costguard.Calibration.from_log, log_path)
        usd = await asyncio.to_thread(costguard.usd_per_token, log_path)
        costs = costguard.wake_costs(context, state.after_compact, self.ttl)
        kilo = costguard.kilo

        def price(equivalent: float) -> str:
            text = costguard.format_cost(equivalent, usd, self.cfg.eur_per_usd, calibration)
            return f" ({esc(text)})" if text else ""

        reason = f": <i>{esc(verdict.reason)}</i>" if verdict.reason else ""
        keep = f"Its cache expired, so continuing it as it is would re-send {kilo(context)} tokens{price(costs.keep)}"
        if verdict.same:
            text = (
                f"🗜 <b>Compacting, then your message</b>: it goes on with this conversation{reason}\n\n"
                f"{keep}, and every later step would re-read them. Compacting costs about that once"
                f"{price(costs.compact)}; after it, each step re-reads ~{kilo(costs.summary)}."
            )
        else:
            old = f" (<i>{esc(title)}</i>)" if title else ""
            text = (
                f"🆕 <b>New conversation for your message</b>: it looks like a different task{reason}\n\n"
                f"{keep}; a new one starts at ~{kilo(costguard.STARTUP)} tokens{price(costs.new)}. "
                f"/list takes you back to the old one{old}."
            )
        haiku = verdict.cost_usd * self.cfg.eur_per_usd
        return text + f"\n\n<i>Decided by Haiku for {haiku:.3f} €. WAKE=ask asks instead.</i>"

    async def _ask_hold(self, key: Key) -> None:
        """The warning for held messages; without it nothing would deliver them, so they go on."""
        try:
            sent = await self._hold_prompt(key)
        except Exception:
            log.exception("hold prompt failed")
            sent = False
        if not sent:
            await self._release(key)

    async def _hold_prompt(self, key: Key) -> bool:
        state = self._state(key)
        sessions = await history.recent(state.cwd)
        rows = [[(str(i), f"r:{s.session_id}") for i, s in enumerate(sessions, 1)]]
        rows = [rows[0][i : i + 5] for i in range(0, len(rows[0]), 5)]
        rows.append([("▶️ Continue this one", "continue"), ("🆕 New one", "new")])
        # Its cache has expired, or the restarted process misses it: the next message re-sends
        # the whole context at full price.
        rows.append([("🗜 Compact it and continue", "compact")])
        idle = f" (last used {history.ago(state.last_active)})" if state.last_active else ""
        footer = (
            f"💤 This conversation was asleep{idle}. Continue it, pick another one or start a new one: "
            "your message goes there right after."
        )
        text = history.render(sessions, state.session_id, self._where(key), footer)
        return await self._prompt(key, "wake", text, rows)

    async def _on_prompt(self, key: Key, kind: str, action: str) -> None:
        """A button of the live warning was tapped (its buttons are already gone)."""
        state = self._state(key)
        if kind == "schedule" and action == "anyway":  # spends the reserve: for every conversation, until it resets
            self._reserve_skip = max(self._reserve_skip, state.limit_until)
            self._reserve = None
            state.limit_until = 0.0
            self.store.put(key, state)
            await self._release(key)
            return
        if kind == "schedule" and action.startswith("catchup-"):  # what /catchup sets, this limit included
            await self._set_catchup(key, action.removeprefix("catchup-"))
            return
        if kind == "schedule":  # _check_limit acts on it once the limit lifts
            state.limit_auto = action
            self.store.put(key, state)
            return
        if kind == "limit":
            if action == "drop":
                state.held, state.limit_cut = [], False
                self.store.put(key, state)
                return
            if state.limit_cut:
                state.limit_cut = False
                state.held.insert(0, {"text": CONTINUE_PROMPT, "ids": []})
                self.store.put(key, state)
                if action == "compact":
                    self._session(key).compact_next = True
            elif self._should_hold(key):  # the wait left the cache cold: where they go is still open
                await self._wake(key)
                return
        if kind == "wake":
            if action == "new":
                await self._new(key)
            elif action == "compact":
                self._session(key).compact_next = True
            elif action.startswith("r:") and action[2:] != state.session_id:
                await self._resume(key, action[2:])
                if self._state(key).session_id != action[2:]:  # it could not be resumed: ask again
                    await self._ask_hold(key)
                    return
        await self._release(key)

    async def _release(self, key: Key) -> None:
        """Deliver the held messages where the conversation now stands, without asking again."""
        await self._drop_prompt(key)
        state = self._state(key)
        if state.limit_cut and not state.limit_until:  # the question is still open: asked again
            state.limit_until = time.time()
            self.store.put(key, state)
        if state.limit_until:  # nothing can reach Claude yet: _check_limit asks when it can
            return
        held, state.held = state.held, []
        self.store.put(key, state)
        for item in held:
            await self._submit(key, item["text"], item["ids"], check=False)

    async def _prompt(
        self, key: Key, kind: str, html: str, rows: list[list[tuple[str, str]]], silent: bool = False
    ) -> bool:
        """Send a warning with buttons (label, action); False if it could not be sent.

        Its buttons carry a fresh nonce (guard:<nonce>:<action>): only the conversation's latest
        warning answers taps, and a new one takes the buttons off the one before.
        """
        await self._drop_prompt(key)
        nonce = secrets.token_hex(3)
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(label, callback_data=f"guard:{nonce}:{action}") for label, action in row]
             for row in rows if row]
        )
        msg_id = await self._output(key).send_html(html, reply_markup=markup, silent=silent)
        if msg_id is None:
            return False
        state = self._state(key)
        state.prompt = {"nonce": nonce, "msg_id": msg_id, "kind": kind}
        self.store.put(key, state)
        return True

    async def _drop_prompt(self, key: Key) -> None:
        """Take the buttons off the live warning, if any: it no longer decides anything."""
        state = self._state(key)
        if not state.prompt:
            return
        msg_id, state.prompt = state.prompt["msg_id"], None
        self.store.put(key, state)
        try:
            await self.app.bot.edit_message_reply_markup(key[0], msg_id, reply_markup=None)
        except TelegramError as e:  # deleted, too old…
            log.debug("could not take the buttons off: %s", e)

    async def _on_guard(self, key: Key, query, rest: str) -> None:
        nonce, _, action = rest.partition(":")
        state = self._state(key)
        if not state.prompt or state.prompt["nonce"] != nonce:
            await query.answer("This prompt has expired")
            try:
                await query.edit_message_reply_markup(None)
            except TelegramError:
                pass
            return
        await query.answer()
        kind = state.prompt["kind"]
        state.prompt = None
        self.store.put(key, state)
        # The warning keeps what was picked, in place of its buttons.
        markup = query.message and query.message.reply_markup
        buttons = [b for row in markup.inline_keyboard for b in row] if markup else []
        label = next((b.text for b in buttons if b.callback_data == query.data), action)
        try:
            await query.edit_message_text(
                f"{query.message.text_html}\n\n→ {esc(label)}", parse_mode="HTML", disable_web_page_preview=True
            )
        except Exception as e:
            log.debug("could not mark the choice: %s", e)
            try:
                await query.edit_message_reply_markup(None)
            except TelegramError:
                pass
        try:
            await self._on_prompt(key, kind, action)
        except Exception:
            log.exception("prompt action %s:%s failed", kind, action)
            await self._release(key)  # never leave the messages stuck

    async def _on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        self._learn_title(self._key(update), msg)
        if self.login and self.login.key == self._key(update) and self.login.waiting:
            if update.message and login.CODE.fullmatch(msg.text.strip()):
                await self._finish_login(self._key(update), msg.text.strip())
                return
        # An edit that changed nothing: it was sent already.
        unchanged = update.edited_message and self.texts.get((msg.chat_id, msg.message_id)) == msg.text
        if update.edited_message:
            log.info("message %s edited (%s)", msg.message_id, "same text, ignored" if unchanged else "text changed")
        if unchanged:
            return
        if self.voice:
            self.voice.typed(self._key(update))
        await self._submit(self._key(update), msg.text, [msg.message_id])

    async def _on_file(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        msg = update.effective_message
        self._learn_title(key, msg)
        if not await self._ready(key):
            await self._output(key).notice("Send the file again once the folder is picked.")
            return
        try:
            line = await uploads.save(msg, Path(self._state(key).cwd))
        except uploads.TooLarge as e:
            await self._output(key).notice(f"⚠️ {e}")
            return
        except Exception as e:
            log.exception("upload failed")
            await self._output(key).notice(f"⚠️ Could not save the file: {e}")
            return
        if msg.voice and self.voice:
            path = Path(self._state(key).cwd) / uploads.path_in(line)
            if await self.voice.on_note(key, path, msg.message_id, msg.caption or ""):
                return
            await self._output(key).notice("⚠️ Could not understand the voice message; Claude gets it as a file")
        if msg.voice or msg.audio:
            line += " (you cannot listen to audio; tell the user if you need a transcript)"
        if msg.media_group_id:
            album = self.albums.get(msg.media_group_id)
            if album is None:
                group = msg.media_group_id
                album = uploads.AlbumCollector(lambda text, ids: self._album_done(group, key, text, ids))
                self.albums[group] = album
            album.add(line, msg.caption, msg.message_id)
            return
        await self._submit(key, f"{line}\n{msg.caption}" if msg.caption else line, [msg.message_id])

    async def _album_done(self, group: str, key: Key, text: str, ids: list[int]) -> None:
        self.albums.pop(group, None)
        await self._submit(key, text, ids)

    async def _post_init(self, app: Application) -> None:
        # Fills Telegram's command menu (the "/" button).
        await app.bot.set_my_commands([BotCommand(name, desc) for name, desc in COMMANDS])
        await self._announce_version()
        await self._announce_restart()
        try:
            await self._update_models()
        except Exception:
            log.exception("could not look for newer models")
        # Messages that were waiting for Claude when the bot stopped.
        for key, state in self.store.items():
            for item in state.pending + state.held + state.for_alarm:  # sent before the restart
                self._remember(key, item["text"], item["ids"])
            if state.pending and self._assigned(key):
                if await self._blocked():
                    pending, state.pending = state.pending, []
                    reserve = None if await self._hard_blocked() else self._reserve
                    await self._on_limited(key, pending, self._plan_resets(), reserve=reserve)
                else:
                    n = len(state.pending)
                    await self._output(key).notice(f"↩️ Passing on {n} message{'s' * (n > 1)} sent before the restart")
                    self._session(key)
            if state.session_id and (not state.last_api_at or not state.context_tokens):
                await self._backfill(key, state)
            # Held for a plan limit, they go on waiting for it or for the answer to its prompt.
            limit = state.limit_until or (state.prompt and state.prompt["kind"] == "limit")
            if state.held and self._assigned(key) and not limit and not state.login_lost_at:
                await self._ask_hold(key)
        self._alarm_task = asyncio.create_task(self._alarm_loop())

    async def _cmd_restart(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/restart [now]: the bot starts again, as at its daily restart; with Claude working, only with now."""
        msg = update.message
        if msg and msg.date.timestamp() < self._started - 5:  # handled by the process before this one
            return
        key = self._key(update)
        out = self._output(key)
        working = sum(1 for sess in self.sessions.values() if sess.pending)
        args = [a.lower() for a in ctx.args or []]
        if working and args == ["idle"]:
            (self.cfg.state_dir / RESTART_FILE).write_text(json.dumps(list(key)))
            (self.cfg.state_dir / RESTART_IDLE_FILE).touch()
            await out.notice(f"♻️ Restarting once no Claude is working ({working} now).")
            return
        if working and args != ["now"]:
            await out.notice(
                f"⚠️ Claude is working in {working} conversation(s): restarting cuts that short. "
                "/restart idle to do it once none is, /restart now to do it anyway."
            )
            return
        (self.cfg.state_dir / RESTART_FILE).write_text(json.dumps(list(key)))
        await out.notice("♻️ Restarting…")
        log.info("restart asked from Telegram")
        self._restarting = True
        self.app.stop_running()

    async def _announce_restart(self) -> None:
        """Back from a /restart: said where it was asked."""
        (self.cfg.state_dir / RESTART_IDLE_FILE).unlink(missing_ok=True)  # whatever restarted it, it's done
        path = self.cfg.state_dir / RESTART_FILE
        if not path.exists():
            return
        try:
            key = tuple(json.loads(path.read_text()))
            await self._output(key).notice(f"✅ Back, v{__version__}")
        except Exception:
            log.exception("restart notice failed")
        path.unlink(missing_ok=True)

    def _bot_topics(self) -> list[Key]:
        """Where news about the bot itself goes: the topic working on the bot, then the most recent
        ones (in case its topic was deleted)."""
        known = [(key, state) for key, state in self.store.items() if self._assigned(key)]
        known.sort(key=lambda item: (_inside(item[1].cwd, REPO_DIR), item[1].last_active), reverse=True)
        return [key for key, _ in known[:VERSION_NOTICE_TRIES]]

    async def _announce_version(self) -> None:
        """Says once, quietly, that a new version is running; restarts on the same one say nothing."""
        seen = self.cfg.state_dir / "version"
        if seen.exists() and seen.read_text().strip() == __version__:
            return
        known = self._bot_topics()
        for key in known:
            if await self._output(key).send_html(f"🔄 Updated to v{__version__}", silent=True):
                break
        else:
            if known:  # not delivered: the next start tries again
                return
        seen.write_text(__version__)

    def _picked_models(self) -> dict[str, list[Key]]:
        """The models picked by hand (main, advisor or fallback) and the conversations using each."""
        used: dict[str, list[Key]] = {}
        for key, state in self.store.items():
            if self._assigned(key):
                for model in {state.model, state.advanced.get("advisor"), state.advanced.get("fallback")} - {None}:
                    used.setdefault(model, []).append(key)
        return used

    async def _change_model(self, old: str, new: str) -> str:
        """Puts the new model wherever the old one was picked; returns what it did, for the user."""
        keys = self._picked_models().get(old, [])
        for key in keys:
            state, sess = self._state(key), self.sessions.get(key)
            roles = [name for name in ("advisor", "fallback") if state.advanced.get(name) == old]
            for name in roles:
                state.advanced[name] = new
            if state.model == old:
                state.model = new
                if sess:
                    try:
                        await sess.set_model(new)
                    except Exception:  # its next process starts with it
                        log.exception("set_model failed")
                        sess.restart_later()
            if roles and sess:
                sess.restart_later()
            self.store.put(key, state)
        count = f"{len(keys)} conversation{'s' * (len(keys) != 1)}"
        return f"🧠 {MODELS.get(old, old)} → {MODELS.get(new, new)} in {count}"

    async def _update_models(self) -> None:
        """Makes the changes of model asked for in UPGRADE_FILE, and suggests, once each, those of
        conversations whose model has a newer version since the bot (and its Claude Code) was updated."""
        asked = self.cfg.state_dir / UPGRADE_FILE
        done = []
        if asked.exists():
            for old, new in json.loads(asked.read_text()).items():
                done.append(await self._change_model(old, new))
            asked.unlink()
        path = self.cfg.state_dir / SUGGESTED_FILE
        suggested = json.loads(path.read_text()) if path.exists() else []
        found = {old: new for old in self._picked_models() if (new := newer_model(old))}
        found = {old: new for old, new in found.items() if f"{old} {new}" not in suggested}
        topics = self._bot_topics()
        for text in done:
            for key in topics:
                if await self._output(key).send_html(text, silent=True):
                    break
        for old, new in found.items():
            names = [self._state(key).title or Path(self._state(key).cwd).name for key in self._picked_models()[old]]
            text = (
                f"🧠 <b>{MODELS[new.removesuffix('[1m]')]}</b> is out, and these conversations are set to "
                f"{esc(MODELS.get(old, old))}: {esc(', '.join(names))}.\n"
                "Change them? Each one's next message sends its context again, without the prompt cache."
            )
            buttons = InlineKeyboardMarkup([[
                InlineKeyboardButton("⬆️ Change", callback_data=f"newer:{old}"),
                InlineKeyboardButton("Leave as is", callback_data="newer:"),
            ]])
            for key in topics:
                if await self._output(key).send_html(text, reply_markup=buttons):
                    suggested.append(f"{old} {new}")
                    path.write_text(json.dumps(suggested))
                    break

    async def _on_newer_model(self, key: Key, query, old: str) -> None:
        await query.answer()
        await query.edit_message_reply_markup(None)
        if old and (new := newer_model(old)):
            await self._output(key).notice(await self._change_model(old, new))

    async def _alarm_loop(self) -> None:
        while True:
            await asyncio.sleep(15)
            for key, state in self.store.items():
                try:
                    await self._check_login(key, state)
                    await self._check_wakeups(key, state)
                    await self._check_limit(key, state)
                    if self.cfg.topic_titles:
                        await self._check_title(key, state)
                    if self.cfg.cache_alarms or self.cfg.keepalive > self.ttl or self.cfg.limit_reserve:
                        await self._check_alarm(key, state)
                    await self._check_live_usage(key, state)
                except Exception:
                    log.exception("login or plan limit check, cache alarm or keep-alive failed")
            try:
                await self._restart_if_outdated()
            except Exception:
                log.exception("restart check failed")

    def _all_asleep(self) -> bool:
        """No Claude process up, no cache left to lose and nothing under way: a restart costs nothing."""
        if self.login and self.login.waiting:
            return False
        if any(sess.pending or sess.connected for sess in self.sessions.values()):
            return False
        now = time.time()
        return all(costguard.cache_left(now, state.last_api_at, self.ttl) <= 0 for _, state in self.store.items())

    def _quiet(self) -> bool:
        """No conversation used in the last RESTART_QUIET: between two turns of a chat isn't idle."""
        now = time.time()
        return all(now - max(s.last_api_at, s.last_active) >= RESTART_QUIET for _, s in self.store.items())

    def _none_working(self) -> bool:
        """No Claude in the middle of a turn nor asking the user: a restart cuts nothing short."""
        if self.login and self.login.waiting:
            return False
        return not any(sess.pending or sess.waiting for sess in self.sessions.values())

    async def _restart_if_outdated(self) -> None:
        """Takes up a new version as soon as everything sleeps, rather than at the daily restart;
        asked for (RESTART_IDLE_FILE: /restart idle, or a deploy), as soon as no Claude is working."""
        idle_file = self.cfg.state_dir / RESTART_IDLE_FILE
        if not self._restarting and idle_file.exists() and self._none_working() and self._quiet():
            idle_file.unlink(missing_ok=True)
            log.info("restart asked for once idle: no Claude working nor talked to for %d min", RESTART_QUIET // 60)
            self._restarting = True
            self.app.stop_running()
            return
        if self._restarting or not self._all_asleep():
            return
        version = await asyncio.to_thread(newer_version, REPO_DIR)
        if not version:
            return
        # One still running was kept for what the user left in it: it isn't asleep yet.
        if self.cfg.docker and await asyncio.to_thread(container.any_running):
            return
        log.info("all asleep: restarting from v%s to v%s", __version__, version)
        self._restarting = True
        self.app.stop_running()

    def _title(self, key: Key, state: ConvState) -> str:
        """The topic's name as it should stand now."""
        sess = self.sessions.get(key)
        if sess and sess.waiting:  # first: it's the one that needs the user
            status = titles.ASKING
        elif state.login_lost_at:
            status = titles.LOGIN
        elif state.limit_until or state.limit_cut:
            status = titles.LIMITED
        elif sess and sess.pending:
            status = titles.WORKING
        elif sess and sess.connected:
            status = titles.IDLE
        else:
            status = titles.ALARM if any(w.get("at") and not w.get("user") for w in state.wakeups) else titles.ASLEEP
        room = ""
        if self.cfg.compact_at:  # the same size Session._needs_compact goes by
            room = titles.room(state.context_tokens, max(self.cfg.compact_at, 2 * state.after_compact))
        # Just compacted, the old context's cache is no use: until the next answer there's none to lose.
        cache = titles.cache(self._cache_lasts(state)) if state.last_api_at and state.context_tokens else ""
        queued = (sess.queued if sess else len(state.pending)) + len(state.held) + len(state.for_alarm)
        model = titles.model(state.model or state.last_model)
        if advisor := titles.model(state.advanced.get("advisor")):
            model += f"({advisor})"
        return titles.compose(state.title, status, room, cache, queued, model)

    def _cache_lasts(self, state: ConvState) -> float:
        """Seconds until this conversation's cache is really lost, with the keep-alives _check_alarm
        would send it. A plan limit stops those; _blocked's last look is enough, it looks again as one falls due."""
        now = time.time()
        left = costguard.cache_left(now, state.last_api_at, self.ttl)
        data = self._plan[1]
        if (
            not state.session_id
            or state.asleep
            or state.login_lost_at
            or (state.limit_until and not self._reserve)
            or state.limit_cut
            or state.context_tokens < self.cfg.wake_small
            or (data and usage.blocked(data) is not None)
        ):
            return left
        return costguard.warm_left(now, left, state.last_active, self.ttl, self._keepalive_window(state))

    async def _check_title(self, key: Key, state: ConvState) -> None:
        """Keep the topic's name showing its status. Only with its real name known (Telegram has no
        way to ask for it): a guessed one would overwrite what the user called it."""
        sess = self.sessions.get(key)
        state = sess.state if sess else state
        general = not key[1]
        if general and key[0] > 0:  # a private chat: no topic to rename
            return
        if general and not (state.title or "").startswith(HOME):  # the workdir's own, not a project's
            state.title = f"{HOME} {state.title or 'General'}"
        if not state.title or not self._assigned(key) or time.time() < self._titles_pause:
            return
        title = self._title(key, state)
        if title == state.shown_title:
            return
        try:
            if general:
                await self.app.bot.edit_general_forum_topic(key[0], name=title)
            else:
                await self.app.bot.edit_forum_topic(key[0], key[1], name=title)
        except RetryAfter as e:
            self._titles_pause = time.time() + float(e.retry_after)
            return
        except BadRequest as e:  # not modified, topic deleted, no permission: not worth insisting
            log.debug("could not rename topic %s: %s", key, e)
        state.shown_title = title
        self.store.put(key, state)

    async def _check_alarm(self, key: Key, state: ConvState) -> None:
        """Warn as the conversation's prompt cache nears its end (CACHE_ALARMS minutes before),
        or keep it warm instead, for a while after the conversation's last use (KEEPALIVE_HOURS)."""
        sess = self.sessions.get(key)
        state = sess.state if sess else state
        alarm = self.alarms.get(key)
        # Used again or reset: the cache is fresh. Compacted: there's nothing left to warn about.
        if alarm and (alarm["at"] != state.last_api_at or not state.context_tokens):
            await self._delete_alarm(key)
            alarm = None
        if state.asleep:  # /sleep: its cache may go
            if alarm:
                await self._delete_alarm(key)
            return
        if not state.session_id or not state.last_api_at or (sess and sess.pending) or not self._assigned(key):
            return
        if not state.context_tokens:
            return
        if state.login_lost_at or state.limit_cut:
            return
        now = time.time()
        left = costguard.cache_left(now, state.last_api_at, self.ttl)
        if self.cfg.limit_reserve and left > 0 and state.context_tokens >= self.cfg.wake_small:
            await self._reserving()  # it may keep this one warm until the reset
        if state.limit_until and not self._reserve:  # waiting for the limit itself
            return
        window = self._keepalive_window(state)
        if state.context_tokens >= self.cfg.wake_small and costguard.keeps_alive(
            now, left, state.last_active, self.ttl, window
        ):  # the cache won't expire yet: no alarms
            due = costguard.keepalive_due(now, left, state.last_active, self.ttl, window)
            if due and not await self._hard_blocked():
                await self._session(key).keepalive()
            return
        if left <= 0 and alarm and alarm["step"]:
            if await self._blocked():  # nothing to do about it until the limit resets
                await self._delete_alarm(key)
                self.alarms[key] = {"at": state.last_api_at, "step": 0, "msg_id": None}
                return
            await self._cache_expired(key, state)
            return
        step = costguard.alarm_step(left, self.ttl, self.cfg.cache_alarms, alarm and alarm["step"])
        if step is None or await self._blocked():  # no message could reach Claude in time anyway
            return
        await self._delete_alarm(key)
        calibration = await asyncio.to_thread(costguard.Calibration.from_log, self.cfg.state_dir / "usage.jsonl")
        est = costguard.estimate(state.context_tokens, True, self.ttl, calibration)
        mins = max(round(left / 60), 1)
        text = (
            f"⏳ <b>{mins} min</b> of cache left. After that the next message re-sends "
            f"{esc(costguard.format_estimate(est))}"
        )
        msg_id = await self._output(key).send_html(text)
        self.alarms[key] = {"at": state.last_api_at, "step": step, "msg_id": msg_id}

    async def _cache_expired(self, key: Key, state: ConvState) -> None:
        """The cache the alarms counted down is gone: say so, with the plan usage (free to fetch)."""
        await self._delete_alarm(key)
        self.alarms[key] = {"at": state.last_api_at, "step": 0, "msg_id": None}
        sess = self.sessions.get(key)
        asleep = "" if sess and sess.connected else ", Claude is asleep"
        text = f"🧊 Cache expired{asleep}. The next message re-sends {costguard.kilo(state.context_tokens)} tokens."
        if not self.cfg.api_key and not self._live_usage_on(key):  # General has it in its own message
            text += "\n\n" + await self._usage_text()
        await self._output(key).send_html(esc(text))

    async def _plan_data(self) -> dict | None:
        """The plan usage, fetched at most once a minute; None if unknown."""
        if self.cfg.api_key:
            return None
        async with self._plan_lock:
            at, data = self._plan
            if time.time() - at > 60:
                try:
                    data = await usage.fetch(self.cfg.cli_path or container.bundled_cli(), usagelog.FRESH)
                except Exception as e:
                    log.debug("plan usage not available: %s", e)
                    data = None
                if data and self.cfg.limit_reserve:
                    self._rates = await asyncio.to_thread(costguard.plan_rates, self.cfg.state_dir / "usage.jsonl")
                self._plan = (time.time(), data)
        return data

    async def _hard_blocked(self) -> bool:
        """Whether a plan limit itself stops Claude now: keep-alives can't go either."""
        data = await self._plan_data()
        return bool(data) and usage.blocked(data) is not None

    async def _blocked(self) -> bool:
        """Whether real work stops now: a plan limit, or the reserve kept for keep-alives before it."""
        return await self._hard_blocked() or await self._reserving() is not None

    async def _reserving(self) -> costguard.Reserve | None:
        """The reserve due now (see costguard.reserve), unless the user chose to spend it."""
        data = await self._plan_data()
        self._reserve = None
        if not self.cfg.limit_reserve or not data or usage.blocked(data) is not None:
            return None
        extra = data.get("extra_usage") or {}
        if extra.get("is_enabled") and (extra.get("utilization") or 0) < 100:  # going past it doesn't stop Claude
            return None
        limits = [
            (lim["kind"], lim.get("percent") or 0, usage.epoch(lim["resets_at"]))
            for lim in data.get("limits") or []
            if lim.get("kind") in costguard.RESERVE_KINDS and lim.get("resets_at")
        ]
        now = time.time()
        contexts = []
        for key, state in self.store.items():
            sess = self.sessions.get(key)
            state = sess.state if sess else state
            if (
                state.session_id
                and state.last_api_at
                and state.context_tokens >= self.cfg.wake_small
                and not state.login_lost_at
                and not state.limit_cut
                and not state.asleep
                and costguard.cache_left(now, state.last_api_at, self.ttl) > 0
                and self._assigned(key)
            ):
                contexts.append(state.context_tokens)
        found = costguard.reserve(now, limits, contexts, self.ttl, self._rates)
        if found and found.resets <= self._reserve_skip + 60:  # the user chose to spend this one
            return None
        self._reserve = found
        return found

    def _plan_resets(self) -> float | None:
        """When the limit _blocked last saw resets, or the one its reserve is for; None if unknown."""
        data = self._plan[1]
        iso = usage.blocked(data) if data else None
        if iso:
            return usage.epoch(iso)
        return self._reserve.resets if self._reserve else None

    def _keepalive_window(self, state: ConvState) -> float:
        """KEEPALIVE_HOURS, or up to the reset while the reserve keeps this conversation warm, or up to
        its alarm while one is set."""
        window = self.cfg.keepalive
        if self._reserve and state.context_tokens in self._reserve.contexts:  # not the ones it left out
            window = max(window, self._reserve.resets - state.last_active + self.ttl)
        # Asleep until an alarm: warm until it rings, if that costs less than writing the context then.
        now = time.time()
        rings = min((w["at"] for w in state.wakeups if w.get("at")), default=0.0)
        if rings > now and costguard.worth_keeping(now, rings, state.context_tokens, self.ttl):
            window = max(window, rings + WAKEUP_SLACK - state.last_active)
        return window

    async def _usage_text(self) -> str:
        try:
            return usage.render(await usage.fetch(self.cfg.cli_path or container.bundled_cli(), USAGE_FRESH))
        except usage.RateLimited as e:
            last = usage.last()
            if not last:
                return f"⚠️ Usage not available: {e}"
            ago = usage.ago(last[0])
            return f"{usage.render(last[1])}\n\n🕰 Reading from {ago}: {e}"
        except usage.Unavailable as e:
            return f"⚠️ Usage not available: {e}"
        except Exception as e:
            log.exception("usage failed")
            return f"⚠️ Could not fetch usage: {e}"

    def _live_usage_on(self, key: Key) -> bool:
        return key[1] is None and self.cfg.live_usage > 0 and not self.cfg.api_key

    async def _check_live_usage(self, key: Key, state: ConvState) -> None:
        """General, while its Claude sleeps: one message with the plan usage, edited in place every few
        minutes (no model call, no tokens). Taken down when Claude wakes; a new one at the bottom when it
        sleeps again."""
        if not self._live_usage_on(key):
            return
        sess = self.sessions.get(key)
        bot = self.app.bot
        if sess and (sess.connected or sess.pending):
            if state.live_usage_msg:
                try:
                    await bot.delete_message(key[0], state.live_usage_msg)
                except TelegramError as e:
                    log.debug("could not delete the live usage: %s", e)
                state.live_usage_msg, state.live_usage_at = None, 0.0
                self.store.put(key, state)
            return
        now = time.time()
        if state.live_usage_msg and now - state.live_usage_at < self.cfg.live_usage:
            return
        every = usage._duration(self.cfg.live_usage)
        stamp = f"🔄 {datetime.now(timezone.utc):%H:%M} UTC, every {every} while Claude sleeps"
        text = f"{await self._usage_text()}\n\n{stamp}"
        state.live_usage_at = now
        if state.live_usage_msg:
            try:
                await bot.edit_message_text(text, key[0], state.live_usage_msg)
                self.store.put(key, state)
                return
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    self.store.put(key, state)
                    return
                log.debug("live usage gone (%s), sending a new one", e)
            except TelegramError as e:
                log.debug("could not update the live usage: %s", e)
                return
        state.live_usage_msg = await self._output(key).send_html(esc(text), silent=True)
        self.store.put(key, state)

    async def _delete_alarm(self, key: Key) -> None:
        """Take down the conversation's last cache alarm: only the latest one says how things stand."""
        alarm = self.alarms.pop(key, None)
        if not alarm or not alarm["msg_id"]:
            return
        try:
            await self.app.bot.delete_message(key[0], alarm["msg_id"])
        except TelegramError as e:
            log.debug("could not delete the cache alarm: %s", e)

    async def _backfill(self, key: Key, state: ConvState) -> None:
        """Context size and last call time from the transcript, for state that lacks them."""
        context, mtime = await asyncio.to_thread(transcript_context, state.session_id)
        state.context_tokens = state.context_tokens or context
        state.last_api_at = state.last_api_at or mtime
        self.store.put(key, state)

    async def _cmd_help(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        cmds = "\n".join(f"/{name}  {desc}" for name, desc in COMMANDS)
        await self._output(key).notice(
            f"Claude Code over Telegram v{__version__}\n"
            f"working in: {self._where(key)}\n\n"
            "Write to talk to Claude; send files and it gets them too.\n\n"
            f"{cmds}\n\n"
            "Other /commands are passed to Claude (e.g. /compact).\n"
            "Parallel conversations: one per Telegram topic, each with its own /cwd.\n\n"
            f"{titles.LEGEND}"
        )

    def _subdirs(self) -> list[str]:
        return sorted(
            p.name for p in self.cfg.workdir.iterdir() if p.is_dir() and not p.name.startswith(".")
        )

    async def _cmd_cwd(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if key[1] is None:
            await self._output(key).notice(
                f"This chat works in {self.cfg.workdir}. Folders are picked per topic "
                "(one first-level folder of the workdir each)."
            )
            return
        if ctx.args:
            await self._set_cwd(key, " ".join(ctx.args))
            return
        current = self._state(key).cwd if self._assigned(key) else None
        where = f"Working in <b>{self._rel(current)}</b>. " if current else ""
        await self._folder_picker(key, f"{where}Pick a folder (starts a new conversation):", current)

    async def _folder_picker(self, key: Key, prompt: str, current: str | None = None) -> None:
        # callback_data is capped at 64 bytes: longer names must be typed with /cwd <dir>.
        names = [n for n in self._subdirs() if len(f"cwd:{n}".encode()) <= 64]
        if not names:
            await self._output(key).notice(f"⚠️ {self.cfg.workdir} has no folders to pick from.")
            return
        mark = lambda n: "● " if str(self.cfg.workdir / n) == current else ""  # noqa: E731
        buttons = [InlineKeyboardButton(f"{mark(n)}📁 {n}", callback_data=f"cwd:{n}") for n in names[:90]]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        await self._output(key).send_html(prompt, reply_markup=InlineKeyboardMarkup(rows))

    async def _set_cwd(self, key: Key, target: str) -> None:
        path = self.cfg.workdir / target.strip().strip("/")
        if "/" in target.strip().strip("/") or not self._valid_cwd(key, path):
            await self._output(key).notice(f"⚠️ {target} is not a first-level folder of {self.cfg.workdir}")
            return
        old = self._state(key)
        sess = self.sessions.pop(key, None)
        if sess:
            await sess.close()
        # A new directory means a new conversation; display preferences carry over.
        state = ConvState(
            cwd=str(path), mode=old.mode, model=old.model, tools=old.tools, title=old.title, advanced=dict(old.advanced)
        )
        # The new conversation gets them.
        state.held, state.limit_until, state.limit_auto = old.held, old.limit_until, old.limit_auto
        state.login_lost_at, state.agent_sends = old.login_lost_at, old.agent_sends
        state.login_retry_at, state.login_retries = old.login_retry_at, old.login_retries
        self.store.put(key, state)
        if old.prompt:
            try:
                await self.app.bot.edit_message_reply_markup(key[0], old.prompt["msg_id"], reply_markup=None)
            except TelegramError:
                pass
        msg = f"📁 Working in {self._rel(state.cwd)} (new conversation)"
        if any(s.state.cwd == state.cwd for k, s in self.sessions.items() if k != key):
            msg += "\n⚠️ Another conversation is also working in this directory."
        await self._output(key).notice(msg)
        if self._dockered(path) and path.name not in self.folder_images:
            await self._image_picker(key, f"New folder {esc(path.name)}: which image do its containers run?")
        for text, ids in self.no_folder.pop(key, []):
            await self._submit(key, text, ids)
        await self._release(key)

    def _dockered(self, cwd: Path) -> bool:
        return bool(self.cfg.docker and self.images and self.cfg.projects.folder(cwd.name).sandbox)

    async def _image_picker(self, key: Key, prompt: str) -> None:
        current = self.folder_images.get(Path(self._state(key).cwd).name, "basic")
        buttons = [
            InlineKeyboardButton(("● " if k == current else "") + label, callback_data=f"image:{k}")
            for k, label in IMAGE_LABELS.items()
        ]
        await self._output(key).send_html(prompt, reply_markup=InlineKeyboardMarkup([buttons]))

    async def _cmd_image(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/image: which image this folder's containers run; buttons to change it."""
        key = self._key(update)
        cwd = Path(self._state(key).cwd)
        if not self._assigned(key) or not self._dockered(cwd):
            await self._output(key).notice("This conversation doesn't run in a container.")
            return
        await self._image_picker(key, f"Image for {esc(cwd.name)}'s containers:")

    async def _on_image(self, key: Key, query, kind: str) -> None:
        await query.answer()
        await query.edit_message_reply_markup(None)
        cwd = Path(self._state(key).cwd)
        if kind not in IMAGE_LABELS or not self._assigned(key) or not self._dockered(cwd):
            return
        changed = self.folder_images.get(cwd.name, "basic") != kind
        self.folder_images[cwd.name] = kind
        self.folder_images_path.write_text(json.dumps(self.folder_images, indent=1, sort_keys=True))
        note = ""
        if changed:
            # Its next start takes it up; the container itself is replaced once nothing runs in it.
            sess = self.sessions.get(key)
            if sess and sess.pending:
                note = " From Claude's next start (it's working now)."
            elif sess:
                self.sessions.pop(key)
                await sess.close()
        await self._output(key).notice(f"{IMAGE_LABELS[kind]} image for {cwd.name}.{note}")

    async def _on_topic_created(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A new topic named like a folder of the workdir works there; otherwise ask for one."""
        key = self._key(update)
        name = update.effective_message.forum_topic_created.name.strip()
        self._set_title(key, name)
        match = next((n for n in self._subdirs() if n.lower() == name.lower()), None)
        if match:
            await self._set_cwd(key, match)
        elif key not in self.no_folder:
            await self._ready(key)

    async def _on_topic_edited(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        name = update.effective_message.forum_topic_edited.name
        if name:  # None when only the icon changed
            self._set_title(self._key(update), titles.plain(name.strip()))

    def _set_title(self, key: Key, title: str) -> None:
        """Remembered to name the conversation's container (from its next start) and its topic."""
        state = self._state(key)
        state.title = title
        state.shown_title = None
        self.store.put(key, state)

    def _learn_title(self, key: Key, msg) -> None:
        """Topics older than the bot's knowing their names: messages in one point at its creation."""
        created = msg.reply_to_message and msg.reply_to_message.forum_topic_created
        if created and key[1] and not self._state(key).title:
            self._set_title(key, created.name)

    async def _cmd_new(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if not await self._ready(key):
            return
        await self._new(key)
        await self._release(key)

    async def _new(self, key: Key) -> None:
        sess = self.sessions.pop(key, None)
        if sess:
            await sess.close()
        state = self._state(key)
        state.session_id = None
        state.limit_cut = state.asleep = False  # that work stays in the old conversation
        state.cost_usd = 0.0
        state.context_tokens = state.after_compact = 0
        state.last_api_at = 0.0
        self.store.put(key, state)
        await self._output(key).notice(f"🆕 New conversation in {state.cwd}")

    async def _cmd_sleep(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/sleep: done with this conversation for now. Its process stops and its cache is let go
        (no warnings, keep-alives or alarms); the next message wakes it up as any asleep one."""
        key = self._key(update)
        if not await self._ready(key):
            return
        out = self._output(key)
        sess = self.sessions.get(key)
        state = sess.state if sess else self._state(key)
        if sess and sess.pending:
            await out.notice("⚠️ Claude is still working: /stop it first, or wait.")
            return
        if not state.session_id:
            await out.notice("Nothing to put to sleep: there's no conversation here yet.")
            return
        self.sessions.pop(key, None)
        if sess:
            await sess.close()
        await self._delete_alarm(key)
        dropped, waiting = len(state.wakeups), len(state.for_alarm)
        state.asleep, state.wakeups, state.for_alarm = True, [], []
        self.store.put(key, state)
        alarms = f" Its {dropped} alarm{'s' * (dropped > 1)} won't ring." if dropped else ""
        if waiting:
            alarms += f" Dropped {waiting} message{'s' * (waiting > 1)} waiting for it."
        await out.notice(
            f"💤 Asleep: no more cache warnings or keep-alives here, its cache may go.{alarms} "
            "Your next message wakes it up."
        )

    async def _cmd_alarm(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/alarm <when> [every <interval> | daily] <text>: the user's own alarm, which tells Claude the text."""
        key = self._key(update)
        if not await self._ready(key):
            return
        out = self._output(key)
        state = self._state(key)
        now = time.time()
        try:
            at, every, reason = _parse_alarm(list(ctx.args or []), now)
            if len(esc(reason)) > AGENT_TEXT_LIMIT:
                raise ValueError(f"Too long: at most {AGENT_TEXT_LIMIT} characters.")
            if len([w for w in state.wakeups if w.get("user")]) >= USER_ALARMS_MAX:
                raise ValueError(f"There are already {USER_ALARMS_MAX} of your alarms here; /alarms to cancel some.")
        except ValueError as e:
            await out.notice(str(e))
            return
        wake_id = secrets.token_hex(6)
        repeats = f", then every {_span(every)}" if every else ""
        html = f"⏰ <b>Your alarm: {_clock(at)}{repeats}</b>\n<pre>{esc(reason)}</pre>"
        state.wakeups.append(
            {
                "id": wake_id,
                "reason": reason,
                "minutes": max(1, round((at - now) / 60)),
                "cwd": state.cwd,
                "asked_at": now,
                "at": at,
                "html": html,
                "user": True,
                **({"every": every, "times": None, "rung": 0} if every else {}),
            }
        )
        self.store.put(key, state)
        cancel = InlineKeyboardButton("🔕 Cancel", callback_data=f"wakeup:{wake_id}:cancel")
        await out.send_html(html, reply_markup=InlineKeyboardMarkup([[cancel]]))

    async def _cmd_alarms(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/alarms: the alarms asked for or set here, each with a button to cancel it."""
        key = self._key(update)
        state = self._state(key)
        if not state.wakeups:
            await self._output(key).notice("No alarms here.")
            return
        lines, rows = ["⏰ <b>Alarms</b>"], []
        for n, item in enumerate(sorted(state.wakeups, key=lambda w: w["at"] or float("inf")), 1):
            when = f"rings at {_clock(item['at'])}" if item["at"] else "waiting for your OK"
            when = ("yours, " if item.get("user") else "") + when
            repeats = f", {_repeats(item)} (rung {item['rung']})" if item.get("every") else ""
            lines.append(f"{n}. {when}{repeats}\n<i>{esc(item['reason'][:300])}</i>")
            rows.append([InlineKeyboardButton(f"🔕 Cancel {n}", callback_data=f"wakeup:{item['id']}:cancel")])
        await self._output(key).send_html("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))

    async def _cmd_wake(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/wake: ring the next alarm now, and with it the messages that waited for it."""
        key = self._key(update)
        if not await self._ready(key):
            return
        state = self._state(key)
        approved = [w for w in state.wakeups if w.get("at") and not w.get("user")]
        if not approved:
            await self._output(key).notice("Nothing to wake: no alarm is set here.")
            return
        item = min(approved, key=lambda w: w["at"])
        item["at"], item["forced"] = time.time(), True
        self.store.put(key, state)
        await self._check_wakeups(key, state)

    async def _cmd_resume(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/list shows the last few conversations here, /older more of them; /resume <n|id> switches to one."""
        key = self._key(update)
        if not await self._ready(key):
            return
        older = bool(update.effective_message and (update.effective_message.text or "").startswith("/older"))
        await self._list(key, ctx.args or [], older)

    async def _list(self, key: Key, args: list[str], older: bool = False) -> None:
        state = self._state(key)
        sessions = await history.recent(state.cwd, history.LIMIT if older or args else history.SHORT)
        if args:
            found = history.find(sessions, args[0])
            if found:
                await self._resume(key, found.session_id)
                await self._release(key)
            else:
                await self._output(key).notice(f"⚠️ No conversation {args[0]} here; /older shows them.")
            return
        if not sessions:
            await self._output(key).notice(f"No past conversations in {self._where(key)}.")
            return
        buttons = [
            InlineKeyboardButton(str(i), callback_data=f"resume:{s.session_id}") for i, s in enumerate(sessions, 1)
        ]
        rows = [buttons[i : i + 5] for i in range(0, len(buttons), 5)]
        footer = history.OLDER_FOOTER
        if not older and len(sessions) >= history.SHORT:  # maybe more: offer them
            rows.append([InlineKeyboardButton("📜 Older ones", callback_data="older:")])
            footer = history.FOOTER
        await self._output(key).send_html(
            history.render(sessions, state.session_id, self._where(key), footer),
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def _resume(self, key: Key, session_id: str) -> None:
        out = self._output(key)
        state = self._state(key)
        if session_id == state.session_id:
            await out.notice("Already in that conversation.")
            return
        if any(s.state.session_id == session_id for k, s in self.sessions.items() if k != key):
            await out.notice("⚠️ That conversation is open in another topic; /new there first.")
            return
        info = next((s for s in await history.recent(state.cwd, history.LIMIT) if s.session_id == session_id), None)
        if info is None:
            await out.notice("⚠️ That conversation is no longer here.")
            return
        sess = self.sessions.pop(key, None)
        if sess:
            await sess.close()
        state.session_id = session_id
        state.limit_cut = state.asleep = False  # that work stays in the old conversation
        state.cost_usd = await asyncio.to_thread(transcript_cost, session_id)
        state.context_tokens, state.last_api_at = await asyncio.to_thread(transcript_context, session_id)
        state.after_compact = 0
        state.last_active = time.time()
        self.store.put(key, state)
        await self._output(key).notice(
            f"⏪ Resumed: {history.title(info)}\n"
            "Your next message continues it. Don't use it in the terminal at the same time."
        )

    async def _cmd_tools(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if not await self._ready(key):
            return
        sess = self._session(key)
        if ctx.args:
            await self._set_tools(sess, ctx.args[0])
            return
        await self._send_picker(key, "tools")

    async def _set_tools(self, sess: Session, level: str) -> None:
        if level not in TOOL_LEVELS:
            await sess.out.notice(f"Unknown level {level}. Options: {', '.join(TOOL_LEVELS)}")
            return
        sess.state.tools = sess.out.tools = level
        sess.save()
        await sess.out.notice(f"Tool activity: {TOOL_LEVELS[level]}")

    async def _cmd_mode(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if not await self._ready(key):
            return
        sess = self._session(key)
        if ctx.args:
            await self._set_mode(sess, ctx.args[0])
            return
        await self._send_picker(key, "mode")

    async def _set_mode(self, sess: Session, mode: str) -> None:
        if mode not in MODES:
            await sess.out.notice(f"Unknown mode {mode}. Options: {', '.join(MODES)}")
            return
        try:
            await sess.set_mode(mode)
        except Exception as e:
            log.exception("set_mode failed")
            await sess.out.notice(f"⚠️ Could not change mode: {e}")
            return
        await sess.out.notice(f"🔐 Permission mode: {mode}")

    async def _cmd_stop(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await self._stop(self._key(update))

    async def _stop(self, key: Key) -> bool:
        """Interrupts Claude and drops what waits for it; False if there was nothing to stop."""
        sess = self.sessions.get(key)
        running, dropped = await sess.stop() if sess else (False, 0)
        state = self._state(key)
        cut = state.limit_cut
        state.limit_auto, state.login_lost_at = "", 0.0  # with nothing waiting, the next message finds out
        state.login_retry_at, state.login_retries = 0.0, 0
        if state.held or cut or state.for_alarm:  # held back by a warning, a plan limit or an alarm: dropped too
            dropped += len(state.held) + len(state.for_alarm)
            state.held, state.limit_cut, state.for_alarm = [], False, []
            self.store.put(key, state)
        await self._drop_prompt(key)
        if not running:
            # When a turn was running, its end reports "Stopped" itself.
            msg = f"🛑 Dropped {dropped} queued message(s)" if dropped else "Nothing to stop"
            if cut:
                msg = "🛑 Claude won't carry on with the work the limit cut short" + (
                    f"\nDropped {dropped} queued message(s)" if dropped else ""
                )
            await self._output(key).notice(msg)
        elif dropped:
            await self._output(key).notice(f"Dropped {dropped} queued message(s)")
        return bool(running or dropped or cut)

    async def _cmd_voice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/voice: how to talk with Claude."""
        out = self._output(self._key(update))
        if not self.voice:
            await out.notice("Voice is not installed: pip install -r requirements-voice.txt, then restart the bot")
            return
        await out.notice(
            "🎙 Send a voice message and Claude answers with another; type to go back to text.\n"
            "🚗 The hands-free app does it by itself, for the car: see Voice in the README."
        )

    async def _cmd_model(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if not await self._ready(key):
            return
        if ctx.args:
            await self._set_model(key, ctx.args[0])
            return
        await self._send_picker(key, "model")

    async def _set_model(self, key: Key, model: str) -> None:
        sess = self._session(key)
        try:
            await sess.set_model(None if model == "default" else model)
        except Exception as e:
            log.exception("set_model failed")
            await sess.out.notice(f"⚠️ Could not change model: {e}")
            return
        await sess.out.notice(f"🧠 Model: {model} (applies from the next message)")

    async def _cmd_catchup(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/catchup [auto|compact|ask]: whether the conversation goes on by itself when a plan limit lifts."""
        key = self._key(update)
        if not await self._ready(key):
            return
        if ctx.args:
            await self._set_catchup(key, ctx.args[0].lower())
            return
        await self._send_picker(key, "catchup")

    def _picker(self, key: Key, what: str) -> tuple[str, list[tuple[str, str]]]:
        """The choices of /tools, /mode, /model or /catchup: a heading and (label, value), the current one marked."""
        state = self._state(key)
        if what == "tools":
            heading, current, options = "Tool activity", state.tools, TOOL_LEVELS.items()
        elif what == "mode":
            current = state.mode or self.cfg.permission_mode
            heading, options = "Permission mode", [(m, f"{m}: {desc}") for m, desc in MODES.items()]
        elif what == "model":
            current = state.model or "default"
            heading, options = "Model", [*MODELS.items(), ("default", "Default (Claude Code's choice)")]
        else:
            heading, current = "After a plan limit", state.catchup
            options = [(arg, CATCHUP_BUTTONS[value]) for arg, value in CATCHUP_ARGS.items()]
            current = next(arg for arg, value in CATCHUP_ARGS.items() if value == current)
        shown = dict(options).get(current, current)
        choices = [(f"{'● ' if v == current else ''}{label}", v) for v, label in options]
        return f"{heading}: <b>{esc(shown)}</b>", choices

    async def _send_picker(self, key: Key, what: str) -> None:
        heading, choices = self._picker(key, what)
        buttons = [[InlineKeyboardButton(label, callback_data=f"{what}:{v}")] for label, v in choices]
        await self._output(key).send_html(heading, reply_markup=InlineKeyboardMarkup(buttons))

    async def _set(self, key: Key, what: str, value: str) -> None:
        """What a button of a picker (/tools, /mode, /model, /catchup or /menu) chose."""
        if what == "catchup":
            await self._set_catchup(key, value)
        else:
            if what == "model":
                await self._set_model(key, value)
                return
            setter = {"tools": self._set_tools, "mode": self._set_mode}[what]
            await setter(self._session(key), value)

    def _menu(self, key: Key) -> tuple[str, InlineKeyboardMarkup]:
        """/menu's main page: the settings, each opening its choices, then the commands."""
        settings = []
        for what, icon in (("model", "🧠"), ("tools", "🛠"), ("mode", "🔐"), ("catchup", "⏰")):
            heading, _ = self._picker(key, what)
            value = re.sub(r"<[^>]+>", "", heading.partition(": ")[2])
            settings.append(InlineKeyboardButton(f"{icon} {value}", callback_data=f"menu:{what}"))
        icon = ADVANCED["advisor"][0]
        settings.insert(1, InlineKeyboardButton(f"{icon} {self._advanced_shown(key, 'advisor')}",
                                                callback_data="menu:adv.advisor"))
        settings.append(InlineKeyboardButton("🔧 Advanced", callback_data="menu:advanced"))
        rows = [settings[:2], settings[2:4], settings[4:]] + [
            [InlineKeyboardButton(label, callback_data=f"menu:{cmd}") for label, cmd in row] for row in MENU_ACTIONS
        ]
        return f"⚙️ {esc(self._where(key))}", InlineKeyboardMarkup(rows)

    async def _cmd_menu(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        text, markup = self._menu(key)
        await self._output(key).send_html(text, reply_markup=markup)

    async def _on_menu(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE, key: Key, query, rest: str) -> None:
        """A /menu button: a setting's page and back, a choice (then back to the main page), or a command."""
        await query.answer()
        page, _, value = rest.partition("=")
        if page == "close":
            await query.edit_message_reply_markup(None)
            return
        if page == "advanced" or page.startswith("adv."):
            if not await self._ready(key):
                return
            name = page.removeprefix("adv.")
            if value:
                await self._set_advanced(key, name, value)
            # A choice goes back to the settings, but tools are toggled on their own page.
            if value and name == "advisor":
                text, markup = self._menu(key)
            elif page == "advanced" or (value and name != "block"):
                text, markup = self._advanced_page(key)
            else:
                text, markup = self._advanced_picker(key, name)
            try:
                await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            except BadRequest as e:
                log.debug("menu not edited: %s", e)
            return
        if page in ("model", "tools", "mode", "catchup"):
            if not await self._ready(key):
                return
            if value:
                await self._set(key, page, value)
            else:
                heading, choices = self._picker(key, page)
                rows = [[InlineKeyboardButton(label, callback_data=f"menu:{page}={v}")] for label, v in choices]
                rows.append([InlineKeyboardButton("‹ Back", callback_data="menu:main")])
                markup = InlineKeyboardMarkup(rows)
                await query.edit_message_text(heading, parse_mode=ParseMode.HTML, reply_markup=markup)
                return
        elif page in MENU_COMMANDS:
            await getattr(self, f"_cmd_{MENU_COMMANDS[page]}")(update, ctx)
        text, markup = self._menu(key)
        try:
            await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        except BadRequest as e:  # unchanged: Telegram refuses an edit to the same thing
            log.debug("menu not edited: %s", e)

    def _advanced_shown(self, key: Key, name: str) -> str:
        """What an /advanced setting is now, as its picker labels it."""
        value = self._state(key).advanced.get(name, "")
        labels = dict(ADVANCED[name][2])
        if name == "block":
            return ", ".join(t for t in value.split(",") if t) or labels["-"]
        return labels.get(value or "-", value)

    def _advanced_page(self, key: Key) -> tuple[str, InlineKeyboardMarkup]:
        """/advanced: each setting with its value, opening its choices."""
        rows = [
            [InlineKeyboardButton(f"{icon} {title}: {self._advanced_shown(key, n)}", callback_data=f"menu:adv.{n}")]
            for n, (icon, title, _) in ADVANCED.items()
            if n != "advisor"
        ]
        rows.append([InlineKeyboardButton("‹ Back", callback_data="menu:main")])
        text = "🔧 <b>Advanced</b>\nChanges start Claude again (resuming) before the next message."
        return text, InlineKeyboardMarkup(rows)

    def _advanced_picker(self, key: Key, name: str) -> tuple[str, InlineKeyboardMarkup]:
        icon, title, options = ADVANCED[name]
        current = self._state(key).advanced.get(name, "")
        if name == "block":
            on = set(current.split(","))
            marks = {v: ("✅ " if v in on else "▫️ ") if v != "-" else "" for v, _ in options}
        else:
            marks = {v: "● " if v == (current or "-") else "" for v, _ in options}
        rows = [[InlineKeyboardButton(marks[v] + label, callback_data=f"menu:adv.{name}={v}")] for v, label in options]
        back = "menu:main" if name == "advisor" else "menu:advanced"
        rows.append([InlineKeyboardButton("‹ Back", callback_data=back)])
        return f"{icon} {title}: <b>{esc(self._advanced_shown(key, name))}</b>", InlineKeyboardMarkup(rows)

    async def _cmd_advanced(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/advanced [setting value]: effort, thinking, fallback model, advisor, limits and blocked tools."""
        key = self._key(update)
        if not await self._ready(key):
            return
        if len(ctx.args or []) == 2:
            await self._set_advanced(key, ctx.args[0].lower(), ctx.args[1])
            return
        text, markup = self._advanced_page(key)
        await self._output(key).send_html(text, reply_markup=markup)

    async def _set_advanced(self, key: Key, name: str, value: str) -> None:
        out = self._output(key)
        if name not in ADVANCED:
            await out.notice(f"Unknown setting {name}. Options: {', '.join(ADVANCED)}")
            return
        icon, title, options = ADVANCED[name]
        values = [v for v, _ in options]
        if value.lower() in ("default", "none", "off", "no") and not (name == "thinking" and value == "off"):
            value = "-"
        state = self._state(key)
        current = state.advanced.get(name, "")
        if name == "block" and value != "-":
            tool = next((t for t in values if t.lower() == value.lower()), None)
            if tool is None:
                await out.notice(f"Unknown tool {value}. Options: {', '.join(values[1:])}")
                return
            on = [t for t in current.split(",") if t]
            on = [t for t in on if t != tool] if tool in on else [*on, tool]
            value = ",".join(t for t in values if t in on) or "-"
        elif name in ("turns", "budget") and value != "-":
            try:
                ok = (int(value) if name == "turns" else float(value)) > 0
            except ValueError:
                ok = False
            if not ok:
                await out.notice(f"{title}: a number above 0, or none")
                return
        elif value not in values:
            await out.notice(f"Unknown choice {value}. Options: {', '.join(values)}")
            return
        if value == "-":
            state.advanced.pop(name, None)
        else:
            state.advanced[name] = value
        self.store.put(key, state)
        if sess := self.sessions.get(key):
            sess.restart_later()
        await out.notice(f"{icon} {title}: {self._advanced_shown(key, name)} (applies from the next message)")

    async def _set_catchup(self, key: Key, arg: str) -> None:
        value = {**CATCHUP_ARGS, "on": "send", "off": "", "no": ""}.get(arg)
        if value is None:
            await self._output(key).notice("Unknown choice. Options: auto, compact, ask")
            return
        state = self._state(key)
        state.catchup = value
        if state.limit_until:  # a limit already stops it: this one too
            state.limit_auto = value
        self.store.put(key, state)
        await self._output(key).notice(f"⏰ After a plan limit: {CATCHUP[value]}")

    async def _cmd_status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        sess = self.sessions.get(key)
        state = sess.state if sess else self._state(key)
        if state.login_retry_at:
            mins = max(0, int(state.login_retry_at - time.time()) // 60)
            activity = f"turned down by Anthropic's servers, trying again in {mins} min"
        elif state.login_lost_at:
            activity = "waiting for /login"
        elif state.limit_until:
            activity = "stopped by a plan limit" + (", goes on when it lifts" if state.limit_auto else "")
        elif not sess or not sess.pending:
            activity = "idle"
        elif sess.waiting:
            activity = "waiting for your permission"
        else:
            activity = "working"
        queued = (sess.queued if sess else 0) + len(state.held)
        lines = [
            f"📊 v{__version__}",
            f"working in: {self._where(key)}",
            f"conversation: {state.session_id or 'new'}",
            f"mode: {state.mode or self.cfg.permission_mode}",
            f"model: {(sess and sess.model) or state.model or 'default'}",
            f"state: {activity}" + (f", {queued} queued" if queued else ""),
            f"tools: {state.tools}",
            f"after a plan limit: {CATCHUP[state.catchup]}",
        ]
        lines += [f"{ADVANCED[n][1].lower()}: {self._advanced_shown(key, n)}" for n in ADVANCED if n in state.advanced]
        try:
            context = await sess.context_usage() if sess else None
        except Exception:
            log.exception("context usage failed")
            context = None
        if context:
            used, total = context["totalTokens"] // 1000, context["maxTokens"] // 1000
            lines.append(f"context: {context['percentage']:.0f}% ({used}k / {total}k tokens)")
        await self._output(key).notice("\n".join(lines))

    async def _cmd_tldr(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/tldr: the TLDR.md Claude keeps at the root of this conversation's folder."""
        key = self._key(update)
        path = Path(self._state(key).cwd) / TLDR_FILE
        try:
            text = path.read_text(errors="replace").strip()
        except OSError:
            text = ""
        if len(text) > TLDR_MAX:
            text = text[:TLDR_MAX].rstrip() + "\n…"
        if text:
            await self._output(key).text(f"📝 {text}")  # it's Markdown: shown formatted
        else:
            await self._output(key).notice(f"No {TLDR_FILE} in {self._where(key)} yet: ask Claude to write one.")

    async def _cmd_cost(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        sess = self.sessions.get(key)
        state = sess.state if sess else self._state(key)
        last = f"\nlast turn: ${sess.last_turn_cost:.4f}" if sess and sess.last_turn_cost is not None else ""
        await self._output(key).notice(
            f"💰 This conversation: ${state.cost_usd:.4f}{last}\n"
            "API-price estimate; on a Claude subscription it counts against your plan limits instead."
        )

    async def _cmd_login(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        if self.cfg.api_key:
            await self._output(key).notice("⚠️ This bot uses an API key, not a Claude login.")
            return
        if self.login:
            self.login.close()
        self.login = login.Login(self.cfg.cli_path or container.bundled_cli(), key)
        try:
            url = await self.login.start()
        except (OSError, login.LoginError) as e:
            await self._output(key).notice(f"⚠️ Could not start the login: {e}")
            return
        await self._output(key).send_html(
            f'🔑 <a href="{esc(url)}">Sign in to Claude here</a>, then send me the code the page shows '
            "(in this topic, within 10 minutes). It goes to the login, not to Claude."
        )

    async def _finish_login(self, key: Key, code: str) -> None:
        try:
            await self.login.finish(code)
        except login.LoginError as e:
            await self._output(key).notice(f"⚠️ The login failed: {e}. /login tries again.")
            return
        await self._output(key).notice("✅ Logged in to Claude. What was waiting for it goes in a moment.")

    async def _cmd_usage(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        text = await self._usage_text()
        wait = usage.retry_at() - time.time()
        if wait > 0 and not usage.fresh(USAGE_FRESH):
            if key not in self._usage_later:
                self._usage_later[key] = asyncio.create_task(self._send_usage_later(key))
            text += "\n\n⏳ I'll send a fresh reading here as soon as the endpoint allows it."
        await self._output(key).notice(text)

    async def _cmd_usagechart(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """/usagechart: the weeks of the plan's weekly limits one over the other, from their reset;
        /usagechart session [days]: the 5-hour session over the last days (7)."""
        key = self._key(update)
        out = self._output(key)
        args = [a.lower() for a in ctx.args or []]
        session = bool(args) and args[0] == "session"
        try:
            days = min(max(int(args[1]), 1), usagehist.CHART_DAYS - 1) if session and len(args) > 1 else 7
        except ValueError:
            await out.notice("/usagechart session takes a number of days, e.g. /usagechart session 3")
            return
        try:
            if session:
                png = await asyncio.to_thread(usagehist.session_chart, usage.history, days)
            else:
                png = await asyncio.to_thread(usagehist.weekly_chart, usage.history)
        except Exception as e:
            log.exception("usage chart failed")
            await out.notice(f"⚠️ Could not draw the chart: {e}")
            return
        if not png:
            await out.notice("📉 Not enough readings yet: the bot keeps one every few minutes from now on.")
            return
        path = self.cfg.state_dir / "usage_chart.png"
        path.write_bytes(png)
        caption = (f"📈 5-hour session, last {days} day{'s' * (days > 1)}" if session
                   else "📈 Weekly limits, week by week (/usagechart session for the 5-hour one)")
        await out.send_path(path, caption=caption)

    async def _send_usage_later(self, key: Key) -> None:
        """/usage while the endpoint was rate-limited: the reading, once it lets the bot ask."""
        try:
            while True:
                await asyncio.sleep(max(usage.retry_at() - time.time(), 0) + 1)
                try:
                    await usage.fetch(self.cfg.cli_path or container.bundled_cli(), USAGE_FRESH)
                except usage.RateLimited:
                    continue
                except Exception:
                    pass  # the reading below says what went wrong
                break
            await self._output(key).notice(await self._usage_text())
        finally:
            self._usage_later.pop(key, None)

    async def _cmd_server(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        key = self._key(update)
        try:
            text = await server.render([Path("/"), self.cfg.workdir, Path(self._state(key).cwd)])
        except server.Unavailable as e:
            text = f"⚠️ Server status not available: {e}"
        except Exception as e:
            log.exception("server status failed")
            text = f"⚠️ Could not read server status: {e}"
        await self._output(key).notice(text)

    async def _on_button(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query.from_user or query.from_user.id not in self.cfg.allowed_user_ids:
            await query.answer()
            return
        key = self._key(update)
        kind, _, rest = (query.data or "").partition(":")
        if kind == "perm":
            req_id, _, choice = rest.partition(":")
            ok = await permissions.resolve(self._output(key), req_id, choice)
            await query.answer(None if ok else "This request is no longer active")
            if not ok:
                await query.edit_message_reply_markup(None)
        elif kind == "agent":
            await self._on_agent_send(key, query, rest)
        elif kind == "wakeup":
            await self._on_wakeup(key, query, rest)
        elif kind == "newer":
            await self._on_newer_model(key, query, rest)
        elif kind == "cwd":
            await query.answer()
            await query.edit_message_reply_markup(None)
            await self._set_cwd(key, rest)
        elif kind == "image":
            await self._on_image(key, query, rest)
        elif kind == "menu":
            await self._on_menu(update, ctx, key, query, rest)
        elif kind == "wake":  # the wake picker of 2.12 and before
            await query.answer("This prompt has expired")
            await query.edit_message_reply_markup(None)
        elif kind in ("tools", "model", "mode", "resume", "older", "guard", "catchup") and not await self._ready(key):
            await query.answer()
        elif kind == "older":
            await query.answer()
            await query.edit_message_reply_markup(None)
            await self._list(key, [], older=True)
        elif kind == "resume":
            await query.answer()
            await query.edit_message_reply_markup(None)
            await self._resume(key, rest)
            await self._release(key)
        elif kind == "guard":
            await self._on_guard(key, query, rest)
        elif kind in ("tools", "model", "catchup", "mode"):
            await query.answer()
            await query.edit_message_reply_markup(None)
            await self._set(key, kind, rest)
        else:
            await query.answer()

    async def _on_stranger(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        user, msg = update.effective_user, update.effective_message
        if user and user.id == self.app.bot.id and msg and msg.forum_topic_created:
            return  # a topic of ours, for a message to an agent: set up when it was created
        if user and user.id == self.app.bot.id and msg and msg.forum_topic_edited:
            # The service message for a rename of ours: the topic's name already says it all.
            try:
                await msg.delete()
            except TelegramError as e:
                log.debug("could not delete the rename notice: %s", e)
            return
        # Logged so the owner can find their own id; nothing is sent back.
        log.warning("ignored update from user id=%s username=%s", user and user.id, user and user.username)

    async def _shutdown(self, app: Application) -> None:
        if self._alarm_task:
            self._alarm_task.cancel()
        if self.voice:
            await self.voice.close()
        for sess in self.sessions.values():
            await sess.close()

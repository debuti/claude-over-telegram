"""Tools Claude gets for talking back through Telegram (an in-process MCP server)."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from . import history
from .output import TelegramOutput

log = logging.getLogger(__name__)

SERVER = "telegram"
SEND_FILE = f"mcp__{SERVER}__send_file"
LIST_AGENTS = f"mcp__{SERVER}__list_agents"
SEND_TO_AGENTS = f"mcp__{SERVER}__send_to_agents"
SET_ALARM = f"mcp__{SERVER}__set_alarm"
LIST_ALARMS = f"mcp__{SERVER}__list_alarms"
CANCEL_ALARM = f"mcp__{SERVER}__cancel_alarm"
SEARCH_HISTORY = f"mcp__{SERVER}__search_history"
READ_HISTORY = f"mcp__{SERVER}__read_history"
ALARM_MAX_MINUTES = 92 * 24 * 60  # three months
# A recurring alarm: how often it may ring, at most and at least, and how many times.
ALARM_EVERY_MIN, ALARM_EVERY_MAX = 15, ALARM_MAX_MINUTES
ALARM_TIMES_MAX = 100
MAX_UPLOAD = 50 * 1024 * 1024  # Bot API limit for files sent by bots

SEND_FILE_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "File to send; relative paths are resolved against the working directory.",
        },
        "caption": {"type": "string", "description": "Optional short text shown under the file."},
    },
    "required": ["path"],
}


SEND_TO_AGENTS_SCHEMA = {
    "type": "object",
    "properties": {
        "to": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Projects to write to, as list_agents names them.",
        },
        "text": {"type": "string", "description": "The message, self-contained: its readers don't know your context."},
    },
    "required": ["to", "text"],
}


SET_ALARM_SCHEMA = {
    "type": "object",
    "properties": {
        "minutes": {
            "type": "integer",
            "minimum": 1,
            "maximum": ALARM_MAX_MINUTES,
            "description": "How long from now to be woken up.",
        },
        "reason": {
            "type": "string",
            "description": "What to do when it rings (e.g. 'check the test run in job.log'); shown to the user "
            "and given back to you then.",
        },
        "every_minutes": {
            "type": "integer",
            "minimum": ALARM_EVERY_MIN,
            "maximum": ALARM_EVERY_MAX,
            "description": "Optional: after it first rings, ring again this often (e.g. 1440 for daily), "
            "until the user cancels it or it has rung `times` times.",
        },
        "times": {
            "type": "integer",
            "minimum": 2,
            "maximum": ALARM_TIMES_MAX,
            "description": "Optional, with every_minutes: how many times it rings in all, the first included.",
        },
        "hibernate": {
            "type": "boolean",
            "description": "Default true: your process ends until it rings and the user's messages wait for it, "
            "for when you have nothing to do but wait (a job running). false: a plain reminder; you aren't "
            "stopped and the user's messages reach you as usual (a reminder days away, a later check).",
        },
    },
    "required": ["minutes", "reason"],
}


@dataclass
class Alarms:
    """What the bot offers a conversation for its own alarms. Both raise ValueError if the request makes no sense."""

    # (minutes, reason, every_minutes, times, hibernate) -> what became of it.
    ask: Callable[[int, str, int | None, int | None, bool], Awaitable[str]]
    overview: Callable[[], str]
    cancel: Callable[[str], Awaitable[str]]  # (id, as overview shows it) -> what became of it


@dataclass
class Agents:
    """What the bot offers a conversation for reaching the agents of other projects."""

    overview: Callable[[], str]
    # (projects, text) -> what became of it. Raises ValueError if the request makes no sense.
    send: Callable[[list[str], str], Awaitable[str]]


def _result(text: str, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "is_error": error}


def make_server(
    out: TelegramOutput,
    cwd: Path,
    agents: Agents | None = None,
    alarms: Alarms | None = None,
    session: Callable[[], str | None] = lambda: None,
):
    @tool(
        "send_file",
        "Send a file from this machine to the user's Telegram chat (images are shown inline). "
        "Use it whenever the user asks for a file, or when a file is the clearest way to deliver a result.",
        SEND_FILE_SCHEMA,
    )
    async def send_file(args: dict[str, Any]) -> dict[str, Any]:
        path = (cwd / Path(args["path"]).expanduser()).resolve()
        if not path.is_file():
            return _result(f"No such file: {path}", error=True)
        size = path.stat().st_size
        if size > MAX_UPLOAD:
            return _result(f"{path} is {size // (1024 * 1024)} MB; Telegram bots can send at most 50 MB.", error=True)
        try:
            await out.send_path(path, args.get("caption") or "")
        except Exception as e:
            log.exception("send_file failed")
            return _result(f"Telegram rejected the file: {e}", error=True)
        shown = f"{size} bytes" if size < 1024 else f"{size // 1024} KB"
        return _result(f"Sent {path.name} ({shown}) to the user.")

    @tool(
        "list_agents",
        "List the other projects, each with its own agent, and how each one stands.",
        {"type": "object", "properties": {}},
    )
    async def list_agents(args: dict[str, Any]) -> dict[str, Any]:
        return _result(agents.overview())

    @tool(
        "send_to_agents",
        "Send a message to the agents of other projects, in their Telegram topics. This returns at once: "
        "the message goes when the user approves it with a button, which may take hours. You only hear "
        "back if they refuse it or it can't be delivered, so don't wait and don't send it again. Agents "
        "answer later, if at all, as a new message to you.",
        SEND_TO_AGENTS_SCHEMA,
    )
    async def send_to_agents(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return _result(await agents.send(args["to"], args["text"]))
        except ValueError as e:
            return _result(str(e), error=True)

    @tool(
        "set_alarm",
        "Ask to be woken up later with a message, instead of checking on something over and over (a test "
        "run, a build, a deploy), or to be reminded of something later. This returns at once: the alarm is "
        "set only if the user approves it with a button. Once it's approved, unless hibernate is false, the "
        "bot ends your process, so anything you run that isn't detached (setsid nohup) stops: start the job "
        "detached first, then ask, then end your turn; the user's messages wait for the alarm meanwhile. "
        "With hibernate false nothing stops and their messages reach you as usual. When it rings "
        "you get a message with the reason. With every_minutes it rings again and again (a daily check, a "
        "watch every few hours) until the user cancels it or it has rung `times` times; the user's messages "
        "reach you between rings as usual, they don't wait for it.",
        SET_ALARM_SCHEMA,
    )
    async def set_alarm(args: dict[str, Any]) -> dict[str, Any]:
        try:
            every, times = args.get("every_minutes"), args.get("times")
            return _result(
                await alarms.ask(
                    int(args["minutes"]),
                    str(args["reason"]),
                    int(every) if every else None,
                    int(times) if times else None,
                    args.get("hibernate", True) is not False,
                )
            )
        except (ValueError, TypeError) as e:
            return _result(str(e), error=True)

    @tool(
        "list_alarms",
        "List this conversation's alarms: id, when each rings (or that it still waits for the user's "
        "approval) and its reason.",
        {"type": "object", "properties": {}},
    )
    async def list_alarms(args: dict[str, Any]) -> dict[str, Any]:
        return _result(alarms.overview())

    @tool(
        "cancel_alarm",
        "Cancel one of the alarms you asked for in this conversation, set or still waiting for approval, by "
        "its id in list_alarms. It's done at once and the user is told. If a new alarm replaces it, cancel "
        "the old one only once list_alarms shows the new one approved: the user may refuse it.",
        {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    )
    async def cancel_alarm(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return _result(await alarms.cancel(str(args["id"])))
        except ValueError as e:
            return _result(str(e), error=True)

    @tool(
        "search_history",
        "Search this project's past conversations with the user (this one before it was compacted, too) "
        "for messages holding all the given words, case aside; only what the user and you wrote, not tool "
        "output. Use it when you lack the context of something done or agreed before, before asking the "
        "user. Each hit shows the conversation id and message number to read around it with read_history.",
        {"type": "object", "properties": {"words": {"type": "string"}}, "required": ["words"]},
    )
    async def search_history(args: dict[str, Any]) -> dict[str, Any]:
        return _result(await asyncio.to_thread(history.search, str(cwd), str(args["words"]), session()))

    @tool(
        "read_history",
        "Read one of this project's past conversations (its id or a prefix of it, as search_history shows), "
        "from message number start on, a few thousand words at a time.",
        {
            "type": "object",
            "properties": {"conversation": {"type": "string"}, "start": {"type": "integer", "minimum": 1}},
            "required": ["conversation"],
        },
    )
    async def read_history(args: dict[str, Any]) -> dict[str, Any]:
        start = int(args.get("start") or 1)
        return _result(await asyncio.to_thread(history.read, str(cwd), str(args["conversation"]), start))

    tools = [send_file, list_agents, send_to_agents] if agents else [send_file]
    tools += [search_history, read_history]
    if alarms:
        tools += [set_alarm, list_alarms, cancel_alarm]
    return create_sdk_mcp_server(SERVER, tools=tools)

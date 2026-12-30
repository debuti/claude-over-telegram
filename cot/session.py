"""One Claude Code conversation, driven through the Agent SDK.

Incoming user messages go into a queue; a single consumer task feeds them to
Claude one turn at a time; those that come while a turn runs are handed to it
mid-turn, and Claude Code reads them before its next step. A reader task forwards everything Claude says, also
the turns it starts on its own (a background job finishing, a Monitor event),
which would otherwise wait unread and come out as the reply to the next message.
"""

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from claude_agent_sdk import (
    TERMINAL_TASK_STATUSES,
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from . import container, costguard, permissions, tg_tools
from .config import REPO_DIR
from .jail import make_connector_hook, make_hook
from .output import TelegramOutput
from .store import ConvState

log = logging.getLogger(__name__)

# What the bot adds to every conversation's system prompt, kept in the repo for the user to edit.
# Read on each start of Claude, so an edit applies from the next one (and costs one cold cache).
# Its "## In a Docker container" section goes only to those running in one, {cpus} and {memory} filled in.
INNER_AGENTS_PROMPT = REPO_DIR / "claude-for-inner-agents.md"
DOCKER_SECTION = "## In a Docker container"


# Every API call re-reads the start of the context, so leave out what can't be used from Telegram:
# the account's claude.ai connectors and the skills for a desktop, browser or terminal UI.
CLI_SETTINGS = {
    # Past conversations stay two years (not 30 days): agents look back at them with search_history.
    "cleanupPeriodDays": 730,
    # Off unless projects.toml gives the folder some (connectors = [...]).
    "disableClaudeAiConnectors": True,
    "skillOverrides": {
        name: "off"
        for name in (
            "artifact-emulator",
            "built-in-browser",
            "chrome-browser",
            "computer-use",
            "docs",
            "google-workspace",
            "import-memory",
            "morning",
            "keybindings-help",
            "plugin-authoring",
        )
    },
}
# Background tasks (a command run with run_in_background) keep the process up until they end,
# this long at most: the process is what tells Claude they ended.
TASK_WAIT = 6 * 60 * 60
# Telegram splits long texts into several messages: wait this long after the last one
# so they reach Claude as a single turn. Messages sent during a turn merge too.
GATHER_SECONDS = 3.0
# Put to sleep for an alarm: how long the running turn gets to end on its own before it's
# interrupted, and then how long the interrupt gets.
SLEEP_GRACE = 60.0
SLEEP_INTERRUPT = 30.0

# What a keep-alive turn sends: as short an answer as possible, and nothing done.
KEEPALIVE_PROMPT = (
    "[Automatic keep-alive from the Telegram bot, to keep the prompt cache warm. The user is "
    "away. Do nothing and reply with just: ok]"
)

OnState = Callable[[ConvState], None]


def idle_disconnect() -> int:
    """Seconds without activity after which the Claude process stops; the next message resumes it.

    Subscription logins get a 1-hour prompt cache (API keys a 5-minute one), so the process lives
    up to just before it expires: until then the next message reads the context from the cache,
    and a long one can still compact cheaply before the process stops.
    """
    return 30 * 60 if os.environ.get("ANTHROPIC_API_KEY") else 55 * 60


TOKEN_KINDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def _command_output(msg) -> bool:
    """The echo of a local command, e.g. "Set model to…" when the model changes: not part of any turn."""
    return (
        isinstance(msg, UserMessage)
        and isinstance(msg.content, str)
        and msg.content.lstrip().startswith("<local-command-")
    )


def _transcripts(session_id: str) -> list[Path]:
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return list((config_dir / "projects").glob(f"*/{session_id}.jsonl"))


def _transcript_exists(session_id: str) -> bool:
    return bool(_transcripts(session_id))


def transcript_context(session_id: str) -> tuple[int, float]:
    """(context tokens at the last answer, epoch seconds of the transcript's last write).

    For a resumed conversation or state saved before 2.13, which don't know them. The context
    is what the main thread's last call sent (subagents run in their own context). (0, 0.0)
    if the transcript can't be read: its format is the CLI's, not a promise.
    """
    context, mtime = 0, 0.0
    try:
        for path in _transcripts(session_id):
            mtime = max(mtime, path.stat().st_mtime)
            with path.open(errors="ignore") as f:
                for line in f:
                    if '"compact_boundary"' not in line and ('"assistant"' not in line or '"usage"' not in line):
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if e.get("subtype") == "compact_boundary":  # what came before is no longer sent
                        context = 0
                    usage = (e.get("message") or {}).get("usage") if e.get("type") == "assistant" else None
                    if usage and not e.get("isSidechain"):
                        context = sum(usage.get(k) or 0 for k in TOKEN_KINDS[:3])
    except Exception:
        log.warning("could not read the transcript of %s", session_id, exc_info=True)
    return context, mtime


def transcript_cost(session_id: str) -> float:
    """What the CLI says the session has cost so far: the total it resumes counting from."""
    cost = 0.0
    for path in _transcripts(session_id):
        with path.open(errors="ignore") as f:
            for line in f:
                if '"cost-state"' in line:
                    try:
                        cost = json.loads(line).get("totalCostUSD", cost)
                    except ValueError:
                        pass
    return cost


class Session:
    def __init__(
        self,
        state: ConvState,
        *,
        out: TelegramOutput,
        on_state: OnState,
        default_mode: str,
        cli_path: str | None,
        cli_env: dict[str, str],
        sandbox_bash: bool,
        connectors: tuple[str, ...] = (),
        compact_at: int = 0,
        compact_asleep: int = 0,
        ttl: int = 3600,
    ):
        self.state = state
        self.out = out
        self._sandbox_bash = sandbox_bash
        self._connectors = connectors  # claude.ai connectors its Claude may use (projects.toml)
        self._on_state = on_state
        self._default_mode = default_mode
        self._cli_path = cli_path
        self._cli_env = cli_env
        self._ttl = ttl  # seconds the prompt cache lives (costguard.cache_ttl)
        self._compact_at = compact_at  # context size (tokens) that compacts before the next turn; 0: never
        self._compact_asleep = compact_asleep  # context size that compacts before the process stops; 0: never
        self.compact_next = False  # compact before the next turn whatever the size
        self._compacting = False
        self._keepalive = False  # the running turn only keeps the cache warm: nothing to show
        self._measure_compacted = False  # the next answer tells how much compaction left
        # Items are {"text", "ids"}: ids of the Telegram messages, to acknowledge them.
        self._queue: asyncio.Queue[dict] = asyncio.Queue()
        self._gathered: list[dict] = []  # taken from the queue, waiting for the rest
        self.on_delivered: Callable[[list[int]], Awaitable[None]] | None = None
        self.on_active: Callable[[], None] | None = None  # Claude started a turn on its own
        self.on_turn_start: Callable[[], None] | None = None
        # The turn's cost, tokens and API calls, for the usage log.
        self.on_turn_end: Callable[[dict], Awaitable[None]] | None = None
        self.on_turn_failed: Callable[[], None] | None = None  # ended without a result
        # A plan limit stopped Claude: the messages it didn't get to, when it resets (if known)
        # and whether it cut Claude's work short.
        self.on_limited: Callable[[list[dict], float | None, bool], Awaitable[None]] | None = None
        self.on_login_lost: Callable[[list[dict], bool], Awaitable[None]] | None = None
        self.agents: tg_tools.Agents | None = None  # the other projects' agents, to write to them
        self.alarms: tg_tools.Alarms | None = None  # its alarms: ask the user for one, see them, cancel them
        self._sent: set[tuple[tuple[int, ...], str]] = set()  # what send has taken, to spot it again
        self._client: ClaudeSDKClient | None = None
        self._task: asyncio.Task | None = None
        self.busy = False
        self.waiting = False  # blocked on a permission prompt
        self.model: str | None = None  # model actually answering, as reported by Claude
        self.last_turn_cost: float | None = None
        self._stopping = False
        self._reader: asyncio.Task | None = None
        self._turn_done: asyncio.Future | None = None  # the user's turn, until its result
        self._last_activity = time.monotonic()
        self._tasks: set[str] = set()  # background tasks still running
        self._login_lost = self._compact_error = False  # what the last turn hit
        self._turn_ok = False  # the last turn ended without an error or being stopped
        self._logging: set[asyncio.Task] = set()
        self._fresh = False  # no turn yet in this Claude process
        self._probe: dict | None = None  # the running turn's cache measurements, for the usage log
        self._limit_hit = False  # the running turn was turned down by a plan limit
        self._fed = False  # this turn has had messages handed to it as it ran
        self._limit_resets: float | None = None  # when, as far as Claude said
        self._handed_back = False  # a limit during this turn's compaction took its messages too
        self._worked = False  # the running turn got some answer from Claude
        self._running_as: str | None = None  # the container's name, if the topic is renamed after it starts
        self._reconnect = False  # /advanced changed: a new Claude process before the next turn

    def _set_waiting(self, value: bool) -> None:
        self.waiting = value

    def restart_later(self) -> None:
        """Options that only a new Claude process takes: it starts again (resuming) before the next turn."""
        self._reconnect = True

    def _advanced(self) -> dict:
        """/advanced's settings as ClaudeAgentOptions' arguments."""
        a = self.state.advanced
        thinking = {"adaptive": {"type": "adaptive"}, "off": {"type": "disabled"}}.get(a.get("thinking", ""))
        fallback = a.get("fallback") or None
        return {
            "effort": a.get("effort") or None,
            "thinking": thinking,
            # The CLI refuses a fallback that is the main model.
            "fallback_model": fallback if fallback != self.state.model else None,
            "max_turns": int(a["turns"]) if a.get("turns") else None,
            "max_budget_usd": float(a["budget"]) if a.get("budget") else None,
            # A stronger model the main one may consult (Claude Code's server-side advisor tool).
            "extra_args": {"advisor": a["advisor"]} if a.get("advisor") else {},
        }

    def _options(self) -> ClaudeAgentOptions:
        self._running_as = self._container_name()
        self._reconnect = False
        blocked = [t for t in self.state.advanced.get("block", "").split(",") if t]
        return ClaudeAgentOptions(
            cwd=self.state.cwd,
            resume=self.state.session_id,
            permission_mode=self.state.mode or self._default_mode,
            model=self.state.model,
            disallowed_tools=["AskUserQuestion", *blocked],
            **self._advanced(),
            # The SDK's 1 MB default per message is too small for image/PDF reads (base64).
            max_buffer_size=64 * 1024 * 1024,
            mcp_servers={
                tg_tools.SERVER: tg_tools.make_server(
                    self.out,
                    Path(self.state.cwd),
                    agents=self.agents,
                    alarms=self.alarms,
                    session=lambda: self.state.session_id,
                )
            },
            # send_to_agents and set_alarm are allowed here because they ask by themselves: permission
            # modes that approve on their own must not let an agent write to the others or wake unseen.
            allowed_tools=[tg_tools.SEND_FILE, tg_tools.LIST_AGENTS, tg_tools.SEND_TO_AGENTS, tg_tools.SET_ALARM,
                           tg_tools.LIST_ALARMS, tg_tools.CANCEL_ALARM, tg_tools.SEARCH_HISTORY,
                           tg_tools.READ_HISTORY],
            system_prompt={"type": "preset", "preset": "claude_code", "append": self._append_prompt()},
            settings=json.dumps(CLI_SETTINGS | {"disableClaudeAiConnectors": not self._connectors}),
            cli_path=self._cli_path,
            env={**self._cli_env, "COT_NAME": self._running_as},
            can_use_tool=permissions.make_can_use_tool(self.out, Path(self.state.cwd), self._set_waiting),
            hooks={"PreToolUse": [make_hook(Path(self.state.cwd))]
                   + ([make_connector_hook(self._connectors)] if self._connectors else [])},
            # Bash writes confined to cwd; needs working unprivileged bubblewrap on Linux.
            sandbox={"enabled": True, "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": False}
            if self._sandbox_bash
            else None,
        )

    def _append_prompt(self) -> str:
        text = INNER_AGENTS_PROMPT.read_text()
        common, _, docker = text.partition(DOCKER_SECTION)
        if not self._in_docker:
            return common.strip()
        gib = int(self._cli_env.get("COT_MEMORY") or 0) / 1024**3
        memory = f"{gib:g} GB" if gib else "limited"
        docker = docker.replace("{cpus}", self._cli_env.get("COT_CPUS", "a few")).replace("{memory}", memory)
        return f"{common.strip()}\n\n{DOCKER_SECTION}\n{docker.strip()}"

    def _container_name(self) -> str:
        """cot-<topic or folder>-<topic id>: tells conversations apart in docker ps."""
        return container.agent_name(self.state.title or Path(self.state.cwd).name, self.out.chat_id, self.out.thread_id)

    @property
    def container(self) -> str:
        """The container this conversation's Claude runs (or would run) in."""
        return self._running_as or self._container_name()

    @property
    def alarm_set(self) -> bool:
        """An approved alarm will wake it: what runs in its container (the tests it waits for) must live on."""
        return any(w.get("at") and not w.get("user") for w in self.state.wakeups)

    async def _end_process(self) -> None:
        """Claude's process goes; its container too, unless an alarm is set or something runs in it."""
        await self._disconnect()
        if self._in_docker:
            end = container.stop_claude if self.alarm_set else container.reap
            await asyncio.to_thread(end, self.container)

    async def _connect(self) -> None:
        client = ClaudeSDKClient(self._options())
        try:
            await client.connect()
        except Exception:
            # Only a session whose transcript is gone starts afresh: any other failure (the
            # CLI or its container not starting) must not cost the conversation its history.
            if not self.state.session_id or _transcript_exists(self.state.session_id):
                raise
            log.warning("resume of %s failed, starting a new session", self.state.session_id)
            self.state.session_id = None
            self.state.cost_usd = 0.0
            self.state.context_tokens = 0
            self.state.after_compact = 0
            self._on_state(self.state)
            client = ClaudeSDKClient(self._options())
            await client.connect()
        self._client = client
        self._fresh = True
        self._reader = asyncio.create_task(self._read(client))

    def start(self) -> None:
        # Messages left waiting when the bot last stopped go first.
        for item in self.state.pending:
            self._queue.put_nowait(item)
        self._task = asyncio.create_task(self._run())

    async def send(self, text: str, ids: list[int] | None = None) -> None:
        # The same Telegram message twice, by a route still unknown (2.24 on, after compacting first).
        # The stack in the log tells which one.
        sent = (tuple(ids or []), text)
        if ids and sent in self._sent:
            log.warning("message %s reached the session again, ignored", ids, stack_info=True)
            return
        self._sent.add(sent)
        item = {"text": text, "ids": ids or []}
        self.state.pending.append(item)
        self._on_state(self.state)
        await self._queue.put(item)

    async def keepalive(self) -> None:
        """Refresh the prompt cache with a tiny turn whose answer nobody sees.

        Not kept in state.pending: one lost in a restart has nothing to pass on.
        """
        if not self.pending:
            await self._queue.put({"text": KEEPALIVE_PROMPT, "ids": [], "keepalive": True})

    @property
    def pending(self) -> bool:
        """True while a turn runs or messages wait in the queue."""
        return self.busy or bool(self._gathered) or not self._queue.empty()

    @property
    def connected(self) -> bool:
        """True while a Claude process is up for this conversation."""
        return self._client is not None

    @property
    def queued(self) -> int:
        return self._queue.qsize() + len(self._gathered)

    async def stop(self) -> tuple[bool, int]:
        """Interrupt the running turn and drop queued messages.

        Returns (a turn was running, number of queued messages dropped).
        """
        dropped = len(self._gathered)
        self._gathered.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
            dropped += 1
        self.state.pending.clear()
        self._on_state(self.state)
        running = self.busy
        if running:
            self._stopping = True
            await permissions.cancel_for(self.out)
            if self._client:
                await self._client.interrupt()
        return running, dropped

    async def sleep(self, grace: float = SLEEP_GRACE) -> bool:
        """End the Claude process, and with it whatever it runs (background waits, polling loops).

        The running turn gets `grace` seconds to end, then it's interrupted. Not if messages
        are waiting for Claude by then, or reached it during the turn: someone is talking to it.
        True if no process is left.
        Jobs started detached (setsid nohup) live on; so does the conversation, resumed by the next message.
        """
        deadline = time.monotonic() + grace
        while self.busy and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        if self.busy and not self.queued and not self._fed:
            self._stopping = True
            await permissions.cancel_for(self.out)
            if self._client:
                await self._client.interrupt()
            deadline = time.monotonic() + SLEEP_INTERRUPT
            while self.busy and time.monotonic() < deadline:
                await asyncio.sleep(0.5)
        if self._client is None:
            return True
        if self.pending:
            return False
        await self._end_process()
        return True

    async def set_model(self, model: str | None) -> None:
        self.state.model = model
        self._on_state(self.state)
        if self._client:
            await self._client.set_model(model)

    async def context_usage(self) -> dict | None:
        """Context window usage, or None while no Claude process is running."""
        if not self._client or self.busy:
            return None
        return await self._client.get_context_usage()

    def save(self) -> None:
        self._on_state(self.state)

    async def set_mode(self, mode: str) -> None:
        self.state.mode = mode
        self._on_state(self.state)
        if self._client:
            await self._client.set_permission_mode(mode)

    async def close(self) -> None:
        await permissions.cancel_for(self.out)
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        await self._disconnect()
        if self._in_docker:
            await asyncio.to_thread(container.stop_claude, self.container)

    @property
    def _in_docker(self) -> bool:
        return "COT_IMAGE" in self._cli_env

    def _alive(self) -> bool:
        """False once the CLI process is gone (killed, crashed): the client can't be reused."""
        process = getattr(getattr(self._client, "_transport", None), "_process", None)
        return process is None or process.returncode is None

    async def _disconnect(self) -> None:
        if self._reader:
            self._reader.cancel()
            self._reader = None
        if self._client:
            try:
                await self._client.disconnect()
            except Exception:
                log.exception("disconnect failed")
            self._client = None
        self._tasks.clear()

    async def _run(self) -> None:
        while True:
            idle = time.monotonic() - self._last_activity
            # Claude working on its own (a turn it started, a background task): look again later.
            timeout = 60 if self.busy or self._tasks else max(idle_disconnect() - idle, 1)
            try:
                item = await asyncio.wait_for(self._queue.get(), timeout if self._client else None)
            except asyncio.TimeoutError:
                idle = time.monotonic() - self._last_activity
                if self.busy or idle < idle_disconnect() or (self._tasks and idle < TASK_WAIT):
                    continue
                if self._alive() and self._compacts_asleep():
                    self.busy = True
                    try:
                        size = self.state.context_tokens
                        await self.out.note(
                            f"🗜 Compacting the conversation ({size // 1000}k tokens of context) "
                            "before it goes to sleep…"
                        )
                        await self._compact()
                    except Exception:
                        log.exception("compaction before sleeping failed")
                    finally:
                        self.busy = False
                        self._stopping = False
                await self._end_process()
                continue
            items = await self._gather(item)
            if not items:  # dropped by /stop while gathering
                continue
            self.busy = True
            self._handed_back = False
            try:
                if self._client is not None and not self._alive():
                    log.warning("Claude exited between turns; reconnecting")
                    await self._disconnect()
                elif self._client is not None and self._reconnect:  # /advanced: options of a new process
                    await self._disconnect()
                if self._client is None:
                    await self._connect()
                if self._needs_compact() and not self._stopping:
                    size = self.state.context_tokens
                    await self.out.notice(f"🗜 Compacting the conversation ({size // 1000}k tokens of context) first…")
                    await self._compact()
                # /stop while connecting or compacting: the messages go too.
                if self._stopping or self._handed_back:
                    continue
                await self._turn(items)
                # A keep-alive brought the process back while it sleeps for an alarm: back to sleep.
                if self._keepalive and self.alarm_set and self._queue.empty() and not self._tasks:
                    await self._end_process()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.exception("turn failed")
                if self.on_turn_failed:
                    self.on_turn_failed()
                await self.out.notice(f"⚠️ Error: {e}")
                # Drop the client so the next message reconnects (resuming the session).
                await self._disconnect()
                await self.out.end_turn()
            finally:
                self._turn_done = None
                self.busy = False
                self._stopping = False
                self._keepalive = False

    def _needs_compact(self) -> bool:
        """Asked to, or the context has grown past compact_at: every call re-reads the whole
        context, so a long conversation costs more each message."""
        # One that compaction can't bring down much shouldn't compact on every message.
        floor = max(self._compact_at, 2 * self.state.after_compact)
        return self.compact_next or bool(self._compact_at and self.state.context_tokens >= floor)

    def _compacts_asleep(self) -> bool:
        """Now, while the cache still holds the context: once it expires compacting reads all of
        it at full price, about 4 times more (usage.jsonl, 2026-10-24 to 11-05)."""
        if costguard.is_cold(time.time(), self.state.last_api_at, self._ttl):
            return False
        return self._needs_compact() or bool(
            self._compact_asleep and self.state.context_tokens >= self._compact_asleep
        )

    async def _compact(self) -> None:
        self.compact_next = False
        self._compacting = True
        self._turn_ok = False
        try:
            await self._turn([{"text": "/compact", "ids": []}])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("compaction failed")
            if self.on_turn_failed:
                self.on_turn_failed()
            await self.out.notice(f"⚠️ Could not compact, going on without: {e}")
            if not self._alive():
                await self._disconnect()
                await self._connect()
        finally:
            self._compacting = False
            self._turn_done = None
        if self._turn_ok:  # a failed or stopped one left the context as it was
            self.state.context_tokens = 0
            self._measure_compacted = True
            self._on_state(self.state)

    async def _gather(self, first: dict) -> list[dict]:
        """The first message plus everything that follows it in quick succession."""
        self._gathered = [first]
        while True:
            try:
                item = await asyncio.wait_for(self._queue.get(), GATHER_SECONDS)
            except asyncio.TimeoutError:
                if self.busy:  # Claude working on a turn of its own: they all go when it ends
                    continue
                break
            self._gathered.append(item)  # after a /stop this starts afresh
        items, self._gathered = self._gathered, []
        # One taken from the queue just before a limit or a /stop took them all back isn't
        # in _gathered yet, so they missed it: it's no longer pending, and doesn't go.
        return [i for i in items if i.get("keepalive") or any(i is p for p in self.state.pending)]

    async def _turn(self, items: list[dict]) -> None:
        assert self._client
        # A message that came with a keep-alive refreshes the cache by itself.
        real = [item for item in items if not item.get("keepalive")]
        self._keepalive = not real
        items = real or items[:1]
        self._turn_done = asyncio.get_running_loop().create_future()
        self._limit_hit = self._login_lost = self._compact_error = self._worked = self._fed = False
        if not self._keepalive:  # keep-alives don't count as use: they stop some hours after it
            self.state.last_active = time.time()
        self._begin_turn()
        await self._client.query("\n\n".join(item["text"] for item in items))
        await self._delivered(items)
        # Messages sent while Claude works reach it at once: it reads them before its next step.
        feeder = None if self._keepalive or self._compacting else asyncio.create_task(self._feed(items))
        try:
            await self._turn_done
        finally:
            if feeder:
                feeder.cancel()
                try:
                    await feeder
                except asyncio.CancelledError:
                    pass
        if self._limit_hit:
            # Claude did nothing with them if it got no further than the limit: they go again.
            # If it did, it's its work that has to go on.
            own = not self._keepalive and not self._compacting
            await self._limited(items if own and not self._worked else [], cut=own and self._worked)
        elif self._login_lost:
            own = not self._keepalive and not self._compacting
            await self._without_login(items if own and not self._worked else [], cut=own and self._worked)
        elif self.state.limit_auto and not self._keepalive and not self._compacting:
            self.state.limit_auto = ""  # it got through: a later limit asks again
            self._on_state(self.state)

    async def _delivered(self, items: list[dict]) -> None:
        """Claude has them: no longer pending, and the user sees they arrived."""
        self.state.pending = [p for p in self.state.pending if p not in items]
        self._on_state(self.state)
        if self.on_delivered:
            await self.on_delivered([i for item in items for i in item["ids"]])

    def _blocked(self) -> bool:
        """The running turn can't take more: it's ending, or a limit or a lost login stopped it."""
        return bool(
            self._stopping or self._limit_hit or self._login_lost or self._limit_resets
            or self._turn_done is None or self._turn_done.done()
        )

    async def _feed(self, items: list[dict]) -> None:
        """Hand Claude, in the middle of its turn, what the user sends meanwhile.

        Claude Code reads them at its next step (between two tool calls); if the turn has none
        left they make a turn of their own, which the reader takes as one Claude started.
        They join `items`, so a limit hands them back with the rest.
        """
        try:
            while True:
                self._gathered = [await self._queue.get()]
                while True:
                    try:
                        self._gathered.append(await asyncio.wait_for(self._queue.get(), GATHER_SECONDS))
                    except asyncio.TimeoutError:
                        break
                new = [i for i in self._gathered if not i.get("keepalive")]
                if not new:  # a keep-alive is not needed while Claude works
                    self._gathered = []
                    continue
                if self._blocked():
                    return  # they wait for the consumer, like before
                self._gathered = []
                # Whole, even if the turn ends meanwhile: half handed over, they'd be lost or go twice.
                await asyncio.shield(self._hand_over(new, items))
        finally:
            # Not handed to Claude: back to the front of the queue, in order (a /stop emptied it).
            if self._gathered:
                rest = [self._queue.get_nowait() for _ in range(self._queue.qsize())]
                for item in self._gathered + rest:
                    self._queue.put_nowait(item)
                self._gathered = []

    async def _hand_over(self, new: list[dict], items: list[dict]) -> None:
        assert self._client
        await self._client.query("\n\n".join(item["text"] for item in new))
        items.extend(new)
        self._fed = True
        await self._delivered(new)

    async def _limited(self, turned_down: list[dict], cut: bool) -> None:
        """A plan limit stopped Claude: nothing queued can reach it, so the bot keeps it all."""
        self._limit_hit = False
        resets, self._limit_resets = self._limit_resets, None
        if self._compacting:  # still wanted once Claude can run again
            self.compact_next = True
        if not self.on_limited:
            return
        try:
            await self.on_limited(self._take_back(turned_down), resets, cut)
        except Exception:
            log.exception("could not report the plan limit")

    async def _without_login(self, turned_down: list[dict], cut: bool) -> None:
        """Claude's login has gone, and no message can reach it until it's back: the bot keeps them."""
        self._login_lost = False
        if self._compacting:  # still wanted once Claude can run again
            self.compact_next = True
        if not self.on_login_lost:
            return
        try:
            await self.on_login_lost(self._take_back(turned_down), cut)
        except Exception:
            log.exception("could not report the lost login")

    def _take_back(self, turned_down: list[dict]) -> list[dict]:
        """All that was going to Claude, out of the session, in order."""
        items, self.state.pending = turned_down + self.state.pending, []
        self._sent.clear()  # they'll come again, rightly
        self._handed_back = True
        self._gathered.clear()
        while not self._queue.empty():
            self._queue.get_nowait()
        return items

    def _begin_turn(self) -> None:
        """Note how the cache should stand, to check against what the turn's first call reports."""
        now, last, context = time.time(), self.state.last_api_at, self.state.context_tokens
        cold = not last or costguard.is_cold(now, last, self._ttl)
        self._probe = {
            "idle_s": round(now - last) if last else None,
            "fresh_process": self._fresh,
            "ttl_s": self._ttl,
            "context_before": context,
            "just_compacted": self._measure_compacted,  # a new summary: written, not read
            "first_call": None,
            "compactions": [],  # context sizes Claude compacted from by itself during the turn
            "estimated": round(costguard.estimate(context, cold, self._ttl).equivalent) if context else None,
        }
        self._fresh = False
        if self.on_turn_start:
            self.on_turn_start()

    def _probe_result(self) -> dict:
        """The probe for the usage log, flagging a cache that broke although it should have held."""
        probe, self._probe = self._probe or {}, None
        first, idle = probe.pop("first_call", None), probe.get("idle_s")
        broke = bool(
            first
            and idle is not None
            and idle < probe.get("ttl_s", self._ttl)
            and probe.get("context_before")
            and not probe.get("just_compacted")
            and first["write"] > first["read"]
        )
        if broke:
            log.warning(
                "cache break: %ss idle (TTL %ss, fresh process: %s), first call wrote %s and read %s tokens",
                idle, probe.get("ttl_s"), probe.get("fresh_process"), first["write"], first["read"],
            )
        return {**probe, "first_call": first, "cache_break": broke}

    async def _read(self, client: ClaudeSDKClient) -> None:
        """Forward all of Claude's output for as long as this process lives."""
        try:
            async for msg in client.receive_messages():
                self._last_activity = time.monotonic()
                if not self._keepalive:
                    self.state.last_active = time.time()  # saved with the turn's result
                if self._track_task(msg):  # bookkeeping, not a turn
                    continue
                # These also come between turns, which they don't start: no result would end it.
                aside = isinstance(msg, SystemMessage) or _command_output(msg)
                if not self.busy and not aside:  # a turn Claude started on its own
                    self.busy = True
                    self._begin_turn()
                    if self.on_active:
                        self.on_active()
                await self._handle(msg)
                if isinstance(msg, ResultMessage):
                    await self.out.end_turn()
                    if self._turn_done and not self._turn_done.done():
                        self._turn_done.set_result(None)
                    elif self._turn_done is None:
                        if self._limit_hit:
                            await self._limited([], cut=True)
                        elif self._login_lost:
                            await self._without_login([], cut=True)
                        self.busy = False
                        self._stopping = False
            raise ConnectionError("Claude stopped")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if self._turn_done and not self._turn_done.done():
                self._turn_done.set_exception(e)
            else:
                log.warning("Claude's output ended between turns: %s", e)
                self.busy = False

    def _track_task(self, msg) -> bool:
        if isinstance(msg, RateLimitEvent):
            info = msg.rate_limit_info
            self._limit_resets = info.resets_at if info.status == "rejected" else None
        elif isinstance(msg, TaskStartedMessage):
            self._tasks.add(msg.task_id)
        elif isinstance(msg, (TaskNotificationMessage, TaskUpdatedMessage)):
            if msg.status in TERMINAL_TASK_STATUSES:
                self._tasks.discard(msg.task_id)
        else:
            return False
        return True

    async def _compacted(self, data: dict) -> None:
        """Claude compacted on its own (CLAUDE_CODE_AUTO_COMPACT_WINDOW), maybe in the middle of a turn."""
        meta = data.get("compact_metadata") or data.get("compactMetadata") or {}
        if self._compacting or meta.get("trigger") == "manual":  # our own /compact reports itself
            return
        size = meta.get("pre_tokens") or meta.get("preTokens") or self.state.context_tokens
        if self._probe is not None:
            self._probe["compactions"].append(size)
        self._measure_compacted = True  # the next answer tells how much it left
        await self.out.notice(f"🗜 Claude compacted the conversation ({size // 1000}k tokens of context) to go on")

    def _compact_failed(self, msg: AssistantMessage) -> bool:
        """A failed /compact doesn't end as an error; all that tells is what it says."""
        said = " ".join(block.text for block in msg.content if isinstance(block, TextBlock))
        if "Error during compaction" not in said:
            return False
        self._compact_error = True
        self._login_lost = self._login_lost or "authenticate" in said
        return True

    async def _handle(self, msg) -> None:
        if isinstance(msg, AssistantMessage):
            nested = msg.parent_tool_use_id is not None
            if not nested and msg.error == "rate_limit":
                self._limit_hit = True
            elif not nested and msg.error == "authentication_failed":
                self._login_lost = True
            elif not nested and self._compacting and self._compact_failed(msg):
                pass
            elif not nested:
                self._worked = True
            if not nested and msg.usage and not msg.error:  # an error's are all 0: no call was made
                u = msg.usage
                self.state.context_tokens = sum(u.get(k) or 0 for k in TOKEN_KINDS[:3])
                # The main thread's cache lives on from its last call (subagents have their own).
                self.state.last_api_at = time.time()
                if self._probe is not None and self._probe["first_call"] is None:
                    self._probe["first_call"] = {
                        "read": u.get("cache_read_input_tokens") or 0,
                        "write": u.get("cache_creation_input_tokens") or 0,
                        "input": u.get("input_tokens") or 0,
                    }
                if self._measure_compacted:
                    self.state.after_compact, self._measure_compacted = self.state.context_tokens, False
            if not nested and msg.model and not msg.model.startswith("<"):
                self.model = self.state.last_model = msg.model
            for block in msg.content:
                if self._keepalive:
                    continue
                if isinstance(block, TextBlock) and block.text.strip() and not nested:
                    await self.out.text(block.text)
                elif isinstance(block, ToolUseBlock):
                    await self.out.tool_use(block.name, block.input, nested)
        elif isinstance(msg, SystemMessage) and msg.subtype == "compact_boundary":
            await self._compacted(msg.data)
        elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, ToolResultBlock) and not self._stopping and not self._keepalive:
                    await self.out.tool_result(block.content, bool(block.is_error))
        elif isinstance(msg, ResultMessage):
            if msg.session_id and msg.session_id != self.state.session_id:
                self.state.session_id = msg.session_id
                self._on_state(self.state)
            # total_cost_usd covers the whole session, earlier processes included (a resume
            # carries the total over), so it is the conversation's cost as it stands.
            if msg.total_cost_usd is not None:
                self.last_turn_cost = max(msg.total_cost_usd - self.state.cost_usd, 0.0)
                self.state.cost_usd = msg.total_cost_usd
            self._on_state(self.state)  # with the context size and last call time
            if self.on_turn_end:
                u = msg.usage or {}
                entry = {
                    "session": msg.session_id,
                    "cost": self.last_turn_cost if msg.total_cost_usd is not None else None,
                    "turns": msg.num_turns,
                    "seconds": round(msg.duration_ms / 1000),
                    "tokens": {k: u.get(k) for k in TOKEN_KINDS},
                    "by": "compact" if self._compacting else "keepalive" if self._keepalive
                    else "user" if self._turn_done else "claude",
                    "context_tokens": self.state.context_tokens,
                    **self._probe_result(),
                }
                task = asyncio.create_task(self.on_turn_end(entry))
                self._logging.add(task)
                task.add_done_callback(self._logging.discard)
            stopped = self._stopping or (msg.terminal_reason or "").startswith("aborted")
            hit = self._limit_hit or self._login_lost
            self._turn_ok = not stopped and not msg.is_error and not hit and not self._compact_error
            if stopped:
                await self.out.notice("🛑 Stopped")
            elif msg.is_error and not hit:  # Claude has said which limit, and until when
                detail = "; ".join(msg.errors or []) or msg.subtype
                await self.out.notice(f"⚠️ Claude ended with an error: {detail}")

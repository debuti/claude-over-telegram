"""Button presses that survive Telegram's flood control and its hiccups.

Every topic is the same chat for Telegram, which limits how much goes to a chat: with many
conversations at once an edit is often refused for some seconds. What a button does must not
depend on that, nor may its message keep buttons that are already decided.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

log = logging.getLogger(__name__)

ATTEMPTS = 10
Where = tuple[int, int]  # chat, message

_latest: dict[Where, object] = {}  # the edit under way on each message: a newer one replaces it
_tasks: set[asyncio.Task] = set()


async def _try(where: Where, call: Callable[[], Awaitable], fallback: Callable[[], Awaitable] | None,
               attempt: int) -> float | None:
    """One attempt at an edit: how long to wait before the next one, or None if there is nothing left to do."""
    try:
        await call()
    except RetryAfter as e:
        log.info("buttons of message %s: flood control, again in %s s", where[1], e.retry_after)
        return float(e.retry_after) + 0.5
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return None
        log.warning("could not edit message %s: %s", where[1], e)
        if fallback:
            return await _try(where, fallback, None, attempt)
    except NetworkError as e:
        log.info("buttons of message %s: %s, trying again", where[1], e)
        return float(min(2**attempt, 60))
    except TelegramError as e:
        log.warning("could not edit message %s: %s", where[1], e)
    return None


async def edit(where: Where, call: Callable[[], Awaitable], fallback: Callable[[], Awaitable] | None = None,
               strip: bool = False) -> None:
    """Edit a message with buttons. Never raises: refused for now, it's tried again in the background.

    fallback: tried if Telegram rejects the edit itself. strip: it only takes the buttons off, so
    it's not needed if another edit of the message is under way.
    """
    if strip and where in _latest:
        return
    me = _latest[where] = object()

    def done() -> None:
        if _latest.get(where) is me:
            del _latest[where]

    async def again(delay: float) -> None:
        try:
            for attempt in range(1, ATTEMPTS):
                await asyncio.sleep(delay)
                if _latest.get(where) is not me:
                    return
                if (wait := await _try(where, call, fallback, attempt)) is None:
                    return
                delay = wait
            log.warning("gave up editing message %s", where[1])
        finally:
            done()

    try:
        delay = await _try(where, call, fallback, 0)
    except BaseException:
        done()
        raise
    if delay is None or _latest.get(where) is not me:
        done()
        return
    task = asyncio.create_task(again(delay))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


class Press:
    """A callback query whose answer and edits never fail, so that they can't stop what the button does."""

    def __init__(self, query):
        self._query = query
        self.data = query.data
        self.message = getattr(query, "message", None)
        chat, msg_id = getattr(self.message, "chat", None), getattr(self.message, "message_id", None)
        self._where: Where = (chat.id, msg_id) if chat and msg_id else (0, id(query))

    async def answer(self, text: str | None = None) -> None:
        try:
            await self._query.answer(text)
        except TelegramError as e:  # pressed too long ago, say
            log.info("could not answer a button: %s", e)

    async def edit_message_reply_markup(self, reply_markup=None) -> None:
        await edit(self._where, lambda: self._query.edit_message_reply_markup(reply_markup), strip=not reply_markup)

    async def edit_message_text(self, text: str, reply_markup=None, **kwargs) -> None:
        await edit(
            self._where,
            lambda: self._query.edit_message_text(text, reply_markup=reply_markup, **kwargs),
            fallback=lambda: self._query.edit_message_reply_markup(reply_markup),
        )

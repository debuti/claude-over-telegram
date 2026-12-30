"""Buttons under flood control: what they do is done once, and their message ends up without them."""

import asyncio
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, RetryAfter, TimedOut

from cot import permissions, presses
from tests.test_wakeups import ME, ask, bot, button  # noqa: F401


class Query:
    """A press whose calls to Telegram fail with the given errors before they work."""

    def __init__(self, data, edits=(), answers=(), msg_id=5):
        self.data, self.from_user = data, SimpleNamespace(id=7)
        self.message = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=msg_id)
        self.edit_errors, self.answer_errors = list(edits), list(answers)
        self.answered, self.shown = [], []

    async def answer(self, text=None):
        if self.answer_errors:
            raise self.answer_errors.pop(0)
        self.answered.append(text)

    async def edit_message_text(self, text, reply_markup=None, **kwargs):
        if self.edit_errors:
            raise self.edit_errors.pop(0)
        self.shown.append((text, reply_markup))

    async def edit_message_reply_markup(self, markup):
        await self.edit_message_text(None, markup)


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """No real waiting; what would have been waited is kept."""
    slept, sleep = [], asyncio.sleep

    async def fast(delay):
        slept.append(delay)
        await sleep(0)

    monkeypatch.setattr(presses, "asyncio", SimpleNamespace(sleep=fast, create_task=asyncio.create_task))
    presses._latest.clear()
    return slept


async def settle():
    while presses._tasks:
        await asyncio.gather(*presses._tasks)
    assert not presses._latest


def run(bot, *queries):  # noqa: F811
    async def go():
        for query in queries:
            await bot._on_button(SimpleNamespace(callback_query=query), None)
        await settle()

    asyncio.run(go())


def test_allowed_alarm_loses_its_buttons_after_a_flood(bot, waits):  # noqa: F811
    ask(bot)
    query = Query(button(bot.asked[0]), edits=[RetryAfter(30), TimedOut(), RetryAfter(3)])
    run(bot, query)
    assert bot._state(ME).wakeups[0]["at"]
    assert waits == [30.5, 2.0, 3.5]
    [(text, markup)] = query.shown
    assert "Allowed" in text and button(markup).endswith(":cancel")


def test_a_failed_answer_does_not_stop_the_button(bot):  # noqa: F811
    ask(bot)
    query = Query(button(bot.asked[0]), answers=[BadRequest("Query is too old")])
    run(bot, query)
    assert bot._state(ME).wakeups[0]["at"] and len(query.shown) == 1


@pytest.mark.parametrize("second", [0, 1])  # allow again, or deny
def test_second_press_of_an_allowed_alarm(bot, second):  # noqa: F811
    ask(bot)
    markup = bot.asked[0]
    first = Query(button(markup), edits=[RetryAfter(30)] * 3)
    again = Query(markup.inline_keyboard[0][second].callback_data)
    run(bot, first, again)
    [item] = bot._state(ME).wakeups
    assert item["at"]
    assert again.answered[0].startswith("Already allowed")
    assert "Allowed" in again.shown[0][0] and button(again.shown[0][1]).endswith(":cancel")
    assert first.shown == []  # the newer edit replaced it


def test_second_press_of_a_denied_alarm_keeps_the_outcome(bot):  # noqa: F811
    ask(bot)
    data = bot.asked[0].inline_keyboard[0][1].callback_data
    first, again = Query(data, edits=[RetryAfter(30)]), Query(data)
    run(bot, first, again)
    assert again.answered == ["This alarm is no longer active"]
    assert "Denied" in first.shown[0][0] and first.shown[0][1] is None
    assert again.shown == []


def test_flood_while_taking_the_buttons_off_a_rejected_text():
    query = Query("x", edits=[BadRequest("Can't parse entities"), RetryAfter(1)])

    async def go():
        await presses.Press(query).edit_message_text("<b")
        await settle()

    asyncio.run(go())
    assert query.shown == [("<b", None)]  # the retry starts over, and by then it went through


def test_text_rejected_for_good_only_takes_the_buttons_off():
    query = Query("x", edits=[BadRequest("Can't parse entities")])
    asyncio.run(presses.Press(query).edit_message_text("<b"))
    assert query.shown == [(None, None)]


def test_unchanged_message_is_not_retried(waits):
    query = Query("x", edits=[BadRequest("Message is not modified")])
    asyncio.run(presses.Press(query).edit_message_text("same"))
    assert query.shown == [] and waits == []


def test_permission_is_settled_and_marked_after_a_flood(bot):  # noqa: F811
    errors, shown = [RetryAfter(20)], []

    class TgBot:
        async def edit_message_text(self, text, **kwargs):
            if errors:
                raise errors.pop()
            shown.append(text)

    async def go():
        future = asyncio.get_running_loop().create_future()
        out = SimpleNamespace(bot=TgBot(), chat_id=1)
        bot._output = lambda key: out
        permissions.PENDING["r1"] = permissions.Pending(out, future, 5, "run ls?")
        first, again = Query(f"perm:r1:{permissions.ALLOW}"), Query(f"perm:r1:{permissions.DENY}")
        try:
            for query in (first, again):
                await bot._on_button(SimpleNamespace(callback_query=query), None)
            await settle()
        finally:
            del permissions.PENDING["r1"]
        assert future.result() == permissions.ALLOW
        assert first.answered == [None] and again.answered == ["This request is no longer active"]
        assert again.shown == []

    asyncio.run(go())
    assert len(shown) == 1 and permissions.OUTCOME[permissions.ALLOW] in shown[0]

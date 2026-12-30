"""Alarms Claude asks for (set_alarm): nothing is set without the user's button, and it wakes Claude."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from cot.bot import WAKEUPS_MAX, Bot
from cot.store import ConvState, Store

ME = (1, 10)
REAL_SUBMIT = Bot._submit  # before the fixture swaps it


class Out:
    def __init__(self, bot):
        self.bot = bot

    async def send_html(self, html, reply_markup=None, silent=False):
        if self.bot.dead:
            return None
        self.bot.posted.append(html)
        if reply_markup:
            self.bot.asked.append(reply_markup)
        return 100 + len(self.bot.posted)

    async def notice(self, text):
        self.bot.posted.append(text)

    async def flush(self):
        pass


class Query:
    def __init__(self, data):
        self.data, self.from_user = data, SimpleNamespace(id=7)
        self.answered, self.edited, self.markup, self.cleared = [], None, None, False

    async def answer(self, text=None):
        self.answered.append(text)

    async def edit_message_text(self, text, reply_markup=None, **kwargs):
        self.edited, self.markup = text, reply_markup

    async def edit_message_reply_markup(self, markup):
        self.cleared = True


@pytest.fixture
def bot(tmp_path, monkeypatch):
    (tmp_path / "me").mkdir()
    b = object.__new__(Bot)
    b.cfg = SimpleNamespace(workdir=tmp_path, allowed_user_ids={7})
    b.store = Store(tmp_path / "sessions.json")
    b.store.put(ME, ConvState(cwd=str(tmp_path / "me")))
    b.sessions = {}
    b.posted, b.asked, b.submitted, b.dead = [], [], [], False

    async def submit(self, key, text, ids=None, check=True, hold=True):
        self.submitted.append((key, text, ids, hold))

    monkeypatch.setattr(Bot, "_key", lambda self, update: ME)
    monkeypatch.setattr(Bot, "_submit", submit)
    monkeypatch.setattr(Bot, "_output", lambda self, key: Out(self))
    monkeypatch.setattr(Bot, "_assigned", lambda self, key: True)
    return b


def ask(bot, minutes=30, reason="check the tests in job.log"):
    return asyncio.run(bot._ask_wakeup(ME, minutes, reason))


def press(bot, data):
    query = Query(data)
    asyncio.run(bot._on_button(SimpleNamespace(callback_query=query), None))
    return query


def button(markup, i=0):
    return markup.inline_keyboard[0][i].callback_data


def ring(bot):
    asyncio.run(bot._check_wakeups(ME, bot.store.get(ME)))


def test_asking_only_shows_the_buttons(bot):
    assert "End your turn" in ask(bot)
    assert "30 min" in bot.posted[0] and "job.log" in bot.posted[0]
    [wake] = bot.store.get(ME).wakeups
    assert not wake["at"]
    ring(bot)
    assert not bot.submitted


@pytest.mark.parametrize("minutes,reason", [(0, "x"), (92 * 24 * 60 + 1, "x"), (5, "  "), (5, "<" * 1000)])
def test_bad_requests_dont_reach_the_user(bot, minutes, reason):
    with pytest.raises(ValueError):
        ask(bot, minutes, reason)
    assert not bot.asked and not bot.store.get(ME).wakeups


def test_an_alarm_three_months_away_says_its_month(bot):
    ask(bot, 92 * 24 * 60)
    assert time.strftime("%d %b", time.localtime(time.time() + 92 * 86400)) in bot.posted[0]


def test_a_request_the_user_cant_see_sets_nothing(bot):
    bot.dead = True
    with pytest.raises(ValueError):
        ask(bot)
    assert not bot.store.get(ME).wakeups


def test_only_a_few_at_once(bot):
    for _ in range(WAKEUPS_MAX):
        ask(bot)
    with pytest.raises(ValueError):
        ask(bot)


def test_denied_nothing_rings_and_claude_isnt_woken(bot):
    ask(bot)
    query = press(bot, button(bot.asked[0], 1))
    assert "Denied" in query.edited and query.markup is None
    assert not bot.store.get(ME).wakeups and not bot.submitted


def test_allowed_it_rings_when_due_and_wakes_claude_past_the_warning(bot, monkeypatch):
    ask(bot, 30)
    query = press(bot, button(bot.asked[0]))
    assert "Allowed" in query.edited and "cancel" in button(query.markup)
    ring(bot)
    assert not bot.submitted  # not yet
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 31 * 60)
    ring(bot)
    [(key, text, ids, hold)] = bot.submitted
    assert key == ME and "check the tests in job.log" in text and "31 min" in text
    assert ids and not hold
    assert not bot.store.get(ME).wakeups
    ring(bot)
    assert len(bot.submitted) == 1


def test_approved_late_it_rings_at_once(bot, monkeypatch):
    ask(bot, 5)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 60 * 60)
    press(bot, button(bot.asked[0]))
    ring(bot)
    assert len(bot.submitted) == 1


def test_cancelled_it_doesnt_ring(bot, monkeypatch):
    ask(bot, 5)
    query = press(bot, button(bot.asked[0]))
    query = press(bot, button(query.markup))
    assert "Cancelled" in query.edited and query.markup is None
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 10 * 60)
    ring(bot)
    assert not bot.submitted
    again = press(bot, button(bot.asked[0]))
    assert "no longer active" in again.answered[0]


def test_it_survives_a_restart(bot, tmp_path, monkeypatch):
    ask(bot, 5)
    bot.store = Store(tmp_path / "sessions.json")
    press(bot, button(bot.asked[0]))
    bot.store = Store(tmp_path / "sessions.json")
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 6 * 60)
    ring(bot)
    assert len(bot.submitted) == 1


def test_a_topic_moved_to_another_folder_isnt_woken(bot, tmp_path, monkeypatch):
    ask(bot, 5)
    press(bot, button(bot.asked[0]))
    state = bot.store.get(ME)
    state.cwd = str(tmp_path / "other")
    bot.store.put(ME, state)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 6 * 60)
    ring(bot)
    assert not bot.submitted and "didn't ring" in bot.posted[-1]


def test_someone_else_cant_press_it(bot):
    ask(bot)
    query = Query(button(bot.asked[0]))
    query.from_user.id = 8
    asyncio.run(bot._on_button(SimpleNamespace(callback_query=query), None))
    assert not bot.store.get(ME).wakeups[0]["at"]


def test_allowed_it_ends_claudes_process(bot):
    slept = []

    class Sess:
        connected = True
        container = "cot-me-10"

        async def sleep(self):
            slept.append(True)
            return True

    sess = Sess()
    sess.state = bot.store.get(ME)
    bot.sessions = {ME: sess}
    bot._sleeping = set()

    async def go():
        await bot._ask_wakeup(ME, 5, "look at job.log")
        query = Query(button(bot.asked[0]))
        await bot._on_button(SimpleNamespace(callback_query=query), None)
        await asyncio.gather(*bot._sleeping)

    asyncio.run(go())
    assert slept and "ended" in bot.posted[-1]
    assert bot.store.get(ME).wakeups[0]["container"] == "cot-me-10"


def test_without_a_process_its_container_is_still_known(bot):
    ask(bot)
    press(bot, button(bot.asked[0]))
    assert bot.store.get(ME).wakeups[0]["container"] == "cot-me-10"


def test_denied_claude_is_left_alone(bot):
    class Sess:
        connected = True

        async def sleep(self):
            raise AssertionError("not to be ended")

    sess = Sess()
    sess.state = bot.store.get(ME)
    bot.sessions = {ME: sess}
    bot._sleeping = set()
    ask(bot)
    press(bot, button(bot.asked[0], 1))
    assert not bot._sleeping


def test_the_topic_shows_an_alarm_clock_while_it_waits(bot):
    from cot import titles

    bot.cfg.compact_at = 0
    state = bot.store.get(ME)
    state.title = "me"
    assert bot._title(ME, state).startswith(titles.ASLEEP)
    ask(bot)
    press(bot, button(bot.asked[0]))
    assert bot._title(ME, bot.store.get(ME)).startswith(titles.ALARM)


def test_keepalives_last_until_the_alarm_when_cheaper(bot, monkeypatch):
    bot.cfg.keepalive, bot.ttl, bot._reserve = 3600, 3600, None
    now = time.time()
    state = bot.store.get(ME)
    state.context_tokens, state.last_active = 100_000, now
    assert bot._keepalive_window(state) == 3600
    state.wakeups = [{"id": "a", "at": now + 3 * 3600}]
    assert bot._keepalive_window(state) == pytest.approx(3 * 3600 + 120, abs=5)
    state.wakeups = [{"id": "a", "at": now + 23 * 3600}]  # costs more than writing it again
    assert bot._keepalive_window(state) == 3600
    state.wakeups = [{"id": "a", "at": 0.0}]  # asked, not approved
    assert bot._keepalive_window(state) == 3600


def write(bot, text):
    bot.texts = getattr(bot, "texts", {})
    asyncio.run(REAL_SUBMIT(bot, ME, text, [5]))


def test_asleep_for_an_alarm_messages_wait_for_it(bot, monkeypatch):
    ask(bot, 30)
    press(bot, button(bot.asked[0]))
    write(bot, "how is it going?")
    write(bot, "and the logs?")
    assert not bot.submitted and "/wake" in bot.posted[-1]
    assert [m["text"] for m in bot.store.get(ME).for_alarm] == ["how is it going?", "and the logs?"]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 31 * 60)
    ring(bot)
    texts = [t for _, t, _, _ in bot.submitted]
    assert "rang" in texts[0] and texts[1:] == ["how is it going?", "and the logs?"]
    assert not any(hold for *_, hold in bot.submitted) and not bot.store.get(ME).for_alarm


def test_wake_rings_the_next_alarm_now(bot):
    for minutes in (60, 30):
        ask(bot, minutes, f"in {minutes}")
    for markup in bot.asked:
        press(bot, button(markup))
    write(bot, "wake up")
    asyncio.run(bot._cmd_wake(None, None))
    texts = [t for _, t, _, _ in bot.submitted]
    assert "woke you" in texts[0] and "in 30" in texts[0] and texts[1:] == ["wake up"]
    [left] = bot.store.get(ME).wakeups
    assert left["reason"] == "in 60"


def test_wake_without_an_alarm_says_so(bot):
    asyncio.run(bot._cmd_wake(None, None))
    assert not bot.submitted and "no alarm" in bot.posted[-1]


def test_cancelling_the_alarm_lets_waiting_messages_go(bot):
    ask(bot, 30)
    query = press(bot, button(bot.asked[0]))
    write(bot, "never mind")
    press(bot, button(query.markup))
    assert [t for _, t, _, _ in bot.submitted] == ["never mind"]


def test_awake_its_messages_go_straight_on(bot):
    ask(bot, 30)
    press(bot, button(bot.asked[0]))
    sess = SimpleNamespace(connected=True, pending=[], state=bot.store.get(ME))
    bot.sessions = {ME: sess}
    assert not bot._alarm_asleep(ME)


def test_a_recurring_alarm_rings_again_until_its_last_time(bot, monkeypatch):
    asyncio.run(bot._ask_wakeup(ME, 30, "daily check", 60, 3))
    assert "then every 1 h, 3 times" in bot.posted[0]
    press(bot, button(bot.asked[0]))
    start = time.time()
    for n in (1, 2):
        monkeypatch.setattr(time, "time", lambda n=n: start + 30 * 60 + (n - 1) * 3600 + 1)
        ring(bot)
        assert "rang, %d time(s) so far" % n in bot.submitted[-1][1]
        [wake] = bot.store.get(ME).wakeups  # it stays, for the next one
        assert wake["rung"] == n and "next at" in bot.posted[-1] and "cancel" in button(bot.asked[-1])
    monkeypatch.setattr(time, "time", lambda: start + 30 * 60 + 2 * 3600 + 1)
    ring(bot)
    assert "3 time(s) so far, the last" in bot.submitted[-1][1] and not bot.store.get(ME).wakeups


def test_a_recurring_alarm_skips_the_rings_it_missed_and_doesnt_hold_messages(bot, monkeypatch):
    asyncio.run(bot._ask_wakeup(ME, 30, "watch", 60))
    press(bot, button(bot.asked[0]))
    assert not bot._alarm_asleep(ME)  # the user's messages don't wait for it
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + 5 * 3600)
    ring(bot)
    [wake] = bot.store.get(ME).wakeups
    assert len(bot.submitted) == 1 and start + 5 * 3600 < wake["at"] <= start + 6 * 3600


@pytest.mark.parametrize("every,times", [(5, None), (60, 1), (None, 3), (93 * 24 * 60, None)])
def test_bad_recurrences_are_refused(bot, every, times):
    with pytest.raises(ValueError):
        asyncio.run(bot._ask_wakeup(ME, 30, "x", every, times))


def test_alarms_lists_them_with_cancel_buttons(bot):
    asyncio.run(bot._cmd_alarms(None, None))
    assert bot.posted[-1] == "No alarms here."
    ask(bot)
    asyncio.run(bot._ask_wakeup(ME, 30, "watch", 60))
    press(bot, button(bot.asked[1]))
    asyncio.run(bot._cmd_alarms(None, None))
    assert "every 1 h (rung 0)" in bot.posted[-1] and "waiting for your OK" in bot.posted[-1]
    assert len(bot.asked[-1].inline_keyboard) == 2


def test_claude_lists_and_cancels_its_own_alarms(bot):
    assert bot._list_wakeups(ME) == "No alarms here."
    ask(bot)
    asyncio.run(bot._ask_wakeup(ME, 30, "watch <it>", 60))
    press(bot, button(bot.asked[1]))
    first, second = bot.store.get(ME).wakeups
    listed = bot._list_wakeups(ME)
    assert f"{second['id']}: rings at" in listed and "every 1 h (rung 0)" in listed
    assert f"{first['id']}: waiting for the user's approval" in listed
    asyncio.run(bot._cancel_wakeup(ME, second["id"]))
    assert bot.store.get(ME).wakeups == [first]
    assert "cancelled" in bot.posted[-1] and "watch &lt;it&gt;" in bot.posted[-1]
    with pytest.raises(ValueError):
        asyncio.run(bot._cancel_wakeup(ME, second["id"]))


def test_claude_cancelling_its_alarm_lets_waiting_messages_go(bot):
    ask(bot)
    press(bot, button(bot.asked[0]))
    write(bot, "never mind")
    asyncio.run(bot._cancel_wakeup(ME, bot.store.get(ME).wakeups[0]["id"]))
    assert [t for _, t, _, _ in bot.submitted] == ["never mind"]


def test_claude_cant_cancel_the_users_alarms(ready):
    alarm(ready, "30m call the dentist")
    [wake] = ready.store.get(ME).wakeups
    assert "set by the user" in ready._list_wakeups(ME)
    with pytest.raises(ValueError):
        asyncio.run(ready._cancel_wakeup(ME, wake["id"]))
    assert ready.store.get(ME).wakeups == [wake]


def alarm(bot, text):
    asyncio.run(bot._cmd_alarm(None, SimpleNamespace(args=text.split())))


@pytest.fixture
def ready(bot, monkeypatch):
    async def ready(self, key):
        return True

    monkeypatch.setattr(Bot, "_ready", ready)
    return bot


def test_parse_alarm():
    from cot.bot import _parse_alarm

    now = time.mktime((2026, 11, 15, 10, 0, 0, 0, 0, -1))
    assert _parse_alarm(["90", "look"], now) == (now + 90 * 60, None, "look")
    assert _parse_alarm(["1h30m", "every", "2h", "a", "b"], now) == (now + 90 * 60, 120, "a b")
    assert _parse_alarm(["09:00", "daily", "x"], now) == (now + 23 * 3600, 1440, "x")
    assert _parse_alarm(["11:30", "x"], now)[0] == now + 90 * 60
    for bad in (["x"], ["90"], ["25:00", "x"], ["93d", "x"], ["1h", "every", "5m", "x"], []):
        with pytest.raises(ValueError):
            _parse_alarm(bad, now)


def test_the_users_alarm_is_set_at_once_and_tells_claude(ready, monkeypatch):
    bot = ready
    alarm(bot, "2h every 1d check the backups")
    [wake] = bot.store.get(ME).wakeups
    assert wake["user"] and wake["at"] and "then every 24 h" in bot.posted[-1] and "cancel" in button(bot.asked[-1])
    assert not bot._alarm_asleep(ME)  # Claude isn't put to sleep for it, messages don't wait
    start = time.time()
    monkeypatch.setattr(time, "time", lambda: start + 2 * 3600 + 1)
    ring(bot)
    [(_, text, _, hold)] = bot.submitted
    assert "the user set with /alarm rang (every 24 h, 1 time(s) so far)" in text and "check the backups" in text
    assert not hold and bot.store.get(ME).wakeups and "next at" in bot.posted[-1]
    alarm(bot, "soon")
    assert "When?" in bot.posted[-1]


def test_the_users_alarms_dont_count_against_claudes(ready):
    bot = ready
    for _ in range(3):
        alarm(bot, "1h x")
    ask(bot)
    asyncio.run(bot._cmd_alarms(None, None))
    assert bot.posted[-1].count("yours, ") == 3


def test_restart_stops_the_bot_and_says_so_when_back(bot, tmp_path):
    from datetime import datetime

    stopped = []
    bot.cfg.state_dir, bot._started, bot._restarting = tmp_path, time.time(), False
    bot.app = SimpleNamespace(stop_running=lambda: stopped.append(1))
    bot.sessions = {ME: SimpleNamespace(pending=True)}
    update = SimpleNamespace(message=SimpleNamespace(date=datetime.now()))
    asyncio.run(bot._cmd_restart(update, SimpleNamespace(args=[])))
    assert "/restart now" in bot.posted[-1] and not stopped  # Claude is working
    asyncio.run(bot._cmd_restart(update, SimpleNamespace(args=["now"])))
    assert stopped and bot._restarting
    old = SimpleNamespace(message=SimpleNamespace(date=datetime.fromtimestamp(time.time() - 60)))
    asyncio.run(bot._cmd_restart(old, SimpleNamespace(args=["now"])))  # one the last process handled
    assert len(stopped) == 1
    asyncio.run(bot._announce_restart())
    assert bot.posted[-1].startswith("✅ Back") and not (tmp_path / "restarted").exists()


def test_a_plain_reminder_doesnt_hibernate_nor_hold_messages(bot, monkeypatch):
    slept = []

    class Sess:
        connected = True
        pending = 0
        container = "cot-me-10"

        async def sleep(self):
            slept.append(True)
            return True

    sess = Sess()
    sess.state = bot.store.get(ME)
    bot.sessions = {ME: sess}
    bot._sleeping = set()

    async def go():
        said = await bot._ask_wakeup(ME, 3 * 24 * 60, "remind about the BIOS fan", hibernate=False)
        assert "End your turn" not in said and "doesn't hibernate" in bot.posted[0]
        query = Query(button(bot.asked[0]))
        await bot._on_button(SimpleNamespace(callback_query=query), None)
        await asyncio.gather(*bot._sleeping)

    asyncio.run(go())
    assert not slept
    bot.sessions = {}  # even once its process is gone, the user's messages don't wait for it
    assert bot.store.get(ME).wakeups[0]["at"] and not bot._alarm_asleep(ME)

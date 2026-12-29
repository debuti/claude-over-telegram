"""Moving conversations to a newer version of their model."""

import json
import mmap
import re
from pathlib import Path
from types import SimpleNamespace

import claude_agent_sdk
import pytest

from cot.bot import MODELS, Bot, model_version, newer_model
from cot.store import ConvState, Store

OLD, NEW = "claude-opus-5-5", "claude-opus-5-6"


@pytest.fixture
def bot(tmp_path):
    b = object.__new__(Bot)
    b.cfg = SimpleNamespace(state_dir=tmp_path)
    b.store = Store(tmp_path / "sessions.json")
    b.store.put((1, 2), ConvState(cwd="/x/web", model=OLD, last_active=2.0))
    b.store.put((1, 3), ConvState(cwd="/x/api", model=NEW, advanced={"advisor": OLD}))
    b.store.put((1, 4), ConvState(cwd="/x/other", last_model=OLD))  # on the default
    b.sessions, b.sent = {}, []

    def output(key):
        async def send_html(text, reply_markup=None, silent=False):
            b.sent.append((key, text, reply_markup))
            return 1

        async def notice(text):
            b.sent.append((key, text, None))

        return SimpleNamespace(send_html=send_html, notice=notice)

    b._assigned, b._output = lambda key: True, output
    b._state = b.store.get
    return b


def test_newer_model():
    assert newer_model(OLD) == NEW
    assert newer_model("claude-opus-4-5-20251101") == NEW
    assert newer_model(OLD + "[1m]") == NEW + "[1m]"
    assert newer_model(NEW) is None
    assert newer_model("claude-opus-99") is None
    assert newer_model("opus") is None


async def test_a_newer_model_is_suggested_once_and_changed_with_the_button(bot):
    await bot._update_models()
    await bot._update_models()
    [(key, text, buttons)] = bot.sent
    assert key == (1, 2) and "web, api" in text and "other" not in text
    assert bot.store.get((1, 2)).model == OLD  # only suggested

    async def nothing(*args):
        pass

    query = SimpleNamespace(answer=nothing, edit_message_reply_markup=nothing)
    kind, _, rest = buttons.inline_keyboard[0][0].callback_data.partition(":")
    assert kind == "newer"
    await bot._on_newer_model(key, query, rest)
    assert bot.store.get((1, 2)).model == NEW
    assert bot.store.get((1, 3)).advanced == {"advisor": NEW}
    assert bot.store.get((1, 4)).model is None


async def test_leave_as_is_changes_nothing(bot):
    async def nothing(*args):
        pass

    await bot._on_newer_model((1, 2), SimpleNamespace(answer=nothing, edit_message_reply_markup=nothing), "")
    assert bot.store.get((1, 2)).model == OLD


async def test_changes_asked_for_beforehand_are_made_at_the_start(bot, tmp_path):
    (tmp_path / "upgrade_models.json").write_text(json.dumps({OLD: NEW}))
    await bot._update_models()
    await bot._update_models()
    assert [text for _, text, _ in bot.sent] == ["🧠 Opus 5.5 → Opus 5.6 in 2 conversations"]
    assert bot.store.get((1, 2)).model == NEW


async def test_an_awake_conversation_changes_too(bot):
    calls = []

    async def set_model(model):
        calls.append(model)

    bot.sessions = {(1, 2): SimpleNamespace(set_model=set_model),
                    (1, 3): SimpleNamespace(restart_later=lambda: calls.append("restart"))}
    await bot._change_model(OLD, NEW)
    assert calls == [NEW, "restart"]


def test_models_has_the_newest_ones_claude_code_knows():
    """Fails when an update of claude-agent-sdk brings a newer model: add it to MODELS, so the bot offers
    it and suggests it to the conversations on the older one."""
    cli = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if not cli.exists():
        pytest.skip("no bundled Claude Code")
    families = {model_version(m)[0] for m in MODELS}
    with cli.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        ids = {m[0].decode() for m in re.finditer(rb"claude-[a-z]+-\d{1,2}(?:-\d{1,2})?(?![\w-])", data)}
    missing = {m for m in ids if model_version(m)[0] in families and newer_than_ours(m)}
    assert not missing


def newer_than_ours(model):
    family, version = model_version(model)
    return version > max(model_version(m)[1] for m in MODELS if model_version(m)[0] == family)

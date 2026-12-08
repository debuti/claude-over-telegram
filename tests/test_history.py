"""Agents looking back at their folder's past conversations."""

from types import SimpleNamespace

from cot import history


def _msg(kind, content):
    return SimpleNamespace(type=kind, message={"content": content})


def _setup(monkeypatch):
    sessions = [
        SimpleNamespace(
            session_id="aaaa1111", last_modified=0, created_at=0, custom_title="Deploy", summary=None, first_prompt=None
        ),
        SimpleNamespace(
            session_id="bbbb2222", last_modified=0, created_at=0, custom_title=None, summary="Old", first_prompt=None
        ),
    ]
    talks = {
        "aaaa1111": [
            _msg("user", "Deploy the web to Cloudflare"),
            _msg("assistant", [{"type": "tool_use", "name": "Bash"}]),
            _msg("user", [{"type": "tool_result", "content": "cloudflare secret output"}]),
            _msg(
                "assistant",
                [{"type": "thinking", "thinking": "x"}, {"type": "text", "text": "Deployed to Cloudflare."}],
            ),
        ],
        "bbbb2222": [
            _msg("user", "We agreed the port is 8090"),
            _msg("assistant", [{"type": "text", "text": "Port 8090 it is."}]),
        ],
    }
    monkeypatch.setattr(history, "list_sessions", lambda cwd, limit, offset, wt: sessions)
    monkeypatch.setattr(history, "get_session_messages", lambda sid, cwd: talks[sid])


def test_search_finds_words_not_tool_output(monkeypatch):
    _setup(monkeypatch)
    out = history.search("/p", "cloudflare", current="aaaa1111")
    assert "[aaaa1111 #1" in out and "(this conversation)" in out and "[aaaa1111 #2" in out
    assert "secret" not in out
    assert "bbbb2222" in history.search("/p", "PORT agreed")
    assert out.count("\n") == 1  # two hits
    assert "Nothing" in history.search("/p", "port cloudflare")


def test_read_from_a_message_and_pages(monkeypatch):
    _setup(monkeypatch)
    out = history.read("/p", "bbbb", 2)
    assert "#2 claude: Port 8090 it is." in out and "#1" not in out
    paged = history.read("/p", "aaaa", 1, chars=80)
    assert "#1 user: Deploy" in paged and "start=2" in paged
    assert "No conversation" in history.read("/p", "zzzz")

"""call_tool must open Telegram for one call only, and never two at once.

The client is faked: these tests are about the connection's lifetime and the lock,
not about any tool's behaviour.
"""

import asyncio
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from telegram_mcp import connection_lock, server


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_STATE_DIR", str(tmp_path))
    return tmp_path


class FakeClient:
    def __init__(self, fail_with=None, disconnect_error=None):
        self.disconnected = False
        self.fail_with = fail_with
        self.disconnect_error = disconnect_error

    async def set_bot(self, bot_username):
        if self.fail_with:
            raise self.fail_with

    async def disconnect(self):
        self.disconnected = True
        if self.disconnect_error:
            raise self.disconnect_error


def _use(fake, monkeypatch):
    async def fake_get_client():
        server._client = fake
        return fake

    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "get_client", fake_get_client)


def test_disconnects_after_a_call(monkeypatch):
    fake = FakeClient()
    _use(fake, monkeypatch)

    asyncio.run(server.call_tool("telegram_connect", {}))

    assert fake.disconnected is True


def test_disconnects_even_when_the_tool_raises(monkeypatch):
    fake = FakeClient(fail_with=RuntimeError("boom"))
    _use(fake, monkeypatch)

    out = asyncio.run(server.call_tool("telegram_connect", {"bot_username": "x"}))

    assert fake.disconnected is True
    assert "boom" in out[0].text


def test_busy_lock_is_reported_plainly(monkeypatch):
    fake = FakeClient()
    _use(fake, monkeypatch)
    monkeypatch.setattr(connection_lock, "DEFAULT_TIMEOUT", 0.2)

    code = textwrap.dedent(
        """
        import fcntl, time
        from telegram_mcp import connection_lock as lock
        fh = open(lock.lock_path(), "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        print("ready", flush=True)
        time.sleep(30)
        """
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout.readline().strip() == "ready"
    try:
        out = asyncio.run(server.call_tool("telegram_connect", {}))
        assert "Claude Code" in out[0].text
        assert fake.disconnected is False  # never connected, so nothing to close
    finally:
        holder.kill()
        holder.wait()


def test_listener_does_not_take_the_lock():
    # The daemon owns a different session and must stay connected; taking this lock
    # would wedge it against every tool call.
    source = Path("src/telegram_mcp/listener.py").read_text()
    assert "connection_lock" not in source


def test_closes_the_connection_when_get_client_raises(monkeypatch):
    """connect() opens the socket and only then checks authorisation.

    A client left connected after that failure is exactly the long-lived shared
    connection this whole change exists to prevent.
    """
    fake = FakeClient()

    async def opens_then_fails():
        server._client = fake
        raise Exception("Session is not authorized. Please re-authenticate.")

    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "get_client", opens_then_fails)

    out = asyncio.run(server.call_tool("telegram_connect", {}))

    assert fake.disconnected is True
    assert "not authorized" in out[0].text


def test_a_failing_disconnect_does_not_discard_the_result(monkeypatch):
    """Losing a successful result makes the agent retry — and send the message twice."""
    fake = FakeClient(disconnect_error=RuntimeError("socket gone"))
    _use(fake, monkeypatch)

    out = asyncio.run(server.call_tool("telegram_connect", {}))

    assert json.loads(out[0].text)["status"] == "connected"


def test_a_local_only_tool_never_opens_telegram(monkeypatch):
    async def must_not_be_called():
        raise AssertionError("telegram_interview_list reads a local file")

    monkeypatch.setattr(server, "get_client", must_not_be_called)

    out = asyncio.run(server.call_tool("telegram_interview_list", {}))

    assert "interviews" in json.loads(out[0].text)


def test_a_local_only_tool_runs_while_another_window_holds_the_lock(monkeypatch):
    monkeypatch.setattr(connection_lock, "DEFAULT_TIMEOUT", 0.2)
    code = textwrap.dedent(
        """
        import fcntl, time
        from telegram_mcp import connection_lock as lock
        fh = open(lock.lock_path(), "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        print("ready", flush=True)
        time.sleep(30)
        """
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True
    )
    assert holder.stdout.readline().strip() == "ready"
    try:
        out = asyncio.run(server.call_tool("telegram_interview_list", {}))
        assert "interviews" in json.loads(out[0].text)
    finally:
        holder.kill()
        holder.wait()


def test_finish_needs_telegram_only_when_it_delivers_a_copy():
    assert server._needs_telegram("telegram_interview_finish", {"id": "x"}) is False
    assert server._needs_telegram("telegram_interview_finish", {"id": "x", "send_to": "me"}) is True
    assert server._needs_telegram("telegram_get_messages", {}) is True

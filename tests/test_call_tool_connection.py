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
    def __init__(self, fail_with: Exception | None = None):
        self.disconnected = False
        self.fail_with = fail_with

    async def set_bot(self, bot_username):
        if self.fail_with:
            raise self.fail_with

    async def disconnect(self):
        self.disconnected = True


def _use(fake, monkeypatch):
    async def fake_get_client():
        return fake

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

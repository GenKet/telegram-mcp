"""The lock that keeps two server processes off one Telegram auth key.

Telegram destroys a key it sees connected from two IP addresses at once, and several
Claude Code windows each run their own telegram_mcp.server. These tests use real
subprocesses, because an in-process fake would not prove anything about flock.
"""

import asyncio
import subprocess
import sys
import textwrap

import pytest

from telegram_mcp import connection_lock as lock


@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_STATE_DIR", str(tmp_path))
    return tmp_path


def _spawn_holder(seconds: int) -> subprocess.Popen:
    """A separate process holding the lock, ready by the time this returns."""
    code = textwrap.dedent(
        f"""
        import fcntl, sys, time
        from telegram_mcp import connection_lock as lock
        fh = open(lock.lock_path(), "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        print("ready", flush=True)
        time.sleep({seconds})
        """
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True
    )
    assert proc.stdout.readline().strip() == "ready"
    return proc


def test_lock_path_creates_its_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_STATE_DIR", str(tmp_path / "missing"))
    assert lock.lock_path().parent.is_dir()


def test_hold_releases_so_the_next_call_gets_it():
    async def scenario():
        async with lock.hold():
            pass
        async with lock.hold(timeout=1.0):
            pass

    asyncio.run(scenario())


def test_second_process_gives_up_with_a_plain_reason():
    holder = _spawn_holder(seconds=30)
    try:
        async def scenario():
            async with lock.hold(timeout=0.5):
                pass

        with pytest.raises(lock.TelegramBusy) as exc:
            asyncio.run(scenario())
        assert "Claude Code" in str(exc.value)
    finally:
        holder.kill()
        holder.wait()


def test_killed_holder_frees_the_lock():
    # Killed, not asked to exit: the OS has to release it, or every later call hangs.
    holder = _spawn_holder(seconds=60)
    holder.kill()
    holder.wait()

    async def scenario():
        async with lock.hold(timeout=5.0):
            pass

    asyncio.run(scenario())

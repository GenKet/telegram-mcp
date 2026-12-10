# One Connection At A Time Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make it impossible for two `telegram_mcp.server` processes to hold the shared Telegram auth key at the same time, by connecting only for the duration of a tool call and serialising calls with an OS-level file lock.

**Architecture:** A new `connection_lock` module owns an exclusive `flock` on a file under the state directory. `call_tool` takes that lock around its whole body, connects, runs the tool, then disconnects in a `finally`. Nothing else in the project takes the lock — the listener daemon has its own session and must keep its persistent connection.

**Tech Stack:** Python 3.11+, `fcntl.flock`, `asyncio`, pytest.

**Spec:** `docs/superpowers/specs/2026-12-10-connection-per-call-design.md`

## Global Constraints

- Lock file: `<state root>/connection.lock`, where the state root is `TELEGRAM_MCP_STATE_DIR` or `~/.telegram-mcp` — the same override `interview_store.state_dir()` honours, so tests can redirect it.
- Default wait before giving up: 30 seconds.
- The busy message names the cause in plain words: another Claude Code session is using Telegram.
- `src/telegram_mcp/listener.py` must not import or take the lock.
- No new test dependency: `pytest-asyncio` is not installed and the existing 72 tests are
  synchronous. Async behaviour is exercised by calling `asyncio.run(...)` inside an ordinary
  test function.

## Review Focus

- Lock file's parent directory does not exist yet → first call must create it, not crash.
- Holder process is killed (not exited cleanly) → the OS releases the `flock`; the next call must acquire it rather than wait out the timeout.
- Tool body raises → the connection must still be closed and the lock still released.
- Timeout reached → caller gets the busy message as a normal tool result, not a traceback.
- Nested acquisition inside one process (a tool that calls another path taking the lock) → must not self-deadlock; the plan avoids this by taking the lock in exactly one place, and Task 2's test pins that place.

---

### Task 1: The lock

**Files:**
- Create: `src/telegram_mcp/connection_lock.py`
- Test: `tests/test_connection_lock.py`

**Interfaces:**
- Produces:
  - `TelegramBusy(Exception)` — raised when the wait runs out.
  - `lock_path() -> Path` — the lock file, parents created.
  - `hold(timeout: float = DEFAULT_TIMEOUT) -> AsyncIterator[None]` — async context manager, exclusive.
  - `DEFAULT_TIMEOUT: float = 30.0`

- [ ] **Step 1: Write the failing tests**

```python
import asyncio, os, signal, subprocess, sys, textwrap
import pytest
from telegram_mcp import connection_lock as lock

@pytest.fixture(autouse=True)
def state_root(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_STATE_DIR", str(tmp_path))
    return tmp_path

def test_lock_path_creates_its_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_MCP_STATE_DIR", str(tmp_path / "missing"))
    assert lock.lock_path().parent.is_dir()

def test_hold_yields_and_releases():
    async with lock.hold():
        pass
    async with lock.hold(timeout=1.0):   # re-acquirable after release
        pass

def test_second_process_waits_then_gives_up(tmp_path):
    # A child process holds the lock; this one must time out rather than connect.
    holder = _spawn_holder(tmp_path, seconds=10)
    try:
        with pytest.raises(lock.TelegramBusy) as exc:
            async with lock.hold(timeout=1.0):
                pass
        assert "Claude Code" in str(exc.value)
    finally:
        holder.kill(); holder.wait()

def test_killed_holder_frees_the_lock(tmp_path):
    holder = _spawn_holder(tmp_path, seconds=60)
    holder.kill(); holder.wait()
    async with lock.hold(timeout=5.0):
        pass
```

`_spawn_holder` runs `python -c` in a subprocess that opens `lock_path()`, takes `fcntl.flock(..., LOCK_EX)`, prints `ready`, and sleeps; the helper waits for that `ready` line before returning so the test never races the child.

- [ ] **Step 2: Run them to verify they fail**

Run: `poetry run pytest tests/test_connection_lock.py -v`
Expected: FAIL — no module named `connection_lock`.

- [ ] **Step 3: Implement the module**

`lock_path()` mirrors `interview_store.state_dir()`'s env override but returns `<root>/connection.lock` (the root itself, not the `interviews` subdirectory), creating parents with `mkdir(parents=True, exist_ok=True)`.

`hold()` is an `@asynccontextmanager`: open the file (`"a+"`), then poll `fcntl.flock(fd, LOCK_EX | LOCK_NB)` in a loop with `await asyncio.sleep(0.1)` between attempts until it succeeds or `timeout` elapses, raising `TelegramBusy` on timeout. Polling rather than a blocking `flock` keeps the event loop free. Release with `LOCK_UN` and close the file in a `finally`.

- [ ] **Step 4: Run them to verify they pass**

Run: `poetry run pytest tests/test_connection_lock.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/telegram_mcp/connection_lock.py tests/test_connection_lock.py
git commit -m "serialise Telegram access with a file lock"
```

---

### Task 2: Use it in the server

**Files:**
- Modify: `src/telegram_mcp/server.py` — `call_tool` (from line 807)
- Test: `tests/test_call_tool_connection.py`

**Interfaces:**
- Consumes: `connection_lock.hold`, `connection_lock.TelegramBusy` from Task 1.

- [ ] **Step 1: Write the failing tests**

Monkeypatch `server.get_client` to return a fake client that records calls, so no Telegram is touched.

```python
def test_disconnects_after_a_call(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(server, "get_client", _returns(fake))
    await server.call_tool("telegram_connect", {})
    assert fake.disconnected is True

def test_disconnects_even_when_the_tool_raises(monkeypatch):
    fake = FakeClient(raise_on_set_bot=RuntimeError("boom"))
    monkeypatch.setattr(server, "get_client", _returns(fake))
    out = await server.call_tool("telegram_connect", {"bot_username": "x"})
    assert fake.disconnected is True
    assert "boom" in out[0].text

def test_busy_lock_is_reported_plainly(monkeypatch):
    monkeypatch.setattr(server.connection_lock, "DEFAULT_TIMEOUT", 0.1)
    # hold the lock from another process, then:
    out = await server.call_tool("telegram_connect", {})
    assert "Claude Code" in out[0].text

def test_listener_does_not_take_the_lock():
    # The daemon owns a different session and must stay connected.
    assert "connection_lock" not in Path("src/telegram_mcp/listener.py").read_text()
```

- [ ] **Step 2: Run them to verify they fail**

Run: `poetry run pytest tests/test_call_tool_connection.py -v`
Expected: FAIL — the client is never disconnected.

- [ ] **Step 3: Wrap the body**

In `call_tool`, put `async with connection_lock.hold():` around the existing body, keep `client = await get_client()` as its first statement, and add `finally: await client.disconnect()` so the connection closes on every path. Catch `TelegramBusy` alongside the existing `except Exception` so its message reaches the caller as the usual `{"error": ...}` JSON.

- [ ] **Step 4: Run the whole suite**

Run: `poetry run pytest -q`
Expected: PASS, no regressions in the existing 72.

- [ ] **Step 5: Commit**

```bash
git add src/telegram_mcp/server.py tests/test_call_tool_connection.py
git commit -m "hold Telegram open only for the length of a call"
```

---

### Task 3: Prove it against the real thing

**Files:**
- Modify: `README.md` — the section describing the listener and sessions

- [ ] **Step 1: Re-authorise, since the current string is dead**

Request a code, read it from chat `777000` with the listener session (which is alive and separate), complete 2FA, write the new `SESSION_STRING`.

- [ ] **Step 2: Verify two concurrent callers serialise**

Run two `telegram_get_messages` calls at the same moment from two shells and confirm both return, neither raises `AuthKeyDuplicated`, and the session still authorises afterwards.

- [ ] **Step 3: Document the behaviour**

One paragraph in `README.md`: the server connects per call and serialises on a lock, so several Claude Code windows share one account safely; the listener is exempt because it has its own session.

- [ ] **Step 4: Commit**

```bash
git add README.md
git commit -m "document per-call connection"
```

# One connection at a time: per-call connect with a cross-process lock

Date: 2026-12-10

## Intent and why

Several `telegram_mcp.server` processes hold one Telegram auth key at the same time.
Telegram destroys a key it sees connected from two IP addresses simultaneously, so the
session dies every few days and every death costs a login code typed by hand. It
happened six times in three weeks.

The cause, measured rather than guessed: `telegram` sits in the **global** `mcpServers`
of `~/.claude.json`, so every Claude Code session on the machine spawns its own server
process. Seven were running, two of them holding an ESTABLISHED TCP connection on the
same key, the oldest process 10 days old. A VPN that moves between exit nodes (Amsterdam,
Naaldwijk, The Hague were all seen) supplies the "two different IP addresses".

Connection caching has been in `server.py` since the initial commit and `disconnect` is
never called, so there is no earlier behaviour to return to: what changed is the number
of concurrent Claude Code windows, not the code.

## Goals

- Two server processes can never be connected with the same key at once.
- A blocked call says it is waiting on another Claude Code session, not `AuthKeyDuplicated`.
- No new long-lived process, no change to the global MCP config.

## Non-goals

- Reaping the stale server processes. Under this design they stop mattering.
- Changing where the session string lives or how it is issued.

## Anti-goals

- Making the listener daemon take the lock. It is a different session and must keep its
  own persistent connection; sharing the lock would deadlock the two against each other.
- Protection that depends on a human remembering to start something.

## Constraints

- All 34 tools reach Telegram through one seam: `get_client()` (`server.py:79`), called
  once from `call_tool` (`server.py:811`).
- The lock must survive a process that is killed, so it has to be an OS-level `flock`
  rather than a file whose presence means "held".

## Approaches

1. **Daemon owns the session, servers proxy to it over a socket.** Closes the problem
   completely and costs no per-call latency, and the existing listener daemon could take
   the role. Rejected for now as a rewrite rather than a fix; it stays the fallback if
   per-call latency proves unacceptable.
2. **Disconnect after every call, no lock.** Shrinks the collision window to the length of
   one call but leaves it open: two windows calling at the same second still burn the key.
   Rejected — "rarely" is what the last six weeks already disproved.
3. **Per-call connect plus a cross-process lock.** Chosen. The lock makes a second
   simultaneous connection impossible by construction, at the price of a Telegram handshake
   on every call and serialised access across windows.

## Design

In `call_tool`, around the whole tool body:

1. Acquire an exclusive `flock` on `~/.telegram-mcp/connection.lock`.
2. Connect, run the tool, disconnect.
3. Release.

A wait longer than ~30s returns a plain "busy, another Claude Code session is using
Telegram" instead of blocking forever.

## Costs, accepted

- Roughly half a second to a second of handshake added to every tool call.
- Long-running tools (`telegram_wait_response`, interview waits) hold the lock for their
  whole wait, so Telegram is unavailable in other windows meanwhile.

## Left to the builder

- Where the lock helper lives and how it is tested without real Telegram.
- Whether the timeout is a constant or configurable.

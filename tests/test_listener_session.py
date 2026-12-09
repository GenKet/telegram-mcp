"""Which session the listener daemon connects with.

Sharing one session string between the daemon and the MCP server is what repeatedly
destroyed this account's auth key, so the choice is worth pinning down.
"""

import pytest

from telegram_mcp.listener import LISTENER_DEVICE_MODEL, session_string


def test_prefers_its_own_session():
    env = {"LISTENER_SESSION_STRING": "listener", "SESSION_STRING": "server"}
    assert session_string(env) == "listener"


def test_falls_back_to_the_server_session():
    assert session_string({"SESSION_STRING": "server"}) == "server"


def test_empty_listener_string_falls_back():
    # An env var left blank in .env is "set" but useless — it must not win.
    env = {"LISTENER_SESSION_STRING": "", "SESSION_STRING": "server"}
    assert session_string(env) == "server"


def test_no_session_at_all_is_an_error():
    with pytest.raises(KeyError):
        session_string({})


def test_device_model_differs_from_the_server_default():
    from telegram_mcp.session_creator import TelegramSessionCreator

    server_default = TelegramSessionCreator(1, "hash").device_model
    assert LISTENER_DEVICE_MODEL != server_default

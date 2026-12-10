"""MCP Server for Telegram bot testing."""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

from .client import TelegramTestClient
from .ai import AIHelper
from . import interview_rules as rules
from . import interview_store as store
from . import connection_lock

# Load environment variables from project root
_project_root = Path(__file__).parent.parent.parent
_env_file = _project_root / ".env"
load_dotenv(_env_file)

# Initialize MCP server
server = Server("telegram-mcp")

# Global client instance
_client: TelegramTestClient | None = None
_connected: bool = False
_ai: AIHelper | None = None

_TOPIC_PROPERTY = {
    "type": ["integer", "string"],
    "description": "Forum topic id — read only that topic (get ids from telegram_list_topics)",
}

_MIN_DATE_PROPERTY = {
    "type": "string",
    "description": "Ignore messages older than this ISO date/datetime, e.g. '2026-09-02' or '2026-09-02T18:00'",
}

_MAX_DATE_PROPERTY = {
    "type": "string",
    "description": "Start from messages older than this ISO date/datetime (upper bound of the window)",
}

_PEER_PROPERTY = {
    "type": "string",
    "description": "Username, t.me link or numeric id of the peer (user/bot/group/private group) to interact with. If not provided, uses the default peer set via telegram_set_bot.",
}


def _describe_listener(beat: dict | None) -> str:
    """Human-readable listener health — a live process with a dead link is not 'alive'."""
    if beat is None:
        return "never started"
    age = int(beat["age"])
    if age >= 60:
        return f"dead, last seen {age}s ago — rely on telegram_interview_pending"
    if beat["connected"] is False:
        return f"process alive {age}s ago but DISCONNECTED — replies delayed, use telegram_interview_pending"
    return f"alive {age}s ago"


def _optional_int(value: Any) -> int | None:
    """Tool arguments arrive as strings just as often as ints."""
    return int(value) if value not in (None, "") else None


def get_ai() -> AIHelper:
    """Get or create the AI helper."""
    global _ai
    if _ai is None:
        _ai = AIHelper()
    return _ai


async def get_client() -> TelegramTestClient:
    """Get or create the Telegram client."""
    global _client, _connected

    if _client is None:
        api_id = os.getenv("API_ID")
        api_hash = os.getenv("API_HASH")
        phone = os.getenv("PHONE")
        session_string = os.getenv("SESSION_STRING")
        session_name = os.getenv("SESSION_NAME", "telegram_mcp_session")

        if not api_id or not api_hash:
            raise Exception(
                "API_ID and API_HASH must be set in environment variables. "
                "Get them from https://my.telegram.org/apps"
            )

        _client = TelegramTestClient(
            api_id=int(api_id),
            api_hash=api_hash,
            session_string=session_string,
            session_name=session_name,
            phone=phone,
        )

    # Check actual connection state, not just the flag
    is_actually_connected = (
        _client.client is not None
        and _client.client.is_connected()
    )

    if not is_actually_connected:
        await _client.connect()
        _connected = True

    return _client


@server.list_tools()
async def list_tools() -> list[Tool]:
    """List available tools."""
    return [
        Tool(
            name="telegram_connect",
            description="Connect to Telegram and optionally set the default peer (bot/user/group) to interact with",
            inputSchema={
                "type": "object",
                "properties": {
                    "bot_username": {
                        "type": "string",
                        "description": "Username of the default peer to interact with (without @). Optional — tools also accept a per-call 'peer' parameter.",
                    }
                },
            },
        ),
        Tool(
            name="telegram_send_message",
            description="Send a text message to a peer (bot, user, or group) and get the response",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Message text to send",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["text"],
            },
        ),
        Tool(
            name="telegram_click_button",
            description="Click a button on the keyboard (reply or inline)",
            inputSchema={
                "type": "object",
                "properties": {
                    "button_text": {
                        "type": "string",
                        "description": "Text of the button to click",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["button_text"],
            },
        ),
        Tool(
            name="telegram_get_keyboard",
            description="Get the current keyboard buttons shown in the conversation",
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_get_messages",
            description="Get recent messages from the conversation with a peer (bot, user, or group). Media is auto-downloaded by default; pass download_media=false to skip.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Number of messages to retrieve (default: 10)",
                        "default": 10,
                    },
                    "download_media": {
                        "type": "boolean",
                        "description": "Download all media in returned messages to /tmp/tg_mcp_media and include 'media_path' per message (default: true)",
                        "default": True,
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_send_voice",
            description="Send a voice message to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the voice file (ogg/mp3/wav)",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="telegram_wait_response",
            description="Wait for a new response from a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "timeout": {
                        "type": ["integer", "string"],
                        "description": "Timeout in seconds (default: 30)",
                        "default": 30,
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_set_bot",
            description="Set the default peer (bot/user/group) for all subsequent operations",
            inputSchema={
                "type": "object",
                "properties": {
                    "bot_username": {
                        "type": "string",
                        "description": "Username of the peer (without @)",
                    }
                },
                "required": ["bot_username"],
            },
        ),
        Tool(
            name="telegram_get_session_string",
            description="Get the current session string for storage (useful after first auth)",
            inputSchema={
                "type": "object",
                "properties": {},
            },
        ),
        Tool(
            name="telegram_open_webapp",
            description="Open a WebApp button and get the URL with init data. Use this to test Mini Apps.",
            inputSchema={
                "type": "object",
                "properties": {
                    "button_text": {
                        "type": "string",
                        "description": "Text of the WebApp button to click. If not provided, clicks the first WebApp button found.",
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_send_photo",
            description="Send a photo to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the photo file (jpg/png/webp)",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption for the photo",
                        "default": "",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="telegram_send_file",
            description="Send a file/document to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the file to send",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption for the file",
                        "default": "",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="telegram_send_video",
            description="Send a video to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the video file (mp4/mov/avi)",
                    },
                    "caption": {
                        "type": "string",
                        "description": "Optional caption for the video",
                        "default": "",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="telegram_send_video_note",
            description="Send a video note (circle/кружок) to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "Path to the video file for the circle message (mp4, should be square)",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["file_path"],
            },
        ),
        Tool(
            name="telegram_ai_send_message",
            description="Generate a text message via GPT from a prompt and send it to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Prompt for GPT describing what the message should say",
                    },
                    "system": {
                        "type": "string",
                        "description": "Optional system prompt to set tone/style",
                    },
                    "model": {
                        "type": "string",
                        "description": "OpenAI chat model (default: gpt-4o-mini)",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["prompt"],
            },
        ),
        Tool(
            name="telegram_ai_send_voice",
            description="Generate a voice message via OpenAI TTS from text (or from a GPT prompt) and send it to a peer",
            inputSchema={
                "type": "object",
                "properties": {
                    "text": {
                        "type": "string",
                        "description": "Text to speak. Either 'text' or 'prompt' must be provided.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Optional prompt for GPT to generate the text first, then synthesize it. Either 'text' or 'prompt' must be provided.",
                    },
                    "voice": {
                        "type": "string",
                        "description": "TTS voice (alloy, echo, fable, onyx, nova, shimmer). Default: alloy",
                    },
                    "model": {
                        "type": "string",
                        "description": "TTS model (default: tts-1)",
                    },
                    "system": {
                        "type": "string",
                        "description": "Optional system prompt when using 'prompt' mode",
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_transcribe_voice",
            description="Download a voice message or video note from the conversation and transcribe it via Whisper",
            inputSchema={
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": ["integer", "string"],
                        "description": "Specific message id to transcribe. If omitted, finds the latest voice/video_note in the conversation.",
                    },
                    "language": {
                        "type": "string",
                        "description": "Optional ISO language code hint (e.g. 'ru', 'en') to improve accuracy",
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_analyze_voice",
            description="Transcribe a voice/video_note via Whisper and analyze the content with GPT based on a prompt",
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Question/instruction for GPT about the transcript (e.g. 'summarize', 'extract action items', 'identify sentiment')",
                        "default": "Summarize the content of this voice message and highlight the key points.",
                    },
                    "message_id": {
                        "type": ["integer", "string"],
                        "description": "Specific message id. If omitted, finds the latest voice/video_note.",
                    },
                    "language": {
                        "type": "string",
                        "description": "Optional ISO language code hint for transcription",
                    },
                    "model": {
                        "type": "string",
                        "description": "OpenAI chat model for analysis (default: gpt-4o-mini)",
                    },
                    "peer": _PEER_PROPERTY,
                },
            },
        ),
        Tool(
            name="telegram_read_channel",
            description=(
                "Read posts/messages from a Telegram channel, group, or user chat. "
                "Supports pagination via offset_id — call repeatedly with oldest_id from previous result to read the full history. "
                "Media is auto-downloaded by default; pass download_media=false to skip."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "channel": {
                        "type": "string",
                        "description": "Channel, group or user: username ('durov'), t.me link, or numeric id for private groups/channels (e.g. '2156914166' or '-1002156914166')",
                    },
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Number of messages to fetch, max 100 per call (default: 100)",
                        "default": 100,
                    },
                    "offset_id": {
                        "type": ["integer", "string"],
                        "description": "Fetch messages older than this ID. Use oldest_id from previous response for pagination. 0 = start from newest.",
                        "default": 0,
                    },
                    "download_media": {
                        "type": "boolean",
                        "description": "Download all media (photos/videos/docs/voice) to /tmp/tg_mcp_media and include 'media_path' per message (default: true)",
                        "default": True,
                    },
                    "topic_id": _TOPIC_PROPERTY,
                    "min_date": _MIN_DATE_PROPERTY,
                    "max_date": _MAX_DATE_PROPERTY,
                },
                "required": ["channel"],
            },
        ),
        Tool(
            name="telegram_find_chat",
            description=(
                "Find chats/groups/channels/users by a name or username substring — returns their numeric id, "
                "type and username, so private groups can then be read by id. Empty query lists recent dialogs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Part of the chat name or username (case-insensitive). Empty = list most recent dialogs.",
                    },
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max results (default: 20)",
                        "default": 20,
                    },
                },
            },
        ),
        Tool(
            name="telegram_search_messages",
            description=(
                "Server-side text search over messages in one chat, or across all chats when 'peer' is omitted. "
                "Far cheaper than paginating full history. Supports pagination via offset_id."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Text to search for"},
                    "peer": _PEER_PROPERTY,
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max messages to return, max 100 (default: 50)",
                        "default": 50,
                    },
                    "offset_id": {
                        "type": ["integer", "string"],
                        "description": "Return messages older than this id. Use oldest_id from the previous response.",
                        "default": 0,
                    },
                    "from_user": {
                        "type": "string",
                        "description": "Only messages from this sender (username or numeric id). Single-chat search only.",
                    },
                    "topic_id": _TOPIC_PROPERTY,
                    "min_date": _MIN_DATE_PROPERTY,
                    "max_date": _MAX_DATE_PROPERTY,
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="telegram_get_thread",
            description=(
                "Show one message in context: what it replies to and every reply to it. "
                "Works in forums/channel comments via real threads and in plain groups by "
                "scanning recent history."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                    "message_id": {
                        "type": ["integer", "string"],
                        "description": "The message whose thread you want",
                    },
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max replies to return (default: 50)",
                        "default": 50,
                    },
                    "scan": {
                        "type": ["integer", "string"],
                        "description": "How far back to scan in plain groups, in messages (default: 300)",
                        "default": 300,
                    },
                },
                "required": ["peer", "message_id"],
            },
        ),
        Tool(
            name="telegram_list_topics",
            description=(
                "List forum topics of a supergroup with their ids, so a single topic can be read "
                "instead of the whole mixed stream. Reports is_forum=false for plain chats."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max topics to return (default: 100)",
                        "default": 100,
                    },
                },
                "required": ["peer"],
            },
        ),
        Tool(
            name="telegram_export_chat",
            description=(
                "Export a chat's history to a local file (jsonl or md) and return only the path and stats. "
                "Use this instead of paginating telegram_read_channel for big dumps — the messages never "
                "pass through the conversation, so a 16k-message chat costs one short response."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                    "out_path": {
                        "type": "string",
                        "description": "Where to write the file (default: /tmp/tg_mcp_export/chat_<id>_<timestamp>.<fmt>)",
                    },
                    "format": {
                        "type": "string",
                        "enum": ["jsonl", "md"],
                        "description": "jsonl for machine reading (default), md for a readable transcript",
                        "default": "jsonl",
                    },
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max messages to export (default: whole history in the given window)",
                    },
                    "topic_id": _TOPIC_PROPERTY,
                    "min_date": _MIN_DATE_PROPERTY,
                    "max_date": _MAX_DATE_PROPERTY,
                },
                "required": ["peer"],
            },
        ),
        Tool(
            name="telegram_digest",
            description=(
                "Summarize a period of a chat via GPT — what broke, who did what, what is still open. "
                "Optionally sends the summary to a peer ('me' = Saved Messages)."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                    "hours": {
                        "type": ["integer", "string"],
                        "description": "Summarize the last N hours (default: 12). Ignored when min_date is given.",
                        "default": 12,
                    },
                    "min_date": _MIN_DATE_PROPERTY,
                    "max_date": _MAX_DATE_PROPERTY,
                    "topic_id": _TOPIC_PROPERTY,
                    "limit": {
                        "type": ["integer", "string"],
                        "description": "Max messages to feed the model (default: 300)",
                        "default": 300,
                    },
                    "send_to": {
                        "type": "string",
                        "description": "Send the summary to this peer — 'me' for Saved Messages. Omit to only return it.",
                    },
                    "system": {
                        "type": "string",
                        "description": "Optional system prompt to change focus or language of the summary",
                    },
                    "model": {
                        "type": "string",
                        "description": "OpenAI chat model (default: gpt-4o-mini)",
                    },
                },
                "required": ["peer"],
            },
        ),
        Tool(
            name="telegram_interview_start",
            description=(
                "Create a brief-gathering interview in 'draft': store the goal and the checklist "
                "of questions YOU generated. Sends nothing — show the first message to the owner first."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Short slug identifying the interview, e.g. 'clientx-site'"},
                    "peer": _PEER_PROPERTY,
                    "goal": {"type": "string", "description": "What the owner wants to find out, in their own words"},
                    "questions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Checklist of questions to close, one per point",
                    },
                    "max_messages": {
                        "type": ["integer", "string"],
                        "description": "Stop and ask the owner after this many sent messages (default: 10)",
                        "default": 10,
                    },
                },
                "required": ["id", "peer", "goal", "questions"],
            },
        ),
        Tool(
            name="telegram_interview_send",
            description=(
                "Send a message to the interviewee and record which checklist items it asks about. "
                "Refuses when the peer has not replied yet, the message limit is reached, or the "
                "interview is finished or escalated."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Interview id"},
                    "text": {"type": "string", "description": "Exact text to send"},
                    "covers": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Checklist item ids this message asks about, e.g. ['q1','q2']",
                    },
                },
                "required": ["id", "text"],
            },
        ),
        Tool(
            name="telegram_interview_list",
            description="List interviews with status, checklist progress, who spoke last, and whether the listener daemon is alive.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="telegram_ask",
            description=(
                "Ask a peer one thing the owner asked you to find out ('when can he meet?', "
                "'is the invoice paid?') and send it right away — the owner's request IS the approval. "
                "Creates a one-item interview, so the reply is tracked and reported back like any other. "
                "For multi-point briefs use telegram_interview_start instead."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "peer": _PEER_PROPERTY,
                    "text": {"type": "string", "description": "Exact message to send, phrased as the owner would"},
                    "about": {
                        "type": "string",
                        "description": "What you need to learn, for the checklist, e.g. 'когда может встретиться'",
                    },
                    "id": {
                        "type": "string",
                        "description": "Optional interview id (default: ask-<peer>-<HHMMSS>)",
                    },
                },
                "required": ["peer", "text", "about"],
            },
        ),
        Tool(
            name="telegram_interview_pending",
            description=(
                "Fetch unprocessed replies for an interview and the current checklist. Always re-reads "
                "the chat itself, so it works even if the listener daemon was down."
            ),
            inputSchema={
                "type": "object",
                "properties": {"id": {"type": "string", "description": "Interview id"}},
                "required": ["id"],
            },
        ),
        Tool(
            name="telegram_interview_mark",
            description=(
                "Record what the replies answered: close checklist items and advance the processed-message "
                "pointer. Call this after reading telegram_interview_pending."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Interview id"},
                    "marks": {
                        "type": "array",
                        "description": "One entry per checklist item you are closing",
                        "items": {
                            "type": "object",
                            "properties": {
                                "item_id": {"type": "string", "description": "Checklist item id, e.g. 'q1'"},
                                "status": {"type": "string", "enum": ["answered", "skipped"], "default": "answered"},
                                "answer": {"type": "string", "description": "The answer distilled from the reply"},
                            },
                            "required": ["item_id"],
                        },
                    },
                    "seen_up_to": {
                        "type": ["integer", "string"],
                        "description": "Highest peer message id you processed (from telegram_interview_pending)",
                    },
                },
                "required": ["id", "marks"],
            },
        ),
        Tool(
            name="telegram_interview_escalate",
            description=(
                "Hand the conversation back to the owner without answering the peer — for questions outside "
                "the checklist: price, deadlines, contracts, a call request, or a negative turn."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Interview id"},
                    "reason": {"type": "string", "description": "Why a human is needed, quoting the peer"},
                },
                "required": ["id", "reason"],
            },
        ),
        Tool(
            name="telegram_interview_finish",
            description="Close the interview with a summary; 'send_to' delivers a copy (use 'me' for Saved Messages).",
            inputSchema={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "Interview id"},
                    "summary": {"type": "string", "description": "The brief you assembled from the answers"},
                    "send_to": {"type": "string", "description": "Peer to send the summary to — 'me' for Saved Messages"},
                },
                "required": ["id", "summary"],
            },
        ),
        Tool(
            name="telegram_download_media",
            description="Download media of a specific message by its id. Returns the local file path so it can be read/viewed.",
            inputSchema={
                "type": "object",
                "properties": {
                    "message_id": {
                        "type": ["integer", "string"],
                        "description": "ID of the message whose media should be downloaded",
                    },
                    "peer": _PEER_PROPERTY,
                },
                "required": ["message_id"],
            },
        ),
    ]


async def _run_tool(
    name: str, arguments: dict[str, Any], client: TelegramTestClient
) -> list[TextContent]:
    """Dispatch one tool against a client that is already connected."""
    try:
        peer = arguments.get("peer")

        if name == "telegram_connect":
            bot_username = arguments.get("bot_username")
            if bot_username:
                await client.set_bot(bot_username)
                result = {"status": "connected", "peer": bot_username}
            else:
                result = {
                    "status": "connected",
                    "peer": None,
                    "note": "No default peer set. Pass 'peer' to individual tools or use telegram_set_bot.",
                }

        elif name == "telegram_send_message":
            text = arguments["text"]
            result = await client.send_message(text, peer=peer)

        elif name == "telegram_click_button":
            button_text = arguments["button_text"]
            result = await client.click_button(button_text, peer=peer)

        elif name == "telegram_get_keyboard":
            result = await client.get_keyboard(peer=peer)

        elif name == "telegram_get_messages":
            limit = int(arguments.get("limit", 10))
            download_media = bool(arguments.get("download_media", True))
            result = await client.get_messages(limit, peer=peer, download_media=download_media)

        elif name == "telegram_send_voice":
            file_path = arguments["file_path"]
            result = await client.send_voice(file_path, peer=peer)

        elif name == "telegram_wait_response":
            timeout = int(arguments.get("timeout", 30))
            result = await client.wait_for_response(timeout, peer=peer)

        elif name == "telegram_set_bot":
            bot_username = arguments["bot_username"]
            await client.set_bot(bot_username)
            result = {"status": "ok", "bot": bot_username}

        elif name == "telegram_get_session_string":
            session_string = client.get_session_string()
            result = {"session_string": session_string}

        elif name == "telegram_open_webapp":
            button_text = arguments.get("button_text")
            result = await client.open_webapp(button_text, peer=peer)

        elif name == "telegram_send_file":
            file_path = arguments["file_path"]
            caption = arguments.get("caption", "")
            result = await client.send_file(file_path, caption=caption, peer=peer)

        elif name == "telegram_send_video":
            file_path = arguments["file_path"]
            caption = arguments.get("caption", "")
            result = await client.send_video(file_path, caption=caption, peer=peer)

        elif name == "telegram_send_video_note":
            file_path = arguments["file_path"]
            result = await client.send_video_note(file_path, peer=peer)

        elif name == "telegram_send_photo":
            file_path = arguments["file_path"]
            caption = arguments.get("caption", "")
            result = await client.send_photo(file_path, caption=caption, peer=peer)

        elif name == "telegram_read_channel":
            channel = arguments["channel"]
            limit = int(arguments.get("limit", 100))
            offset_id = int(arguments.get("offset_id", 0))
            download_media = bool(arguments.get("download_media", True))
            result = await client.read_channel(
                channel,
                limit=limit,
                offset_id=offset_id,
                download_media=download_media,
                topic_id=_optional_int(arguments.get("topic_id")),
                min_date=arguments.get("min_date"),
                max_date=arguments.get("max_date"),
            )

        elif name == "telegram_find_chat":
            result = await client.find_chat(
                arguments.get("query", ""),
                limit=int(arguments.get("limit", 20)),
            )

        elif name == "telegram_search_messages":
            result = await client.search_messages(
                arguments["query"],
                peer=peer,
                limit=int(arguments.get("limit", 50)),
                offset_id=int(arguments.get("offset_id", 0)),
                from_user=arguments.get("from_user"),
                topic_id=_optional_int(arguments.get("topic_id")),
                min_date=arguments.get("min_date"),
                max_date=arguments.get("max_date"),
            )

        elif name == "telegram_get_thread":
            result = await client.get_thread(
                arguments["peer"],
                int(arguments["message_id"]),
                limit=int(arguments.get("limit", 50)),
                scan=int(arguments.get("scan", 300)),
            )

        elif name == "telegram_list_topics":
            result = await client.list_topics(
                arguments["peer"],
                limit=int(arguments.get("limit", 100)),
            )

        elif name == "telegram_export_chat":
            limit = arguments.get("limit")
            result = await client.export_chat(
                arguments["peer"],
                out_path=arguments.get("out_path"),
                fmt=arguments.get("format", "jsonl"),
                limit=int(limit) if limit else None,
                topic_id=_optional_int(arguments.get("topic_id")),
                min_date=arguments.get("min_date"),
                max_date=arguments.get("max_date"),
            )

        elif name == "telegram_digest":
            ai = get_ai()
            min_date = arguments.get("min_date")
            if not min_date:
                hours = int(arguments.get("hours", 12))
                min_date = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()

            messages = await client.collect_messages(
                peer=arguments["peer"],
                limit=int(arguments.get("limit", 300)),
                topic_id=_optional_int(arguments.get("topic_id")),
                min_date=min_date,
                max_date=arguments.get("max_date"),
            )
            if not messages:
                result = {"summary": None, "messages_analyzed": 0, "note": "no messages in this period"}
            else:
                transcript = "\n".join(
                    f"[{m['date']}] {m.get('sender') or 'unknown'}: {m['text']}"
                    + (f" <{m['media_type']}>" if m.get("media_type") else "")
                    for m in messages
                )
                summary = await ai.generate_text(
                    prompt=f"Сообщения чата за период:\n\n{transcript}",
                    system=arguments.get("system")
                    or (
                        "Ты дежурный инженер. Сожми переписку в сводку на русском: "
                        "1) что сломалось и как решили, 2) что ещё висит без ответа, "
                        "3) кто чем занимался. Коротко, пунктами, без воды."
                    ),
                    model=arguments.get("model"),
                )
                result = {
                    "summary": summary,
                    "messages_analyzed": len(messages),
                    "period": {"from": messages[0]["date"], "to": messages[-1]["date"]},
                }
                send_to = arguments.get("send_to")
                if send_to:
                    await client.send_message(summary, peer=send_to)
                    result["sent_to"] = send_to

        elif name == "telegram_interview_start":
            state = store.create(
                arguments["id"],
                arguments["peer"],
                arguments["goal"],
                list(arguments["questions"]),
                max_messages=int(arguments.get("max_messages", 10)),
            )
            result = {
                "id": state["id"],
                "status": state["status"],
                "checklist": state["checklist"],
                "note": "draft created, nothing sent — show the first message to the owner, then call telegram_interview_send",
            }

        elif name == "telegram_interview_send":
            state = store.load(arguments["id"])
            allowed, reason = rules.can_send(state, datetime.now(timezone.utc))
            if not allowed:
                result = {"sent": False, "reason": reason, "status": state["status"]}
            else:
                sent = await client.send_plain(arguments["text"], peer=state["peer"])
                state["peer_id"] = sent["peer_id"]
                rules.record_sent(
                    state,
                    arguments["text"],
                    message_id=sent["message_id"],
                    covers=list(arguments.get("covers") or []),
                    now=datetime.now(timezone.utc),
                )
                store.save(state)
                result = {
                    "sent": True,
                    "status": state["status"],
                    "message_id": sent["message_id"],
                    "sent_count": state["sent_count"],
                    "open_items": [item["id"] for item in rules.open_items(state)],
                }

        elif name == "telegram_interview_list":
            beat = store.heartbeat_status()
            result = {
                "listener": _describe_listener(beat),
                "interviews": [
                    {
                        "id": state["id"],
                        "peer": state["peer"],
                        "status": state["status"],
                        "escalation": state["escalation"],
                        "closed_items": sum(
                            1 for item in state["checklist"] if item["status"] in rules.CLOSED_STATUSES
                        ),
                        "total_items": len(state["checklist"]),
                        "last_sender": rules.last_sender(state),
                        "sent_count": state["sent_count"],
                    }
                    for state in store.load_all()
                ],
            }

        elif name == "telegram_ask":
            now = datetime.now(timezone.utc)
            interview_id = arguments.get("id") or f"ask-{arguments['peer']}-{now.strftime('%H%M%S')}"
            state = store.create(
                interview_id,
                arguments["peer"],
                arguments["about"],
                [arguments["about"]],
                max_messages=4,
            )
            sent = await client.send_plain(arguments["text"], peer=state["peer"])
            state["peer_id"] = sent["peer_id"]
            rules.record_sent(state, arguments["text"], sent["message_id"], ["q1"], now)
            store.save(state)
            result = {
                "id": state["id"],
                "asked": arguments["about"],
                "message_id": sent["message_id"],
                "status": state["status"],
                "note": "reply will be picked up by the listener; read it with telegram_interview_pending",
            }

        elif name == "telegram_interview_pending":
            state = store.load(arguments["id"])
            fetched, peer_id = await client.messages_since(
                state["peer"], after_id=state["last_seen_message_id"]
            )
            state["peer_id"] = peer_id
            added = rules.merge_messages(state, fetched)
            store.save(state)
            result = {
                "id": state["id"],
                "status": state["status"],
                "new_messages": added,
                "replies": rules.delta(state),
                "checklist": state["checklist"],
                "open_items": [item["id"] for item in rules.open_items(state)],
                "sent_count": state["sent_count"],
                "max_messages": state["max_messages"],
            }

        elif name == "telegram_interview_mark":
            state = store.load(arguments["id"])
            rules.mark_answers(
                state,
                list(arguments["marks"]),
                seen_up_to=_optional_int(arguments.get("seen_up_to")),
            )
            store.save(state)
            result = {
                "id": state["id"],
                "status": state["status"],
                "open_items": [item["id"] for item in rules.open_items(state)],
                "complete": rules.is_complete(state),
            }

        elif name == "telegram_interview_escalate":
            state = store.load(arguments["id"])
            rules.escalate(state, arguments["reason"])
            store.save(state)
            result = {"id": state["id"], "status": state["status"], "escalation": state["escalation"]}

        elif name == "telegram_interview_finish":
            state = store.load(arguments["id"])
            rules.finish(state, arguments["summary"])
            store.save(state)
            result = {
                "id": state["id"],
                "status": state["status"],
                "path": str(store.interview_path(state["id"])),
                "answers": [
                    {"question": item["question"], "answer": item["answer"], "status": item["status"]}
                    for item in state["checklist"]
                ],
            }
            send_to = arguments.get("send_to")
            if send_to:
                await client.send_plain(arguments["summary"], peer=send_to)
                result["sent_to"] = send_to

        elif name == "telegram_download_media":
            message_id = int(arguments["message_id"])
            result = await client.download_message(message_id, peer=peer)

        elif name == "telegram_ai_send_message":
            ai = get_ai()
            text = await ai.generate_text(
                prompt=arguments["prompt"],
                system=arguments.get("system"),
                model=arguments.get("model"),
            )
            send_result = await client.send_message(text, peer=peer)
            result = {"generated_text": text, "response": send_result}

        elif name == "telegram_ai_send_voice":
            ai = get_ai()
            text = arguments.get("text")
            prompt = arguments.get("prompt")
            if not text and not prompt:
                raise Exception("Either 'text' or 'prompt' must be provided")
            if not text:
                text = await ai.generate_text(
                    prompt=prompt,
                    system=arguments.get("system"),
                )
            voice_path = await ai.generate_voice(
                text=text,
                voice=arguments.get("voice"),
                model=arguments.get("model"),
            )
            try:
                send_result = await client.send_voice(voice_path, peer=peer)
            finally:
                if os.path.exists(voice_path):
                    os.unlink(voice_path)
            result = {"generated_text": text, "response": send_result}

        elif name == "telegram_transcribe_voice":
            ai = get_ai()
            message_id = arguments.get("message_id")
            if message_id is not None:
                message_id = int(message_id)
            download = await client.download_voice(peer=peer, message_id=message_id)
            file_path = download["file_path"]
            try:
                transcript = await ai.transcribe_audio(
                    file_path=file_path,
                    language=arguments.get("language"),
                )
            finally:
                if file_path and os.path.exists(file_path):
                    os.unlink(file_path)
            result = {
                "message_id": download["message_id"],
                "is_voice": download["is_voice"],
                "is_video_note": download["is_video_note"],
                "transcript": transcript,
            }

        elif name == "telegram_analyze_voice":
            ai = get_ai()
            message_id = arguments.get("message_id")
            if message_id is not None:
                message_id = int(message_id)
            download = await client.download_voice(peer=peer, message_id=message_id)
            file_path = download["file_path"]
            try:
                transcript = await ai.transcribe_audio(
                    file_path=file_path,
                    language=arguments.get("language"),
                )
            finally:
                if file_path and os.path.exists(file_path):
                    os.unlink(file_path)
            analysis_prompt = arguments.get(
                "prompt",
                "Summarize the content of this voice message and highlight the key points.",
            )
            analysis = await ai.generate_text(
                prompt=f"{analysis_prompt}\n\nTranscript:\n{transcript}",
                model=arguments.get("model"),
            )
            result = {
                "message_id": download["message_id"],
                "transcript": transcript,
                "analysis": analysis,
            }

        else:
            result = {"error": f"Unknown tool: {name}"}

        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]

    except Exception as e:
        error_result = {"error": str(e)}
        return [TextContent(type="text", text=json.dumps(error_result, ensure_ascii=False, indent=2))]


# These read and write ~/.telegram-mcp/interviews/ and never reach Telegram. Making them
# queue behind someone else's long wait would break the very path the tools recommend
# when the listener is down.
LOCAL_TOOLS = frozenset(
    {
        "telegram_interview_list",
        "telegram_interview_mark",
        "telegram_interview_escalate",
    }
)


def _needs_telegram(name: str, arguments: dict[str, Any]) -> bool:
    """Whether this call has to open Telegram at all."""
    if name in LOCAL_TOOLS:
        return False
    if name == "telegram_interview_finish":
        return bool(arguments.get("send_to"))
    return True


async def _close_client() -> None:
    """Close whatever get_client() opened, including what it left behind on failure.

    TelegramTestClient.connect() opens the socket and only then checks authorisation,
    so a failure there hands back no client while leaving one connected. Closing the
    module-level client instead of a returned handle covers both paths. A disconnect
    that itself fails must not propagate: it would discard a tool result that already
    succeeded, and an agent's answer to an error is to retry — sending a real person
    the same message twice.
    """
    global _connected
    if _client is not None:
        try:
            await _client.disconnect()
        except Exception:
            pass
    _connected = False


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    """Hold Telegram for exactly one call.

    Every Claude Code window runs its own copy of this server on the same session
    string, so a connection kept open between calls is a second IP waiting to happen
    and Telegram answers that by destroying the key. The lock makes the overlap
    impossible; disconnecting afterwards keeps the window to one call.
    """
    try:
        if not _needs_telegram(name, arguments):
            return await _run_tool(name, arguments, None)

        async with connection_lock.hold():
            try:
                client = await get_client()
                return await _run_tool(name, arguments, client)
            finally:
                await _close_client()
    except Exception as e:
        error_result = {"error": str(e)}
        return [TextContent(type="text", text=json.dumps(error_result, ensure_ascii=False, indent=2))]


def main():
    """Run the MCP server."""
    asyncio.run(run_server())


async def run_server():
    """Async server runner."""
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    main()

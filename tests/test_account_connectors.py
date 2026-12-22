"""CONDUIT_ALLOW_ACCOUNT_CONNECTORS: isolation by default, hidden calls when on."""
import asyncio
import json

import pytest
from claude_agent_sdk import StreamEvent

from conduit import sessions as sessions_mod
from conduit.config import Settings
from conduit.routes import messages as messages_mod
from conduit.sessions import Session, SessionManager
from conduit.streaming import stream_tool_events
from conduit.tool_bridge import is_internal_tool


class FakeClient:
    def __init__(self, options=None, messages=()):
        self.options, self.messages = options, messages

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def query(self, prompt):
        return None

    async def receive_response(self):
        for m in self.messages:
            yield m


@pytest.mark.parametrize("allow", [False, True])
@pytest.mark.parametrize("tools", [None, [{"name": "t", "input_schema": {"type": "object"}}]])
async def test_session_options(monkeypatch, allow, tools):
    monkeypatch.setattr(sessions_mod, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr(
        sessions_mod, "settings",
        lambda: Settings(_env_file=None, allow_account_connectors=allow),
    )
    sess = await SessionManager().create(tools_spec=tools)
    opts = sess.client.options
    assert opts.strict_mcp_config is (not allow)
    assert opts.env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert ("ToolSearch" in opts.tools) is allow
    assert sess.uses_pump is (allow or tools is not None)


@pytest.mark.parametrize("cfg,fmt,system,expected", [
    ({}, None, "Be brief.", "Be brief.\n\n" + sessions_mod._CONNECTOR_NOTICE),
    ({}, None, None, sessions_mod._CONNECTOR_NOTICE),
    ({}, {"type": "json_schema", "schema": {}}, "Be brief.", "Be brief."),
    ({"connector_notice": False}, None, "Be brief.", "Be brief."),
    ({"connector_notice": False}, None, None, None),
    ({"allow_account_connectors": True}, None, "Be brief.", "Be brief."),
])
async def test_connector_notice(monkeypatch, cfg, fmt, system, expected):
    monkeypatch.setattr(sessions_mod, "ClaudeSDKClient", FakeClient)
    monkeypatch.setattr(sessions_mod, "settings", lambda: Settings(_env_file=None, **cfg))
    mgr = SessionManager()
    sess = await mgr.create(system_prompt=system, output_format=fmt)
    path = sess.system_prompt_path
    got = open(path, encoding="utf-8", newline="").read() if path else None
    await mgr.delete(sess.id)
    assert got == expected


@pytest.mark.parametrize("allow,value", [(False, "disabled"), (True, "enabled")])
def test_connectors_header(monkeypatch, allow, value):
    monkeypatch.setattr(
        messages_mod, "settings",
        lambda: Settings(_env_file=None, allow_account_connectors=allow),
    )
    headers = messages_mod._response_headers(Session(id="s", client=None))
    assert headers == {"x-conduit-session-id": "s", "x-conduit-connectors": value}


def test_is_internal_tool():
    assert is_internal_tool("mcp__claude_ai_Adobe_for_creativity__font_search")
    assert is_internal_tool("ToolSearch")
    assert not is_internal_tool("mcp__conduit__ToolSearch")
    assert not is_internal_tool("WebSearch")


def _message(block, delta, stop):
    evs = [
        {"type": "message_start", "message": {"id": "m", "content": []}},
        {"type": "content_block_start", "index": 0, "content_block": block},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop}},
        {"type": "message_stop"},
    ]
    return [StreamEvent(uuid="u", session_id="s", event=e) for e in evs]


async def test_connector_call_is_hidden_from_client():
    msgs = _message(
        {"type": "tool_use", "id": "x", "name": "mcp__claude_ai_Docs__read", "input": {}},
        {"type": "input_json_delta", "partial_json": "{}"}, "tool_use",
    ) + _message({"type": "text", "text": ""}, {"type": "text_delta", "text": "hi"}, "end_turn")
    sess = Session(id="s", client=FakeClient(messages=msgs))
    sess.events_queue = asyncio.Queue()
    out = [json.loads(e["data"]) async for e in stream_tool_events(sess, "q", "m")]
    assert [e["type"] for e in out] == [
        "message_start", "content_block_start", "content_block_delta",
        "content_block_stop", "message_delta", "message_stop",
    ]
    assert out[1]["content_block"]["type"] == "text" and out[1]["index"] == 0
    assert out[4]["delta"]["stop_reason"] == "end_turn"

"""Offline compatibility checks for the SDK and tracing serializer migration."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import TypedDict
from uuid import UUID

import httpx
import numpy as np
from pydantic import BaseModel
import pytest

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph_sdk._async.http import _adecode_json, _aencode_json
from langgraph_sdk._sync.http import _decode_json, _encode_json
from langgraph_sdk.errors import _adecode_error_body, _decode_error_body
from langgraph_sdk.sse import SSEDecoder
from langsmith._internal import _orjson
from langsmith._internal._serde import dumps_json
from langsmith.secret import LANGSMITH_SECRET_MASK, LangSmithSecret


class EncodedModel(BaseModel):
    label: str


@dataclass
class EncodedRecord:
    identifier: UUID
    observed_at: datetime


class CheckpointState(TypedDict):
    count: int
    values: list[int]


@pytest.mark.asyncio
async def test_sdk_http_codecs_preserve_structured_values_and_empty_bodies():
    payload = {
        "array": np.array([1, 2], dtype=np.int64),
        "keys": {1: "one"},
        "model": EncodedModel(label="fixture"),
    }
    expected = {"array": [1, 2], "keys": {"1": "one"}, "model": {"label": "fixture"}}
    encoded = [_encode_json(payload), await _aencode_json(payload)]
    for headers, body in encoded:
        assert isinstance(body, bytes)
        assert headers == {"Content-Length": str(len(body)), "Content-Type": "application/json"}
        assert json.loads(body) == expected
        assert _decode_json(httpx.Response(200, content=body)) == expected
        assert await _adecode_json(httpx.Response(200, content=body)) == expected

    assert _encode_json(None) == ({}, None)
    assert await _aencode_json(None) == ({}, None)
    assert _decode_json(httpx.Response(204)) is None
    assert await _adecode_json(httpx.Response(204)) is None
    for content, expected_error in [(b'{"detail":"unavailable"}', {"detail": "unavailable"}),
                                    (b"unavailable", "unavailable")]:
        assert _decode_error_body(httpx.Response(503, content=content)) == expected_error
        assert await _adecode_error_body(httpx.Response(503, content=content)) == expected_error


def test_sdk_sse_preserves_event_identity_and_nested_multiline_json():
    decoder = SSEDecoder()
    for line in [b"id: fixture-event", b"event: update", b'data: {"values": [1,', b"data: 2]}"]:
        assert decoder.decode(line) is None
    part = decoder.decode(b"")
    assert part is not None
    assert part.event == "update"
    assert part.id == "fixture-event"
    assert part.data == {"values": [1, 2]}
    assert decoder.last_event_id == "fixture-event"
    assert decoder.decode(b"") is None


def test_langsmith_serializer_embeds_fragments_and_redacts_nested_secrets():
    identifier = UUID("00000000-0000-0000-0000-000000000001")
    observed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    payload = {
        "inputs": _orjson.Fragment(dumps_json({"nested": {"count": 2}})),
        "nested": [{"value": LangSmithSecret("fixture-secret-value")}],
        "keys": {LangSmithSecret("fixture-secret-key"): "masked", 1: "numeric"},
        "array": np.array([1, 2], dtype=np.int64),
        "record": EncodedRecord(identifier, observed_at),
    }
    encoded = dumps_json(payload)
    assert isinstance(encoded, bytes)
    assert b"fixture-secret-value" not in encoded
    assert b"fixture-secret-key" not in encoded
    decoded = json.loads(encoded)
    assert decoded["inputs"] == {"nested": {"count": 2}}
    assert decoded["nested"] == [{"value": LANGSMITH_SECRET_MASK}]
    assert decoded["keys"] == {LANGSMITH_SECRET_MASK: "masked", "1": "numeric"}
    assert decoded["array"] == [1, 2]
    assert decoded["record"]["identifier"] == str(identifier)
    assert datetime.fromisoformat(decoded["record"]["observed_at"]) == observed_at


def test_langsmith_serializer_preserves_large_integer_during_unicode_cleanup():
    encoded = dumps_json({"large": 2**80, "text": "before\ud800after"})
    assert isinstance(encoded, bytes)
    assert json.loads(encoded) == {"large": 2**80, "text": "beforeafter"}


@pytest.mark.asyncio
async def test_sqlite_checkpoint_survives_close_and_reopen(tmp_path):
    path = tmp_path / "checkpoint.sqlite"
    config = {"configurable": {"thread_id": "serialization-fixture"}}

    def build_graph(saver):
        builder = StateGraph(CheckpointState)
        builder.add_node("advance", lambda state: {"count": state["count"] + 1})
        builder.add_edge(START, "advance")
        builder.add_edge("advance", END)
        return builder.compile(checkpointer=saver)

    async with AsyncSqliteSaver.from_conn_string(str(path)) as saver:
        graph = build_graph(saver)
        result = await graph.ainvoke({"count": 1, "values": [1, 2]}, config=config)
        assert result == {"count": 2, "values": [1, 2]}
        assert (await graph.aget_state(config)).values == result

    assert path.is_file() and path.stat().st_size > 0
    async with AsyncSqliteSaver.from_conn_string(str(path)) as reopened:
        assert (await build_graph(reopened).aget_state(config)).values == result

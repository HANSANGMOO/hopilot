"""Unit tests for AgentWorker.run() — LogosDTO + LogosEvent ReAct loop."""

import asyncio
from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from core.bus import EventBus
from core.errors import LlmServerError
from core.models import (
    AgentCallbacks,
    BaseTool,
    HOChunk,
    HOMessage,
    HopilotPayload,
    LogosDTO,
    TextPayload,
    ToolCallPayload,
    ToolOutputPayload,
    ToolSchema,
)
from engine.agent_worker import (
    AgentWorker,
    ChunkDelta,
    MessageEnd,
    MessageStart,
    ReactEnd,
    ReactError,
    ReactStart,
)
from engine.payload_engine import PayloadEngine
from engine.tool_engine import ToolEngine


class _FakeArgsSchema(BaseModel):
    x: int


class _FakeTool(BaseTool):
    id = "fake_tool"
    name = "fake_tool"
    description = "fake"
    input_schema = _FakeArgsSchema

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(self, x: int) -> str:
        return f"val={x}"


def _make_dto(tool: BaseTool | None = None) -> LogosDTO:
    user_msg = HOMessage(
        role="user",
        chunks=[HOChunk(payload=TextPayload(text="hello"))],
    )
    return LogosDTO(
        memory=[],
        query=[user_msg],
        tools=[tool] if tool else [],
    )


@pytest.mark.anyio(backend="asyncio")
async def test_react_loop_three_turns_event_sequence_and_immutable_snapshots():
    tool = _FakeTool()
    dto = _make_dto(tool)
    initial_query_len = len(dto.query)
    payload_engine = PayloadEngine()
    tool_engine = ToolEngine()
    worker = AgentWorker(event_bus=MagicMock(spec=EventBus))

    observed_payloads: list[HopilotPayload] = []

    async def fake_stream_opener(payload: HopilotPayload) -> AsyncGenerator[HOChunk, None]:
        observed_payloads.append(payload)
        turn = len(observed_payloads)
        if turn <= 3:
            yield HOChunk(
                payload=ToolCallPayload(
                    call_id=f"call_{turn}",
                    tool_name="fake_tool",
                    tool_args={"x": turn},
                )
            )
        else:
            yield HOChunk(payload=TextPayload(text="final answer"))

    callbacks = AgentCallbacks(
        payload_builder=payload_engine.build_payload,
        stream_opener=fake_stream_opener,
        tool_executor=tool_engine.execute_tools,
    )

    events = [e async for e in worker.run(dto=dto, callbacks=callbacks)]

    # dto.query는 외부 부수효과 없이 보존됨
    assert len(dto.query) == initial_query_len

    # 4턴 스냅샷이 서로 덮어써지지 않고 누적 길이를 유지함
    assert [len(p.query) for p in observed_payloads] == [1, 3, 5, 7]

    # 마지막 턴 payload.query의 role 시퀀스와 tool.ref_id 검증
    last_query = observed_payloads[-1].query
    assert [m.role for m in last_query] == ["user", "ai", "tool", "ai", "tool", "ai", "tool"]
    assert last_query[2].ref_id == last_query[1].message_id
    assert last_query[4].ref_id == last_query[3].message_id
    assert last_query[6].ref_id == last_query[5].message_id

    # LogosEvent 프레임 검증
    assert isinstance(events[0], ReactStart)
    assert isinstance(events[-1], ReactEnd)

    msg_starts = [e.role for e in events if isinstance(e, MessageStart)]
    msg_ends = [e.role for e in events if isinstance(e, MessageEnd)]
    assert msg_starts == ["ai", "tool", "ai", "tool", "ai", "tool", "ai"]
    assert msg_ends == ["ai", "tool", "ai", "tool", "ai", "tool", "ai"]

    tool_outputs = [
        e.chunk.payload
        for e in events
        if isinstance(e, ChunkDelta) and isinstance(e.chunk.payload, ToolOutputPayload)
    ]
    assert [(o.call_id, o.output) for o in tool_outputs] == [
        ("call_1", "val=1"),
        ("call_2", "val=2"),
        ("call_3", "val=3"),
    ]


@pytest.mark.anyio(backend="asyncio")
async def test_stops_without_tool_execution_when_tool_executor_is_none():
    dto = _make_dto()
    worker = AgentWorker(event_bus=MagicMock(spec=EventBus))

    async def fake_stream_opener(_payload: HopilotPayload) -> AsyncGenerator[HOChunk, None]:
        yield HOChunk(payload=ToolCallPayload(call_id="c1", tool_name="fake_tool", tool_args={"x": 1}))

    callbacks = AgentCallbacks(
        payload_builder=AsyncMock(return_value=HopilotPayload(query=list(dto.query))),
        stream_opener=fake_stream_opener,
        tool_executor=None,
    )

    events = [e async for e in worker.run(dto=dto, callbacks=callbacks)]
    assert [e.role for e in events if isinstance(e, MessageStart)] == ["ai"]
    assert isinstance(events[-1], ReactEnd)


@pytest.mark.anyio(backend="asyncio")
async def test_emits_react_error_and_react_end_on_hopilot_error():
    dto = _make_dto()
    worker = AgentWorker(event_bus=MagicMock(spec=EventBus))

    async def failing_stream(_payload: HopilotPayload) -> AsyncGenerator[HOChunk, None]:
        raise LlmServerError("upstream failed", status_code=500)
        yield  # pragma: no cover

    callbacks = AgentCallbacks(
        payload_builder=AsyncMock(return_value=HopilotPayload(query=list(dto.query))),
        stream_opener=failing_stream,
    )

    events = [e async for e in worker.run(dto=dto, callbacks=callbacks)]
    assert isinstance(events[0], ReactStart)
    assert events[-2] == ReactError(message="upstream failed")
    assert isinstance(events[-1], ReactEnd)


@pytest.mark.anyio(backend="asyncio")
async def test_propagates_cancelled_error():
    dto = _make_dto()
    worker = AgentWorker(event_bus=MagicMock(spec=EventBus))

    async def cancelled_stream(_payload: HopilotPayload) -> AsyncGenerator[HOChunk, None]:
        raise asyncio.CancelledError()
        yield  # pragma: no cover

    callbacks = AgentCallbacks(
        payload_builder=AsyncMock(return_value=HopilotPayload(query=list(dto.query))),
        stream_opener=cancelled_stream,
    )

    with pytest.raises(asyncio.CancelledError):
        async for _ in worker.run(dto=dto, callbacks=callbacks):
            pass

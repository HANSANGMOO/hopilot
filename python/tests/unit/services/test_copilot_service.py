"""Unit tests for CopilotService, SessionHandler, and call_id/ref_id contracts."""

import asyncio
from typing import AsyncGenerator
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel, ValidationError

from api.api_manager import ApiManager
from contracts.copilot import CopilotRunStreamDTO
from controller.handlers.session_handler import SessionHandler
from core.bus import EventBus
from core.errors import LlmServerError
from core.models import (
    BaseTool,
    CopilotDTO,
    EType,
    HOChunk,
    HOMessage,
    HOSession,
    HopilotPayload,
    ModelInfo,
    StreamPayload,
    TextPayload,
    ToolCallPayload,
    ToolDTO,
    ToolOutputPayload,
    ToolSchema,
)
from engine.agent_worker import AgentWorker
from engine.payload_engine import PayloadEngine
from engine.tool_engine import ToolEngine
from services.copilot_service import CopilotService
from services.session_service import SessionService


class _Args(BaseModel):
    x: int


class _DummyTool(BaseTool):
    id = "dummy"
    name = "dummy"
    description = "dummy"
    input_schema = _Args

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(self, x: int) -> str:
        return f"res={x}"


class _FakeApiManager(ApiManager):
    def __init__(self, handler) -> None:
        super().__init__()
        self._handler = handler

    async def generate_stream(
        self, payload: HopilotPayload, model_info: ModelInfo
    ) -> AsyncGenerator[HOChunk, None]:
        async for chunk in self._handler(payload, model_info):
            yield chunk


class DescribeContracts:
    def it_enforces_ref_id_for_tool_messages_and_stream_dtos(self):
        with pytest.raises(ValidationError):
            HOMessage(role="tool")

        with pytest.raises(ValidationError):
            CopilotRunStreamDTO(
                chunk=HOChunk(payload=ToolOutputPayload(call_id="c1", tool_name="t", output="ok")),
                msg_id="msg_tool",
                session_id="sess_1",
                role="tool",
                timestamp="2026-01-01T00:00:00+09:00",
            )

        valid_msg = HOMessage(role="tool", ref_id="msg_ai")
        assert valid_msg.ref_id == "msg_ai"

    def it_enforces_call_id_on_tool_output_and_accepts_legacy_id_alias(self):
        with pytest.raises(ValidationError):
            ToolOutputPayload(tool_name="t", output="ok")  # type: ignore[call-arg]

        with pytest.raises(ValidationError):
            ToolOutputPayload(call_id="", tool_name="t", output="ok")

        migrated = ToolOutputPayload.model_validate(
            {"type": "tool_output", "id": "legacy_1", "tool_name": "t", "output": "ok"}
        )
        assert migrated.call_id == "legacy_1"


class DescribeCopilotService:
    @pytest.mark.anyio(backend="asyncio")
    async def it_streams_user_system_ai_tool_with_ref_id_and_merges_into_session(self):
        turn = 0

        async def handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield HOChunk(
                    payload=ToolCallPayload(call_id="call_1", tool_name="dummy", tool_args={"x": 9})
                )
            else:
                yield HOChunk(payload=TextPayload(text="안녕"))
                yield HOChunk(payload=TextPayload(text="하세요"))

        tool = _DummyTool()
        tool_engine = ToolEngine()
        service = CopilotService(
            event_bus=MagicMock(spec=EventBus),
            api_manager=_FakeApiManager(handler),
            payload_engine=PayloadEngine(),
            agent_worker=AgentWorker(event_bus=MagicMock(spec=EventBus)),
        )
        session = HOSession()
        model = ModelInfo(id="m1", provider="claude", display_name="Claude Test")
        dto = CopilotDTO(
            session=session,
            prompt="계산해줘",
            model=model,
            tool_set=ToolDTO(tools=[tool], execute_tools=tool_engine.execute_tools),
        )

        emitted = [d async for d in service.process_user_request(dto)]

        # 스트리밍 DTO role 순서: user -> system -> ai(tool_call) -> tool(tool_output) -> ai -> ai
        assert [d.role for d in emitted] == ["user", "system", "ai", "tool", "ai", "ai"]

        # tool DTO는 직전 ai 메시지의 msg_id를 ref_id로 가짐
        ai_1_dto = emitted[2]
        tool_dto = emitted[3]
        assert tool_dto.ref_id == ai_1_dto.msg_id
        assert isinstance(tool_dto.chunk.payload, ToolOutputPayload)
        assert tool_dto.chunk.payload.call_id == "call_1"
        assert tool_dto.chunk.payload.output == "res=9"

        # 깊은 복사로 인해 이미 yield된 델타 DTO가 변조되지 않음
        assert emitted[4].chunk.payload.text == "안녕"
        assert emitted[5].chunk.payload.text == "하세요"

        # 세션에는 system 제외 [user, ai_1, tool_1, ai_2]가 저장되고 텍스트는 병합됨
        assert [m.role for m in session.messages] == ["user", "ai", "tool", "ai"]
        assert session.messages[2].ref_id == session.messages[1].message_id
        assert session.messages[3].chunks[0].payload.text == "안녕하세요"

    @pytest.mark.anyio(backend="asyncio")
    async def it_emits_fresh_ai_error_message_on_error(self):
        async def failing_handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            raise LlmServerError("boom", status_code=500)
            yield  # pragma: no cover

        service = CopilotService(
            event_bus=MagicMock(spec=EventBus),
            api_manager=_FakeApiManager(failing_handler),
            payload_engine=PayloadEngine(),
            agent_worker=AgentWorker(event_bus=MagicMock(spec=EventBus)),
        )
        session = HOSession()
        model = ModelInfo(id="m1", provider="claude", display_name="Claude Test")
        dto = CopilotDTO(session=session, prompt="hi", model=model)

        emitted = [d async for d in service.process_user_request(dto)]

        assert isinstance(emitted[-1].chunk.payload, StreamPayload)
        assert emitted[-1].chunk.payload.event == EType.ERROR
        assert emitted[-1].chunk.payload.error_message == "boom"
        assert emitted[-1].role == "ai"

    @pytest.mark.anyio(backend="asyncio")
    async def it_appends_fresh_cancel_notice_message_on_cancelled_error(self):
        async def cancelled_handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            yield HOChunk(payload=TextPayload(text="부분 응답"))
            raise asyncio.CancelledError()

        service = CopilotService(
            event_bus=MagicMock(spec=EventBus),
            api_manager=_FakeApiManager(cancelled_handler),
            payload_engine=PayloadEngine(),
            agent_worker=AgentWorker(event_bus=MagicMock(spec=EventBus)),
        )
        session = HOSession()
        model = ModelInfo(id="m1", provider="claude", display_name="Claude Test")
        dto = CopilotDTO(session=session, prompt="hi", model=model)

        with pytest.raises(asyncio.CancelledError):
            async for _ in service.process_user_request(dto):
                pass

        assert [m.role for m in session.messages] == ["user", "ai", "ai"]
        assert session.messages[1].chunks[0].payload.text == "부분 응답"
        assert "취소" in session.messages[2].chunks[0].payload.text


class DescribeSessionHandlerDetailDto:
    def it_merges_parallel_same_name_tool_outputs_by_ref_id_and_call_id(self):
        handler = SessionHandler(session_service=MagicMock(spec=SessionService))
        user_msg = HOMessage(role="user", chunks=[HOChunk(payload=TextPayload(text="run two"))])
        ai_msg = HOMessage(
            role="ai",
            chunks=[
                HOChunk(
                    payload=ToolCallPayload(
                        call_id="call_first", tool_name="dummy", tool_args={"x": 1}
                    )
                ),
                HOChunk(
                    payload=ToolCallPayload(
                        call_id="call_second", tool_name="dummy", tool_args={"x": 2}
                    )
                ),
            ],
        )
        # 완료 순서가 역순(call_second 먼저, call_first 나중)이어도 call_id로 정확 매칭되어야 함
        tool_msg = HOMessage(
            role="tool",
            ref_id=ai_msg.message_id,
            chunks=[
                HOChunk(
                    payload=ToolOutputPayload(
                        call_id="call_second", tool_name="dummy", output="res=2"
                    )
                ),
                HOChunk(
                    payload=ToolOutputPayload(
                        call_id="call_first", tool_name="dummy", output="res=1"
                    )
                ),
            ],
        )
        session = HOSession(messages=[user_msg, ai_msg, tool_msg])

        detail = handler._to_detail_dto(session)

        assert [m.role for m in detail.messages] == ["user", "ai"]
        ai_blocks = detail.messages[1].blocks
        assert len(ai_blocks) == 2
        assert ai_blocks[0].tool is not None and ai_blocks[0].tool.output == "res=1"
        assert ai_blocks[1].tool is not None and ai_blocks[1].tool.output == "res=2"

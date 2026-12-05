import asyncio
from typing import AsyncGenerator

from api.api_manager import ApiManager
from contracts.copilot import CopilotRunStreamDTO
from core.bus import EventBus
from core.models import (
    AgentCallbacks,
    CopilotDTO,
    EType,
    HOChunk,
    HOMessage,
    HOreAct,
    LogosDTO,
    StreamPayload,
    TextPayload,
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


def _stream(
    session_id: str,
    message: HOMessage,
    chunk: HOChunk,
) -> CopilotRunStreamDTO:
    return CopilotRunStreamDTO(
        chunk=chunk,
        msg_id=message.message_id,
        session_id=session_id,
        role=message.role,
        timestamp=message.timestamp.isoformat(),
        ref_id=message.ref_id,
    )


class CopilotService:
    def __init__(
        self,
        event_bus: EventBus,
        api_manager: ApiManager,
        payload_engine: PayloadEngine,
        agent_worker: AgentWorker,
    ):
        self.event_bus = event_bus
        self.api_manager = api_manager
        self.payload_engine = payload_engine
        self.agent_worker = agent_worker

    async def process_user_request(
        self, dto: CopilotDTO
    ) -> AsyncGenerator[CopilotRunStreamDTO, None]:
        session     = dto.session
        prompt      = dto.prompt
        model       = dto.model
        model_name  = model.display_name if model else None
        tool_set    = dto.tool_set
        context     = dto.context
        attachments = dto.attachments

        react = HOreAct()

        # 1. User message (attachment chunks + text)
        attachment_chunks = [HOChunk(payload=a.as_payload()) for a in (attachments or [])]
        user_msg = HOMessage(
            role="user",
            chunks=attachment_chunks + [HOChunk(payload=TextPayload(text=prompt))],
            react_id=react.react_id,
        )
        react.add_message(user_msg)
        for chunk in user_msg.chunks:
            yield _stream(session.session_id, user_msg, chunk)

        # 2. System message (UI 안내 전용, 세션 DB에는 미저장)
        system_msg = HOMessage(
            role="system",
            chunks=[HOChunk(payload=TextPayload(text="요청을 처리하는 중입니다. 잠시만 기다려주세요..."))],
            react_id=react.react_id,
        )
        for chunk in system_msg.chunks:
            yield _stream(session.session_id, system_msg, chunk)

        # 3. LogosDTO & Callbacks
        logos_dto = LogosDTO(
            context=context,
            memory=session.messages,
            query=[user_msg],
            tools=tool_set.tools if tool_set else [],
        )
        callbacks = AgentCallbacks(
            payload_builder=self.payload_engine.build_payload,
            stream_opener=lambda p: self.api_manager.generate_stream(p, model_info=model),
            tool_executor=tool_set.execute_tools if tool_set else None,
        )

        # 4. LogosEvent 수신 → react 조립 + UI 스트림 배출
        current_msg: HOMessage | None = None

        try:
            async for event in self.agent_worker.run(dto=logos_dto, callbacks=callbacks):
                match event:
                    case ReactStart():
                        react.status = "running"

                    case MessageStart(role=role):
                        ref_id: str | None = None
                        if role == "tool":
                            prev_ai = next((m for m in reversed(react.messages) if m.role == "ai"), None)
                            ref_id = prev_ai.message_id if prev_ai else None
                        current_msg = HOMessage(
                            role=role,
                            react_id=react.react_id,
                            ref_id=ref_id,
                            model_name=model_name if role == "ai" else None,
                        )
                        react.add_message(current_msg)

                    case ChunkDelta(chunk=chunk):
                        if current_msg is None:
                            continue
                        current_msg.append_chunk(chunk.model_copy(deep=True))
                        yield _stream(session.session_id, current_msg, chunk)

                    case MessageEnd():
                        current_msg = None

                    case ReactError(message=error_message):
                        react.status = "failed"
                        error_msg = HOMessage(
                            role="ai",
                            react_id=react.react_id,
                            model_name=model_name,
                        )
                        error_chunk = HOChunk(
                            payload=StreamPayload(event=EType.ERROR, error_message=error_message)
                        )
                        yield _stream(session.session_id, error_msg, error_chunk)

                    case ReactEnd():
                        if react.status != "failed":
                            react.status = "completed"

        except asyncio.CancelledError:
            cancel_msg = HOMessage(
                role="ai",
                react_id=react.react_id,
                model_name=model_name,
            )
            cancel_msg.append_notice("사용자의 요청에 의해 취소 되었습니다.")
            react.add_message(cancel_msg)
            react.status = "failed"
            raise

        finally:
            session.messages.extend(react.messages)

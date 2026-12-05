import asyncio
from dataclasses import dataclass
from typing import AsyncGenerator, Literal, TypeAlias

from core.bus import EventBus
from core.errors import HopilotError
from core.models import (
    AgentCallbacks,
    HOChunk,
    HOMessage,
    LogosDTO,
    ToolCallPayload,
)
from utils import get_logger

logger = get_logger("AgentWorker")

_MAX_TURNS = 100

MessageRole: TypeAlias = Literal["ai", "tool"]


# ==========================================
# Logos Execution Events (AgentWorker 출력 계약)
# ==========================================
@dataclass(frozen=True)
class ReactStart:
    """ReAct 실행 사이클 시작."""


@dataclass(frozen=True)
class MessageStart:
    """단일 메시지 시작 ('ai' 또는 'tool')."""

    role: MessageRole


@dataclass(frozen=True)
class ChunkDelta:
    """LLM 또는 도구 실행에서 발생한 순수 데이터 청크."""

    chunk: HOChunk


@dataclass(frozen=True)
class MessageEnd:
    """단일 메시지 종료 ('ai' 또는 'tool')."""

    role: MessageRole


@dataclass(frozen=True)
class ReactError:
    """실행 중 발생한 복구 불가 오류."""

    message: str


@dataclass(frozen=True)
class ReactEnd:
    """ReAct 실행 사이클 종료."""


LogosEvent: TypeAlias = (
    ReactStart | MessageStart | ChunkDelta | MessageEnd | ReactError | ReactEnd
)


async def _stream_chunks(
    role: MessageRole,
    stream: AsyncGenerator[HOChunk, None],
    target: HOMessage,
) -> AsyncGenerator[LogosEvent, None]:
    yield MessageStart(role=role)
    async for chunk in stream:
        target.append_chunk(chunk.model_copy(deep=True))
        yield ChunkDelta(chunk=chunk)
    yield MessageEnd(role=role)


class AgentWorker:
    """
    LLM 생성 및 도구 실행(ReAct 루프)을 수행하고,
    LogosEvent 스트림을 배출하는 순수 실행 엔진.
    """

    def __init__(self, event_bus: EventBus):
        self.event_bus = event_bus
        logger.info("AgentWorker initialized with EventBus.")

    async def run(
        self,
        dto: LogosDTO,
        callbacks: AgentCallbacks,
    ) -> AsyncGenerator[LogosEvent, None]:
        """
        LogosDTO와 콜백(AgentCallbacks)을 받아 ReAct 루프를 실행하고,
        실행 라이프사이클과 순수 청크를 LogosEvent 스트림으로 배출합니다.
        """
        logger.info(f"[AgentWorker] 스트리밍 시작 - 태스크: {dto.task_id}")

        payload_builder = callbacks.payload_builder
        stream_opener   = callbacks.stream_opener
        tool_executor   = callbacks.tool_executor

        yield ReactStart()

        try:
            payload = await payload_builder(dto)
            tool_map = {t.name: t for t in dto.tools}

            for _ in range(_MAX_TURNS):
                # 1. AI 생성
                ai_msg = HOMessage(role="ai")
                async for event in _stream_chunks("ai", stream_opener(payload), ai_msg):
                    yield event
                payload = payload.model_copy(update={"query": [*payload.query, ai_msg]})

                # 2. Tool Call 확인
                tool_calls = [
                    c.payload for c in ai_msg.chunks
                    if isinstance(c.payload, ToolCallPayload)
                ]
                if not tool_calls:
                    break

                if tool_executor is None:
                    logger.warning(
                        "[AgentWorker] tool_executor 없이 tool_call 수신 - 종료: "
                        f"{dto.task_id}"
                    )
                    break

                # 3. 도구 실행
                tool_msg = HOMessage(role="tool", ref_id=ai_msg.message_id)
                async for event in _stream_chunks("tool", tool_executor(tool_calls, tool_map), tool_msg):
                    yield event
                payload = payload.model_copy(update={"query": [*payload.query, tool_msg]})
            else:
                logger.warning(f"[AgentWorker] 최대 턴 초과 - 태스크: {dto.task_id}")
                yield ReactError(message="최대 실행 단계를 초과하여 중단되었습니다.")
                yield ReactEnd()
                return

            logger.info(f"[AgentWorker] 스트리밍 완료 - 태스크: {dto.task_id}")
            yield ReactEnd()

        except asyncio.CancelledError:
            raise

        except HopilotError as e:
            logger.error(f"[AgentWorker] 에러 - 태스크: {dto.task_id}, {e}")
            yield ReactError(message=str(e))
            yield ReactEnd()

        except Exception:
            logger.error(f"[AgentWorker] 예상치 못한 에러 - 태스크: {dto.task_id}", exc_info=True)
            yield ReactError(message="알 수 없는 오류가 발생했습니다.")
            yield ReactEnd()

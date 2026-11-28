import asyncio
from enum import Enum

from pydantic import BaseModel, Field

from contracts.copilot import CopilotRunStreamDTO
from core.bus import EventBus
from core.errors import HopilotError
from core.models import (
    AgentCallbacks,
    CopilotTask,
    EType,
    HOChunk,
    HOMessage,
    StreamPayload,
    TextPayload,
    ToolCallPayload,
    ToolOutputPayload,
)
from utils import get_logger

logger = get_logger("AgentWorker")

_MAX_TRANSITIONS = 50


class OracleState(str, Enum):
    """AgentWorker 실행 루프의 제어 상태."""

    INIT = "init"
    ORAC = "orac"
    EXEC = "exec"
    HALT = "halt"


_TRANSITIONS: dict[tuple[OracleState, str | None], OracleState] = {
    (OracleState.INIT, None):          OracleState.ORAC,
    (OracleState.ORAC, "tool_call"):   OracleState.EXEC,
    (OracleState.ORAC, "text"):        OracleState.HALT,
    (OracleState.ORAC, None):          OracleState.HALT,
    (OracleState.EXEC, "tool_output"): OracleState.ORAC,
    (OracleState.EXEC, None):          OracleState.ORAC,
}


class Tape(BaseModel):
    """완성된 HOChunk(Payload)가 1칸에 1개씩 기록되는 순수 1차원 실행 테이프."""

    cells: list[HOChunk] = Field(default_factory=list)

    def __len__(self) -> int:
        return len(self.cells)

    def read(self, index: int) -> HOChunk | None:
        """index 위치의 셀을 반환합니다. 범위 밖이면 None(Blank)을 반환합니다."""
        if 0 <= index < len(self.cells):
            return self.cells[index]
        return None

    def write(self, chunk: HOChunk) -> int:
        """청크 1개를 새 셀에 기록하고 인덱스를 반환합니다."""
        self.cells.append(chunk.model_copy(deep=True))
        return len(self.cells) - 1

    def write_many(self, chunks: list[HOChunk]) -> None:
        """여러 청크를 순서대로 각 셀에 기록합니다."""
        for chunk in chunks:
            self.write(chunk)

    def slice(self, start: int, end: int | None = None) -> list[HOChunk]:
        """[start:end] 구간의 셀 목록을 반환합니다."""
        return self.cells[start:end]


def _decode_symbol(chunks: list[HOChunk]) -> str | None:
    """한 턴의 청크 묶음에서 전이 결정용 대표 Payload.type 심볼을 우선순위로 추출합니다."""
    if any(isinstance(c.payload, ToolCallPayload) for c in chunks):
        return "tool_call"
    if any(isinstance(c.payload, ToolOutputPayload) for c in chunks):
        return "tool_output"
    if any(isinstance(c.payload, TextPayload) for c in chunks):
        return "text"
    return None


def _make_error_dto(
    message: str, session_id: str, ai_message: HOMessage | None = None
) -> CopilotRunStreamDTO:
    msg = ai_message or HOMessage(role="ai", chunks=[])
    return CopilotRunStreamDTO(
        chunk=HOChunk(payload=StreamPayload(event=EType.ERROR, error_message=message)),
        msg_id=msg.message_id,
        session_id=session_id,
        role=msg.role,
        timestamp=msg.timestamp.isoformat(),
    )


class AgentWorker:
    """
    LLM 생성을 수행하고 실시간 스트리밍(Chunk)을 EventBus에 퍼블리시하는 워커 객체.
    스레드 없이 비동기(async)로 동작합니다.
    """

    def __init__(self, event_bus: EventBus):
        self.event_bus = event_bus
        logger.info("AgentWorker initialized with EventBus.")

    def _next_state(self, state: OracleState, symbol: str | None) -> OracleState:
        """현재 상태와 관측 심볼로 다음 OracleState를 결정하는 순수 전이 규칙."""
        return _TRANSITIONS.get((state, symbol), OracleState.HALT)

    async def run(
        self,
        task: CopilotTask,
        callbacks: AgentCallbacks,
    ):
        """
        Task와 콜백 인터페이스(AgentCallbacks)를 받아
        실시간으로 Chunk를 생성하고 AsyncGenerator 형태로 배출(yield)합니다.
        """
        logger.info(f"[AgentWorker] 스트리밍 시작 - 태스크: {task.task_id}")

        session_id      = task.session_id
        model           = task.model
        react           = task.react
        payload_builder = callbacks.payload_builder
        stream_opener   = callbacks.stream_opener
        tool_executor   = callbacks.tool_executor

        ai_message: HOMessage | None = react.messages[-1] if react.messages else None
        payload = None
        tool_map = {}

        tape = Tape()
        turn_start = 0
        state = OracleState.INIT
        transitions = 0

        try:
            while state != OracleState.HALT:
                if transitions >= _MAX_TRANSITIONS:
                    logger.warning(f"[AgentWorker] 최대 전이 횟수 초과 - 태스크: {task.task_id}")
                    yield _make_error_dto(
                        "최대 실행 단계를 초과하여 중단되었습니다.", session_id, ai_message
                    )
                    state = OracleState.HALT
                    break
                transitions += 1

                match state:
                    case OracleState.INIT:
                        payload = await payload_builder(task)
                        payload.query = react.messages
                        tool_map = {t.name: t for t in (task.tools or [])}
                        ai_message = react.messages[-1]
                        for msg in react.messages:
                            tape.write_many(msg.chunks)
                        state = self._next_state(state, None)

                    case OracleState.ORAC:
                        assert payload is not None and ai_message is not None
                        async for chunk in stream_opener(payload):
                            ai_message.append_chunk(chunk)
                            yield CopilotRunStreamDTO(
                                chunk=chunk,
                                msg_id=ai_message.message_id,
                                session_id=session_id,
                                role=ai_message.role,
                                timestamp=ai_message.timestamp.isoformat(),
                            )

                        turn_start = len(tape)
                        tape.write_many(ai_message.chunks)
                        symbol = _decode_symbol(tape.slice(turn_start))
                        state = self._next_state(state, symbol)

                    case OracleState.EXEC:
                        if tool_executor is None:
                            logger.warning(
                                "[AgentWorker] tool_executor 없이 tool_call 수신 - 종료: "
                                f"{task.task_id}"
                            )
                            state = OracleState.HALT
                            continue
                        assert ai_message is not None

                        tool_calls = [
                            c.payload
                            for c in tape.slice(turn_start)
                            if isinstance(c.payload, ToolCallPayload)
                        ]

                        tool_result_msg = HOMessage(
                            role="user", chunks=[], react_id=react.react_id
                        )
                        react.add_message(tool_result_msg)

                        async for chunk in tool_executor(tool_calls, tool_map):
                            tool_result_msg.chunks.append(chunk)
                            yield CopilotRunStreamDTO(
                                chunk=chunk,
                                msg_id=ai_message.message_id,
                                session_id=session_id,
                                role=ai_message.role,
                                timestamp=tool_result_msg.timestamp.isoformat(),
                            )

                        turn_start = len(tape)
                        tape.write_many(tool_result_msg.chunks)

                        ai_message = HOMessage(
                            role="ai",
                            react_id=react.react_id,
                            model_name=model.display_name if model else None,
                        )
                        react.add_message(ai_message)
                        symbol = _decode_symbol(tape.slice(turn_start))
                        state = self._next_state(state, symbol)

            logger.info(f"[AgentWorker] 스트리밍 완료 - 태스크: {task.task_id}")

        except asyncio.CancelledError:
            raise

        except HopilotError as e:
            logger.error(f"[AgentWorker] 에러 - 태스크: {task.task_id}, {e}")
            yield _make_error_dto(str(e), session_id, ai_message)

        except Exception:
            logger.error(f"[AgentWorker] 예상치 못한 에러 - 태스크: {task.task_id}", exc_info=True)
            yield _make_error_dto("알 수 없는 오류가 발생했습니다.", session_id, ai_message)

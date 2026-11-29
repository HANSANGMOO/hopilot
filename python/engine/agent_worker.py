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
    ToolCallPayload,
)
from utils import get_logger

logger = get_logger("AgentWorker")

_MAX_TICKS = 500


class OracleState(str, Enum):
    """AgentWorker 실행 루프의 제어 상태."""

    INIT = "init"
    ORAC = "orac"
    DECODE = "decode"
    EXEC = "exec"
    HALT = "halt"


class Move(int, Enum):
    """표준 튜링 머신의 헤드 이동 방향 (L=-1, S=0, R=+1)."""

    LEFT = -1
    STAY = 0
    RIGHT = 1


class TapeCell(BaseModel):
    """Tape 1칸에 기록되는 단위: 발화 주체(role)와 HOChunk 쌍."""

    role: str
    chunk: HOChunk


class Tape(BaseModel):
    """완성된 HOChunk(Payload)가 1칸에 1개씩 기록되는 순수 1차원 실행 테이프."""

    cells: list[TapeCell] = Field(default_factory=list)

    def __len__(self) -> int:
        return len(self.cells)

    def read(self, index: int) -> TapeCell | None:
        """index 위치의 셀을 반환합니다. 범위 밖이면 None(Blank)을 반환합니다."""
        if 0 <= index < len(self.cells):
            return self.cells[index]
        return None

    def write(self, chunk: HOChunk, role: str) -> int:
        """청크 1개를 새 셀에 기록하고 인덱스를 반환합니다."""
        return self.write_at(len(self.cells), chunk, role=role)

    def write_at(self, index: int, chunk: HOChunk, role: str) -> int:
        """index 위치에 셀을 기록합니다 (끝이면 추가, 기존 위치면 덮어쓰기)."""
        cell = TapeCell(role=role, chunk=chunk.model_copy(deep=True))
        if index == len(self.cells):
            self.cells.append(cell)
        elif 0 <= index < len(self.cells):
            self.cells[index] = cell
        else:
            raise IndexError(f"Tape index out of range: {index}")
        return index

    def write_many(self, chunks: list[HOChunk], role: str) -> None:
        """여러 청크를 순서대로 각 셀에 기록합니다."""
        for chunk in chunks:
            self.write(chunk, role=role)

    def slice(self, start: int, end: int | None = None) -> list[TapeCell]:
        """[start:end] 구간의 셀 목록을 반환합니다."""
        return self.cells[start:end]

    def to_messages(self, react_id: str | None = None) -> list[HOMessage]:
        """테이프의 셀들을 연속된 role 단위로 묶어 HOMessage 리스트로 투영합니다."""
        messages: list[HOMessage] = []
        for cell in self.cells:
            copied = cell.chunk.model_copy(deep=True)
            if messages and messages[-1].role == cell.role:
                messages[-1].chunks.append(copied)
            else:
                messages.append(
                    HOMessage(role=cell.role, chunks=[copied], react_id=react_id)
                )
        return messages


class Head:
    """Tape 위에서 1셀 단위로 read / write / move만 제공하는 원자적 헤드."""

    def __init__(self, tape: Tape, pos: int = 0) -> None:
        self.tape = tape
        self.pos = pos

    def read(self) -> TapeCell | None:
        """현재 pos 위치의 셀 1개를 읽습니다 (이동 없음)."""
        return self.tape.read(self.pos)

    def write(self, chunk: HOChunk, role: str) -> int:
        """현재 pos 위치에 셀 1개를 기록합니다 (이동 없음)."""
        return self.tape.write_at(self.pos, chunk, role=role)

    def move(self, direction: Move) -> None:
        """direction 방향으로 정확히 1칸 이동합니다 (0 ~ len(tape) 경계 유지)."""
        self.pos = max(0, min(self.pos + direction.value, len(self.tape)))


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

    def _transition(
        self,
        state: OracleState,
        symbol: str | None,
        *,
        queue_empty: bool,
    ) -> tuple[OracleState, Move]:
        """(현재 상태, 셀 타입, 대기열 비어있음)으로 (다음 상태, 이동)을 결정합니다."""
        match (state, symbol, queue_empty):
            case (OracleState.INIT, _, _):
                return (OracleState.ORAC, Move.STAY)

            case (OracleState.ORAC, None, _):
                return (OracleState.DECODE, Move.STAY)
            case (OracleState.ORAC, _, _):
                return (OracleState.ORAC, Move.RIGHT)

            case (OracleState.DECODE, None, False):
                return (OracleState.EXEC, Move.STAY)
            case (OracleState.DECODE, None, True):
                return (OracleState.HALT, Move.STAY)
            case (OracleState.DECODE, _, _):
                return (OracleState.DECODE, Move.RIGHT)

            case (OracleState.EXEC, _, _):
                return (OracleState.ORAC, Move.STAY)

            case _:
                return (OracleState.HALT, Move.STAY)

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
        head = Head(tape)
        pending_calls: list[ToolCallPayload] = []

        state = OracleState.INIT
        ticks = 0

        try:
            while state != OracleState.HALT:
                if ticks >= _MAX_TICKS:
                    logger.warning(f"[AgentWorker] 최대 틱 초과 - 태스크: {task.task_id}")
                    yield _make_error_dto(
                        "최대 실행 단계를 초과하여 중단되었습니다.", session_id, ai_message
                    )
                    state = OracleState.HALT
                    break
                ticks += 1

                cell = head.read()
                symbol = cell.chunk.payload.type if cell else None

                match state:
                    case OracleState.INIT:
                        payload = await payload_builder(task)
                        tool_map = {t.name: t for t in (task.tools or [])}
                        ai_message = react.messages[-1]
                        for msg in react.messages:
                            tape.write_many(msg.chunks, role=msg.role)

                    case OracleState.ORAC:
                        if cell is None:
                            assert payload is not None and ai_message is not None
                            turn_payload = payload.model_copy(
                                update={"query": tape.to_messages(react_id=react.react_id)}
                            )
                            async for chunk in stream_opener(turn_payload):
                                ai_message.append_chunk(chunk)
                                yield CopilotRunStreamDTO(
                                    chunk=chunk,
                                    msg_id=ai_message.message_id,
                                    session_id=session_id,
                                    role=ai_message.role,
                                    timestamp=ai_message.timestamp.isoformat(),
                                )
                            tape.write_many(ai_message.chunks, role=ai_message.role)

                    case OracleState.DECODE:
                        if cell is not None and isinstance(cell.chunk.payload, ToolCallPayload):
                            pending_calls.append(cell.chunk.payload)

                    case OracleState.EXEC:
                        if tool_executor is None:
                            logger.warning(
                                "[AgentWorker] tool_executor 없이 tool_call 수신 - 종료: "
                                f"{task.task_id}"
                            )
                            pending_calls.clear()
                            state = OracleState.HALT
                            break

                        assert ai_message is not None
                        tool_result_msg = HOMessage(
                            role="user", chunks=[], react_id=react.react_id
                        )
                        react.add_message(tool_result_msg)

                        async for chunk in tool_executor(pending_calls, tool_map):
                            tool_result_msg.chunks.append(chunk)
                            yield CopilotRunStreamDTO(
                                chunk=chunk,
                                msg_id=ai_message.message_id,
                                session_id=session_id,
                                role=ai_message.role,
                                timestamp=tool_result_msg.timestamp.isoformat(),
                            )

                        pending_calls.clear()
                        tape.write_many(tool_result_msg.chunks, role=tool_result_msg.role)

                        ai_message = HOMessage(
                            role="ai",
                            react_id=react.react_id,
                            model_name=model.display_name if model else None,
                        )
                        react.add_message(ai_message)

                state, move = self._transition(state, symbol, queue_empty=not pending_calls)
                head.move(move)

            logger.info(f"[AgentWorker] 스트리밍 완료 - 태스크: {task.task_id}")

        except asyncio.CancelledError:
            raise

        except HopilotError as e:
            logger.error(f"[AgentWorker] 에러 - 태스크: {task.task_id}, {e}")
            yield _make_error_dto(str(e), session_id, ai_message)

        except Exception:
            logger.error(f"[AgentWorker] 예상치 못한 에러 - 태스크: {task.task_id}", exc_info=True)
            yield _make_error_dto("알 수 없는 오류가 발생했습니다.", session_id, ai_message)

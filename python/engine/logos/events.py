from dataclasses import dataclass
from typing import Literal, TypeAlias

from core.models import HOChunk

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

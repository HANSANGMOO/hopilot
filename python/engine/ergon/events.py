from dataclasses import dataclass
from typing import TypeAlias

from .state import OracleState


# ==========================================
# Ergon Execution Events (OracleMachine 출력 계약)
# ==========================================
@dataclass(frozen=True)
class MachineStart:
    """OracleMachine 실행 시작."""


@dataclass(frozen=True)
class PhaseChanged:
    """제어 상태 전이 이벤트."""

    prev: OracleState
    current: OracleState


@dataclass(frozen=True)
class MachineError:
    """실행 중 발생한 복구 불가 오류."""

    message: str


@dataclass(frozen=True)
class MachineHalt:
    """OracleMachine 정상 종료."""

    reason: str = "completed"


ErgonEvent: TypeAlias = MachineStart | PhaseChanged | MachineError | MachineHalt

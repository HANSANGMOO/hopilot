from enum import Enum


class OracleState(str, Enum):
    """OracleMachine 실행 루프의 제어 상태."""

    INIT = "init"
    RUN = "run"
    TRAP = "trap"
    ORACLE = "oracle"
    HALT = "halt"

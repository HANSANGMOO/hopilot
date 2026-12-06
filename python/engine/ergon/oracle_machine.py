from typing import AsyncGenerator

from utils import get_logger

from .events import ErgonEvent
from .state import OracleState

logger = get_logger("OracleMachine")


class OracleMachine:
    """
    Ergon 아키텍처의 핵심 실행 엔진.
    결정론적 실행 루프(INIT -> RUN -> TRAP -> ORACLE -> HALT)를 관리합니다.
    """

    def __init__(self) -> None:
        self.state: OracleState = OracleState.INIT
        logger.info("OracleMachine initialized.")

    async def run(self) -> AsyncGenerator[ErgonEvent, None]:
        """OracleMachine 실행 루프 진입점."""
        raise NotImplementedError("OracleMachine.run() is not implemented yet.")
        yield  # pragma: no cover

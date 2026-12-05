from typing import List, Literal, Optional
from typing_extensions import TypedDict

from pydantic import BaseModel, Field, model_validator

from contracts.signal import BaseStreamSignal
from core.models import HOChunk


class CopilotRunParams(TypedDict, total=False):
    session_id: str
    query: str
    model_id: str
    project_id: str
    attachment_ids: List[str]
    tool_ids: List[str]


class CopilotRunStreamSignal(BaseStreamSignal):
    """사용자의 쿼리를 Copilot 에이전트로 전송하고 스트리밍 응답을 받는 신호입니다."""

    method: str = "copilot/run"
    params: CopilotRunParams


class CopilotRunStreamDTO(BaseModel):
    """CopilotService가 생성하여 Handler 계층으로 전달하는 스트리밍 청크 데이터입니다."""

    chunk: HOChunk
    msg_id: str
    session_id: str
    role: Literal["user", "ai", "tool", "system"] = Field(..., description="'user', 'ai', 'tool', or 'system'")
    timestamp: str = Field(..., description="메시지 생성 시각 (ISO 8601)")
    ref_id: Optional[str] = Field(
        default=None,
        description="병합 대상 메시지 ID (role=='tool'일 때 필수)",
    )

    @model_validator(mode="after")
    def _validate_tool_ref(self) -> "CopilotRunStreamDTO":
        if self.role == "tool" and not self.ref_id:
            raise ValueError("role='tool' 스트림 DTO는 반드시 ref_id를 가져야 합니다.")
        return self

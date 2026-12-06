from functools import partial
from typing import List, Optional

from pydantic import BaseModel, Field

from api.api_manager import ApiManager
from core.models import (
    AgentCallbacks,
    BaseTool,
    ContextDTO,
    HOChunk,
    HOMessage,
    KernelDTO,
    LogosDTO,
    ModelInfo,
    TextPayload,
    ToolParameters,
    ToolSchema,
)
from engine.logos import (
    AgentWorker,
    ChunkDelta,
    MessageStart,
    ReactError,
)
from engine.payload_engine import PayloadEngine
from engine.tool_engine import ToolEngine
from utils import get_logger

logger = get_logger("CallAgentTool")


class CallAgentArgs(BaseModel):
    goal: str = Field(
        ...,
        description="A clear, self-contained objective for the sub-agent to accomplish.",
    )
    background: Optional[str] = Field(
        None,
        description=(
            "Optional minimal context the sub-agent needs "
            "(e.g., file paths, constraints, or prior findings). "
            "The sub-agent cannot see the parent conversation."
        ),
    )
    allowed_tools: Optional[List[str]] = Field(
        None,
        description=(
            "Optional list of tool names to grant the sub-agent. "
            "If omitted, inherits all currently available tools except 'call_agent'. "
            "Pass an empty list [] for a reasoning-only sub-agent with no tools."
        ),
    )


class CallAgentTool(BaseTool):
    id = "call_agent"
    name = "call_agent"
    description = (
        "Delegate a self-contained sub-task to an independent sub-agent and receive its final "
        "summary. The sub-agent starts with a clean context (no prior conversation history) and "
        "cannot invoke 'call_agent'. Include all required details in 'goal' and 'background'."
    )
    input_schema = CallAgentArgs
    dependencies = [AgentWorker, PayloadEngine, ApiManager, ToolEngine]
    required_kwargs = ["model", "context", "tools", "kernel"]

    def __init__(
        self,
        agent_worker: AgentWorker,
        payload_engine: PayloadEngine,
        api_manager: ApiManager,
        tool_engine: ToolEngine,
    ) -> None:
        self._worker = agent_worker
        self._payload_engine = payload_engine
        self._api_manager = api_manager
        self._tool_engine = tool_engine

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(
        self,
        goal: str,
        background: Optional[str] = None,
        allowed_tools: Optional[List[str]] = None,
        *,
        model: Optional[ModelInfo] = None,
        context: Optional[ContextDTO] = None,
        tools: Optional[List[BaseTool]] = None,
        kernel: Optional[KernelDTO] = None,
    ) -> str:
        if model is None:
            return "Error: model is not configured."

        inheritable = [t for t in (tools or []) if t.id != self.id]
        if allowed_tools is None:
            child_tools = inheritable
        else:
            allowed_set = set(allowed_tools)
            child_tools = [
                t for t in inheritable if t.name in allowed_set or t.id in allowed_set
            ]

        prompt = f"{goal}\n\n[Background]\n{background}" if background else goal
        user_msg = HOMessage(
            role="user",
            chunks=[HOChunk(payload=TextPayload(text=prompt))],
        )

        child_dto = LogosDTO(
            context=context,
            memory=[],
            query=[user_msg],
            tools=child_tools,
        )
        child_kernel = kernel.spawn(child_dto.task_id) if kernel is not None else None
        child_params = ToolParameters(
            kg_jsonl_path=context.dynamic if context else None,
            kernel=child_kernel,
        )
        callbacks = AgentCallbacks(
            payload_builder=self._payload_engine.build_payload,
            stream_opener=lambda p: self._api_manager.generate_stream(p, model_info=model),
            tool_executor=(
                partial(self._tool_engine.execute_tools, params=child_params)
                if child_tools
                else None
            ),
        )

        logger.info(
            f"[CallAgentTool] Starting sub-agent (task={child_dto.task_id}, "
            f"tools={[t.name for t in child_tools]})"
        )

        turn_texts: List[str] = []
        last_error: Optional[str] = None

        try:
            async for event in self._worker.run(dto=child_dto, callbacks=callbacks):
                match event:
                    case MessageStart(role="ai"):
                        turn_texts.clear()
                    case ChunkDelta(chunk=HOChunk(payload=TextPayload(text=text))):
                        turn_texts.append(text)
                    case ReactError(message=message):
                        last_error = message
        finally:
            if child_kernel is not None:
                await child_kernel.close()

        if last_error:
            logger.warning(
                f"[CallAgentTool] Sub-agent failed (task={child_dto.task_id}): {last_error}"
            )
            return f"Sub-agent failed: {last_error}"

        result = "".join(turn_texts).strip()
        logger.info(f"[CallAgentTool] Sub-agent completed (task={child_dto.task_id})")
        return result or "(Sub-agent completed without a text response.)"

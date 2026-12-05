from functools import partial
from typing import List, Optional

from pydantic import BaseModel, Field

from api.api_manager import ApiManager
from core.models import (
    AgentCallbacks,
    BaseTool,
    ContextDTO,
    CopilotTask,
    EType,
    HOChunk,
    HOMessage,
    HOreAct,
    ModelInfo,
    StreamPayload,
    TextPayload,
    ToolParameters,
    ToolSchema,
)
from engine.agent_worker import AgentWorker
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
    required_kwargs = ["session_id", "model", "context", "tools"]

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
        session_id: str = "",
        model: Optional[ModelInfo] = None,
        context: Optional[ContextDTO] = None,
        tools: Optional[List[BaseTool]] = None,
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

        child_react = HOreAct()
        child_react.add_message(
            HOMessage(
                role="user",
                chunks=[HOChunk(payload=TextPayload(text=prompt))],
                react_id=child_react.react_id,
            )
        )
        child_react.add_message(
            HOMessage(
                role="ai",
                react_id=child_react.react_id,
                model_name=model.display_name,
            )
        )

        child_params = ToolParameters(kg_jsonl_path=context.dynamic if context else None)
        child_task = CopilotTask(
            session_id=session_id,
            memory=[],
            model=model,
            tools=child_tools,
            react=child_react,
            context=context,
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
            f"[CallAgentTool] Starting sub-agent (task={child_task.task_id}, "
            f"tools={[t.name for t in child_tools]})"
        )

        last_error: Optional[str] = None
        async for dto in self._worker.run(task=child_task, callbacks=callbacks):
            payload = dto.chunk.payload
            if isinstance(payload, StreamPayload) and payload.event == EType.ERROR:
                last_error = payload.error_message

        if last_error:
            logger.warning(
                f"[CallAgentTool] Sub-agent failed (task={child_task.task_id}): {last_error}"
            )
            return f"Sub-agent failed: {last_error}"

        final_ai = next((m for m in reversed(child_react.messages) if m.role == "ai"), None)
        texts = [
            c.payload.text
            for c in (final_ai.chunks if final_ai else [])
            if isinstance(c.payload, TextPayload)
        ]
        result = "\n".join(texts).strip()
        logger.info(f"[CallAgentTool] Sub-agent completed (task={child_task.task_id})")
        return result or "(Sub-agent completed without a text response.)"

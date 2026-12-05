from pathlib import Path
from typing import AsyncGenerator, List
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel

from api.api_manager import ApiManager
from core.bus import EventBus, SignalBus
from core.di import ToolDependency
from core.errors import LlmServerError
from core.models import (
    AgentCallbacks,
    BaseTool,
    ContextDTO,
    CopilotTask,
    HOChunk,
    HOMessage,
    HOreAct,
    HopilotPayload,
    ModelInfo,
    TextPayload,
    ToolCallPayload,
    ToolOutputPayload,
    ToolParameters,
    ToolSchema,
)
from engine.agent_worker import AgentWorker
from engine.payload_engine import PayloadEngine
from engine.tool_engine import ToolEngine
from engine.tools.call_agent_tool import CallAgentTool
from io_.knowledge_graph_manager import KnowledgeGraphManager
from services.tool_service import ToolService


class _EchoArgs(BaseModel):
    msg: str


class _EchoTool(BaseTool):
    def __init__(self, tool_name: str = "echo_tool") -> None:
        self.id = tool_name
        self.name = tool_name
        self.description = f"Echo tool ({tool_name})"
        self.input_schema = _EchoArgs

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(self, msg: str) -> str:
        return f"echo:{msg}"


def _make_model() -> ModelInfo:
    return ModelInfo(id="test-model", provider="gemini", display_name="Test Model")


def _make_context() -> ContextDTO:
    return ContextDTO(static="System rules", dynamic=Path("/tmp/dynamic.jsonl"))


class _FakeApiManager(ApiManager):
    def __init__(self, handler) -> None:
        super().__init__()
        self._handler = handler
        self.seen_payloads: List[HopilotPayload] = []

    async def generate_stream(
        self,
        payload: HopilotPayload,
        model_info: ModelInfo,
    ) -> AsyncGenerator[HOChunk, None]:
        self.seen_payloads.append(payload)
        async for chunk in self._handler(payload, model_info):
            yield chunk


class DescribeCallAgentTool:
    @pytest.mark.anyio(backend="asyncio")
    async def it_runs_sub_agent_with_clean_memory_and_inherits_tools_except_self(self):
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))
        payload_engine = PayloadEngine()
        tool_engine = ToolEngine()
        echo_tool = _EchoTool("echo_tool")
        other_tool = _EchoTool("other_tool")

        turn = 0

        async def handler(
            payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            nonlocal turn
            turn += 1
            if turn == 1:
                yield HOChunk(
                    payload=ToolCallPayload(tool_name="echo_tool", tool_args={"msg": "hello"})
                )
            else:
                yield HOChunk(payload=TextPayload(text="Final sub-agent summary"))

        api_manager = _FakeApiManager(handler)
        call_agent = CallAgentTool(worker, payload_engine, api_manager, tool_engine)

        result = await call_agent.execute(
            goal="Analyze echo output",
            background="Check hello",
            session_id="sess_1",
            model=_make_model(),
            context=_make_context(),
            tools=[call_agent, echo_tool, other_tool],
        )

        assert result == "Final sub-agent summary"
        assert len(api_manager.seen_payloads) == 2

        first_payload = api_manager.seen_payloads[0]
        assert first_payload.memory == []
        assert [t.name for t in first_payload.tools] == ["echo_tool", "other_tool"]
        user_text = first_payload.query[0].chunks[0].payload.text
        assert "Analyze echo output" in user_text
        assert "[Background]\nCheck hello" in user_text

    @pytest.mark.anyio(backend="asyncio")
    async def it_filters_allowed_tools_and_always_excludes_call_agent(self):
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))
        payload_engine = PayloadEngine()
        tool_engine = ToolEngine()
        tool_a = _EchoTool("tool_a")
        tool_b = _EchoTool("tool_b")

        async def handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            yield HOChunk(payload=TextPayload(text="done"))

        api_manager = _FakeApiManager(handler)
        call_agent = CallAgentTool(worker, payload_engine, api_manager, tool_engine)

        await call_agent.execute(
            goal="Use only tool_a",
            allowed_tools=["tool_a", "call_agent"],
            session_id="sess_1",
            model=_make_model(),
            context=_make_context(),
            tools=[call_agent, tool_a, tool_b],
        )

        assert [t.name for t in api_manager.seen_payloads[0].tools] == ["tool_a"]

    @pytest.mark.anyio(backend="asyncio")
    async def it_supports_empty_allowed_tools_for_reasoning_only(self):
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))
        payload_engine = PayloadEngine()
        tool_engine = ToolEngine()
        tool_a = _EchoTool("tool_a")

        async def handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            yield HOChunk(payload=TextPayload(text="pure reasoning answer"))

        api_manager = _FakeApiManager(handler)
        call_agent = CallAgentTool(worker, payload_engine, api_manager, tool_engine)

        result = await call_agent.execute(
            goal="Summarize concept",
            allowed_tools=[],
            session_id="sess_1",
            model=_make_model(),
            context=_make_context(),
            tools=[call_agent, tool_a],
        )

        assert result == "pure reasoning answer"
        assert api_manager.seen_payloads[0].tools == []

    @pytest.mark.anyio(backend="asyncio")
    async def it_handles_parallel_sub_agents_on_singleton_worker_via_parent_loop(self):
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))
        payload_engine = PayloadEngine()
        tool_engine = ToolEngine()
        echo_tool = _EchoTool("echo_tool")

        async def handler(
            payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            first_msg = payload.query[0].chunks[0].payload.text
            has_tool_outputs = any(
                isinstance(c.payload, ToolOutputPayload)
                for m in payload.query
                for c in m.chunks
            )

            # Parent turns
            if first_msg == "Parent task":
                if not has_tool_outputs:
                    yield HOChunk(
                        payload=ToolCallPayload(
                            tool_name="call_agent",
                            tool_args={"goal": "Subtask A"},
                        )
                    )
                    yield HOChunk(
                        payload=ToolCallPayload(
                            tool_name="call_agent",
                            tool_args={"goal": "Subtask B"},
                        )
                    )
                else:
                    outputs = sorted(
                        c.payload.output
                        for m in payload.query
                        for c in m.chunks
                        if isinstance(c.payload, ToolOutputPayload)
                    )
                    yield HOChunk(payload=TextPayload(text=f"Merged: {', '.join(outputs)}"))
            # Child turns
            elif first_msg == "Subtask A":
                yield HOChunk(payload=TextPayload(text="Result A"))
            elif first_msg == "Subtask B":
                yield HOChunk(payload=TextPayload(text="Result B"))

        api_manager = _FakeApiManager(handler)
        call_agent = CallAgentTool(worker, payload_engine, api_manager, tool_engine)
        model = _make_model()
        context = _make_context()

        parent_react = HOreAct()
        parent_react.add_message(
            HOMessage(
                role="user",
                chunks=[HOChunk(payload=TextPayload(text="Parent task"))],
                react_id=parent_react.react_id,
            )
        )
        parent_react.add_message(
            HOMessage(role="ai", react_id=parent_react.react_id, model_name=model.display_name)
        )

        parent_task = CopilotTask(
            session_id="sess_parent",
            memory=[HOMessage(role="user", chunks=[HOChunk(payload=TextPayload(text="Old chat"))])],
            model=model,
            tools=[call_agent, echo_tool],
            react=parent_react,
            context=context,
        )
        parent_params = ToolParameters(
            kg_jsonl_path=context.dynamic,
            session_id="sess_parent",
            model=model,
            context=context,
        )
        callbacks = AgentCallbacks(
            payload_builder=payload_engine.build_payload,
            stream_opener=lambda p: api_manager.generate_stream(p, model_info=model),
            tool_executor=lambda calls, tmap: tool_engine.execute_tools(calls, tmap, parent_params),
        )

        async for _ in worker.run(task=parent_task, callbacks=callbacks):
            pass

        final_ai = parent_react.messages[-1]
        final_text = "".join(
            c.payload.text for c in final_ai.chunks if isinstance(c.payload, TextPayload)
        )
        assert final_text == "Merged: Result A, Result B"

    @pytest.mark.anyio(backend="asyncio")
    async def it_returns_error_message_when_sub_agent_fails_or_model_missing(self):
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))
        payload_engine = PayloadEngine()
        tool_engine = ToolEngine()

        async def failing_handler(
            _payload: HopilotPayload, _model: ModelInfo
        ) -> AsyncGenerator[HOChunk, None]:
            raise LlmServerError("upstream down", status_code=500)
            yield  # pragma: no cover

        api_manager = _FakeApiManager(failing_handler)
        call_agent = CallAgentTool(worker, payload_engine, api_manager, tool_engine)

        no_model_res = await call_agent.execute(goal="Test", model=None)
        assert no_model_res == "Error: model is not configured."

        err_res = await call_agent.execute(goal="Test", model=_make_model())
        assert err_res == "Sub-agent failed: upstream down"

    def it_registers_via_tool_service_di(self):
        tool_engine = ToolEngine()
        tool_service = ToolService(tool_engine=tool_engine)
        deps = ToolDependency()
        deps.register(SignalBus, MagicMock(spec=SignalBus))
        deps.register(KnowledgeGraphManager, MagicMock(spec=KnowledgeGraphManager))
        deps.register(AgentWorker, AgentWorker(event_bus=MagicMock(spec=EventBus)))
        deps.register(PayloadEngine, PayloadEngine())
        deps.register(ApiManager, ApiManager())
        deps.register(ToolEngine, tool_engine)

        tool_service.initialize(deps=deps, groups=[])
        resolved = tool_service.resolve(["call_agent"])

        assert resolved is not None
        assert len(resolved.tools) == 1
        assert isinstance(resolved.tools[0], CallAgentTool)

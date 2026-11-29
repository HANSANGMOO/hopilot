from typing import AsyncGenerator
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import BaseModel

from api.provider.exaone.formatter import format_payload as format_exaone_payload
from api.provider.local.formatter import format_payload as format_local_payload
from core.bus import EventBus
from core.models import (
    AgentCallbacks,
    BaseTool,
    CopilotTask,
    EType,
    HOChunk,
    HOMessage,
    HOreAct,
    HopilotPayload,
    StreamPayload,
    TextPayload,
    ThoughtPayload,
    ToolCallPayload,
    ToolOutputPayload,
    ToolSchema,
)
from engine.agent_worker import AgentWorker, Tape
from engine.tool_engine import ToolEngine


class _DummyArgs(BaseModel):
    x: int


class _DummyTool(BaseTool):
    id = "dummy"
    name = "dummy"
    description = "dummy tool"
    input_schema = _DummyArgs

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(self, x: int) -> str:
        return f"val={x}"


class DescribeTapeProjection:
    def it_groups_consecutive_roles_and_preserves_provider_extras(self):
        tape = Tape()
        tape.write(HOChunk(payload=TextPayload(text="question")), role="user")
        tape.write(
            HOChunk(payload=ThoughtPayload(thought="thinking", signature="sig_1")),
            role="ai",
        )
        tape.write(
            HOChunk(
                payload=ToolCallPayload(
                    tool_name="dummy",
                    tool_args={"x": 1},
                    thoughtSignature="gem_sig",
                    id="call_1",
                )
            ),
            role="ai",
        )
        tape.write(
            HOChunk(payload=StreamPayload(event=EType.MESSAGE_END, response_id="resp_1")),
            role="ai",
        )
        tape.write(
            HOChunk(payload=ToolOutputPayload(tool_name="dummy", output="val=1", id="call_1")),
            role="user",
        )

        msgs = tape.to_messages(react_id="rct_1")

        assert [m.role for m in msgs] == ["user", "ai", "user"]
        assert len(msgs[1].chunks) == 3
        assert msgs[1].chunks[0].payload.model_extra["signature"] == "sig_1"
        assert msgs[1].chunks[1].payload.model_extra["thoughtSignature"] == "gem_sig"
        assert msgs[1].chunks[2].payload.model_extra["response_id"] == "resp_1"
        assert msgs[2].chunks[0].payload.model_extra["id"] == "call_1"

    @pytest.mark.anyio(backend="asyncio")
    async def it_feeds_orac_from_tape_independent_of_react_messages(self):
        tool = _DummyTool()
        tool_engine = ToolEngine()
        worker = AgentWorker(event_bus=MagicMock(spec=EventBus))

        react = HOreAct()
        react.add_message(
            HOMessage(
                role="user",
                chunks=[HOChunk(payload=TextPayload(text="start"))],
                react_id=react.react_id,
            )
        )
        react.add_message(HOMessage(role="ai", react_id=react.react_id))

        task = CopilotTask(
            session_id="sess_tape",
            memory=[],
            tools=[tool],
            react=react,
        )

        observed_queries: list[list[HOMessage]] = []

        async def fake_stream_opener(payload: HopilotPayload) -> AsyncGenerator[HOChunk, None]:
            observed_queries.append([m.model_copy(deep=True) for m in payload.query])
            if len(observed_queries) == 1:
                react.messages[0].chunks[0].payload.text = "MUTATED_REACT"
                yield HOChunk(payload=ToolCallPayload(tool_name="dummy", tool_args={"x": 7}))
            else:
                yield HOChunk(payload=TextPayload(text="finished"))

        callbacks = AgentCallbacks(
            payload_builder=AsyncMock(return_value=HopilotPayload()),
            stream_opener=fake_stream_opener,
            tool_executor=tool_engine.execute_tools,
        )

        async for _ in worker.run(task=task, callbacks=callbacks):
            pass

        assert len(observed_queries) == 2
        assert [m.role for m in observed_queries[0]] == ["user"]
        assert observed_queries[0][0].chunks[0].payload.text == "start"

        assert [m.role for m in observed_queries[1]] == ["user", "ai", "user"]
        assert observed_queries[1][0].chunks[0].payload.text == "start"
        assert isinstance(observed_queries[1][1].chunks[0].payload, ToolCallPayload)
        assert observed_queries[1][2].chunks[0].payload.output == "val=7"

    def it_preserves_mixed_tool_output_and_text_in_exaone_and_local_formatters(self):
        mixed = [
            HOMessage(role="user", chunks=[HOChunk(payload=TextPayload(text="start"))]),
            HOMessage(
                role="ai",
                chunks=[
                    HOChunk(payload=ToolCallPayload(tool_name="dummy", tool_args={"x": 7}, id="c1"))
                ],
            ),
            HOMessage(
                role="user",
                chunks=[
                    HOChunk(payload=ToolOutputPayload(tool_name="dummy", output="val=7", id="c1")),
                    HOChunk(payload=TextPayload(text="extra note")),
                ],
            ),
        ]

        for fmt in (format_exaone_payload, format_local_payload):
            req = fmt(HopilotPayload(query=mixed), model="test-model", config={})
            msgs_out = req["messages"]
            assert [m["role"] for m in msgs_out] == ["user", "assistant", "tool", "user"]
            assert msgs_out[2]["content"] == "val=7"
            assert msgs_out[3]["content"] == "extra note"

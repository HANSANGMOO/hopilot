import sys
from typing import Optional

from pydantic import BaseModel, Field

from core.models import BaseTool, KernelDTO, ToolSchema
from kernel import KernelError, KernelTimeoutError

_PY_VER = f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


class PythonExecutionArgs(BaseModel):
    code: str = Field(
        ...,
        description="The Python code to execute. Always use print() to output results.",
    )
    explanation: str = Field(
        ...,
        description="Brief Korean description of what the code does. (e.g. '데이터 분석', '수치 계산')",
    )
    reset: bool = Field(
        default=False,
        description="Set to true to reset the persistent kernel memory before executing code.",
    )


class PythonExecutionTool(BaseTool):
    id = "execute_python"
    name = "execute_python"
    description = (
        "Execute Python code in a persistent session kernel and return stdout/stderr/error. "
        "Variables, imports, and function definitions persist across calls within the same session. "
        "Pass reset=true to clear kernel memory if needed. "
        "If you encounter a ModuleNotFoundError, install the package and retry. "
        "Always use print() to output results. "
        f"Runtime: {_PY_VER}. "
        "ALWAYS provide the 'explanation' field with a brief Korean description."
    )
    input_schema = PythonExecutionArgs
    required_kwargs = ["kernel"]

    def get_tool_schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.input_schema.model_json_schema(),
        )

    async def execute(
        self,
        code: str,
        explanation: str = "",
        reset: bool = False,
        *,
        kernel: Optional[KernelDTO] = None,
    ) -> str:
        if kernel is None:
            return "Error: Python kernel is not configured."

        try:
            if reset:
                await kernel.reset()
            result = await kernel.execute(code)
        except KernelTimeoutError as e:
            return f"Error: {e} (Kernel was terminated; memory will reset on next execution.)"
        except KernelError as e:
            return f"Error: {e}"

        output = []
        if result.stdout:
            output.append(f"--- Stdout ---\n{result.stdout.strip()}")
        if result.stderr:
            output.append(f"--- Stderr ---\n{result.stderr.strip()}")
        if result.error:
            output.append(f"--- Error ---\n{result.error.strip()}")

        state_lines = []
        if result.modules:
            state_lines.append(f"Modules: {', '.join(result.modules)}")
        for name, summary in result.variables.items():
            state_lines.append(f"{name}: {summary}")
        if state_lines:
            output.append("--- Kernel State ---\n" + "\n".join(state_lines))

        if not output:
            return "Execution completed successfully, but there was no output. (Did you forget to use print()?)"
        return "\n\n".join(output)

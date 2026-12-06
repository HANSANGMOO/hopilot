"""
Hopilot Python Kernel 상주 워커 프로세스.
표준 라이브러리만 사용하며, stdin/stdout JSON Lines로
단일 영속 네임스페이스(env)에서 코드를 순차 실행합니다.
"""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import asdict, dataclass, field
import io
import json
import os
import site
import sys
import traceback
import types
from typing import Any, Literal, TextIO


@dataclass(frozen=True)
class ExecRequest:
    id: str
    code: str
    type: Literal["exec"] = "exec"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict) -> "ExecRequest":
        if not isinstance(data, dict):
            raise ValueError("Request payload must be a JSON object.")
        if data.get("type") != "exec":
            raise ValueError(f"Unsupported request type: {data.get('type')}")
        if "id" not in data or data.get("id") is None:
            raise ValueError("Request 'id' is required.")
        return cls(id=str(data["id"]), code=str(data.get("code", "")))


@dataclass(frozen=True)
class ExecResult:
    id: str | None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    variables: dict[str, str] = field(default_factory=dict)
    modules: list[str] = field(default_factory=list)
    type: Literal["result"] = "result"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: dict) -> "ExecResult":
        return cls(
            id=data.get("id"),
            stdout=data.get("stdout", ""),
            stderr=data.get("stderr", ""),
            error=data.get("error"),
            variables=dict(data.get("variables") or {}),
            modules=list(data.get("modules") or []),
        )


_MAX_SUMMARY_VARS = 30
_MAX_PREVIEW_LEN = 60
_MAX_DICT_KEYS = 5


def _summarize_value(value: Any) -> str:
    """변수의 타입과 크기 정보를 토큰 효율적인 1줄 문자열로 요약합니다."""
    try:
        if value is None:
            return "None"
        if isinstance(value, (bool, int, float)):
            return f"{type(value).__name__} = {value!r}"
        if isinstance(value, (str, bytes)):
            type_name = type(value).__name__
            length = len(value)
            preview = repr(value[:_MAX_PREVIEW_LEN])
            if length > _MAX_PREVIEW_LEN:
                return f"{type_name}(len={length}) = {preview}..."
            return f"{type_name}(len={length}) = {preview}"
        if isinstance(value, dict):
            length = len(value)
            if length == 0:
                return "dict(len=0)"
            keys = [repr(k) for k in list(value.keys())[:_MAX_DICT_KEYS]]
            suffix = f", +{length - _MAX_DICT_KEYS}" if length > _MAX_DICT_KEYS else ""
            return f"dict(len={length}, keys=[{', '.join(keys)}{suffix}])"
        if isinstance(value, (list, tuple, set, frozenset)):
            return f"{type(value).__name__}(len={len(value)})"
        if isinstance(value, (types.FunctionType, types.BuiltinFunctionType)):
            return "function"
        if isinstance(value, type):
            return "class"
        shape = getattr(value, "shape", None)
        if isinstance(shape, tuple):
            return f"{type(value).__name__}(shape={shape})"
        return type(value).__name__
    except Exception:
        return type(value).__name__


def _summarize_env(env: dict) -> tuple[dict[str, str], list[str]]:
    """영속 네임스페이스에서 사용자 변수 요약과 임포트된 모듈 목록을 추출합니다."""
    variables: dict[str, str] = {}
    modules: list[str] = []
    overflow = 0

    for k, v in env.items():
        if not isinstance(k, str) or k.startswith("__"):
            continue
        if isinstance(v, types.ModuleType):
            mod_name = getattr(v, "__name__", k)
            modules.append(k if k == mod_name else f"{k} ({mod_name})")
        else:
            if len(variables) < _MAX_SUMMARY_VARS:
                variables[k] = _summarize_value(v)
            else:
                overflow += 1

    if overflow > 0:
        variables["..."] = f"(+{overflow} more)"

    modules.sort()
    return variables, modules


def _configure_stdio() -> None:
    """Windows 파이프의 기본 인코딩(cp949 등) 문제를 방지하기 위해 UTF-8을 강제합니다."""
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


def _init_user_site() -> None:
    """Portable Python(._pth) 환경에서도 PYTHONUSERBASE 패키지를 import할 수 있게 경로를 추가합니다."""
    if not os.environ.get("PYTHONUSERBASE"):
        return
    user_site = site.getusersitepackages()
    if user_site and user_site not in sys.path:
        sys.path.append(user_site)


def _send(proto_out: TextIO, result: ExecResult) -> None:
    proto_out.write(result.to_json() + "\n")
    proto_out.flush()


def _execute(code: str, env: dict) -> tuple[str, str, str | None]:
    """단일 영속 env에서 코드를 실행하고 (stdout, stderr, error)를 반환합니다."""
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    error: str | None = None

    saved_stdin = sys.stdin
    try:
        # 사용자 코드가 input()을 호출해 JSON 프로토콜 파이프를 훔쳐 읽는 것을 방지
        sys.stdin = io.StringIO("")
        compiled = compile(code, "<kernel>", "exec")
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            exec(compiled, env)
    except (Exception, SystemExit):
        error = traceback.format_exc()
    finally:
        sys.stdin = saved_stdin

    return out_buf.getvalue(), err_buf.getvalue(), error


def main() -> None:
    _configure_stdio()
    _init_user_site()

    proto_in = sys.stdin
    proto_out = sys.stdout
    
    env: dict = {"__name__": "__main__"}

    for raw_line in proto_in:
        line = raw_line.strip()
        if not line:
            continue

        try:
            raw_data = json.loads(line)
        except json.JSONDecodeError as e:
            _send(proto_out, ExecResult(id=None, error=f"Invalid JSON request: {e}"))
            continue

        req_id = raw_data.get("id") if isinstance(raw_data, dict) else None
        try:
            req = ExecRequest.from_dict(raw_data)
        except ValueError as e:
            _send(
                proto_out,
                ExecResult(id=str(req_id) if req_id is not None else None, error=str(e)),
            )
            continue

        stdout, stderr, error = _execute(req.code, env)
        variables, modules = _summarize_env(env)
        _send(
            proto_out,
            ExecResult(
                id=req.id,
                stdout=stdout,
                stderr=stderr,
                error=error,
                variables=variables,
                modules=modules,
            ),
        )


if __name__ == "__main__":
    main()

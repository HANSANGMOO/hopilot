import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from config import EMBEDDED_PYTHON_PATH, EXT_LIB_DIR
from core.errors import HopilotError
from kernel.worker import ExecRequest, ExecResult
from utils import get_logger

logger = get_logger("PythonKernel")

_WORKER_PATH = Path(__file__).with_name("worker.py")
_DEFAULT_TIMEOUT = 300.0
_CLOSE_GRACE_TIMEOUT = 3.0
_STREAM_LIMIT = 10 * 1024 * 1024  # 10MB


class KernelError(HopilotError):
    """Python 커널 인프라 에러의 베이스."""


class KernelNotRunningError(KernelError):
    """커널 프로세스가 실행 중이 아닐 때 호출하면 발생합니다."""


class KernelTimeoutError(KernelError):
    """커널 코드 실행 시간이 초과되어 워커를 강제 종료했을 때 발생합니다."""


class KernelCrashedError(KernelError):
    """워커 프로세스가 예기치 않게 종료되었거나 응답 프로토콜이 손상됐을 때 발생합니다."""


class PythonKernel:
    """
    단일 Python worker.py 상주 프로세스의 생명주기와 JSON Lines 통신을 관리합니다.
    동일 인스턴스 내 실행은 asyncio.Lock으로 직렬화되어 영속 메모리를 안전하게 공유합니다.
    """

    def __init__(
        self,
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        self._cwd = cwd
        self._extra_env = env
        self._timeout = timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    @property
    def is_alive(self) -> bool:
        """워커 프로세스가 현재 실행 중인지 여부를 반환합니다."""
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        """worker.py 서브프로세스를 시작합니다. 이미 실행 중이면 아무 작업도 하지 않습니다."""
        if self.is_alive:
            return

        python_exe = self._resolve_python_exe()
        platform_kwargs: dict = {}
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            platform_kwargs["creationflags"] = creationflags

        self._proc = await asyncio.create_subprocess_exec(
            python_exe,
            "-u",
            str(_WORKER_PATH),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._cwd) if self._cwd else None,
            env=self._build_env(),
            limit=_STREAM_LIMIT,
            **platform_kwargs,
        )
        logger.info(f"PythonKernel started (pid={self._proc.pid}, exe={python_exe}).")

    async def execute(self, code: str, *, timeout: float | None = None) -> ExecResult:
        """
        영속 worker 네임스페이스에서 코드를 실행하고 ExecResult를 반환합니다.
        타임아웃 또는 취소 시 파이프 오염을 막기 위해 워커를 강제 종료합니다.
        """
        effective_timeout = self._timeout if timeout is None else timeout

        async with self._lock:
            if not self.is_alive:
                raise KernelNotRunningError("Kernel is not running. Call start() first.")

            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise KernelNotRunningError("Kernel stdio pipes are not available.")

            req_id = uuid.uuid4().hex[:8]
            req = ExecRequest(id=req_id, code=code)
            payload = (req.to_json() + "\n").encode("utf-8")

            try:
                proc.stdin.write(payload)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as e:
                await self._terminate_process(force=True)
                raise KernelCrashedError(f"Failed to write to kernel stdin: {e}") from e

            try:
                return await asyncio.wait_for(
                    self._read_result(req_id),
                    timeout=effective_timeout,
                )
            except asyncio.TimeoutError as e:
                logger.warning(f"PythonKernel execution timed out after {effective_timeout}s.")
                await self._terminate_process(force=True)
                raise KernelTimeoutError(
                    f"Kernel execution timed out after {effective_timeout} seconds."
                ) from e
            except asyncio.CancelledError:
                await self._terminate_process(force=True)
                raise
            except KernelCrashedError:
                await self._terminate_process(force=True)
                raise

    async def restart(self) -> None:
        """기존 워커를 종료하고 깨끗한 메모리의 새 워커를 시작합니다."""
        await self.close()
        await self.start()

    async def close(self, *, force: bool = False) -> None:
        """워커 프로세스를 종료합니다 (idempotent)."""
        await self._terminate_process(force=force)

    async def __aenter__(self) -> "PythonKernel":
        await self.start()
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    @staticmethod
    def _resolve_python_exe() -> str:
        if EMBEDDED_PYTHON_PATH.exists():
            return str(EMBEDDED_PYTHON_PATH)
        return sys.executable

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["PYTHONUSERBASE"] = str(EXT_LIB_DIR)
        if self._extra_env:
            env.update(self._extra_env)
        return env

    async def _read_result(self, expected_id: str) -> ExecResult:
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise KernelCrashedError("Kernel stdout pipe is not available.")

        while True:
            try:
                raw_line = await proc.stdout.readline()
            except ValueError as e:
                raise KernelCrashedError(f"Kernel output exceeded stream limit: {e}") from e

            if raw_line == b"":
                stderr_text = ""
                if proc.stderr is not None:
                    try:
                        raw_err = await asyncio.wait_for(proc.stderr.read(), timeout=1.0)
                        stderr_text = raw_err.decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                detail = f": {stderr_text}" if stderr_text else ""
                raise KernelCrashedError(f"Kernel worker exited unexpectedly{detail}")

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue

            try:
                data = json.loads(line)
            except json.JSONDecodeError as e:
                raise KernelCrashedError(f"Invalid JSON from kernel worker: {e}") from e

            result = ExecResult.from_dict(data)
            if result.id != expected_id:
                raise KernelCrashedError(
                    f"Mismatched response id from kernel: expected '{expected_id}', got '{result.id}'"
                )
            return result

    async def _terminate_process(self, *, force: bool) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return

        if proc.returncode is None:
            if not force and proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=_CLOSE_GRACE_TIMEOUT)
                    return
                except asyncio.TimeoutError:
                    logger.warning("PythonKernel graceful shutdown timed out; forcing kill.")

            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        else:
            await proc.wait()

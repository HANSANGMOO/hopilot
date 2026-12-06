"""
키(session_id / task_id 등)별 PythonKernel 풀과 생명주기를 관리하는 서비스입니다.
startup.py의 lifespan 훅에서 shutdown()을 호출하여 활성 워커를 정리합니다.
"""

import asyncio
from functools import partial
from pathlib import Path

from core.models import KernelDTO
from kernel import ExecResult, PythonKernel
from utils import get_logger

logger = get_logger("KernelService")


class KernelService:
    """
    키(key)별로 PythonKernel 인스턴스를 생성·보관하고 수명을 관리합니다.
    풀 조회/생성은 _pool_lock으로 직렬화하고, 실제 코드 실행은 각 커널의 Lock을 사용합니다.
    """

    def __init__(self, *, timeout: float = 300.0) -> None:
        self._timeout = timeout
        self._kernels: dict[str, PythonKernel] = {}
        self._pool_lock = asyncio.Lock()

    def resolve(self, key: str, *, cwd: Path | None = None) -> KernelDTO:
        """key가 바인딩된 Lazy 커널 실행기(KernelDTO)를 반환합니다 (실제 워커는 첫 execute 시 기동)."""
        return KernelDTO(
            execute=partial(self.execute, key, cwd=cwd),
            reset=partial(self.reset, key),
            close=partial(self.close, key),
            spawn=partial(self.spawn, key, cwd=cwd),
        )

    def spawn(
        self, parent_key: str, child_key: str, *, cwd: Path | None = None
    ) -> KernelDTO:
        """parent_key 하위에 격리된 자식 커널 실행기(KernelDTO)를 생성해 반환합니다."""
        return self.resolve(f"{parent_key}:{child_key}", cwd=cwd)

    async def get_or_create(
        self, key: str, *, cwd: Path | None = None
    ) -> tuple[PythonKernel, bool]:
        """key의 살아있는 커널과 (기존 커널이 죽어 재시작됐는지 여부)를 반환합니다."""
        async with self._pool_lock:
            existing = self._kernels.get(key)
            if existing is not None and existing.is_alive:
                return existing, False

            restarted = existing is not None
            if existing is not None:
                await existing.close(force=True)

            kernel = PythonKernel(cwd=cwd, timeout=self._timeout)
            await kernel.start()
            self._kernels[key] = kernel

            action = "restarted" if restarted else "created"
            logger.info(f"Kernel {action} for key='{key}'.")
            return kernel, restarted

    async def execute(
        self,
        key: str,
        code: str,
        *,
        cwd: Path | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        """key의 커널에서 코드를 실행하고 ExecResult를 반환합니다."""
        kernel, _ = await self.get_or_create(key, cwd=cwd)
        return await kernel.execute(code, timeout=timeout)

    async def reset(self, key: str) -> None:
        """key의 커널을 재시작해 메모리를 초기화합니다 (없으면 no-op)."""
        async with self._pool_lock:
            kernel = self._kernels.get(key)
            if kernel is None:
                return
            await kernel.restart()
            logger.info(f"Kernel reset for key='{key}'.")

    async def close(self, key: str, *, force: bool = False) -> None:
        """key와 하위 자식 커널들을 모두 종료하고 풀에서 제거합니다."""
        prefix = f"{key}:"
        async with self._pool_lock:
            targets = [k for k in self._kernels if k == key or k.startswith(prefix)]
            kernels = [self._kernels.pop(k) for k in targets]

        if len(kernels) == 1:
            await kernels[0].close(force=force)
        elif kernels:
            await asyncio.gather(
                *(k.close(force=force) for k in kernels), return_exceptions=True
            )
        if kernels:
            logger.info(f"Kernel closed for key='{key}' ({len(kernels)} kernel(s)).")

    async def shutdown(self) -> None:
        """풀의 모든 커널을 병렬로 종료합니다 (앱 종료 훅)."""
        async with self._pool_lock:
            kernels = list(self._kernels.values())
            self._kernels.clear()
        if kernels:
            await asyncio.gather(*(k.close() for k in kernels), return_exceptions=True)
        logger.info(f"KernelService shutdown complete ({len(kernels)} kernel(s) closed).")

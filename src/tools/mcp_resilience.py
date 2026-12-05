"""car-agent MCP 客户端韧性组件：熔断器 + 指数退避。"""

from __future__ import annotations

import asyncio
import logging
import random
import time

logger = logging.getLogger(__name__)


class CircuitOpenError(Exception):
    """熔断器打开，快速失败。"""


class CircuitBreaker:
    """连续失败达阈值后打开；冷却 reset_timeout 秒进入半开（放行探针）。"""

    def __init__(self, fail_threshold: int = 5, reset_timeout: float = 30.0):
        self.fail_threshold = fail_threshold
        self.reset_timeout = reset_timeout
        self._failures = 0
        self._opened_at = 0.0
        self._lock = asyncio.Lock()

    def _state(self) -> str:
        if self._opened_at == 0.0:
            return "closed"
        if time.monotonic() - self._opened_at >= self.reset_timeout:
            return "half_open"
        return "open"

    async def before_call(self) -> None:
        if self._state() == "open":
            raise CircuitOpenError("circuit open")

    async def record_success(self) -> None:
        async with self._lock:
            self._failures = 0
            self._opened_at = 0.0

    async def record_failure(self) -> None:
        async with self._lock:
            if self._state() == "half_open":
                # 半开探针失败：重新打开
                self._opened_at = time.monotonic()
                return
            self._failures += 1
            if self._failures >= self.fail_threshold and self._opened_at == 0.0:
                self._opened_at = time.monotonic()
                logger.warning("rag mcp circuit opened failures=%s", self._failures)


def backoff_delay(attempt: int, base: float = 0.5, cap: float = 8.0) -> float:
    """第 attempt 次重试前的退避（含抖动）。"""
    return min(cap, base * (2 ** attempt)) + random.uniform(0, base)

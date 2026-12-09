"""在途任务暂停门控（仅用于运维演练/验收夹具）。

单 worker 下，处理 ``POST /api/recover`` 的线程可以在任务生命周期的固定
检查点上等待放行，从而制造“旧卷上有在途大包、此时执行切卷”的确定现场：

* ``upload_spooled``：原包已全部接收并落盘（输入临时包已生成），恢复处理
  尚未开始；
* ``pack_start``：扫描核验已完成，**输出临时包（recovered.zip）即将打开**
  之前。这正是需求中“暂停一个 Stored 包的出包”的检查点。

门控只在内存中维护（threading.Event），不接触任何临时卷；暂停期间任务
持有的文件句柄保持打开，与真实“在途任务”语义一致。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

# 全部受支持的检查点（顺序即任务生命周期顺序）
GATE_PHASES = ("upload_spooled", "pack_start")
DEFAULT_PHASE = "pack_start"


@dataclass
class _PhaseState:
    event: threading.Event
    waiters: int = 0


class PauseGate:
    """按检查点暂停/放行在途任务；线程安全，可重复使用。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._phases: dict[str, _PhaseState] = {
            name: _PhaseState(event=threading.Event()) for name in GATE_PHASES
        }
        for state in self._phases.values():
            state.event.set()  # 默认全部放行

    def wait_if_paused(self, phase: str) -> None:
        """任务线程在检查点调用：若该阶段被暂停则阻塞到放行。"""
        state = self._phases.get(phase)
        if state is None:
            raise ValueError(f"未知门控阶段: {phase!r}")
        with self._lock:
            state.waiters += 1
        try:
            state.event.wait()
        finally:
            with self._lock:
                state.waiters -= 1

    def pause(self, phase: str) -> None:
        self._require_phase(phase).event.clear()

    def resume(self, phase: str) -> None:
        self._require_phase(phase).event.set()

    def resume_all(self) -> None:
        for state in self._phases.values():
            state.event.set()

    def status(self) -> dict[str, dict]:
        with self._lock:
            return {
                name: {"paused": not state.event.is_set(),
                       "waiters": state.waiters}
                for name, state in self._phases.items()
            }

    def _require_phase(self, phase: str) -> _PhaseState:
        state = self._phases.get(phase)
        if state is None:
            raise ValueError(
                f"未知门控阶段: {phase!r}，可选 {list(GATE_PHASES)}")
        return state

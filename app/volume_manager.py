"""临时卷（临时盘）管理：双卷热切换、在途任务跟踪、可卸载判定与排空迁移。

设计要点
--------
1. 服务同时挂载两个临时卷 ``vol_a`` / ``vol_b``，任一时刻只有一个
   **active** 卷承载新任务；另一个为 standby。切换是进程内的状态翻转，
   服务 PID 不变、HTTP 不中断。
2. 每个任务在创建时绑定一个卷（``job_registry`` 记录归属），任务的输入/
   输出临时包始终落在归属卷上——在途任务不重传、不搬迁，跑完为止。
3. 切卷后新任务只写新卷；旧卷进入 **draining**：
   - 在途任务自然跑完；
   - 任务完成时立即删除输入临时包 ``input.zip``（仅在处理期间需要）；
   - 任务完成后把最终产物（``recovered.zip`` / ``result.json`` 等）迁移
     到新卷并删除旧卷上的任务目录；
4. 旧卷同时满足“无在途任务、无本服务打开的文件、无残留任务目录”才报告
   ``unmountable=true``，且此时卷上属于本服务的目录已被清空/删除。
5. 目标卷不可写时 ``switch`` 抛 :class:`VolumeUnavailableError`，当前卷
   保持 active，服务继续在当前卷接单。
6. ``offline`` 只由验收/运维接口注入（模拟卸载后磁盘不可访问）：离线卷
   上不执行任何 I/O；其名下任务的产物必须已在可卸载前迁走，因此离线后
   原链接仍可从接管卷下载。

所有对外方法均在锁内完成状态判定；阻塞型 I/O 在锁外执行，避免下载等
长操作阻塞切换。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

SERVICE_DIRNAME = ".scan-recovery"
STATE_FILENAME = "active-state.json"
REGISTRY_FILENAME = "job-registry.json"
VOLUME_NAMES = ("vol_a", "vol_b")
# 任务目录中属于“临时包”的文件：任务完成后立即从归属卷删除
TEMP_INPUT_NAME = "input.zip"
# 迁移后必须随任务带走的最终产物（其余文件如 error.txt 也一并迁移）
FINAL_ARTIFACTS = ("recovered.zip", "result.json")


class VolumeError(RuntimeError):
    """卷管理相关错误基类。"""


class VolumeUnavailableError(VolumeError):
    """目标卷不可写或已离线，切换/接单被拒绝。"""


class UnknownVolumeError(VolumeError):
    """请求了未配置的卷名。"""


@dataclass
class VolumeInfo:
    name: str
    root: Path
    active: bool = False
    draining: bool = False
    offline: bool = False
    open_files: int = 0
    active_jobs: set[str] = field(default_factory=set)

    @property
    def service_dir(self) -> Path:
        return self.root / SERVICE_DIRNAME

    @property
    def jobs_dir(self) -> Path:
        return self.service_dir / "jobs"

    def to_dict(self, unmountable: Optional[bool] = None,
                job_dirs: Optional[list[str]] = None) -> dict:
        data = {
            "name": self.name,
            "root": str(self.root),
            "state": ("offline" if self.offline else
                      "active" if self.active else
                      "draining" if self.draining else "standby"),
            "active": self.active,
            "draining": self.draining,
            "offline": self.offline,
            "open_files": self.open_files,
            "active_jobs": sorted(self.active_jobs),
        }
        if unmountable is not None:
            data["unmountable"] = unmountable
        if job_dirs is not None:
            data["job_dirs"] = job_dirs
        return data


class VolumeManager:
    """双临时卷的状态机与文件活动登记处（进程内单例）。"""

    def __init__(self, roots: dict[str, os.PathLike | str],
                 preferred_active: Optional[str] = None) -> None:
        missing = [n for n in VOLUME_NAMES if n not in roots]
        if missing:
            raise VolumeError(f"缺少临时卷配置: {missing}")
        self._lock = threading.RLock()
        self._volumes: dict[str, VolumeInfo] = {}
        for name in VOLUME_NAMES:
            root = Path(roots[name]).resolve()
            self._volumes[name] = VolumeInfo(name=name, root=root)
        self._preferred_active = (
            preferred_active if preferred_active in VOLUME_NAMES
            else VOLUME_NAMES[0])
        self._active_name = self._preferred_active
        # job_id -> 归属卷名
        self._job_registry: dict[str, str] = {}
        # job_id -> 正在进行的下载/读取引用数（排空时跳过这些任务，避免
        # 与下载并发迁移；下载结束后下一次排空再迁）
        self._job_readers: dict[str, int] = {}
        # 只保留最近若干条文件活动，供夹具/值班员核查
        self._events: list[dict] = []
        self._events_max = 2000
        self._ensure_layout()
        self._load_registry()
        self._volumes[self._active_name].active = True

    # ------------------------------------------------------------------ 布局
    def _ensure_layout(self) -> None:
        for vol in self._volumes.values():
            if vol.offline:
                continue
            vol.jobs_dir.mkdir(parents=True, exist_ok=True)

    def _load_registry(self) -> None:
        """启动时重建内存状态：job 归属表 + 上次活动卷。

        * 归属表以两个卷上实际存在的任务目录扫描为准，保证重启后全部
          下载链接都能恢复（即使状态文件缺失）。
        * 活动卷优先采用两个卷中 ``updated_at`` 最新的 active-state.json
          （热切换结果跨重启保持，检修中的旧卷不会因重启重新接单）；
          状态缺失或其声明的卷不可写/离线时，回退到构造参数指定的
          首选卷（默认 vol_a）。
        """
        for name, vol in self._volumes.items():
            try:
                if vol.jobs_dir.is_dir():
                    for entry in vol.jobs_dir.iterdir():
                        if entry.is_dir() and entry.name not in self._job_registry:
                            self._job_registry[entry.name] = name
            except OSError:
                pass

        restored = self._read_persisted_active()
        if restored is not None and self._volume_usable(restored):
            self._active_name = restored
        elif not self._volume_usable(self._active_name):
            # 首选卷不可用时回退到另一卷
            fallback = next(n for n in VOLUME_NAMES
                            if n != self._active_name and self._volume_usable(n))
            if fallback:
                self._active_name = fallback
        if self._volumes[self._active_name].offline:
            self._active_name = next(
                n for n in VOLUME_NAMES if not self._volumes[n].offline)

    def _read_persisted_active(self) -> Optional[str]:
        latest: tuple[float, str] | None = None
        for name, vol in self._volumes.items():
            state_file = vol.service_dir / STATE_FILENAME
            try:
                if not state_file.is_file():
                    continue
                payload = json.loads(state_file.read_text(encoding="utf-8"))
                candidate = payload.get("active")
                if candidate not in self._volumes:
                    continue
                updated = float(payload.get("updated_at", 0.0))
                if latest is None or updated > latest[0]:
                    latest = (updated, candidate)
            except (OSError, ValueError, TypeError):
                continue
        return latest[1] if latest else None

    def _volume_usable(self, name: str) -> bool:
        """卷是否在线且根目录可写（用于启动期活动卷恢复校验）。"""
        vol = self._volumes[name]
        if vol.offline:
            return False
        try:
            probe = vol.root / f".startup-probe-{uuid.uuid4().hex}"
            with open(probe, "wb") as fp:
                fp.write(b"x")
            os.remove(probe)
            return True
        except OSError:
            return False

    def _persist_state_locked(self) -> None:
        """把 active/registry 写到当前 active 卷（离线时跳过）。"""
        vol = self._volumes[self._active_name]
        if vol.offline:
            return
        try:
            vol.service_dir.mkdir(parents=True, exist_ok=True)
            (vol.service_dir / STATE_FILENAME).write_text(
                json.dumps({"active": self._active_name,
                            "updated_at": time.time()},
                           ensure_ascii=False, indent=2),
                encoding="utf-8")
            (vol.service_dir / REGISTRY_FILENAME).write_text(
                json.dumps(self._job_registry, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError:
            # 持久化失败不影响内存状态机（权威状态在内存）
            pass

    # ------------------------------------------------------------- 只读视图
    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def snapshot(self) -> dict:
        """返回两卷状态、可卸载判定与活动事件（GET /api/volumes 用）。"""
        with self._lock:
            volumes = []
            for name in VOLUME_NAMES:
                vol = self._volumes[name]
                job_dirs = self._list_job_dirs(vol)
                unmountable = self._is_unmountable_locked(vol, job_dirs)
                volumes.append(vol.to_dict(
                    unmountable=unmountable, job_dirs=job_dirs))
            return {
                "active_volume": self._active_name,
                "volumes": volumes,
                "jobs": dict(sorted(self._job_registry.items())),
                "events": list(self._events[-200:]),
            }

    def _list_job_dirs(self, vol: VolumeInfo) -> list[str]:
        if vol.offline:
            return []
        try:
            if not vol.jobs_dir.is_dir():
                return []
            return sorted(
                entry.name for entry in vol.jobs_dir.iterdir()
                if entry.is_dir())
        except OSError:
            return []

    def _is_unmountable_locked(self, vol: VolumeInfo,
                               job_dirs: Optional[list[str]] = None) -> bool:
        """可卸载四条件：非 active、非离线（离线无需再卸载）、零打开文件、
        零在途任务、卷上无残留任务目录。"""
        if vol.active or vol.offline:
            return False
        if vol.open_files != 0 or vol.active_jobs:
            return False
        if job_dirs is None:
            job_dirs = self._list_job_dirs(vol)
        return not job_dirs

    def is_unmountable(self, volume_name: str) -> bool:
        with self._lock:
            vol = self._require_volume(volume_name)
            return self._is_unmountable_locked(vol)

    def _require_volume(self, name: str) -> VolumeInfo:
        vol = self._volumes.get(name)
        if vol is None:
            raise UnknownVolumeError(
                f"未知临时卷 {name!r}，已配置: {list(VOLUME_NAMES)}")
        return vol

    # ------------------------------------------------------------- 文件活动
    def _record_locked(self, volume_name: str, action: str, path: str,
                       **extra) -> None:
        event = {"ts": round(time.time(), 6), "volume": volume_name,
                 "action": action, "path": path}
        event.update(extra)
        self._events.append(event)
        if len(self._events) > self._events_max:
            del self._events[: len(self._events) - self._events_max]

    def events(self, limit: int = 200) -> list[dict]:
        with self._lock:
            return list(self._events[-limit:])

    # ------------------------------------------------------------- 接单路径
    def active_volume(self) -> VolumeInfo:
        with self._lock:
            vol = self._volumes[self._active_name]
            if vol.offline:
                raise VolumeUnavailableError(
                    f"当前临时卷 {vol.name} 已离线，无法接单")
            return vol

    def register_job(self, job_id: str) -> tuple[VolumeInfo, Path]:
        """新任务登记：在 active 卷上创建任务目录并绑定归属。"""
        with self._lock:
            vol = self._volumes[self._active_name]
            if vol.offline:
                raise VolumeUnavailableError(
                    f"当前临时卷 {vol.name} 已离线，无法接单")
            job_dir = vol.jobs_dir / job_id
            try:
                job_dir.mkdir(parents=True, exist_ok=False)
            except OSError as exc:
                raise VolumeUnavailableError(
                    f"临时卷 {vol.name} 上创建任务目录失败: {exc}") from exc
            self._job_registry[job_id] = vol.name
            vol.active_jobs.add(job_id)
            self._record_locked(vol.name, "job.register", str(job_dir),
                                job_id=job_id)
            self._persist_state_locked()
            return vol, job_dir

    def job_volume(self, job_id: str) -> Optional[VolumeInfo]:
        with self._lock:
            name = self._job_registry.get(job_id)
            return self._volumes[name] if name else None

    def job_dir(self, job_id: str) -> Optional[Path]:
        vol = self.job_volume(job_id)
        if vol is None:
            return None
        return vol.jobs_dir / job_id

    def complete_job(self, job_id: str) -> None:
        """任务处理结束（成功或失败）：移出在途集合并触发旧卷排空。"""
        with self._lock:
            name = self._job_registry.get(job_id)
            if name is not None:
                self._volumes[name].active_jobs.discard(job_id)
            self._persist_state_locked()
        self.drain_idle()

    # ------------------------------------------------- 文件打开/关闭计数跟踪
    def acquire_reader(self, job_id: str) -> VolumeInfo:
        """登记一个针对某任务产物的读取（下载）引用，返回其所在卷。

        排空迁移会跳过仍有读取引用的任务，避免“边下载边迁移”的竞态；
        读取结束必须调用 :meth:`release_reader`。
        """
        with self._lock:
            name = self._job_registry.get(job_id)
            if name is None:
                raise UnknownVolumeError(f"未知任务 {job_id}")
            vol = self._volumes[name]
            if vol.offline:
                raise VolumeUnavailableError(
                    f"任务 {job_id} 所在卷 {name} 已离线")
            self._job_readers[job_id] = self._job_readers.get(job_id, 0) + 1
            return vol

    def release_reader(self, job_id: str) -> None:
        with self._lock:
            count = self._job_readers.get(job_id, 0)
            if count <= 1:
                self._job_readers.pop(job_id, None)
            else:
                self._job_readers[job_id] = count - 1

    def open_tracked(self, volume_name: str, path: Path,
                     mode: str = "rb") -> "TrackedFile":
        """打开卷上文件并登记一个本服务持有的句柄。"""
        with self._lock:
            vol = self._require_volume(volume_name)
            if vol.offline:
                raise VolumeUnavailableError(
                    f"临时卷 {vol.name} 已离线，无法打开 {path}")
            fp = open(path, mode)  # 先开文件，成功后再计数
            vol.open_files += 1
            self._record_locked(volume_name, "file.open", str(path))
            return TrackedFile(self, vol, fp, str(path))

    def _release(self, vol: VolumeInfo, fp, path: str) -> None:
        with self._lock:
            try:
                fp.close()
            finally:
                vol.open_files = max(0, vol.open_files - 1)
                self._record_locked(vol.name, "file.close", path)

    # ------------------------------------------------------------- 切卷状态机
    @staticmethod
    def _probe_writable(root: Path) -> None:
        """在目标卷根目录做一次 create/write/fsync/delete 写探针。"""
        probe = root / f".write-probe-{uuid.uuid4().hex}"
        try:
            root.mkdir(parents=True, exist_ok=True)
            with open(probe, "wb") as fp:
                fp.write(b"probe")
                fp.flush()
                os.fsync(fp.fileno())
            os.remove(probe)
        except OSError as exc:
            try:
                if probe.exists():
                    probe.unlink()
            except OSError:
                pass
            raise VolumeUnavailableError(
                f"目标卷 {root} 不可写: {type(exc).__name__}: {exc}") from exc

    def switch(self, target_name: str) -> dict:
        """把 active 卷切换为 ``target_name``。

        - 目标卷不存在 -> UnknownVolumeError（400）；
        - 目标卷离线/写探针失败 -> VolumeUnavailableError（409），
          当前卷保持 active，服务继续在当前卷接单；
        - 目标卷已是 active -> 409（幂等拒绝，状态不变）。
        成功后旧卷转 draining 并立即尝试排空迁移。
        """
        with self._lock:
            target = self._require_volume(target_name)
            if target.offline:
                raise VolumeUnavailableError(
                    f"目标临时卷 {target.name} 已离线，拒绝切换")
            if target.active:
                raise VolumeUnavailableError(
                    f"卷 {target.name} 已是当前活动卷，无需切换")
            old = self._volumes[self._active_name]
            # 写探针在锁内执行（很快）；失败则状态完全不变
            self._probe_writable(target.root)
            target.jobs_dir.mkdir(parents=True, exist_ok=True)

            old.active = False
            old.draining = True
            target.active = True
            target.draining = False
            self._active_name = target.name
            self._record_locked(target.name, "volume.switch", str(target.root),
                                **{"from": old.name, "to": target.name})
            self._persist_state_locked()
            snapshot = self.snapshot()
        # 锁外执行可能的迁移 I/O
        self.drain_idle()
        return snapshot

    # ------------------------------------------------------------- 排空迁移
    def drain_idle(self) -> dict:
        """把已完成且归属在非 active 卷上的任务产物迁到 active 卷。

        迁移是“复制并校验 -> 删除源目录”：目标写入后逐文件比对字节数，
        确保下载内容与原链接字节一致；任一步失败则保留源目录，卷继续
        报不可卸载，等待下一次排空重试。
        """
        moved: list[dict] = []
        with self._lock:
            sources = [self._volumes[n] for n in VOLUME_NAMES
                       if n != self._active_name]
            plan: list[tuple[VolumeInfo, str]] = []
            for src_vol in sources:
                if src_vol.offline:
                    continue
                for job_id in self._list_job_dirs(src_vol):
                    if job_id in src_vol.active_jobs:
                        continue  # 在途任务：不搬迁，等其跑完
                    if self._job_readers.get(job_id, 0) > 0:
                        continue  # 下载进行中：等读取结束后下次排空再迁
                    plan.append((src_vol, job_id))
        if not plan:
            return {"moved": moved}

        for src_vol, job_id in plan:
            with self._lock:
                target = self._volumes[self._active_name]
                if target.offline:
                    break
                src_dir = src_vol.jobs_dir / job_id
                dst_dir = target.jobs_dir / job_id
            try:
                self._migrate_job(src_vol, target, src_dir, dst_dir, job_id)
                moved.append({"job_id": job_id,
                              "from": src_vol.name, "to": target.name})
            except OSError as exc:
                # 保留源目录，等待下次 drain_idle 重试
                with self._lock:
                    self._record_locked(
                        src_vol.name, "migrate.failed", str(src_dir),
                        job_id=job_id, error=str(exc))
                continue
        return {"moved": moved}

    def _migrate_job(self, src_vol: VolumeInfo, target: VolumeInfo,
                     src_dir: Path, dst_dir: Path, job_id: str) -> None:
        with self._lock:
            self._record_locked(src_vol.name, "migrate.begin", str(src_dir),
                                job_id=job_id, target=target.name)
        # 1) 临时输入包先清理（需求：临时包都清理后才可卸载）
        input_tmp = src_dir / TEMP_INPUT_NAME
        if input_tmp.exists():
            input_tmp.unlink()
            with self._lock:
                self._record_locked(src_vol.name, "temp.delete",
                                    str(input_tmp), job_id=job_id)
        # 2) 复制最终产物到 active 卷（分块，避免大结果包整包入内存）
        dst_dir.mkdir(parents=True, exist_ok=True)
        for item in sorted(src_dir.iterdir()):
            if not item.is_file():
                continue
            dst_file = dst_dir / item.name
            with open(item, "rb") as src_fp, \
                    self.open_tracked(target.name, dst_file, "wb") as out_fp:
                shutil.copyfileobj(src_fp, out_fp.fp, length=1 << 20)
            if item.stat().st_size != dst_file.stat().st_size:
                raise OSError(
                    f"迁移 {item.name} 后尺寸不一致："
                    f"{item.stat().st_size} != {dst_file.stat().st_size}")
        # 3) 校验并删除源任务目录
        shutil.rmtree(src_dir)
        with self._lock:
            self._job_registry[job_id] = target.name
            self._record_locked(target.name, "migrate.complete",
                                str(dst_dir), job_id=job_id,
                                **{"from": src_vol.name})
            self._persist_state_locked()

    def cleanup_temp_input(self, volume_name: str, job_id: str) -> None:
        """任务完成时立即删除输入临时包（在 drain 迁移之外也保证清理）。"""
        with self._lock:
            vol = self._require_volume(volume_name)
            path = vol.jobs_dir / job_id / TEMP_INPUT_NAME
        if not vol.offline:
            try:
                if path.exists():
                    path.unlink()
                    with self._lock:
                        self._record_locked(volume_name, "temp.delete",
                                            str(path), job_id=job_id)
            except OSError:
                pass

    # ------------------------------------------------- 验收用：模拟卷离线/恢复
    def set_offline(self, name: str, offline: bool) -> VolumeInfo:
        """注入/解除“卷不可访问”状态（演练卸载后场景）。

        只允许对已可卸载的卷置离线，避免把仍有任务/句柄的卷强行摘掉。
        """
        with self._lock:
            vol = self._require_volume(name)
            if offline:
                if vol.active:
                    raise VolumeError(
                        f"卷 {name} 仍是活动卷，不能置为离线")
                job_dirs = self._list_job_dirs(vol)
                if not self._is_unmountable_locked(vol, job_dirs):
                    raise VolumeError(
                        f"卷 {name} 尚不可卸载"
                        f"（open_files={vol.open_files}, "
                        f"active_jobs={sorted(vol.active_jobs)}, "
                        f"job_dirs={job_dirs}），不能置为离线")
                vol.offline = True
                self._record_locked(name, "volume.offline", str(vol.root))
            else:
                vol.offline = False
                self._record_locked(name, "volume.online", str(vol.root))
                self._ensure_layout()
            return vol


class TrackedFile:
    """带卷句柄计数的文件对象包装；上下文退出时自动注销。"""

    def __init__(self, manager: VolumeManager, vol: VolumeInfo,
                 fp, path: str) -> None:
        self._manager = manager
        self._vol = vol
        self.fp = fp
        self._path = path
        self._closed = False

    def __enter__(self) -> "TrackedFile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._manager._release(self._vol, self.fp, self._path)

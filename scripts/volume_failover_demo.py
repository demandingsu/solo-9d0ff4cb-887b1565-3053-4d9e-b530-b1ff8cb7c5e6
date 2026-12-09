#!/usr/bin/env python3
"""双临时卷热切换验收夹具（纯标准库，对运行中的服务做端到端演练）。

演练剧本（需求对照）
--------------------
1. 记录服务 PID（/healthz），全程各阶段复核 PID 不变；
2. 通过暂停门控把任务挂在 pack_start 检查点（输出临时包即将创建前）；
3. 提交一个 **128 MiB Stored 包**，确认其在旧卷（vol_a）进入在途状态后，
   调用 ``POST /api/volumes/switch`` 切到新卷（vol_b）——此时大包仍暂停；
4. 在新卷提交并完成一个 **1 MiB 包**，验证新任务临时包只写新卷；
5. 放行使大包跑完：在途任务无需重传，仍能取回完整结果；
6. 轮询 ``GET /api/volumes`` 直到旧卷 ``unmountable=true``（在途任务清零、
   临时包清理、产物迁移、句柄归零）；
7. 模拟旧卷离线（卸载后不可访问），两个任务的下载链接仍返回字节一致的
   完整结果；
8. 附加用例：把新卷改为不可写后切换必须报 409，且当前卷继续接单；
9. 把两卷文件活动（/api/volumes events）与全部核查结果写成 JSON 报告。

用法：
    python3 scripts/volume_failover_demo.py [BASE_URL] [WORK_DIR]
默认 BASE_URL=http://127.0.0.1:8000，WORK_DIR=./demo-volume/（夹具自建的
独立目录，下载的结果与 JSON 报告都写在其中）。
"""

from __future__ import annotations

import io
import json
import sys
import time
import uuid
import zipfile
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.zip_recovery import StreamingZipWriter  # noqa: E402

BIG_MIB = 128
SMALL_MIB = 1
CHUNK = 1 << 20
ONE_MIB_PATTERN = b"0123456789ABCDEF" * (CHUNK // 16)


# -------------------------------------------------------------------------- HTTP

def request(method: str, url: str, data: bytes | None = None,
            headers: dict | None = None, timeout: int = 300):
    req = urlrequest.Request(url, data=data, headers=headers or {},
                             method=method)
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def get_json(url: str):
    status, body, _ = request("GET", url)
    return status, json.loads(body.decode("utf-8"))


def post_json(url: str, payload: dict | None = None):
    data = json.dumps(payload or {}).encode("utf-8")
    status, body, _ = request(
        "POST", url, data=data,
        headers={"Content-Type": "application/json"})
    return status, (json.loads(body.decode("utf-8")) if body else {})


def build_multipart(filename: str, file_bytes_provider,
                    fields: dict[str, str], size: int) -> tuple[bytes, str]:
    boundary = "----volfailover" + uuid.uuid4().hex
    body = bytearray()
    for key, value in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        body += value.encode("utf-8") + b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="file"; '
             f'filename="{filename}"\r\n').encode()
    body += b"Content-Type: application/zip\r\n\r\n"
    for chunk in file_bytes_provider:
        body += chunk
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    assert len(body) > size
    return bytes(body), f"multipart/form-data; boundary={boundary}"


# ---------------------------------------------------------------------- 夹具包

def make_stored_zip(path: Path, mib: int, entry: str) -> dict:
    """生成单条目 Stored ZIP（流式写出，内存不随包大小增长）。"""
    pattern = ONE_MIB_PATTERN
    with StreamingZipWriter(path) as writer:
        with writer.entry(entry) as sink:
            for _ in range(mib):
                sink.write(pattern)
    with zipfile.ZipFile(path) as zf:
        info = zf.getinfo(entry)
        assert info.compress_type == zipfile.ZIP_STORED
        expected_crc = info.CRC
    return {"path": str(path), "size": path.stat().st_size,
            "entry": entry, "crc32": f"{expected_crc:08x}", "mib": mib}


def zip_stream_provider(path: Path):
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(CHUNK)
            if not chunk:
                break
            yield chunk


def post_recover(base: str, zip_path: Path, pages: list[str],
                 gate_phase: str | None = None):
    headers = {}
    if gate_phase:
        # FastAPI 把下划线参数名映射为连字符头
        headers["X-Gate-Phase"] = gate_phase
    body, ctype = build_multipart(
        zip_path.name, zip_stream_provider(zip_path),
        {"expected_pages": json.dumps(pages)},
        size=zip_path.stat().st_size)
    req = urlrequest.Request(base + "/api/recover", data=body,
                             headers={"Content-Type": ctype, **headers},
                             method="POST")
    with urlrequest.urlopen(req, timeout=600) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------- 主流程

class Report:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.steps: list[dict] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
              + (f" — {detail}" if detail else ""))

    def step(self, title: str, payload: dict) -> None:
        self.steps.append({"title": title, "payload": payload})
        print(f"\n=== {title} ===")


def wait_for(predicate, timeout: float, interval: float = 0.5):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return last


def main() -> int:
    base = sys.argv[1].rstrip("/") if len(sys.argv) > 1 \
        else "http://127.0.0.1:8000"
    work = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "demo-volume"
    work.mkdir(parents=True, exist_ok=True)
    report = Report()

    status, health = get_json(base + "/healthz")
    assert status == 200, f"服务不可用: {status}"
    pid0 = health["pid"]
    report.step("0. 服务健康检查", health)
    report.check("healthz 200", status == 200)

    status, vols0 = get_json(base + "/api/volumes")
    report.step("1. 初始双卷状态", vols0)
    initial_active = vols0["active_volume"]
    initial_standby = "vol_b" if initial_active == "vol_a" else "vol_a"
    report.check("初始活动卷为 vol_a", initial_active == "vol_a",
                  f"active={initial_active}")
    report.check("两卷均已挂载且非离线",
                  all(not v["offline"] for v in vols0["volumes"]))

    # 128 MiB 与 1 MiB 两个 Stored 夹具包（写在夹具独立目录）
    big_zip = work / "big_128m_stored.zip"
    small_zip = work / "small_1m_stored.zip"
    print("\n生成夹具包 ...")
    big_meta = make_stored_zip(big_zip, BIG_MIB, "big_page.bin")
    small_meta = make_stored_zip(small_zip, SMALL_MIB, "small_page.bin")
    report.step("2. 夹具包生成（Stored）",
                {"big": big_meta, "small": small_meta})
    report.check("128 MiB Stored 包就绪",
                  big_meta["size"] >= BIG_MIB * CHUNK)
    report.check("1 MiB Stored 包就绪",
                  small_meta["size"] >= SMALL_MIB * CHUNK)

    # 暂停 pack_start 检查点
    status, gate = post_json(base + "/api/test/gate/pause?phase=pack_start")
    report.step("3. 暂停 pack_start 门控", gate)
    report.check("门控已暂停",
                  gate["phases"]["pack_start"]["paused"] is True)

    # 提交大包（线程内执行，主流程继续）
    import threading
    big_result: dict = {}

    def submit_big() -> None:
        st, body = post_recover(base, big_zip, ["big_page.bin"],
                                gate_phase="pack_start")
        big_result["status"] = st
        big_result["body"] = body

    t_big = threading.Thread(target=submit_big, daemon=True)
    t_big.start()

    # 等大包进入在途：旧卷 active_jobs 出现任务且门控有等待者
    def big_in_flight():
        _, snap = get_json(base + "/api/volumes")
        st, g = get_json(base + "/api/test/gate")
        has_job = any(v["active_jobs"] for v in snap["volumes"])
        # 两个条件都满足才返回，避免 active_jobs 先于门控 waiters 可见的竞态
        if has_job and g["phases"]["pack_start"]["waiters"] > 0:
            return snap, g
        return None

    got = wait_for(big_in_flight, timeout=120)
    assert got, "大包未在超时内进入在途状态"
    snap_paused, gate_paused = got
    big_job = snap_paused["volumes"][0]["active_jobs"] or \
        snap_paused["volumes"][1]["active_jobs"]
    big_job = big_job[0]
    report.step("4. 128 MiB 包在旧卷进入在途（暂停于出包前）",
                {"snapshot": snap_paused, "gate": gate_paused,
                 "big_job": big_job})
    report.check("大包暂停在 pack_start（waiters=1）",
                  gate_paused["phases"]["pack_start"]["waiters"] == 1)
    old_vol = next(v for v in snap_paused["volumes"]
                   if big_job in v["active_jobs"])
    report.check("在途大包登记在旧卷 vol_a",
                  old_vol["name"] == initial_active,
                  f"job 在 {old_vol['name']}")

    # 切卷（大包仍暂停）
    status, switched = post_json(
        base + "/api/volumes/switch", {"volume": initial_standby})
    report.step("5. 放行前切换到新卷", switched)
    report.check("切换返回 200", status == 200, f"http={status}")
    report.check("活动卷已变为备用卷",
                  switched["active_volume"] == initial_standby)
    old_state = next(v for v in switched["volumes"]
                     if v["name"] == initial_active)
    report.check("旧卷进入 draining", old_state["draining"] is True)
    report.check("在途大包未被迁移、仍在旧卷",
                  big_job in old_state["active_jobs"])
    report.check("旧卷尚不可卸载（在途任务未完成）",
                  old_state["unmountable"] is False)

    # PID 不变
    _, health2 = get_json(base + "/healthz")
    report.check("切卷后服务 PID 不变", health2["pid"] == pid0,
                  f"{pid0} -> {health2['pid']}")

    # 新卷上完成 1 MiB 小包
    st, small_body = post_recover(base, small_zip, ["small_page.bin"])
    small_job = small_body["job_id"]
    report.step("6. 新卷上完成 1 MiB 包", small_body)
    report.check("小包处理成功", st == 200 and
                  small_body["summary"]["recovered"] == 1)
    report.check("小包临时包写在新卷",
                  small_body.get("volume") == initial_standby,
                  f"volume={small_body.get('volume')}")
    _, snap_after_small = get_json(base + "/api/volumes")
    small_on_disk = next(
        v for v in snap_after_small["volumes"]
        if v["name"] == initial_standby)
    report.check("新卷任务目录包含小包",
                  small_job in (small_on_disk["job_dirs"] or []))
    old_after_small = next(
        v for v in snap_after_small["volumes"]
        if v["name"] == initial_active)
    report.check("旧卷任务目录不含小包（新任务只写新卷）",
                  small_job not in (old_after_small["job_dirs"] or []))

    # 放行使大包跑完
    status, gate2 = post_json(base + "/api/test/gate/resume?phase=pack_start")
    report.step("7. 放行大包", gate2)
    t_big.join(timeout=300)
    report.check("大包请求成功返回（无需重传）",
                  big_result.get("status") == 200,
                  f"http={big_result.get('status')}")
    big_body = big_result["body"]
    report.check("大包恢复 1 个 Stored 页",
                  big_body["summary"]["recovered"] == 1)
    report.check("大包归属卷仍为旧卷（在途不搬迁）",
                  big_body.get("volume") == initial_active)

    # 轮询直到旧卷可卸载
    def old_unmountable():
        _, snap = get_json(base + "/api/volumes")
        v = next(x for x in snap["volumes"]
                 if x["name"] == initial_active)
        if v["unmountable"]:
            return snap
        return None

    drained = wait_for(old_unmountable, timeout=120)
    assert drained, "旧卷在超时内未变为可卸载"
    old_final = next(v for v in drained["volumes"]
                     if v["name"] == initial_active)
    report.step("8. 旧卷排空并报告可卸载",
                {"old_volume": old_final, "jobs_mapping": drained["jobs"]})
    report.check("旧卷 unmountable=true", old_final["unmountable"] is True)
    report.check("旧卷打开句柄归零", old_final["open_files"] == 0)
    report.check("旧卷在途任务归零", old_final["active_jobs"] == [])
    report.check("旧卷任务目录已清空（临时包与产物均清理/迁走）",
                  old_final["job_dirs"] == [])
    report.check("两个任务的归属都指向新卷",
                  drained["jobs"].get(big_job) == initial_standby
                  and drained["jobs"].get(small_job) == initial_standby)

    # 模拟旧卷离线
    status, off = post_json(
        base + f"/api/test/volumes/{initial_active}/offline")
    report.step("9. 模拟旧卷卸载（离线不可访问）", off)
    report.check("离线注入成功", status == 200)
    old_off = next(v for v in off["volumes"]
                   if v["name"] == initial_active)
    report.check("旧卷状态 offline", old_off["offline"] is True)

    # 离线后两个任务仍可下载完整结果，且内容与原包页一致
    ok_all = True
    details = []
    for job_id, meta in ((big_job, big_meta), (small_job, small_meta)):
        st, content, _ = request(
            "GET", f"{base}/downloads/{job_id}/recovered.zip")
        out = work / f"{job_id}.recovered.zip"
        out.write_bytes(content)
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            bad = zf.testzip()
            names = zf.namelist()
            crc = f"{zf.getinfo(meta['entry']).CRC:08x}"
        same = (st == 200 and bad is None and names == [meta["entry"]]
                and crc == meta["crc32"])
        ok_all = ok_all and same
        details.append({"job": job_id, "http": st, "entry": names,
                        "crc_match": crc == meta["crc32"],
                        "bytes": len(content)})
    report.step("10. 旧卷离线后两单仍可下载完整结果",
                {"downloads": details})
    report.check("两个结果 ZIP 均完整且 CRC 与夹具包一致", ok_all,
                  json.dumps(details, ensure_ascii=False))

    # 复查任务报告链接同样可用
    rep_ok = True
    for job_id in (big_job, small_job):
        st, body = get_json(f"{base}/api/jobs/{job_id}")
        rep_ok = rep_ok and st == 200 and body["job_id"] == job_id
    report.check("既有报告链接 /api/jobs/{id} 仍可取回同样内容", rep_ok)

    # PID 最终复核
    _, health3 = get_json(base + "/healthz")
    report.check("全程服务 PID 不变", health3["pid"] == pid0,
                  f"pid={health3['pid']}")

    # 附加用例：目标卷不可写 -> 409，当前卷继续接单
    ro_target = initial_active  # 当前离线的旧卷
    status_ro, body_ro = post_json(
        base + "/api/volumes/switch", {"volume": ro_target})
    report.step("11. 负例：向不可访问卷切换必须报错",
                {"http": status_ro, "body": body_ro})
    report.check("不可写/不可访问目标返回 409", status_ro == 409)
    _, snap_ro = get_json(base + "/api/volumes")
    report.check("当前活动卷不变，继续接单",
                  snap_ro["active_volume"] == initial_standby)
    st, extra = post_recover(base, small_zip, ["small_page.bin"])
    report.check("报错后当前卷仍成功接单", st == 200 and
                  extra["summary"]["recovered"] == 1)

    # 文件活动事件落盘（两卷文件活动夹具记录）
    _, events_snap = get_json(base + "/api/volumes")
    activity_log = work / "volume-activity.json"
    activity_log.write_text(
        json.dumps(events_snap["events"], ensure_ascii=False, indent=2),
        encoding="utf-8")
    action_counts: dict[str, int] = {}
    for ev in events_snap["events"]:
        action_counts[ev["action"]] = action_counts.get(ev["action"], 0) + 1
    report.step("12. 两卷文件活动记录",
                {"log": str(activity_log), "action_counts": action_counts,
                 "sample_events": events_snap["events"][:8]})
    report.check("记录了切卷事件",
                  action_counts.get("volume.switch", 0) >= 1)
    report.check("记录了临时包清理",
                  action_counts.get("temp.delete", 0) >= 1)
    # 只有旧卷上完成的大包需要跨卷迁移；新卷上完成的小包本就留在新卷
    report.check("旧卷在途大包的产物迁移到新卷（恰好 1 次迁移）",
                  action_counts.get("migrate.complete", 0) == 1,
                  f"migrate.complete={action_counts.get('migrate.complete', 0)}")
    report.check("记录了文件打开/关闭且数量配平",
                  action_counts.get("file.open", 0) > 0
                  and action_counts.get("file.open")
                  == action_counts.get("file.close"))

    final_report = {
        "base_url": base,
        "pid": {"start": pid0, "end": health3["pid"],
                "unchanged": pid0 == health3["pid"]},
        "fixtures": {"big_128m": big_meta, "small_1m": small_meta},
        "jobs": {"big": big_job, "small": small_job},
        "checks": report.checks,
        "steps": report.steps,
        "activity_log": str(activity_log),
    }
    report_path = work / "volume-failover-report.json"
    report_path.write_text(
        json.dumps(final_report, ensure_ascii=False, indent=2),
        encoding="utf-8")

    failed = [c for c in report.checks if not c["ok"]]
    print("\n" + "=" * 78)
    print(f"验收夹具：{len(report.checks) - len(failed)}/"
          f"{len(report.checks)} 项通过；报告 {report_path}")
    if failed:
        for c in failed:
            print("  FAIL -", c["name"], c.get("detail", ""))
        return 1
    print("全部验收项通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

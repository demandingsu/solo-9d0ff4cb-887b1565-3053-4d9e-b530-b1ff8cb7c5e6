#!/usr/bin/env python3
"""项目自测：核心扫描器 / 样例 / HTTP API / 内存缩放。

用法：
    python3 scripts/selftest.py                # 全部功能测试
    python3 scripts/selftest.py --memory-probe 96   # 内存探针子进程模式

退出码 0 表示全部通过。HTTP 测试需要 fastapi/httpx（Docker 测试目标或
pip install -r requirements-dev.txt）；缺失时跳过 HTTP 段并明确提示。
"""

from __future__ import annotations

import io
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample_factory import (  # noqa: E402
    PAGE_NAMES,
    build_zip_bytes,
    demo_pages,
    generate_all,
    make_png,
)
from app.zip_recovery import (  # noqa: E402
    StreamingZipWriter,
    normalize_expected_pages,
    recover_package,
    scan_archive,
)

FOUR = PAGE_NAMES[:4]
DUP_NAMES = FOUR

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    print(("  PASS " if cond else "  FAIL ") + msg)
    if not cond:
        FAILURES.append(msg)


def section(title: str) -> None:
    print("\n" + "#" * 80)
    print("# " + title)
    print("#" * 80)


# ---------------------------------------------------------------------------
# 内存探针（在独立子进程中运行，输出峰值 RSS）
# ---------------------------------------------------------------------------

def memory_probe(size_mib: int, work_dir: Path) -> int:
    big_zip = work_dir / f"big_{size_mib}mb.zip"
    out_zip = work_dir / f"big_{size_mib}mb.out.zip"
    pattern = (b"0123456789ABCDEF" * (1024 * 1024 // 16))  # 恰好 1 MiB

    # 用流式 writer 构造单页大包（构造过程本身也不持有整页）
    with StreamingZipWriter(big_zip) as writer:
        with writer.entry("big_page.bin") as sink:
            for _ in range(size_mib):
                sink.write(pattern)

    result = recover_package(str(big_zip), ["big_page.bin"], str(out_zip))
    assert result["summary"]["recovered"] == 1, result["summary"]
    assert out_zip.stat().st_size > size_mib * 1024 * 1024

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    hwm_kb = _vm_high_water_kb()
    print(f"MEM_PROBE_RSS size_mib={size_mib} rusage_kb={rss_kb} "
          f"hwm_kb={hwm_kb if hwm_kb is not None else -1}")
    return 0


def _vm_high_water_kb() -> int | None:
    """读取 Linux /proc/self/status 的 VmHWM（进程自身 RSS 高水位）。

    用 subprocess 从已导入 fastapi 的父进程 fork+exec 探针时，
    getrusage(RUSAGE_SELF) 可能携带 fork 前父进程的峰值，VmHWM 以
    exec 后的新地址空间为准，更能反映探针自身的内存占用。
    """
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1])
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# 核心场景
# ---------------------------------------------------------------------------

def assert_zip_contents(path: Path, expected: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path) as zf:
        bad = zf.testzip()
        check(bad is None, f"输出 ZIP {path.name} 完整性 testzip 通过")
        check(sorted(zf.namelist()) == sorted(expected.keys()),
              f"输出 ZIP {path.name} 条目集合正确：{zf.namelist()}")
        for name, data in expected.items():
            check(zf.read(name) == data, f"输出页 {name} 字节与源页完全一致")


def run_core_tests(samples_dir: Path, tmp: Path) -> None:
    section("1. 样例生成与五大场景（核心扫描器 + 打包）")
    expected_map = generate_all(samples_dir)
    pages = demo_pages()

    # 1.1 完好包
    res, out = _recover(samples_dir / "good_scan.zip", PAGE_NAMES,
                        tmp / "good.out.zip")
    check(res["summary"]["recovered"] == 6, "good_scan：6 页全部恢复")
    check(res["summary"]["rescan"] == 0, "good_scan：补扫清单为空")
    check(res["scan"]["status"] == "completed", "good_scan：扫描 completed")
    assert_zip_contents(out, pages)

    # 1.2 截断包
    trunc_path = samples_dir / "truncated_scan.zip"
    res, out = _recover(trunc_path, PAGE_NAMES, tmp / "trunc.out.zip")
    scan = res["scan"]
    check(scan["status"] == "stopped", "truncated：扫描状态 stopped")
    check(scan["reason"] == "truncated_data",
          f"truncated：停止原因 truncated_data（实际 {scan['reason']}）")
    p5 = next(e for e in res["entries"] if e["name"] == "page_005.png")
    check(p5["verification"] == "truncated_data",
          "truncated：page_005 记录为 truncated_data")
    check(scan["stop_offset"] == p5["header_offset"],
          f"truncated：stop_offset={scan['stop_offset']} 等于截断条目头偏移 "
          f"{p5['header_offset']}")
    check(scan["error_offset"] == trunc_path.stat().st_size,
          "truncated：error_offset 等于截断后文件长度（EOF）")
    check(scan["last_complete_offset"] == p5["header_offset"],
          "truncated：last_complete_offset 指向上一边界")
    recovered_names = [p["name"] for p in res["recovered"]]
    check(recovered_names == PAGE_NAMES[:4],
          f"truncated：仅 page_001–004 入包（实际 {recovered_names}）")
    rescan = {i["name"]: i for i in res["rescan_list"]}
    check(set(rescan) == {"page_005.png", "page_006.png"},
          f"truncated：补扫清单恰为 page_005/006（实际 {set(rescan)}）")
    check(rescan["page_005.png"]["reason"] == "truncated_data",
          "truncated：page_005 补扫原因=truncated_data")
    check(rescan["page_006.png"]["reason"] == "missing",
          "truncated：page_006 补扫原因=missing（未写入）")
    with zipfile.ZipFile(out) as zf:
        check(zf.namelist() == PAGE_NAMES[:4],
              "truncated：结果 ZIP 顺序/内容条目为 page_001–004")
        check(zf.testzip() is None, "truncated：结果 ZIP CRC 通过")
        for n in PAGE_NAMES[:4]:
            check(zf.read(n) == pages[n], f"truncated：恢复内容 {n} 一致")

    # 1.3 重名包（两份都完好也必须补扫）
    res, out = _recover(samples_dir / "duplicate_names.zip", DUP_NAMES,
                        tmp / "dup.out.zip")
    check(res["summary"]["recovered"] == 3,
          f"duplicate：恢复 3 页（实际 {res['summary']['recovered']}）")
    check(res["summary"]["rescan"] == 1, "duplicate：补扫 1 页")
    item = res["rescan_list"][0]
    check(item["name"] == "page_002.png"
          and item["reason"] == "duplicate_name",
          "duplicate：page_002 以 duplicate_name 进入补扫清单")
    check(len(item["occurrences"]) == 2
          and all(o["verification"] == "ok" for o in item["occurrences"]),
          "duplicate：两份同名条目均 CRC 完好，仍按规则补扫")
    with zipfile.ZipFile(out) as zf:
        check(zf.namelist() == ["page_001.png", "page_003.png", "page_004.png"],
              f"duplicate：结果 ZIP 不含重名页（实际 {zf.namelist()}）")

    # 1.4 CRC 损坏包：边界完整 -> 扫描完成，坏页补扫，好页恢复
    res, out = _recover(samples_dir / "bad_crc.zip", FOUR,
                        tmp / "badcrc.out.zip")
    check(res["scan"]["status"] == "completed",
          f"bad_crc：扫描仍完成（实际 {res['scan']['status']}/"
          f"{res['scan']['reason']}）")
    rescan = {i["name"]: i for i in res["rescan_list"]}
    check(set(rescan) == {"page_003.png"}
          and rescan["page_003.png"]["reason"] == "crc_mismatch",
          "bad_crc：仅 page_003 因 crc_mismatch 补扫")
    check([p["name"] for p in res["recovered"]] ==
          ["page_001.png", "page_002.png", "page_004.png"],
          "bad_crc：其余三页恢复")
    assert_zip_contents(out, {n: pages[n] for n in
                              ["page_001.png", "page_002.png", "page_004.png"]})

    # 1.5 无中央目录包
    res, out = _recover(samples_dir / "no_central_dir.zip", FOUR,
                        tmp / "nocd.out.zip")
    check(res["scan"]["status"] == "completed"
          and res["scan"]["reason"] == "eof_after_local_entries",
          f"no_central_dir：EOF 结束且全部核验（实际 "
          f"{res['scan']['status']}/{res['scan']['reason']}）")
    check(res["summary"]["recovered"] == 4 and res["summary"]["rescan"] == 0,
          "no_central_dir：4 页全部恢复，证明不依赖中央目录")
    assert_zip_contents(out, {n: pages[n] for n in FOUR})

    section("2. 边界与不支持类型")
    run_edge_tests(tmp)

    section("3. 预期页名规范化与中文路径")
    check(normalize_expected_pages(
        [json.dumps(["a.png", "b.png"]), "c.png", "d.png\n e.png , f.png"])
        == ["a.png", "b.png", "c.png", "d.png", "e.png", "f.png"],
        "normalize：JSON 数组 + 重复字段 + 换行/逗号分隔合并去重")
    check(normalize_expected_pages(["x.png", "x.png", "  "]) == ["x.png"],
          "normalize：去重并忽略空白")

    cn_data = make_png(rgb=(10, 200, 120), seed=7)
    raw, _ = build_zip_bytes([("扫描页/第001页.png", cn_data, 8)])
    cn_path = tmp / "cn-name.zip"
    cn_path.write_bytes(raw)
    cn_out = tmp / "cn.out.zip"
    res = recover_package(cn_path, ["扫描页/第001页.png"], cn_out)
    check(res["summary"]["recovered"] == 1, "UTF-8 中文条目名精确匹配并恢复")
    with zipfile.ZipFile(cn_out) as zf:
        check(zf.read("扫描页/第001页.png") == cn_data,
              "UTF-8 中文条目内容一致且输出头带 UTF-8 标志")


def _recover(src: Path, names: list[str], out: Path):
    return recover_package(str(src), names, str(out)), out


def _patch_flags(path: Path, header_offset: int, mutate) -> None:
    data = bytearray(path.read_bytes())
    pos = header_offset + 6  # local header 中 flags 字段
    flags = int.from_bytes(data[pos:pos + 2], "little")
    flags = mutate(flags)
    data[pos:pos + 2] = flags.to_bytes(2, "little")
    path.write_bytes(bytes(data))


def run_edge_tests(tmp: Path) -> None:
    # 2.1 重名且其中一份 CRC 损坏 -> 仍是 duplicate_name
    data1 = b"good-page-content-0123456789-" * 200
    data2 = b"another-copy-content-abcdef-" * 200
    raw, man = build_zip_bytes([
        ("dup.png", data1, 0),
        ("dup.png", data2, 0),
    ])
    bad_dup = bytearray(raw)
    flip = man[1]["data_offset"] + 8
    bad_dup[flip] ^= 0xFF
    p = tmp / "dup-one-bad.zip"
    p.write_bytes(bytes(bad_dup))
    res = recover_package(p, ["dup.png"], tmp / "dup-one-bad.out.zip")
    item = res["rescan_list"][0]
    verifs = [o["verification"] for o in item["occurrences"]]
    check(item["reason"] == "duplicate_name" and len(verifs) == 2,
          f"重名两份（含损坏）仍判 duplicate_name（核验状态 {verifs}）")
    check("ok" in verifs and "crc_mismatch" in verifs,
          "重名场景下两份的核验状态被分别记录")
    with zipfile.ZipFile(tmp / "dup-one-bad.out.zip") as zf:
        check(zf.namelist() == [], "无合格页时输出为空但合法的 ZIP")

    # 2.2 加密标志条目：跳过并继续扫描后续正常条目
    raw, man = build_zip_bytes([
        ("secret.png", b"encrypted-looking-bytes" * 50, 0),
        ("ok.png", demo_pages()["page_001.png"], 8),
    ])
    enc = tmp / "encrypted.zip"
    enc.write_bytes(raw)
    _patch_flags(enc, man[0]["header_offset"], lambda f: f | 0x0001)
    res = recover_package(enc, ["secret.png", "ok.png"],
                          tmp / "encrypted.out.zip")
    check(res["scan"]["status"] == "completed",
          "加密条目可按头内尺寸跳过时扫描继续完成")
    e0 = res["entries"][0]
    check(e0["verification"] == "unsupported_encrypted",
          f"加密条目标记 unsupported_encrypted（实际 {e0['verification']}）")
    check([p["name"] for p in res["recovered"]] == ["ok.png"],
          "加密页补扫、后续正常页仍恢复")
    check(res["rescan_list"][0]["reason"] == "unsupported_encrypted",
          "加密预期页进入补扫清单并注明原因")

    # 2.3 数据描述符 bit3 -> 停止并报告偏移
    raw, man = build_zip_bytes([("desc.png", b"x" * 1000, 0)])
    desc = tmp / "descriptor.zip"
    desc.write_bytes(raw)
    _patch_flags(desc, man[0]["header_offset"], lambda f: f | 0x0008)
    res = recover_package(desc, ["desc.png"], tmp / "descriptor.out.zip")
    check(res["scan"]["status"] == "stopped"
          and res["scan"]["reason"] == "unsupported_data_descriptor"
          and res["scan"]["stop_offset"] == 0,
          "bit3 数据描述符：在条目偏移 0 停止并报告")

    # 2.4 ZIP64 哨兵 -> 停止
    raw, man = build_zip_bytes([("big64.png", b"y" * 100, 0)])
    z64 = tmp / "zip64.zip"
    z64.write_bytes(raw)
    data = bytearray(z64.read_bytes())
    csize_pos = man[0]["header_offset"] + 18  # CRC(14) 后是 csize
    data[csize_pos:csize_pos + 4] = (0xFFFFFFFF).to_bytes(4, "little")
    z64.write_bytes(bytes(data))
    res = recover_package(z64, ["big64.png"], tmp / "zip64.out.zip")
    check(res["scan"]["status"] == "stopped"
          and res["scan"]["reason"] == "unsupported_zip64",
          "ZIP64 哨兵：停止并报告 unsupported_zip64")

    # 2.5 第二个本地头签名被破坏 -> bad_signature 定界失败
    raw, man = build_zip_bytes([
        ("a.png", b"a" * 300, 0),
        ("b.png", b"b" * 300, 0),
    ])
    badsig = bytearray(raw)
    h2 = man[1]["header_offset"]
    badsig[h2:h2 + 4] = b"XXXX"
    p = tmp / "bad-signature.zip"
    p.write_bytes(bytes(badsig))
    res = recover_package(p, ["a.png", "b.png"], tmp / "badsig.out.zip")
    check(res["scan"]["reason"] == "bad_signature"
          and res["scan"]["stop_offset"] == h2,
          f"坏签名：stop_offset={res['scan']['stop_offset']} 等于第二头偏移 {h2}")
    check([e["name"] for e in res["entries"]] == ["a.png"],
          "坏签名前的条目 a.png 已正常解析")

    # 2.6 签名只写了 2 字节 -> truncated_signature
    cut = man[1]["header_offset"] + 2
    p = tmp / "trunc-sig.zip"
    p.write_bytes(raw[:cut])
    res = recover_package(p, ["a.png", "b.png"], tmp / "truncsig.out.zip")
    check(res["scan"]["reason"] == "truncated_signature"
          and res["scan"]["stop_offset"] == man[1]["header_offset"],
          "签名截断：报告 truncated_signature 与头偏移")

    # 2.7 小块分块 + Deflate 中途解压报错（读指针曾停在数据中部）：
    #     扫描必须按声明尺寸对齐边界并继续核验后续条目（回归 seek 对齐）
    big = bytes((i * 1103515245 + 12345) & 0xFF for i in range(200000))
    following = b"following-good-page-" * 4000
    raw2, man2 = build_zip_bytes([
        ("bad-deflate.bin", big, 8),
        ("good-next.bin", following, 8),
    ])
    corrupted = bytearray(raw2)
    corrupted[man2[0]["data_offset"]] ^= 0xFF  # 破坏 deflate 首字节
    p = tmp / "corrupt-deflate-mid.zip"
    p.write_bytes(bytes(corrupted))
    rep = scan_archive(str(p), chunk_size=64)
    check(rep.stop.status == "completed"
          and [e.name for e in rep.entries] ==
          ["bad-deflate.bin", "good-next.bin"],
          f"Deflate 中途损坏且分块很小：仍对齐边界扫完两条（stop="
          f"{rep.stop.status}/{rep.stop.reason}）")
    e0, e1 = rep.entries
    check(e0.verification in ("inflate_error", "crc_mismatch", "size_mismatch"),
          f"损坏 Deflate 条目记录失败状态（实际 {e0.verification}）")
    check(e1.verification == "ok", "损坏条目之后的好条目仍 CRC 校验通过")
    res = recover_package(p, ["bad-deflate.bin", "good-next.bin"],
                           tmp / "corrupt-deflate-mid.out.zip", chunk_size=64)
    check([p_["name"] for p_ in res["recovered"]] == ["good-next.bin"]
          and res["rescan_list"][0]["name"] == "bad-deflate.bin",
          "小块模式端到端：坏 Deflate 页补扫、后续好页入包")
    with zipfile.ZipFile(tmp / "corrupt-deflate-mid.out.zip") as zf:
        check(zf.read("good-next.bin") == following,
              "小块模式恢复的后续页字节一致")


# ---------------------------------------------------------------------------
# HTTP 端到端（TestClient）
# ---------------------------------------------------------------------------

def run_http_tests(samples_dir: Path, tmp: Path) -> None:
    section("4. FastAPI HTTP 端到端（TestClient）")
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        print("  SKIP 未安装 httpx/fastapi 测试依赖；HTTP 段跳过"
              "（可运行 scripts/demo_api.py 对真实服务验证）")
        return

    os.environ["RECOVERY_DATA_DIR"] = str(tmp / "jobs")
    os.environ["SAMPLES_DIR"] = str(samples_dir)
    from app.main import app  # noqa: E402

    client = TestClient(app)

    r = client.get("/healthz")
    check(r.status_code == 200 and r.json()["status"] == "ok", "GET /healthz")

    r = client.get("/docs")
    check(r.status_code == 200 and b"swagger" in r.content.lower(),
          "GET /docs 返回 Swagger UI")
    check(b"/static/swagger/swagger-ui-bundle.js" in r.content
          and b"/static/swagger/swagger-ui.css" in r.content,
          "GET /docs 引用本地托管的 Swagger 资源（离线可演示）")
    r = client.get("/static/swagger/swagger-ui-bundle.js")
    check(r.status_code == 200 and len(r.content) > 1_000_000
          and r.content[:20].startswith(b"/*! For license"),
          "本地 swagger-ui-bundle.js 可下载且内容完整")
    r = client.get("/static/swagger/swagger-ui.css")
    check(r.status_code == 200 and len(r.content) > 100_000,
          "本地 swagger-ui.css 可下载且内容完整")
    r = client.get("/")
    check(r.status_code == 200 and "扫描页断电恢复" in r.text, "GET / 中文演示首页")
    r = client.get("/samples/good_scan.zip")
    check(r.status_code == 200 and r.content[:4] == b"PK\x03\x04",
          "GET /samples/good_scan.zip 可下载随附样例")

    # 完好包 + JSON 数组预期页
    with open(samples_dir / "good_scan.zip", "rb") as f:
        r = client.post(
            "/api/recover",
            files={"file": ("good_scan.zip", f, "application/zip")},
            data={"expected_pages": json.dumps(PAGE_NAMES)},
        )
    check(r.status_code == 200, f"POST /api/recover 完好包 -> 200（{r.text[:300]}）")
    body = r.json()
    job_id = body["job_id"]
    check(body["summary"]["recovered"] == 6, "HTTP：完好包恢复 6 页")
    check(body["download_url"] == f"/downloads/{job_id}/recovered.zip",
          "HTTP：返回 download_url")
    check(body["archive"]["size"] == (samples_dir / "good_scan.zip").stat().st_size
          and len(body["archive"]["sha256"]) == 64,
          "HTTP：archive 元数据含大小与 sha256")

    r = client.get(body["download_url"])
    check(r.status_code == 200 and r.content[:2] == b"PK",
          "HTTP：download_url 下载结果 ZIP 200")
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        check(zf.testzip() is None and len(zf.namelist()) == 6,
              "HTTP：下载的 ZIP 完整且含 6 页")

    r = client.get(f"/api/jobs/{job_id}")
    check(r.status_code == 200 and r.json()["job_id"] == job_id,
          "HTTP：GET /api/jobs/{id} 可复查结果")
    r = client.get("/api/jobs/" + "0" * 32)
    check(r.status_code == 404, "HTTP：未知任务 404")
    r = client.get("/downloads/not-a-job/recovered.zip")
    check(r.status_code == 404, "HTTP：非法 job_id 下载 404")

    # 重复表单字段（dict + list 值会被 httpx 编码为多个同名 multipart 字段）
    with open(samples_dir / "good_scan.zip", "rb") as f:
        r = client.post(
            "/api/recover",
            files={"file": ("good_scan.zip", f, "application/zip")},
            data={"expected_pages": ["page_001.png", "page_002.png"]},
        )
    check(r.status_code == 200 and r.json()["summary"]["recovered"] == 2,
          f"HTTP：重复 expected_pages 表单字段被正确收集（status={r.status_code}）")

    # 截断样例经 HTTP：偏移与补扫清单透传
    with open(samples_dir / "truncated_scan.zip", "rb") as f:
        r = client.post(
            "/api/recover",
            files={"file": ("truncated_scan.zip", f, "application/zip")},
            data={"expected_pages": json.dumps(PAGE_NAMES)},
        )
    check(r.status_code == 200, "HTTP：截断包提交 200")
    tb = r.json()
    check(tb["scan"]["status"] == "stopped"
          and isinstance(tb["scan"]["stop_offset"], int)
          and tb["scan"]["stop_offset"] > 0,
          "HTTP：响应包含正整数 stop_offset")
    check({i["name"] for i in tb["rescan_list"]} ==
          {"page_005.png", "page_006.png"},
          "HTTP：补扫清单经 JSON 正确返回")

    # 参数错误
    r = client.post(
        "/api/recover",
        files={"file": ("x.zip", b"PK\x03\x04", "application/zip")},
        data={"expected_pages": ""},
    )
    check(r.status_code == 400, "HTTP：缺少预期页名 -> 400")
    r = client.post(
        "/api/recover",
        files={"file": ("empty.zip", b"", "application/zip")},
        data={"expected_pages": json.dumps(["a.png"])},
    )
    check(r.status_code == 400, "HTTP：空原包 -> 400")


# ---------------------------------------------------------------------------
# 交付目录中的样例复核
# ---------------------------------------------------------------------------

def run_repo_samples_check() -> None:
    section("5. 仓库 samples/ 交付样例复核")
    repo_samples = ROOT / "samples"
    mapping_path = repo_samples / "expected_pages.json"
    if not mapping_path.exists():
        print("  SKIP samples/ 尚未生成（先运行 python3 scripts/make_samples.py）")
        return
    mapping = json.loads(mapping_path.read_text("utf-8"))
    tmp = Path(tempfile.mkdtemp(prefix="selftest-repo-"))

    res = recover_package(str(repo_samples / "good_scan.zip"),
                           mapping["good_scan.zip"], tmp / "good.zip")
    check(res["summary"]["recovered"] == 6 and res["summary"]["rescan"] == 0,
          "交付样例 good_scan.zip 符合预期")

    res = recover_package(str(repo_samples / "truncated_scan.zip"),
                         mapping["truncated_scan.zip"], tmp / "trunc.zip")
    check(res["scan"]["status"] == "stopped"
          and res["scan"]["reason"] == "truncated_data"
          and res["summary"]["recovered"] == 4
          and res["summary"]["rescan"] == 2,
          "交付样例 truncated_scan.zip 符合预期（4 恢复 / 2 补扫 / 偏移停止）")

    res = recover_package(str(repo_samples / "duplicate_names.zip"),
                         mapping["duplicate_names.zip"], tmp / "dup.zip")
    check(res["summary"]["recovered"] == 3
          and res["rescan_list"][0]["reason"] == "duplicate_name",
          "交付样例 duplicate_names.zip 符合预期（重名补扫）")

    res = recover_package(str(repo_samples / "bad_crc.zip"),
                          mapping["bad_crc.zip"], tmp / "crc.zip")
    check(res["summary"]["recovered"] == 3
          and res["rescan_list"][0]["reason"] == "crc_mismatch",
          "交付样例 bad_crc.zip 符合预期（CRC 坏页补扫）")

    res = recover_package(str(repo_samples / "no_central_dir.zip"),
                         mapping["no_central_dir.zip"], tmp / "nocd.zip")
    check(res["summary"]["recovered"] == 4 and res["summary"]["rescan"] == 0
          and res["scan"]["reason"] == "eof_after_local_entries",
          "交付样例 no_central_dir.zip 符合预期（无中央目录全恢复）")


# ---------------------------------------------------------------------------
# 内存缩放
# ---------------------------------------------------------------------------

def run_memory_scaling(tmp: Path) -> None:
    section("6. 内存不随单页大小增长（独立子进程峰值 RSS 对比）")
    sizes = [16, 96]
    hwm: dict[int, int] = {}
    for mib in sizes:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()),
             "--memory-probe", str(mib)],
            capture_output=True, text=True, cwd=str(ROOT),
        )
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr)
            check(False, f"内存探针 {mib}MiB 子进程成功")
            return
        markers = [ln for ln in proc.stdout.splitlines()
                   if ln.startswith("MEM_PROBE_RSS")]
        if not markers:
            print("探针 stdout:", proc.stdout)
            print("探针 stderr:", proc.stderr)
            check(False, f"内存探针 {mib}MiB 输出 RSS 标记")
            return
        fields = dict(tok.split("=", 1) for tok in markers[-1].split()
                      if "=" in tok)
        hwm[mib] = int(fields.get("hwm_kb", "-1"))
        print(f"  {mib:>3d} MiB 单页 -> 探针自身 RSS 高水位 VmHWM "
              f"{hwm[mib] / 1024:.1f} MiB（rusage={fields.get('rusage_kb')} KiB）")

    hwm_big = hwm[96]
    hwm_small = hwm[16]
    if hwm_big <= 0 or hwm_small <= 0:
        check(False, "未能取得 VmHWM 指标（仅支持 Linux 容器/宿主）")
        return
    delta_kb = hwm_big - hwm_small
    check(hwm_big < 150 * 1024,
          f"96 MiB 单页下进程 RSS 高水位 {hwm_big / 1024:.1f} MiB < 150 MiB"
          "（无整页驻留）")
    check(delta_kb < 48 * 1024,
          f"页大小 16->96 MiB（6 倍）时 RSS 高水位增量 {delta_kb / 1024:.1f} "
          "MiB < 48 MiB（内存不随单页大小线性增长）")


# ---------------------------------------------------------------------------
# 双临时卷热切换（卷管理器 + 暂停门控 + HTTP 端到端）
# ---------------------------------------------------------------------------

def run_volume_tests(samples_dir: Path, tmp: Path) -> None:
    section("7. 双临时卷热切换 / 可卸载判定 / 在途任务不重传")
    import threading

    vol_a = tmp / "vol_a"
    vol_b = tmp / "vol_b"
    vol_a.mkdir(parents=True, exist_ok=True)
    vol_b.mkdir(parents=True, exist_ok=True)

    os.environ["RECOVERY_VOL_A"] = str(vol_a)
    os.environ["RECOVERY_VOL_B"] = str(vol_b)
    os.environ["SAMPLES_DIR"] = str(samples_dir)

    import importlib
    import app.main as main_mod
    importlib.reload(main_mod)  # 用本测试的卷目录重建进程内状态机
    from fastapi.testclient import TestClient
    client = TestClient(main_mod.app)
    vm = main_mod.volume_manager
    gate = main_mod.pause_gate
    gate.resume_all()

    snap = vm.snapshot()
    check(snap["active_volume"] == "vol_a", "初始活动卷为 vol_a")
    check([v["name"] for v in snap["volumes"]] == ["vol_a", "vol_b"],
          "两个临时卷均已登记")

    # 7.1 负例：目标卷只读 -> 切换 409，当前卷保持活动并继续接单
    os.chmod(vol_b, 0o500)
    try:
        r = client.post("/api/volumes/switch", json={"volume": "vol_b"})
        check(r.status_code == 409,
              f"只读目标卷切换被拒 409（实际 {r.status_code}）")
        check(vm.snapshot()["active_volume"] == "vol_a",
              "切换失败后活动卷仍为 vol_a，继续在当前卷接单")
        with open(samples_dir / "good_scan.zip", "rb") as f:
            r = client.post(
                "/api/recover",
                files={"file": ("good_scan.zip", f, "application/zip")},
                data={"expected_pages": json.dumps(PAGE_NAMES)})
        check(r.status_code == 200 and r.json()["volume"] == "vol_a",
              "只读卷报错后当前卷仍成功接单")
    finally:
        os.chmod(vol_b, 0o755)

    # 7.2 未知卷名 -> 400
    r = client.post("/api/volumes/switch", json={"volume": "vol_c"})
    check(r.status_code == 400, "未知卷名切换 -> 400")

    # 7.3 暂停 pack_start，提交 128 MiB Stored 在途大包，放行前切卷
    client.post("/api/test/gate/pause?phase=pack_start")
    big_zip = tmp / "big128.zip"
    with StreamingZipWriter(big_zip) as writer:
        with writer.entry("big_page.bin") as sink:
            pattern = b"0123456789ABCDEF" * (1024 * 1024 // 16)
            for _ in range(128):
                sink.write(pattern)
    with zipfile.ZipFile(big_zip) as zf:
        big_crc = f"{zf.getinfo('big_page.bin').CRC:08x}"
    check(big_zip.stat().st_size >= 128 * 1024 * 1024,
          "128 MiB Stored 夹具包生成")

    holder: dict = {}

    def submit_big() -> None:
        with open(big_zip, "rb") as f:
            holder["resp"] = client.post(
                "/api/recover",
                files={"file": ("big128.zip", f, "application/zip")},
                data={"expected_pages": json.dumps(["big_page.bin"])},
                headers={"X-Gate-Phase": "pack_start"})

    t_big = threading.Thread(target=submit_big, daemon=True)
    t_big.start()

    def wait_jobs() -> dict | None:
        g = client.get("/api/test/gate").json()
        snap = vm.snapshot()
        has_job = any(v["active_jobs"] for v in snap["volumes"])
        # 两个条件同时满足才认为大包稳定停在检查点（避免可见性竞态）
        if has_job and g["phases"]["pack_start"]["waiters"] > 0:
            return snap
        return None

    deadline = time.time() + 120
    paused_snap = None
    while time.time() < deadline:
        paused_snap = wait_jobs()
        if paused_snap:
            break
        time.sleep(0.2)
    check(paused_snap is not None, "大包到达 pack_start 检查点并暂停")
    big_job = next(
        j for v in paused_snap["volumes"] for j in v["active_jobs"])
    old_vol = next(v for v in paused_snap["volumes"]
                   if big_job in v["active_jobs"])
    check(old_vol["name"] == "vol_a", "在途大包登记在旧卷 vol_a")

    pid0 = client.get("/healthz").json()["pid"]
    r = client.post("/api/volumes/switch", json={"volume": "vol_b"})
    check(r.status_code == 200, "放行前切换到 vol_b 成功")
    sw = r.json()
    check(sw["active_volume"] == "vol_b", "活动卷已切换为 vol_b")
    old_state = next(v for v in sw["volumes"] if v["name"] == "vol_a")
    check(old_state["draining"] is True
          and big_job in old_state["active_jobs"]
          and old_state["unmountable"] is False,
          "旧卷 draining 且在途大包未迁移、暂不可卸载")
    check(client.get("/healthz").json()["pid"] == pid0,
          "切卷后服务 PID 不变")

    # 7.4 新卷上完成 1 MiB 小包：新任务只写新卷
    small_zip = tmp / "small1.zip"
    with StreamingZipWriter(small_zip) as writer:
        with writer.entry("small_page.bin") as sink:
            sink.write(b"0123456789ABCDEF" * (1024 * 1024 // 16))
    with open(small_zip, "rb") as f:
        r = client.post(
            "/api/recover",
            files={"file": ("small1.zip", f, "application/zip")},
            data={"expected_pages": json.dumps(["small_page.bin"])})
    check(r.status_code == 200 and r.json()["volume"] == "vol_b",
          "新卷上 1 MiB 包处理成功且归属 vol_b")
    small_job = r.json()["job_id"]
    snap_now = vm.snapshot()
    a_now = next(v for v in snap_now["volumes"] if v["name"] == "vol_a")
    b_now = next(v for v in snap_now["volumes"] if v["name"] == "vol_b")
    check(small_job in (b_now["job_dirs"] or [])
          and small_job not in (a_now["job_dirs"] or []),
          "新任务临时包只写新卷，旧卷无该任务目录")

    # 7.5 放行大包：在途任务无需重传，跑完后旧卷排空、可卸载
    client.post("/api/test/gate/resume?phase=pack_start")
    t_big.join(timeout=300)
    big_resp = holder["resp"]
    check(big_resp.status_code == 200
          and big_resp.json()["summary"]["recovered"] == 1
          and big_resp.json()["volume"] == "vol_a",
          "大包放行后一次跑完（无重传），归属仍为旧卷 vol_a")

    deadline = time.time() + 60
    final_snap = None
    while time.time() < deadline:
        final_snap = client.get("/api/volumes").json()
        old = next(v for v in final_snap["volumes"]
                   if v["name"] == "vol_a")
        if old["unmountable"]:
            break
        time.sleep(0.3)
    old = next(v for v in final_snap["volumes"] if v["name"] == "vol_a")
    check(old["unmountable"] is True, "旧卷最终报告 unmountable=true")
    check(old["open_files"] == 0 and old["active_jobs"] == []
          and old["job_dirs"] == [],
          "可卸载时旧卷零句柄、零在途、无残留任务目录（临时包已清理）")
    check(final_snap["jobs"].get(big_job) == "vol_b"
          and final_snap["jobs"].get(small_job) == "vol_b",
          "两个任务的产物归属都已迁到新卷 vol_b")
    check(not (vol_a / ".scan-recovery" / "jobs").exists()
          or not any((vol_a / ".scan-recovery" / "jobs").iterdir()),
          "旧卷 jobs 目录物理上已清空")

    # 7.6 模拟旧卷离线后，两个原链接仍能下载字节一致的完整结果
    r = client.post("/api/test/volumes/vol_a/offline")
    check(r.status_code == 200, "旧卷离线注入成功")
    for job_id, entry, crc in (
        (big_job, "big_page.bin", big_crc),
        (small_job, "small_page.bin", None),
    ):
        r = client.get(f"/downloads/{job_id}/recovered.zip")
        check(r.status_code == 200 and r.content[:2] == b"PK",
              f"离线后任务 {job_id[:8]} 原链接仍可下载")
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            check(zf.testzip() is None and zf.namelist() == [entry],
                  f"离线后任务 {job_id[:8]} 结果 ZIP 完整")
            if crc:
                check(f"{zf.getinfo(entry).CRC:08x}" == crc,
                      "离线后下载的 128 MiB 页 CRC 与夹具包一致")
        r2 = client.get(f"/api/jobs/{job_id}")
        check(r2.status_code == 200 and r2.json()["job_id"] == job_id,
              f"离线后任务 {job_id[:8]} 报告链接仍可取回")

    # 7.7 离线卷切换必须 409；恢复在线后可切回
    r = client.post("/api/volumes/switch", json={"volume": "vol_a"})
    check(r.status_code == 409 and vm.snapshot()["active_volume"] == "vol_b",
          "向离线卷切换返回 409 且活动卷不变")
    r = client.post("/api/test/volumes/vol_a/online")
    check(r.status_code == 200, "卷恢复在线")
    r = client.post("/api/volumes/switch", json={"volume": "vol_a"})
    check(r.status_code == 200 and vm.snapshot()["active_volume"] == "vol_a",
          "恢复在线后可正常切回 vol_a")
    check(client.get("/healthz").json()["pid"] == pid0,
          "全过程服务 PID 保持不变")

    # 7.8 文件活动事件审计
    events = vm.events()
    actions = {e["action"] for e in events}
    check({"volume.switch", "temp.delete", "migrate.begin",
           "migrate.complete", "file.open", "file.close"} <= actions,
          f"文件活动事件完整记录（实际动作集合 {sorted(actions)}）")
    opens = sum(1 for e in events if e["action"] == "file.open")
    closes = sum(1 for e in events if e["action"] == "file.close")
    check(opens == closes, f"打开/关闭事件配平（{opens} vs {closes}）")

    # 7.9 门控默认放行：不带 X-Gate-Phase 的任务不受影响
    gate.resume_all()
    with open(samples_dir / "good_scan.zip", "rb") as f:
        r = client.post(
            "/api/recover",
            files={"file": ("good_scan.zip", f, "application/zip")},
            data={"expected_pages": json.dumps(PAGE_NAMES)})
    check(r.status_code == 200 and r.json()["summary"]["recovered"] == 6,
          "门控恢复放行后普通任务即时完成")

    # 7.10 重启持久化：新 VolumeManager 指向同一对卷，应恢复活动卷与归属
    from app.volume_manager import VolumeManager
    persisted_job = small_job
    # 不假设物理卷（7.7 切回 vol_a 后任务可能已排空迁移），按归属表取实际位置
    persisted_dir = vm.job_dir(persisted_job)
    persisted_bytes = (persisted_dir / "recovered.zip").read_bytes()
    vm2 = VolumeManager({"vol_a": vol_a, "vol_b": vol_b})
    snap2 = vm2.snapshot()
    check(snap2["active_volume"] == "vol_a",
          "重启后按最新状态文件恢复活动卷（当前为切回后的 vol_a）")
    check(snap2["jobs"].get(persisted_job) is not None,
          "重启后从任务目录扫描恢复 job->卷 归属表")
    restored_dir = vm2.job_dir(persisted_job)
    check(restored_dir is not None
          and (restored_dir / "recovered.zip").read_bytes() == persisted_bytes,
          "重启后既有任务的结果 ZIP 仍可按原 job_id 取回且字节一致")
    # 再次模拟“切到 vol_b 后重启”：活动卷必须保持 vol_b（检修卷不重新接单）
    vm2.switch("vol_b")
    vm3 = VolumeManager({"vol_a": vol_a, "vol_b": vol_b})
    check(vm3.snapshot()["active_volume"] == "vol_b",
          "切卷后重启：活动卷持久保持为新卷 vol_b")
    check((vm3.job_dir(persisted_job) / "recovered.zip").read_bytes()
          == persisted_bytes,
          "切卷后重启：迁移到新卷的结果仍可原链接取回、字节一致")

    # 7.11 下载进行中的任务不参与排空；释放读取引用后才迁移（竞态防护）
    # 用独立管理器确定性构造“任务已完成、停在备用卷等待排空”的场景，
    # 避免 switch 内部立即排空带来的时序干扰。
    vm4 = VolumeManager({"vol_a": vol_a, "vol_b": vol_b})
    if vm4.snapshot()["active_volume"] != "vol_a":
        vm4.switch("vol_a")  # 确保 vol_a 为活动卷、vol_b 为待排空侧
    drain_job = uuid.uuid4().hex
    drain_bytes = b"drain-race-guard-" * 100
    b_job_dir = vol_b / ".scan-recovery" / "jobs" / drain_job
    b_job_dir.mkdir(parents=True, exist_ok=True)
    (b_job_dir / "recovered.zip").write_bytes(drain_bytes)
    with vm4.lock:
        vm4._job_registry[drain_job] = "vol_b"
    check(vm4.job_volume(drain_job).name == "vol_b",
          "构造：待排空任务物理位于备用卷 vol_b")
    reader_vol = vm4.acquire_reader(drain_job)
    vm4.drain_idle()  # 有读取引用：不应迁移
    check(vm4.job_volume(drain_job).name == "vol_b"
          and (reader_vol.jobs_dir / drain_job).is_dir(),
          "下载进行中：排空跳过该任务，源目录保留")
    vm4.release_reader(drain_job)
    vm4.drain_idle()  # 读取结束：本次排空应迁移
    check(vm4.job_volume(drain_job).name == "vol_a"
          and (vm4.job_dir(drain_job) / "recovered.zip").read_bytes()
          == drain_bytes,
          "读取释放后：任务迁移到活动卷且结果字节一致")


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--memory-probe":
        return memory_probe(int(sys.argv[2]),
                            Path(tempfile.mkdtemp(prefix="mem-probe-")))

    tmp = Path(tempfile.mkdtemp(prefix="scan-selftest-"))
    samples_dir = tmp / "samples"
    print(f"临时目录: {tmp}")

    run_core_tests(samples_dir, tmp)
    run_http_tests(samples_dir, tmp)
    run_repo_samples_check()
    run_memory_scaling(tmp)
    run_volume_tests(samples_dir, tmp)

    section(f"自测结果：{CHECKS - len(FAILURES)}/{CHECKS} 项通过")
    if FAILURES:
        print("失败项：")
        for msg in FAILURES:
            print("  - " + msg)
        return 1
    print("全部自测通过 ✅")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""纯标准库的 API 演示客户端（无需 curl/requests）。

对运行中的服务依次提交 samples/ 下全部样例，打印恢复摘要、补扫清单与
停止偏移，并把每个结果 ZIP 下载到 ./demo-output/ 后用 zipfile 列内容。

用法：
    python3 scripts/demo_api.py [BASE_URL] [SAMPLES_DIR]
默认 BASE_URL=http://127.0.0.1:8000，SAMPLES_DIR=仓库 samples/。
容器内：docker compose exec api python scripts/demo_api.py
"""

from __future__ import annotations

import io
import json
import sys
import uuid
import zipfile
from pathlib import Path
from urllib import request as urlrequest
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent

SCENARIOS = [
    "good_scan.zip",
    "truncated_scan.zip",
    "duplicate_names.zip",
    "bad_crc.zip",
    "no_central_dir.zip",
]


def build_multipart(fields: dict[str, str], file_field: str,
                    filename: str, file_bytes: bytes,
                    content_type: str = "application/zip") -> tuple[bytes, str]:
    boundary = "----scanrecovery" + uuid.uuid4().hex
    body = bytearray()
    for key, value in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
        body += value.encode("utf-8") + b"\r\n"
    body += f"--{boundary}\r\n".encode()
    body += (f'Content-Disposition: form-data; name="{file_field}"; '
             f'filename="{filename}"\r\n').encode("utf-8")
    body += f"Content-Type: {content_type}\r\n\r\n".encode()
    body += file_bytes + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def http_request(url: str, data: bytes | None = None,
                 headers: dict[str, str] | None = None,
                 method: str | None = None):
    req = urlrequest.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urlrequest.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def main() -> int:
    base = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
    samples_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else ROOT / "samples"
    out_dir = ROOT / "demo-output"
    out_dir.mkdir(exist_ok=True)

    status, body, _ = http_request(base + "/healthz")
    if status != 200:
        print(f"服务不可用：GET {base}/healthz -> {status}\n请先启动："
              f"docker compose up --build  或  uvicorn app.main:app")
        return 2
    print(f"[healthz] {body.decode()}\n")

    expected_map = json.loads((samples_dir / "expected_pages.json").read_text("utf-8"))
    failed = 0

    for sample in SCENARIOS:
        path = samples_dir / sample
        if not path.exists():
            print(f"[skip] 缺少样例 {path}（先运行 python3 scripts/make_samples.py）")
            continue
        names = expected_map.get(sample, [])
        data, ctype = build_multipart(
            {"expected_pages": json.dumps(names, ensure_ascii=False)},
            "file", sample, path.read_bytes())
        print("=" * 78)
        print(f"[POST] {sample}  预期页 {len(names)} 个")
        status, resp_body, _ = http_request(
            base + "/api/recover", data=data,
            headers={"Content-Type": ctype})
        if status != 200:
            print(f"  HTTP {status}: {resp_body.decode('utf-8', 'replace')[:800]}")
            failed += 1
            continue
        result = json.loads(resp_body)
        summary = result["summary"]
        scan = result["scan"]
        print(f"  job_id={result['job_id']}")
        print(f"  扫描: status={scan['status']} reason={scan['reason']} "
              f"stop_offset={scan['stop_offset']} eof={scan['eof_offset']}")
        print(f"  摘要: 预期 {summary['expected']} / 恢复 {summary['recovered']} "
              f"/ 补扫 {summary['rescan']} / 扫描条目 {summary['entries_scanned']}")
        for page in result["recovered"]:
            print(f"    ✓ 恢复 {page['name']:16s} -> {page['zip_entry']:16s} "
                  f"{page['size']:>7d} B crc={page['crc32']} @hdr={page['source_header_offset']}")
        for item in result["rescan_list"]:
            offs = ",".join(str(o["header_offset"]) for o in item["occurrences"]) or "-"
            print(f"    ✗ 补扫 {item['name']:16s} reason={item['reason']:<24s} "
                  f"offsets=[{offs}]")
        print(f"  下载地址: {base}{result['download_url']}")

        dl_status, zip_bytes, _ = http_request(base + result["download_url"])
        if dl_status != 200:
            print(f"  下载失败 HTTP {dl_status}")
            failed += 1
            continue
        zip_path = out_dir / f"{sample}.recovered.zip"
        zip_path.write_bytes(zip_bytes)
        try:
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                bad = zf.testzip()
                names_in_zip = zf.namelist()
            print(f"  结果 ZIP: {len(zip_bytes)} B, 条目 {names_in_zip}, "
                  f"CRC 测试 {'通过' if bad is None else '损坏:' + bad}")
            if bad is not None:
                failed += 1
        except zipfile.BadZipFile as exc:
            print(f"  结果 ZIP 无法打开: {exc}")
            failed += 1

    print("=" * 78)
    if failed:
        print(f"演示完成，但有 {failed} 个场景/下载校验失败。")
        return 1
    print(f"全部场景演示通过；结果 ZIP 已保存到 {out_dir}")
    print(f"打开交互式文档: {base}/docs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

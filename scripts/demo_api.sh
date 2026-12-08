#!/usr/bin/env bash
# curl 版端到端演示：对运行中的服务依次提交 samples/ 下全部样例，
# 打印恢复/补扫/停止偏移，并下载、校验结果 ZIP。
#
# 用法：
#   BASE_URL=http://127.0.0.1:8000 bash scripts/demo_api.sh
# （需要 curl 与 python3；无 curl 时可用纯标准库的 scripts/demo_api.py）
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SAMPLES_DIR="${SAMPLES_DIR:-$ROOT/samples}"
OUT="$ROOT/demo-output-sh"
mkdir -p "$OUT"

if ! command -v curl >/dev/null 2>&1; then
  echo "未找到 curl；请改用：python3 scripts/demo_api.py" >&2
  exit 2
fi

curl -fsS "$BASE_URL/healthz" >/dev/null || {
  echo "服务不可用：$BASE_URL/healthz" >&2
  echo "请先启动：docker compose up --build  或  uvicorn app.main:app" >&2
  exit 2
}

SAMPLES=(
  good_scan.zip
  truncated_scan.zip
  duplicate_names.zip
  bad_crc.zip
  no_central_dir.zip
)

for sample in "${SAMPLES[@]}"; do
  path="$SAMPLES_DIR/$sample"
  if [[ ! -f "$path" ]]; then
    echo "[skip] 缺少 $path（先运行 python3 scripts/make_samples.py）"
    continue
  fi

  names="$(python3 - "$SAMPLES_DIR/expected_pages.json" "$sample" <<'PY'
import json, sys
mapping = json.load(open(sys.argv[1], encoding="utf-8"))
print(json.dumps(mapping[sys.argv[2]], ensure_ascii=False))
PY
)"

  echo "=============================================================================="
  echo "[POST] $sample  expected=$names"
  resp_file="$OUT/$sample.response.json"
  curl -sS -X POST "$BASE_URL/api/recover" \
      -F "file=@$path;type=application/zip" \
      -F "expected_pages=$names" -o "$resp_file"

  python3 - "$resp_file" <<'PY'
import json, sys
r = json.load(open(sys.argv[1], encoding="utf-8"))
s = r["scan"]
sm = r["summary"]
print(f"  job_id={r['job_id']}")
print(f"  扫描: {s['status']} {s['reason']} stop_offset={s['stop_offset']} eof={s['eof_offset']}")
print(f"  摘要: 预期 {sm['expected']} / 恢复 {sm['recovered']} / 补扫 {sm['rescan']} / 条目 {sm['entries_scanned']}")
for p in r["recovered"]:
    print(f"    OK  {p['name']:16s} {p['size']:>7d}B crc={p['crc32']} @hdr={p['source_header_offset']}")
for i in r["rescan_list"]:
    offs = ",".join(str(o["header_offset"]) for o in i["occurrences"]) or "-"
    print(f"    RESCAN {i['name']:16s} {i['reason']:<24s} offsets=[{offs}]")
print("  download:", r["download_url"])
PY

  url="$(python3 - "$resp_file" <<'PY'
import json, sys
print(json.load(open(sys.argv[1], encoding="utf-8"))["download_url"])
PY
)"
  out_zip="$OUT/$sample.recovered.zip"
  curl -fsS -o "$out_zip" "$BASE_URL$url"
  python3 - "$out_zip" <<'PY'
import sys, zipfile
p = sys.argv[1]
with zipfile.ZipFile(p) as zf:
    bad = zf.testzip()
    print(f"  结果 ZIP: {p} 条目={zf.namelist()} CRC={'通过' if bad is None else '损坏:' + bad}")
    if bad is not None:
        sys.exit(1)
PY
done

echo "=============================================================================="
echo "全部场景演示通过；响应 JSON 与结果 ZIP 在 $OUT"
echo "打开交互式文档：$BASE_URL/docs"

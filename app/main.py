"""FastAPI 入口：接收断电 ZIP 原包与预期页名，返回恢复 ZIP 与补扫清单。

运行（本地开发）：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
容器中由 docker-compose / Dockerfile 以同样命令启动。
交互式文档：http://localhost:8000/docs
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .gate import DEFAULT_PHASE, GATE_PHASES, PauseGate
from .schemas import (
    GateState,
    RecoverResponse,
    SwitchVolumeRequest,
    VolumeSnapshot,
)
from .volume_manager import (
    VOLUME_NAMES,
    VolumeUnavailableError,
    UnknownVolumeError,
    VolumeManager,
)
from .zip_recovery import DEFAULT_CHUNK_SIZE, recover_package

BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
SAMPLES_DIR = Path(os.environ.get("SAMPLES_DIR", str(BASE_DIR / "samples")))

# ---- 双临时卷配置 -----------------------------------------------------------
# 两个卷都由 docker-compose 挂载（默认 /mnt/vol_a、/mnt/vol_b）；
# RECOVERY_DATA_DIR 仅作为单卷旧配置的回退（映射到 vol_a）。
_default_a = os.environ.get("RECOVERY_VOL_A",
                            os.environ.get("RECOVERY_DATA_DIR",
                                           str(BASE_DIR / "data" / "vol_a")))
_default_b = os.environ.get("RECOVERY_VOL_B",
                            str(BASE_DIR / "data" / "vol_b"))
VOLUME_ROOTS = {
    "vol_a": Path(_default_a),
    "vol_b": Path(_default_b),
}
for _root in VOLUME_ROOTS.values():
    _root.mkdir(parents=True, exist_ok=True)

volume_manager = VolumeManager(VOLUME_ROOTS)
pause_gate = PauseGate()

JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

app = FastAPI(
    title="扫描页断电恢复服务",
    version="1.1.0",
    # 关闭默认 /docs（其 Swagger 资源走 CDN），改为下方本地托管版本
    docs_url=None,
    description=(
        "扫描机断电后，从未写完的 ZIP 中按本地文件头顺序恢复扫描页。\n\n"
        "**能力**\n"
        "- 不依赖中央目录，直接扫描 `PK\\x03\\x04` 本地头并逐条 CRC32/尺寸核验；\n"
        "- 仅支持未加密、Stored/Deflate、头内带 CRC32 与尺寸、非 ZIP64 条目；\n"
        "- 截断/无法定界时停止扫描并报告字节偏移；\n"
        "- 预期页重名时（即使一份完好）一律进入补扫清单；\n"
        "- 仅把唯一匹配且校验通过的预期页流式装入新 ZIP；\n"
        "- 分块流式处理，内存不随单页大小增长。\n\n"
        "**双临时卷热切换（出包临时盘检修）**\n"
        "- `POST /api/volumes/switch` 在两个挂载卷之间热切换，服务 PID 不变、"
        "不中断接单；新任务只写新卷，在途任务留在原卷跑完、无需重传；\n"
        "- 旧卷上在途任务跑完、临时包清理、最终产物迁移到新卷且无打开句柄后，"
        "`GET /api/volumes` 才把该卷标记为 `unmountable=true`；\n"
        "- 目标卷不可写时切换返回 409 且当前卷保持活动，继续接单。\n\n"
        "**演示样例**见 `/samples/`（good_scan.zip、truncated_scan.zip、"
        "duplicate_names.zip、bad_crc.zip、no_central_dir.zip），"
        "预期页名见 `/samples/expected_pages.json`。"
    ),
)

if SAMPLES_DIR.is_dir():
    app.mount(
        "/samples",
        StaticFiles(directory=str(SAMPLES_DIR), html=True),
        name="samples",
    )

# 本地托管 Swagger UI 静态资源，保证 /docs 在无外网环境也能渲染
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html() -> HTMLResponse:
    return get_swagger_ui_html(
        openapi_url=app.openapi_url or "/openapi.json",
        title=f"{app.title} · Swagger UI",
        swagger_js_url="/static/swagger/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger/swagger-ui.css",
    )


LANDING_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>扫描页断电恢复服务</title>
<style>
  :root { color-scheme: light; }
  body { font-family: -apple-system, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
         margin: 0; background: #f4f6fa; color: #1f2937; line-height: 1.7; }
  .wrap { max-width: 960px; margin: 0 auto; padding: 32px 20px 64px; }
  h1 { font-size: 28px; margin: 0 0 8px; }
  .sub { color: #4b5563; margin-bottom: 24px; }
  .card { background: #fff; border: 1px solid #e5e7eb; border-radius: 12px;
          padding: 20px 24px; margin: 18px 0; box-shadow: 0 1px 2px rgba(0,0,0,.04); }
  h2 { font-size: 19px; margin: 0 0 12px; }
  a.btn { display: inline-block; background: #2563eb; color: #fff !important;
          padding: 10px 18px; border-radius: 8px; text-decoration: none;
          font-weight: 600; margin-right: 10px; }
  a.btn.secondary { background: #374151; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { border: 1px solid #e5e7eb; padding: 8px 10px; text-align: left; vertical-align: top; }
  th { background: #f9fafb; }
  code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
  code { background: #eef2ff; padding: 1px 6px; border-radius: 4px; font-size: 13px; }
  pre { background: #0f172a; color: #e2e8f0; padding: 14px 16px; border-radius: 8px;
        overflow-x: auto; font-size: 13px; }
  .tag { display: inline-block; padding: 1px 8px; border-radius: 999px; font-size: 12px;
         font-weight: 600; }
  .ok { background: #dcfce7; color: #166534; }
  .warn { background: #fef9c3; color: #854d0e; }
  .bad { background: #fee2e2; color: #991b1b; }
  ul { margin: 8px 0; padding-left: 22px; }
</style>
</head>
<body>
<div class="wrap">
  <h1>🖨️ 扫描页断电恢复服务</h1>
  <div class="sub">从断电时未写完的 ZIP 中找回扫描页：顺序扫描本地头、CRC32 核验、重名页转补扫、合格页打包下载。</div>

  <p>
    <a class="btn" href="/docs" target="_blank">打开 /docs 交互式演示（Swagger）</a>
    <a class="btn secondary" href="/redoc" target="_blank">/redoc 文档</a>
    <a class="btn secondary" href="/healthz">健康检查</a>
  </p>

  <div class="card">
    <h2>在 /docs 中演示的步骤</h2>
    <ol>
      <li>先从下表下载一个样例包到本机（容器内也可直接用 <code>scripts/demo_api.py</code>）。</li>
      <li>打开 <a href="/docs" target="_blank"><code>/docs</code></a>，找到 <code>POST /api/recover</code>，点 <b>Try it out</b>。</li>
      <li><code>file</code> 选择下载的样例 ZIP；<code>expected_pages</code> 填入该样例的预期页名
          （JSON 数组，例如 <code>["page_001.png","page_002.png"]</code>，也可每行一个）。</li>
      <li>执行后查看响应中的 <code>download_url</code>（结果新 ZIP）与 <code>rescan_list</code>（补扫清单）、
          <code>scan.stop_offset</code>（停止字节偏移）。</li>
      <li>用浏览器打开 <code>download_url</code> 下载恢复包，解压核对页数。</li>
    </ol>
  </div>

  <div class="card">
    <h2>出包临时盘检修：双临时卷热切换（服务不重启，PID 不变）</h2>
    <table>
      <tr><th>操作</th><th>端点</th><th>说明</th></tr>
      <tr>
        <td>查看两卷与可卸载性</td>
        <td><code>GET /api/volumes</code></td>
        <td>返回每卷 active/draining/standby/offline 状态、打开句柄数、在途任务、
            残留任务目录与 <code>unmountable</code>，以及最近文件活动。</td>
      </tr>
      <tr>
        <td>热切换临时卷</td>
        <td><code>POST /api/volumes/switch</code><br>
            <small>body <code>{"volume":"vol_b"}</code></small></td>
        <td>新任务临时包只写新卷；在途任务留旧卷跑完、无需重传。目标卷不可写
            返回 <b>409</b>，当前卷保持活动继续接单。</td>
      </tr>
      <tr>
        <td>手动排空</td>
        <td><code>POST /api/volumes/drain</code></td>
        <td>把旧卷已完成任务的最终产物迁到活动卷并清理临时包；
            旧卷“零在途 + 零句柄 + 无残留目录”后才报 <code>unmountable=true</code>。</td>
      </tr>
      <tr>
        <td>暂停/放行在途任务（演练）</td>
        <td><code>POST /api/test/gate/pause|resume</code></td>
        <td>把任务挂在出包前检查点，配合单 worker 演示“放行前切卷、新卷先完成小包”。</td>
      </tr>
      <tr>
        <td>模拟卸载后不可访问</td>
        <td><code>POST /api/test/volumes/vol_a/offline</code></td>
        <td>仅对已 <code>unmountable</code> 的卷生效；离线后原下载链接仍可从接管卷取回。</td>
      </tr>
    </table>
    <p>全自动验收（生成 128 MiB Stored 在途大包 + 1 MiB 新卷小包，记录两卷文件活动）：
       <code>python3 scripts/volume_failover_demo.py</code></p>
  </div>

  <div class="card">
    <h2>随附样例包（<code>/samples/</code>）</h2>
    <table>
      <tr><th>样例</th><th>情形</th><th>预期结果</th></tr>
      <tr>
        <td><a href="/samples/good_scan.zip">good_scan.zip</a><br>
            <small><a href="/samples/expected_pages.json">expected_pages.json</a></small></td>
        <td>完好包，6 页，Stored/Deflate 混合，含中央目录</td>
        <td><span class="tag ok">6 页全部恢复</span> 补扫清单为空</td>
      </tr>
      <tr>
        <td><a href="/samples/truncated_scan.zip">truncated_scan.zip</a></td>
        <td>写到 page_005 数据中途断电；page_006 未写入，中央目录缺失</td>
        <td><span class="tag ok">page_001–004 恢复</span>
            <span class="tag bad">page_005 截断 / page_006 缺失 → 补扫</span>
            <br>响应含 <code>stop_offset</code> 与 <code>stop_reason=truncated_data</code></td>
      </tr>
      <tr>
        <td><a href="/samples/duplicate_names.zip">duplicate_names.zip</a></td>
        <td><code>page_002.png</code> 重名两份且都 CRC 完好</td>
        <td><span class="tag ok">page_001/003/004 恢复</span>
            <span class="tag warn">page_002 重名 → 必须补扫</span></td>
      </tr>
      <tr>
        <td><a href="/samples/bad_crc.zip">bad_crc.zip</a></td>
        <td>page_003 数据区一个字节损坏（长度边界仍完整）</td>
        <td><span class="tag ok">其余 3 页恢复</span>
            <span class="tag bad">page_003 CRC 不符 → 补扫</span>，扫描继续完成</td>
      </tr>
      <tr>
        <td><a href="/samples/no_central_dir.zip">no_central_dir.zip</a></td>
        <td>4 个本地条目完整，但中央目录/EOCD 被截掉</td>
        <td><span class="tag ok">4 页全部恢复</span>，证明不依赖中央目录</td>
      </tr>
    </table>
  </div>

  <div class="card">
    <h2>命令行示例</h2>
    <pre>curl -sS -X POST http://localhost:8000/api/recover \\
  -F "file=@samples/truncated_scan.zip" \\
  -F 'expected_pages=["page_001.png","page_002.png","page_003.png","page_004.png","page_005.png","page_006.png"]' \\
  | python3 -m json.tool</pre>
    <p>然后下载结果包：</p>
    <pre>curl -sS -OJ http://localhost:8000/downloads/&lt;job_id&gt;/recovered.zip</pre>
    <p>或在宿主机运行全自动演示：<code>bash scripts/demo_api.sh</code>（需 curl）；
       无 curl 时用 <code>python3 scripts/demo_api.py</code>（纯标准库）。</p>
  </div>

  <div class="card">
    <h2>恢复规则速览</h2>
    <ul>
      <li>只接受：未加密、Stored(0)/Deflate(8)、<b>本地头内带 CRC32 与尺寸</b>（bit3=0）、非 ZIP64。</li>
      <li>每个条目按头内声明尺寸定界，分块流式 CRC32 / 增量解压；内存占用与单页大小无关。</li>
      <li>遇到截断或签名无法定界：立即停止扫描，报告 <code>scan.stop_offset</code> 等偏移字段。</li>
      <li>预期页在包内<b>重名</b>（≥2 个同名条目）：即使一份校验完好，也放入补扫清单，不打进结果 ZIP。</li>
      <li>仅“唯一匹配 + CRC/尺寸通过”的预期页进入新 ZIP；缺页、坏页、重名页均进入 <code>rescan_list</code>。</li>
    </ul>
  </div>
</div>
</body>
</html>
"""


def _job_dir(job_id: str) -> Path:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    job_dir = volume_manager.job_dir(job_id)
    if job_dir is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期清理。")
    return job_dir


@app.get("/healthz", summary="健康检查（含服务 PID，便于核验切卷全程不重启）")
def healthz() -> dict:
    return {
        "status": "ok",
        "service": "scan-zip-recovery",
        "version": app.version,
        "pid": os.getpid(),
        "active_volume": volume_manager.snapshot()["active_volume"],
    }


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index() -> HTMLResponse:
    return HTMLResponse(LANDING_HTML)


@app.post(
    "/api/recover",
    response_model=RecoverResponse,
    summary="上传原包与预期页名，执行恢复（任务临时包落在当前活动卷）",
    responses={400: {"description": "上传为空或未提供预期页名"},
               409: {"description": "当前活动卷不可写/离线，拒绝接单"},
               500: {"description": "恢复处理内部错误"}},
)
def recover(
    file: UploadFile = File(..., description="扫描机断电后留下的未写完 ZIP 原包"),
    expected_pages: list[str] = Form(
        default=[],
        description=(
            "预期页名。可重复填写多个字段；也可填一个 JSON 数组字符串 "
            "（如 [\"page_001.png\"]）或换行/逗号分隔的文本。"
        ),
    ),
    x_gate_phase: str | None = Header(
        default=None,
        description="验收夹具用：声明本任务在哪个门控阶段暂停 "
                    "（upload_spooled / pack_start），由 /api/test/gate 控制放行。",
    ),
) -> RecoverResponse:
    # 表单解析（FastAPI 已收集重复字段）；再做一次规范化/校验
    from .zip_recovery import normalize_expected_pages

    expected = normalize_expected_pages(expected_pages)
    if not expected:
        raise HTTPException(
            status_code=400,
            detail="未提供预期页名：请在 expected_pages 中至少给出一个页名"
                   "（JSON 数组、重复表单字段或换行分隔均可）。",
        )

    gate_phase = None
    if x_gate_phase:
        if x_gate_phase not in GATE_PHASES:
            raise HTTPException(
                status_code=400,
                detail=f"未知 X-Gate-Phase {x_gate_phase!r}，"
                       f"可选 {list(GATE_PHASES)}")
        gate_phase = x_gate_phase

    job_id = uuid.uuid4().hex
    try:
        vol, job_dir = volume_manager.register_job(job_id)
    except VolumeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    input_path = job_dir / "input.zip"

    # 分块接收落盘；UploadFile 本身已在框架侧落临时盘，这里再以 1 MiB
    # 分块写到归属卷，边写边算 SHA-256，内存不随原包大小增长。
    sha256 = hashlib.sha256()
    total_size = 0
    try:
        with volume_manager.open_tracked(vol.name, input_path, "wb") as tracked:
            out_f = tracked.fp
            while True:
                chunk = file.file.read(DEFAULT_CHUNK_SIZE)
                if not chunk:
                    break
                out_f.write(chunk)
                sha256.update(chunk)
                total_size += len(chunk)
            out_f.flush()
            os.fsync(out_f.fileno())
    except VolumeUnavailableError as exc:
        # 卷在接收过程中变为不可写/离线：明确 409，调用方可改日重试
        shutil.rmtree(job_dir, ignore_errors=True)
        volume_manager.complete_job(job_id)
        raise HTTPException(status_code=409,
                            detail=f"临时卷不可写，已拒绝该单：{exc}") from exc
    except Exception as exc:  # 其他上传落盘失败
        shutil.rmtree(job_dir, ignore_errors=True)
        volume_manager.complete_job(job_id)
        raise HTTPException(status_code=400,
                            detail=f"原包接收失败：{exc}") from exc
    finally:
        file.file.close()

    if total_size == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        volume_manager.complete_job(job_id)
        raise HTTPException(status_code=400, detail="上传的原包为空（0 字节）。")

    # 检查点 1：原包已完整落盘（输入临时包已生成），恢复尚未开始
    if gate_phase == "upload_spooled":
        pause_gate.wait_if_paused("upload_spooled")

    output_zip = job_dir / "recovered.zip"
    try:
        result = recover_package(
            str(input_path), expected, str(output_zip),
            chunk_size=DEFAULT_CHUNK_SIZE,
            gate_callback=(pause_gate.wait_if_paused
                           if gate_phase == "pack_start" else None),
        )
    except Exception as exc:
        # 保留现场以便排查；返回 500 并带任务 id
        try:
            (job_dir / "error.txt").write_text(
                f"{type(exc).__name__}: {exc}\n", encoding="utf-8")
        except OSError:
            pass
        volume_manager.complete_job(job_id)
        raise HTTPException(
            status_code=500,
            detail=f"恢复处理失败（job_id={job_id}）：{type(exc).__name__}: {exc}",
        ) from exc

    # 输入临时包使命结束：立即清理（可卸载判定要求临时包全部清理）
    volume_manager.cleanup_temp_input(vol.name, job_id)

    result["job_id"] = job_id
    result["archive"] = {
        "filename": file.filename or "upload.zip",
        "size": total_size,
        "sha256": sha256.hexdigest(),
    }
    result["volume"] = vol.name
    result["download_url"] = f"/downloads/{job_id}/recovered.zip"
    for page in result["recovered"]:
        page["download_url"] = result["download_url"]

    (job_dir / "result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # 任务结束：移出在途集合；若归属卷已在排空，触发产物迁移
    volume_manager.complete_job(job_id)
    return RecoverResponse(**result)


@app.get("/api/jobs/{job_id}", response_model=RecoverResponse,
         summary="查询某次恢复任务的完整结果")
def get_job(job_id: str) -> RecoverResponse:
    vol = volume_manager.job_volume(job_id)
    if vol is not None and vol.offline:
        raise HTTPException(status_code=409,
                            detail="结果所在临时卷不可访问，请联系值班员。")
    result_path = _job_dir(job_id) / "result.json"
    if not result_path.is_file():
        raise HTTPException(status_code=404, detail="任务结果不存在或已过期清理。")
    data = json.loads(result_path.read_text(encoding="utf-8"))
    return RecoverResponse(**data)


@app.get("/downloads/{job_id}/recovered.zip",
         summary="下载恢复出的合格页新 ZIP（句柄计入卷活动，下载结束即释放）")
def download_recovered_zip(job_id: str) -> StreamingResponse:
    job_dir = _job_dir(job_id)
    zip_path = job_dir / "recovered.zip"
    if not zip_path.is_file():
        raise HTTPException(status_code=404, detail="结果 ZIP 不存在。")
    try:
        vol = volume_manager.acquire_reader(job_id)
    except VolumeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    tracked = volume_manager.open_tracked(vol.name, zip_path, "rb")
    file_size = zip_path.stat().st_size

    def _iter_chunks():
        try:
            while True:
                chunk = tracked.fp.read(DEFAULT_CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            tracked.close()              # 句柄第一时间归还卷计数
            volume_manager.release_reader(job_id)

    return StreamingResponse(
        _iter_chunks(),
        media_type="application/zip",
        headers={
            "Content-Length": str(file_size),
            "Content-Disposition":
                'attachment; filename="recovered_pages.zip"',
            "X-Job-Id": job_id,
            "X-Volume": vol.name,
        },
    )


@app.get("/api/jobs/{job_id}/result.json", include_in_schema=False,
         summary="下载任务结果 JSON")
def download_result_json(job_id: str) -> StreamingResponse:
    result_path = _job_dir(job_id) / "result.json"
    if not result_path.is_file():
        raise HTTPException(status_code=404, detail="任务结果不存在。")
    try:
        vol = volume_manager.acquire_reader(job_id)
    except VolumeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    tracked = volume_manager.open_tracked(vol.name, result_path, "rb")
    file_size = result_path.stat().st_size

    def _iter_chunks():
        try:
            yield tracked.fp.read()
        finally:
            tracked.close()
            volume_manager.release_reader(job_id)

    return StreamingResponse(
        _iter_chunks(),
        media_type="application/json",
        headers={
            "Content-Length": str(file_size),
            "Content-Disposition":
                f'attachment; filename="recovery-result-{job_id[:8]}.json"',
        },
    )


# ============================================================================
# 双临时卷热切换与可卸载判定
# ============================================================================

@app.get("/api/volumes", response_model=VolumeSnapshot,
         summary="查看两个临时卷状态及哪一卷可卸载")
def list_volumes() -> VolumeSnapshot:
    # 顺手触发一次排空重试（若之前迁移失败、现在条件已恢复）
    volume_manager.drain_idle()
    return VolumeSnapshot(**volume_manager.snapshot())


@app.post("/api/volumes/switch", response_model=VolumeSnapshot,
          summary="把新任务临时包切换到目标卷（服务不重启，在途任务不重传）",
          responses={400: {"description": "未知卷名"},
                     409: {"description": "目标卷不可写/离线，或已是当前卷；"
                                          "当前卷保持活动并继续接单"}})
def switch_volume(req: SwitchVolumeRequest) -> VolumeSnapshot:
    try:
        snapshot = volume_manager.switch(req.volume)
    except UnknownVolumeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except VolumeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VolumeSnapshot(**snapshot)


@app.post("/api/volumes/drain",
          summary="手动触发旧卷排空（迁移已完成任务的最终产物并清理临时包）")
def drain_volumes() -> dict:
    return volume_manager.drain_idle()


# ============================================================================
# 验收/演练辅助端点（单机内网演示用；生产可由网关限制访问）
# ============================================================================

@app.get("/api/test/gate", response_model=GateState,
         summary="查看在途任务暂停门控状态")
def gate_status() -> GateState:
    return GateState(phases=pause_gate.status(),
                     note="检查点：" + " / ".join(GATE_PHASES))


@app.post("/api/test/gate/pause", response_model=GateState,
          summary="暂停指定检查点（在途任务到达后阻塞，保持文件句柄打开）")
def gate_pause(phase: str = DEFAULT_PHASE) -> GateState:
    if phase not in GATE_PHASES:
        raise HTTPException(status_code=400,
                            detail=f"未知阶段 {phase!r}，可选 {list(GATE_PHASES)}")
    pause_gate.pause(phase)
    return GateState(phases=pause_gate.status())


@app.post("/api/test/gate/resume", response_model=GateState,
          summary="放行指定检查点（在途任务继续处理直至完成）")
def gate_resume(phase: str = DEFAULT_PHASE) -> GateState:
    if phase not in GATE_PHASES:
        raise HTTPException(status_code=400,
                            detail=f"未知阶段 {phase!r}，可选 {list(GATE_PHASES)}")
    pause_gate.resume(phase)
    return GateState(phases=pause_gate.status())


@app.post("/api/test/volumes/{volume_name}/offline",
          response_model=VolumeSnapshot,
          summary="模拟卷卸载后不可访问（仅允许对已可卸载的卷操作）",
          responses={409: {"description": "卷仍有在途任务/打开句柄/残留目录"}})
def mark_volume_offline(volume_name: str) -> VolumeSnapshot:
    if volume_name not in VOLUME_NAMES:
        raise HTTPException(status_code=400,
                            detail=f"未知卷名 {volume_name!r}")
    try:
        volume_manager.set_offline(volume_name, True)
    except VolumeUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:  # VolumeError 等
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return VolumeSnapshot(**volume_manager.snapshot())


@app.post("/api/test/volumes/{volume_name}/online",
          response_model=VolumeSnapshot,
          summary="恢复模拟离线的卷访问")
def mark_volume_online(volume_name: str) -> VolumeSnapshot:
    if volume_name not in VOLUME_NAMES:
        raise HTTPException(status_code=400,
                            detail=f"未知卷名 {volume_name!r}")
    volume_manager.set_offline(volume_name, False)
    return VolumeSnapshot(**volume_manager.snapshot())

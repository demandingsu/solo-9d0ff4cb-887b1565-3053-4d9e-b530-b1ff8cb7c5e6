# 扫描页断电恢复服务（Scan ZIP Recovery）

扫描机断电后，值班员需要从没写完的 ZIP 里找回扫描页。本项目提供一个
FastAPI 服务：接收**原包 ZIP** 与**预期页名**，在**没有中央目录**的情况下
顺序扫描本地文件头、逐条做 CRC32/尺寸核验；遇到截断或无法定界立即停止并
报告字节偏移；把「唯一匹配、校验通过、未重名」的预期页流式打包成新 ZIP，
返回下载地址与**补扫清单**。

**v1.1 新增：出包临时盘检修的双临时卷热切换。** 服务同时挂载两块临时卷
（`vol_a` / `vol_b`），通过 API 在两卷间热切换：新任务临时包只写新卷，
在途任务留在旧卷跑完、无需重传；旧卷上本服务文件全部关闭、临时包清理、
最终产物迁移到新卷后才报告可卸载；目标卷不可写则报错并继续用当前卷接单。
全程**单 API worker、服务 PID 不变**，既有报告与结果包按原链接取回同样内容。

- 交互文档：服务启动后访问 <http://localhost:8000/docs>（Swagger UI；
  Swagger UI 5.36.0 资源已 vendored 到 `app/static/swagger/` 并由本服务
  本地托管，无外网/CDN 受限也能完整打开）
- 中文演示首页：<http://localhost:8000/>
- 随附完好包与 4 类损坏/边界样例：`samples/`，并通过 `/samples/` 静态提供下载

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 接收原包和预期页名 | `POST /api/recover`，`multipart/form-data`：`file` + `expected_pages`（JSON 数组字符串 / 重复表单字段 / 换行逗号分隔均可） |
| 中央目录缺失也要核验已写入条目 | 核心扫描器 `app/zip_recovery.py` 从字节 0 顺序解析 `PK\x03\x04` 本地头，完全不读中央目录；`no_central_dir.zip` 样例验证 |
| 截断 / 无法定界即停止并报告字节偏移 | `ScanStop` 返回 `status/reason/stop_offset/error_offset/eof_offset/last_complete_offset/message`；覆盖签名截断、头截断、数据截断、坏签名 |
| 仅支持头带大小和 CRC32 的未加密 Stored/Deflate、非 ZIP64 | 严格判定 flag bit0（加密）、bit3（数据描述符）、方法 0/8、`0xFFFFFFFF` ZIP64 哨兵；越界类型明确记录/停止，不静默猜测 |
| 预期页重名即使一份完好也补扫 | 同名匹配条目 ≥2 即判 `duplicate_name` 进补扫清单，不进结果 ZIP（两份都完好、或一好一坏均有测试） |
| 完整、校验通过且未重名的预期页装进新 ZIP，返回下载地址和补扫清单 | 第二遍分块抽取并由 `StreamingZipWriter` 写成标准 Stored ZIP（带头内 CRC/尺寸 + 中央目录）；响应含 `download_url` 与 `rescan_list` |
| 内存不随单页大小增长 | 接收落盘、扫描核验、抽取打包全部 1 MiB 分块流式；96 MiB 单页探针实测进程 RSS 高水位 ≈ 19 MiB，与 16 MiB 页持平 |
| **API 在两个临时卷间切换并查看哪卷可卸载** | `POST /api/volumes/switch` + `GET /api/volumes`；每卷返回 `state/open_files/active_jobs/job_dirs/unmountable` |
| **切换后新任务只写新卷，在途任务不重传仍拿完整结果** | 任务创建即绑定归属卷（`job_registry`）；切换只翻转活动卷，在途任务在原卷跑完；完成后产物迁到新卷，下载链接不变 |
| **旧卷文件全关闭、临时包全清理后才报可卸载** | 可卸载四条件：非 active、`open_files=0`、`active_jobs=[]`、卷上无残留任务目录；输入临时包 `input.zip` 完成即删，产物迁移后删除源目录 |
| **目标卷不可写就报错，继续用当前卷接单** | 切换前做 create/write/fsync/delete 写探针；失败返回 409 且活动卷状态完全不变（自测含只读目录与离线卷两个负例） |
| **附 Python 夹具记录两卷文件活动** | `scripts/volume_failover_demo.py`（纯标准库）：128 MiB Stored 在途大包 + 1 MiB 新卷小包，落盘 `volume-activity.json` 与完整报告 |
| **单 worker；暂停旧卷 128 MiB Stored 包，放行前切卷并在新卷完成 1 MiB 包** | uvicorn `--workers 1`；`app/gate.py` 暂停门控把任务挂在出包前 `pack_start` 检查点，夹具按此剧本验收 |
| **报可卸载后即使旧卷不可访问，两单仍可下载完整结果** | 可卸载前产物已全部迁到接管卷；`/api/test/volumes/{name}/offline` 模拟离线后，两单原链接仍 200 且 CRC 与夹具包一致 |
| **全程服务 PID 不变，既有报告/包按原链接取回同样内容** | 切换是进程内状态翻转，`/healthz` 暴露 `pid` 供核验；下载走同一 `/downloads/{job_id}` 路径，迁移前后字节一致（含重启后） |
| Docker Compose 挂载两卷并启动服务，从 /docs 演示 | `Dockerfile`（`test` 自测目标、非 root、单 worker）+ `docker-compose.yml`（命名卷 `scan_vol_a`/`scan_vol_b` 挂到 `/mnt/vol_a`/`/mnt/vol_b`） |

## 2. 目录结构

```
.
├── app/
│   ├── main.py             # FastAPI 路由、双卷切换端点、任务目录、静态样例、中文首页
│   ├── schemas.py          # 响应 Pydantic 模型（/docs schema，含卷状态/切换请求）
│   ├── volume_manager.py   # 双临时卷状态机：接单绑定、写探针、在途/句柄计数、排空迁移、可卸载判定、持久化
│   ├── gate.py             # 在途任务暂停门控（pack_start / upload_spooled 检查点，演练夹具用）
│   ├── zip_recovery.py     # 核心：顺序扫描、流式 CRC/解压核验、决策、流式 ZIP 写出
│   └── sample_factory.py   # 纯标准库生成演示样例（合法 PNG 扫描页 + 各类损坏包）
├── scripts/
│   ├── make_samples.py     # 重新生成 samples/
│   ├── selftest.py         # 141 项自测：核心场景/边界/HTTP/内存缩放/双卷热切换/重启持久化/并发排空
│   ├── volume_failover_demo.py  # 双卷热切换验收夹具（128 MiB 在途 + 1 MiB 新卷，记录两卷文件活动）
│   ├── demo_api.py         # 纯标准库端到端演示客户端（无 curl 依赖）
│   └── demo_api.sh         # curl 版端到端演示脚本
├── samples/                # 随附样例（已生成，可直接用于 /docs Try it out）
│   ├── good_scan.zip           # 完好包：6 页，Stored/Deflate 混合，含中央目录
│   ├── truncated_scan.zip      # 断电截断：page_005 数据写 1/3 时切断，page_006 未写入
│   ├── duplicate_names.zip     # page_002.png 重名两份且均 CRC 完好
│   ├── bad_crc.zip             # page_003 数据区 1 字节翻转（CRC 失败，边界完整）
│   ├── no_central_dir.zip      # 4 个本地条目完整，中央目录/EOCD 被截掉
│   └── expected_pages.json     # 每个样例对应的预期页名
├── data/                   # 旧版单卷回退目录 / 状态文件（运行时实际任务在两个挂载卷内）
├── Dockerfile
├── docker-compose.yml      # 命名卷 scan_vol_a / scan_vol_b 挂到 /mnt/vol_a / /mnt/vol_b
├── requirements.txt        # 运行依赖（版本即本地实测版本）
└── requirements-dev.txt     # 自测额外依赖（httpx）
```

## 3. 扫描与判定语义

### 3.1 支持的条目画像

本地文件头（30 字节固定部分 + 文件名 + 额外字段）按小端解析：

- 签名必须是 `PK\x03\x04`；
- general purpose flag **bit 0 = 0**（未加密）；
- flag **bit 3 = 0**：CRC32、压缩尺寸、未压缩尺寸以本地头字段为准（不使用数据描述符）；
- 压缩方法 ∈ {0 Stored, 8 Deflate}；
- 尺寸字段不得为 `0xFFFFFFFF`（非 ZIP64）。

核验方式（全部增量、分块）：

- Stored：直接对数据块做 `zlib.crc32` 并累计长度；
- Deflate：`zlib.decompressobj(-15)` 增量 raw-inflate，对解压输出做 CRC32、累计尺寸，
  并检查流正常结束（`eof`）、无多余数据；
- 每条记录输出 `verification`：`ok` / `crc_mismatch` / `size_mismatch` /
  `inflate_error` / `truncated_data` / `truncated_header` /
  `unsupported_encrypted` / `unsupported_method` 等。

### 3.2 停止与偏移

扫描严格按「上一条目 `data_offset + compressed_size`」定界到下一条目：

- 文件正常到 EOF（所有本地条目完整）→ `completed / eof_after_local_entries`
  （中央目录缺失的典型断电形态）；
- 遇到中央目录签名 `PK\x01\x02` → `completed / central_directory_reached`；
- 签名不足 4 字节、固定头/文件名不足、条目数据不足声明尺寸 → `stopped`，
  原因分别为 `truncated_signature / truncated_header / truncated_data`；
- 期望位置出现其他字节 → `stopped / bad_signature`；
- 遇到 ZIP64 哨兵或 bit3 数据描述符 → 在该条目偏移停止
  （`unsupported_zip64 / unsupported_data_descriptor`）；
- 加密或其他压缩法但头内尺寸权威、边界可定界 → 记录 `unsupported_*` 后
  **按声明尺寸跳过并继续**扫描，尽量恢复后续页。

偏移字段含义（响应 `scan` 对象）：

| 字段 | 含义 |
| --- | --- |
| `stop_offset` | 停止逻辑边界：出问题条目的**本地头起始偏移**（= 最后一个完整定界条目之后的第一个位置） |
| `error_offset` | 实际检测到异常时的读取位置（数据截断时通常等于文件长度 EOF） |
| `eof_offset` | 归档文件总字节数 |
| `last_complete_offset` | 最后一个完整定界条目的结束偏移 |
| `message` | 中文诊断，含具体偏移与缺失字节数 |

每条 `entries[]` 还带 `header_offset / data_offset / compressed_size`，可据此
精确定位断电写入点。

### 3.3 预期页决策

预期页名先规范化（JSON 数组 / 重复字段 / 换行逗号分隔、去重保序），匹配规则：
精确匹配条目名；若预期名是纯文件名，也允许匹配 `目录/预期名` 形式。

对每个预期页：

1. 包内同名条目 **≥ 2** → `rescan / duplicate_name`（即使其中一份 `ok`），
   `occurrences` 列出全部同名条目的偏移与核验状态；
2. 恰好 1 条且 `verification=ok` → `recover`，进入结果 ZIP；
3. 恰好 1 条但核验失败 → `rescan`，原因透传（`crc_mismatch` 等）；
4. 0 条 → `rescan / missing`；若扫描中途停止，message 会注明停止偏移，
   提示该页可能位于未扫描区域。

结果 ZIP 为标准 Stored ZIP（UTF-8 文件名标志、头内 CRC/尺寸、中央目录、EOCD），
条目名经路径净化（去除绝对路径与 `..` 穿越段）；打包后还会把输出流增量 CRC/尺寸
与首遍核验值交叉比对。

## 4. API

### `POST /api/recover`

`multipart/form-data`：

- `file`（必填）：断电遗留的 ZIP 原包；
- `expected_pages`（必填，至少一个页名）：字符串数组（Swagger 可逐项添加）、
  或 JSON 数组字符串、或换行/逗号分隔文本。

响应 `200 RecoverResponse`（结构见 `/docs` schema），关键字段：

```json
{
  "job_id": "32 位 hex",
  "archive": {"filename": "truncated_scan.zip", "size": 169618, "sha256": "..."},
  "expected_pages": ["page_001.png", "..."],
  "scan": {"status": "stopped", "reason": "truncated_data",
           "stop_offset": 156500, "error_offset": 169618,
           "eof_offset": 169618, "last_complete_offset": 156500, "message": "..."},
  "entries": ["...每条本地条目的完整记录..."],
  "recovered": [{"name": "page_001.png", "zip_entry": "page_001.png",
                 "size": 39042, "crc32": "2a6ada7d",
                 "source_header_offset": 0, "download_url": "/downloads/.../recovered.zip"}],
  "rescan_list": [{"name": "page_005.png", "reason": "truncated_data",
                   "reason_zh": "...", "message": "...", "occurrences": []}],
  "download_url": "/downloads/{job_id}/recovered.zip",
  "summary": {"expected": 6, "recovered": 4, "rescan": 2,
             "entries_scanned": 5, "scan_status": "stopped",
             "stop_reason": "truncated_data"}
}
```

其他端点：

- `GET /api/jobs/{job_id}`：复查任务完整结果；
- `GET /downloads/{job_id}/recovered.zip`：下载结果新 ZIP
  （`Content-Disposition: attachment; filename="recovered_pages.zip"`）；
- `GET /api/jobs/{job_id}/result.json`：下载结果 JSON；
- `GET /samples/`：样例目录浏览与下载；
- `GET /api/volumes`：查看两卷状态与 `unmountable`（详见第 5 章）；
- `POST /api/volumes/switch` / `POST /api/volumes/drain`：热切换与排空；
- `POST /api/test/gate/pause|resume`、
  `POST /api/test/volumes/{name}/offline|online`：演练辅助端点；
- `GET /healthz`：健康检查（含 `pid` 与当前 `active_volume`）。

curl 示例：

```bash
curl -sS -X POST http://localhost:8000/api/recover \
  -F "file=@samples/truncated_scan.zip" \
  -F 'expected_pages=["page_001.png","page_002.png","page_003.png","page_004.png","page_005.png","page_006.png"]' \
  | python3 -m json.tool

curl -sS -OJ http://localhost:8000/downloads/<job_id>/recovered.zip
```

## 5. 双临时卷热切换（出包临时盘检修）

### 5.1 模型与不变量

服务进程内维护一个 `VolumeManager`（`app/volume_manager.py`），同时管理
两个挂载卷 `vol_a`、`vol_b`。任一时刻只有一个 **active** 卷承接新任务，
另一个为 standby；切换后旧卷进入 **draining**。关键不变量：

1. **任务与卷绑定**：`POST /api/recover` 创建任务即在 active 卷建立
   `<卷>/.scan-recovery/jobs/<job_id>/` 并登记 `job_registry`。任务的
   输入临时包 `input.zip`、输出包 `recovered.zip`、报告 `result.json`
   始终落在归属卷，在途任务绝不搬迁、绝不要求客户端重传。
2. **切换只翻转状态**：`switch` 是进程内加锁的状态翻转，不重启进程、
   不中断 HTTP；`/healthz` 的 `pid` 字段可用于核验全程 PID 不变。
3. **新任务只写新卷**：切换后 `register_job` 只在新 active 卷建目录。
4. **可卸载四条件同时满足**才把某卷标记为 `unmountable=true`：
   非 active、本服务在该卷 `open_files=0`、`active_jobs=[]`（无在途）、
   卷上无任何残留任务目录。
5. **临时包及时清理**：任务处理完立即删除输入临时包 `input.zip`；
   排空迁移把最终产物复制到新卷（逐文件校验尺寸）后删除旧卷任务目录。
6. **下载链接稳定**：迁移只改 `job_registry` 的卷指向，
   `/downloads/{job_id}/recovered.zip` 路径不变、内容字节一致。
7. **下载与排空互斥**：每个任务有读取引用计数，正在下载的任务不会被
   排空迁移（源目录保留），下载结束后下一次排空再迁。

### 5.2 卷相关 API

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/volumes` | 两卷状态快照：`state`（active/draining/standby/offline）、`open_files`、`active_jobs`、`job_dirs`、`unmountable`，以及 `jobs` 归属映射和最近 200 条文件活动 `events` |
| `POST /api/volumes/switch` | body `{"volume":"vol_b"}`；先做写探针（create/write/fsync/delete），不可写或离线返回 **409** 且活动卷不变；成功后旧卷 draining 并立即尝试排空 |
| `POST /api/volumes/drain` | 手动触发排空（切换与任务完成时也会自动触发） |
| `POST /api/test/gate/pause?phase=pack_start` / `resume` | 演练用暂停门控；`pack_start` 在输出临时包创建前阻塞，保持输入句柄打开 |
| `POST /api/test/volumes/{name}/offline` / `online` | 模拟卷卸载后不可访问 / 恢复；仅允许对已 `unmountable` 的卷置离线 |

`POST /api/recover` 增加可选请求头 `X-Gate-Phase: pack_start`，声明该任务
参与暂停门控；不带该头的普通任务行为与旧版完全一致。

### 5.3 验收剧本（与 `scripts/volume_failover_demo.py` 一致）

1. `GET /healthz` 记录 PID；`GET /api/volumes` 确认初始 active=vol_a。
2. `POST /api/test/gate/pause?phase=pack_start` 暂停出包检查点。
3. 提交 **128 MiB Stored** 包（后台线程），轮询到它在 vol_a 进入在途且
   门控 `waiters=1`。
4. **放行前** `POST /api/volumes/switch {"volume":"vol_b"}` → 200，
   vol_a 转 draining、大包仍在 vol_a 在途、`unmountable=false`，PID 不变。
5. 在 vol_b 提交并完成 **1 MiB** 包：响应 `volume=vol_b`，vol_a 上无该任务目录。
6. `resume` 放行使大包一次跑完（无重传），归属仍为 vol_a。
7. 轮询 `GET /api/volumes` 直到 vol_a `unmountable=true`（零句柄、零在途、
   无残留目录），两个任务的 `jobs` 指向都变为 vol_b。
8. `POST /api/test/volumes/vol_a/offline` 模拟卸载；随后两个原下载链接均
   200，结果 ZIP `testzip()` 通过且 CRC 与夹具包一致。
9. 负例：向离线卷切换返回 409，活动卷不变且当前卷仍能成功接单。
10. 全程多次核对 `/healthz` 的 PID 恒定；两卷文件活动写入
    `demo-volume/volume-activity.json`。

### 5.4 持久化与重启

- 切换结果写入活动卷 `.scan-recovery/active-state.json`（含时间戳）；
  重启时取两卷中最新的状态恢复活动卷，并做可写校验，失败回退默认卷——
  **检修中的旧卷不会因进程重启重新接单**。
- `job_registry` 以两卷实际任务目录扫描重建，即使状态文件缺失也能恢复
  全部下载链接；自测验证重启后 `recovered.zip` 与重启前字节一致。
- “离线”是注入的内存态（真实场景对应卸载块设备）；重启后内存态清空，
  但卷上的文件与持久化状态不受影响。

## 6. 启动方式

### 6.1 Docker Compose（推荐，任务指定方式）

```bash
docker compose up --build        # 启动 api：http://localhost:8000
# 浏览器打开 http://localhost:8000/docs ，下载 samples/ 里的样例后 Try it out
```

- 端口 `8000`；**两个独立命名卷** `scan_vol_a` / `scan_vol_b` 分别挂到
  容器内 `/mnt/vol_a` / `/mnt/vol_b`（环境变量 `RECOVERY_VOL_A/B`），
  可单独卸载/检修；`./data` 挂到 `/app/data` 作旧版单卷回退目录；
- 容器以非 root 用户 `appuser`（uid 1001）运行，对两个挂载点可写；
- uvicorn 显式 `--workers 1`，保证双卷状态机与暂停门控始终在同一进程；
- 镜像内已含 `samples/`，也可直接访问 <http://localhost:8000/samples/> 下载；
- 容器内跑端到端演示：

  ```bash
  docker compose exec api python scripts/demo_api.py
  docker compose exec api python scripts/volume_failover_demo.py
  # 或（镜像含 curl 时）宿主机执行：
  BASE_URL=http://localhost:8000 bash scripts/demo_api.sh
  ```

- 在容器里跑完整自测（含 HTTP TestClient、内存探针与双卷热切换）：

  ```bash
  docker compose --profile test run --rm selftest
  ```

### 6.2 本地直接运行（Python 3.11+）

```bash
python3 -m pip install -r requirements.txt
python3 scripts/make_samples.py          # 可选：重新生成 samples/
# 显式单 worker；通过环境变量指定两个临时卷目录
RECOVERY_VOL_A=./data/vol_a RECOVERY_VOL_B=./data/vol_b \
  uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
# 自测（HTTP 段需要 httpx：pip install -r requirements-dev.txt）
python3 scripts/selftest.py
# 端到端演示（服务启动后）
python3 scripts/demo_api.py
# 双卷热切换验收（服务启动后，自动生成 128 MiB / 1 MiB 夹具包）
python3 scripts/volume_failover_demo.py
```

卷与样例目录可用环境变量覆盖：`RECOVERY_VOL_A`（默认 `./data/vol_a`）、
`RECOVERY_VOL_B`（默认 `./data/vol_b`）、`RECOVERY_DATA_DIR`（旧版单卷
回退，作为 vol_a 默认值）、`SAMPLES_DIR`（默认 `./samples`）。

## 7. 实测结果（本仓库交付前已执行）

自测脚本 `scripts/selftest.py` 共 **141 项断言全部通过（exit 0）**，其中
原 5 大恢复场景/边界/HTTP/内存缩放 98 项保持通过，新增双卷相关 **43 项**：

- 5 个交付样例的全部预期行为（恢复页数、补扫原因、偏移等值、输出 ZIP 字节级一致）；
- 边界：重名且一份 CRC 坏、加密标志跳过续扫、bit3 描述符停止、ZIP64 哨兵停止、
  坏签名 `bad_signature`、签名截断 `truncated_signature`、UTF-8 中文条目名、
  极小分块下 Deflate 中途解压报错时按声明尺寸对齐边界继续扫描；
- 名称规范化（JSON/重复字段/换行逗号/去重）；
- FastAPI TestClient 端到端：`/healthz`、`/docs`、首页、`/samples` 下载、
  POST 200、结果 ZIP 下载并 `zipfile.testzip()` 通过、任务查询/404、
  重复表单字段、缺页名 400、空包 400；
- 仓库 `samples/` 交付文件逐项复核；
- 内存缩放：独立子进程分别构造 **16 MiB 与 96 MiB 单页** 包并走完整
  扫描+打包，`/proc/self/status` VmHWM 均约 **19 MiB**（页大小放大 6 倍，
  RSS 高水位零增长；探针内 `getrusage` 因 fork 继承父进程峰值会显示约
  52 MiB，故以 exec 后自身 VmHWM 为准）；
- **双卷热切换**：只读目标卷切换 409 且当前卷继续接单、未知卷名 400、
  128 MiB Stored 在途大包暂停于出包前、放行前切卷、新卷 1 MiB 小包只写新卷、
  放行后大包无重传一次跑完、旧卷最终 `unmountable=true`（零句柄/零在途/
  无残留目录/临时包已清理）、两任务产物迁到新卷、模拟离线后原链接下载
  CRC 一致、离线卷切换 409、恢复在线后可切回、全过程 PID 不变、文件活动
  事件完整且打开/关闭配平、门控恢复后普通任务即时完成；
- **重启持久化**：新管理器指向同一对卷，活动卷按最新状态恢复、归属表从
  任务目录重建、结果 ZIP 重启后字节一致；切到 vol_b 后重启活动卷保持 vol_b；
- **并发排空**：下载进行中的任务排空时保留源目录，读取释放后才迁移且字节一致。

另对**真实单 worker uvicorn 进程**（`--workers 1`）执行：

- `scripts/volume_failover_demo.py`：**38/38 项验收通过**，含 128 MiB
  在途大包（输出 134,217,850 字节）与 1 MiB 小包（1,048,702 字节），
  报告写在 `demo-volume/volume-failover-report.json`，两卷文件活动写在
  `demo-volume/volume-activity.json`；切卷前后 `/healthz` PID 恒定；
- 慢客户端背压下载实测：下载期间该卷 `open_files` 持续为 1，下载结束归零；
- 进程重启后原 `/downloads/{job_id}` 链接仍返回与重启前 SHA-256 完全一致
  的结果包，活动卷持久保持为切换后的新卷；
- `scripts/demo_api.py` 与 `scripts/demo_api.sh`：5 个恢复场景全部符合
  预期，下载的结果 ZIP 经 Python `zipfile` 与系统 `unzip -t` 校验均
  `No errors detected`。关键实测偏移（截断样例）：

```
scan.status=stopped reason=truncated_data
stop_offset=156500        # page_005 本地头起始
eof_offset=error_offset=169618
recovered=page_001..004 ; rescan=page_005(truncated_data), page_006(missing)
```

## 8. 限制与未完成项（如实说明）

1. **本交付沙箱没有 Docker / Docker Compose 守护进程**（`docker`、`podman`
   均不存在，也无 `/var/run/docker.sock`），因此 `docker compose up --build`
   未在本环境实际构建运行；已用与 `requirements.txt` 完全相同的依赖版本在
   本机 Python 3.11 以 `uvicorn --workers 1` 真实启动并完成全部端到端验证
   （含 128 MiB 大包热切换），`docker-compose.yml` 已通过 YAML 解析校验，
   Dockerfile 按标准 python:3.11-slim 多阶段编写、含非 root 用户与单 worker
   启动命令。在装有 Docker 的目标机器上执行第 6.1 节命令即可。
2. 按任务约定**不支持**加密包、ZIP64、数据描述符（bit3）、Stored/Deflate
   以外的压缩法；遇到时会给出明确原因与偏移（加密/其他压缩且边界可定时会
   跳过续扫），不会尝试解密或解压。
3. 任务产物保存在卷内 `.scan-recovery/jobs/<job_id>/`，目前**没有自动
   过期清理**与鉴权/多用户隔离；`/api/test/*` 演练端点也未加访问控制，
   生产部署应放在网关后限制访问，并加定期清理策略。
4. “卷离线”由 `/api/test/volumes/{name}/offline` 在内存中模拟（真实场景
   对应卸载块设备/拔盘）；服务进程重启后该内存态清空，需重新注入，但
   卷上文件与活动卷持久化状态不受影响。
5. 扫描以本地头顺序为准，未做中央目录与本地头的交叉比对（任务核心场景是
   中央目录缺失）；对带中央目录的完好包同样正常工作（会在扫到中央目录签名时
   收尾）。
6. 样例中的扫描页是脚本生成的合法 PNG 图案（非真实扫描影像），用于确定性
   验证；接入真实扫描件时直接用 `POST /api/recover` 上传即可，解析器对
   任意 Stored/Deflate 页内容透明。

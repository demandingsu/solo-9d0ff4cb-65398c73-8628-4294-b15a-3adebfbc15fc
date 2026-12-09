# 备用检定台 · 旧版曲线库 WAL 恢复台

备用检定台装回旧版曲线库后，把散落在多块移动盘里的**写前日志（WAL）备份**乱序汇聚、
按连续版号接续恢复到检修员选定的更高目标版本。纯 Python 标准库实现，无第三方依赖，
可通过 Docker Compose 一键启动，自带可暂停/继续的本地样例。

## 需求与实现对照

| 需求 | 实现方式 |
| --- | --- |
| 网页可乱序上传备份，版号连续，每版仅记录少数探头的替换/撤下 | 每版一个不可变 WAL 段文件（`segments/v0000xx.json`），服务端按版号重排；操作仅 `replace`/`remove` 两种 |
| 选定更高目标版本，从现用版接续恢复 | 预检区间 `[现用版+1, 目标版]`；暂存库从现用完整库深拷贝起步，逐版套用，每版落盘检查点 |
| 缺版或同版内容冲突时列出版号，现用曲线照常可查 | 创建恢复前预检，返回 `missing_versions` / `conflict_versions`，不创建会话、不动现用库 |
| 同版内容如何判定 | 对 `version + ops` 规范化后计算 sha256（来源盘、上传时间等传输字段不参与）；同版不同内容即冲突，已接收段保持不变，冲突件另存 `segments/conflicts/` |
| 恢复期间仍可收备份 | 上传与恢复并发，互不阻塞；同版同内容幂等确认 |
| 恢复所需版本出现同版冲突，须退回本次恢复 | 上传路径实时通知状态机；命中恢复区间即整次 `ABORTED`、清除暂存，已发布旧库不受影响 |
| 查询只会看到完整的旧库或目标库 | 不可变快照 + 发布指针原子替换（temp → fsync → rename → 目录 fsync）；暂存库对查询接口不可见 |
| 强停重启后，已确认接收的备份仍可用于恢复 | 所有备份段独立原子落盘；重启后直接从 `segments/` 读取 |
| 强停重启后，已确认发布的版本仍生效 | 发布指针与快照均为崩溃安全写入；启动校验快照哈希 |
| 强停重启后恢复怎么办 | 启动对账：`READY` 保持待发布；`RUNNING/PAUSED/PENDING` 从检查点自动续跑；暂存丢失则从现用库重来 |
| 可暂停恢复的本地样例 | `samples/generate_samples.py` + `samples/demo.sh`，`--pacing` 控制每版套用节奏，网页/API 均可暂停继续 |
| Docker Compose 启动 | `docker compose up -d`，数据在命名卷 `recovery-data` 中持久化 |

## 目录结构

```
app/
  models.py     备份段校验、规范化哈希、操作套用（纯函数）
  storage.py    崩溃安全文件存储（原子写、快照、发布指针、审计事件）
  recovery.py   恢复状态机与后台套用线程（暂停/继续/中止/发布复核/重启对账）
  server.py     HTTP 路由（标准库 http.server）
  main.py       入口（支持 python -I app/main.py 隔离模式）
  static/index.html  单页网页（上传、恢复控制、查询、审计事件，2 秒轮询）
samples/
  generate_samples.py  生成旧库种子与三块移动盘的 WAL 备份（含一组同版冲突）
  demo.sh              端到端演示：乱序上传、缺版预检、暂停继续、发布、强停重启、冲突退回
tests/
  test_recovery.py     14 项单元/HTTP/强停重启测试
  run_tests.py         测试入口（--crash 开启 SIGKILL 子进程测试）
Dockerfile / docker-compose.yml
```

数据卷布局：

```
/data/
├── current/published.json        发布指针（查询只认它）
├── current/snapshots/v0000xx.json 不可变完整曲线库快照
├── segments/v0000xx.json         已确认接收的 WAL 段
├── segments/conflicts/           同版内容冲突件（不覆盖已接收段）
├── recovery/active.json          当前恢复会话状态
├── recovery/<id>/state.json      会话私有状态（重启对账冗余）
├── recovery/<id>/staging.json    暂存库（查询不可见，中止即删）
└── events.log                    单行 JSON 追加式审计日志
```

## Docker Compose 启动

```bash
# 可选：把装回的旧版完整曲线库放到 seed/seed_library.json（格式见下）
mkdir -p seed
python3 samples/generate_samples.py        # 生成的样例种子在 samples/generated/seed_library.json
cp samples/generated/seed_library.json seed/

docker compose up -d
# 打开 http://localhost:8080
docker compose logs -f
```

种子文件只在**首次启动**生效；数据卷初始化后再更换种子不会覆盖已发布版本。
种子格式：

```json
{ "version": 0,
  "library": { "P-101": {"curve_id": "C-001", "kind": "temperature", "points": [[0, 20.0]]} } }
```

不提供种子时，服务以内置最小样例库（v0，3 个探头）初始化，便于直接试用上传与恢复。

## 本地直接运行（无需 Docker）

```bash
python3 samples/generate_samples.py
python3 -I app/main.py --data-dir ./data --port 8080 --pacing 1 \
        --seed samples/generated/seed_library.json
# 浏览器打开 http://localhost:8080；--pacing 让每版套用停 1 秒，方便观察暂停
```

跑演示与测试：

```bash
bash samples/demo.sh                 # 端到端演示（自动启停临时服务）
python3 -I tests/run_tests.py        # 单元 + HTTP 测试
python3 -I tests/run_tests.py --crash  # 额外跑 SIGKILL 强停重启子进程测试
```

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/backups` | 上传一个 WAL 段；返回 `accepted`(201) / `duplicate`(200) / `conflict`(409)。冲突时若该版在恢复区间内，恢复自动退回 |
| GET  | `/api/backups` | 已接收段清单（版号、来源盘、哈希、操作数） |
| POST | `/api/recoveries` | 体 `{"target_version": N}`；预检不过返回 409 并列 `missing_versions`、`conflict_versions` |
| GET  | `/api/recoveries/active` | 当前恢复会话（无则 `recovery: null`） |
| GET  | `/api/recoveries/<id>` | 会话详情与进度 |
| POST | `/api/recoveries/<id>/pause` `/resume` `/cancel` `/publish` | 暂停 / 继续 / 取消 / 确认发布 |
| GET  | `/api/library` | 现用完整曲线库（只会是完整旧库或已发布目标库） |
| GET  | `/api/probes/<probe_id>` | 单探头曲线查询，不存在返回 404 |
| GET  | `/api/diagnostics` | 发布版、已接收版号、冲突登记、活动恢复一览 |
| GET  | `/api/events` | 最近审计事件 |
| GET  | `/health` | 健康检查（Compose 健康探针使用） |

备份段格式：

```json
{
  "version": 5,
  "producer": "disk-A",
  "ops": [
    {"type": "replace", "probe_id": "P-101", "curve": {"curve_id": "C-77", "points": [[0,1]]}},
    {"type": "remove",  "probe_id": "P-202"}
  ]
}
```

## 恢复状态机

```
create → RUNNING ⇄ PAUSED
          │  每版套用后落盘暂存并推进检查点
          ├─ 缺版/冲突/取消 → ABORTED（删暂存、摘 active 指针，现用库不动）
          └─ 全部套用完成 → READY ──publish（全量复核哈希）→ PUBLISHED（指针原子切换）
```

关键语义：

- 同一时刻只允许一个未终结恢复；`ABORTED/PUBLISHED` 的会话记录保留在 `recovery/<id>/` 可追溯。
- 发布前会从现用库重新套用全区间并与暂存比对哈希，任一缺版或不一致都拒绝发布并退回。
- 恢复中止/失败永不触碰已发布指针，因此查询在任何时刻都只看到一个完整一致的库。

## 崩溃安全说明

所有写操作统一走「临时文件 → `fsync` → `os.replace` 原子改名 → 父目录 `fsync`」；
审计日志为单行 JSON 追加并 `fsync`，强停最多损失末尾半行（读取时跳过）。
进程被 `SIGKILL` 后重启：

1. 已 `accepted` 的备份段文件完好，立即可用于新的恢复；
2. `published.json` 指向的快照通过哈希校验，已发布版本继续生效；
3. 活动恢复按检查点续跑（演示脚本第 5 节与 `CrashRestartTests` 覆盖此场景）。

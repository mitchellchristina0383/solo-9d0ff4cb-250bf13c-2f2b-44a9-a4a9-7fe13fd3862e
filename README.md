# 风机振动记录复核（Flask + 本地分段 CSV）

楼宇运维场景：风机振动记录按班次存为本地 CSV 分段文件，网页支持按振动值区间
筛查需复核记录，并按记录号更正读数。

## 功能对照

| 需求 | 实现 |
| --- | --- |
| Flask 读取按班次分段的本地 CSV | `data/versions/vXXXXXX/` 下每个班次一个 CSV（白班/晚班/夜班），启动时自动播种内置样例 |
| 网页填写振动值区间查询 | 首页区间表单 → `GET /api/query?low=&high=`，闭区间过滤 |
| 按记录号更正读数 | 首页更正表单 → `POST /api/correct`，按全局唯一记录号定位并重写所在段 |
| 先按各段当前 min/max 排除不相交段，再读剩余文件 | 查询先读当前快照 `manifest.json` 的段范围做剪枝，只对相交段打开 CSV，响应同时返回剪枝段与实际打开的文件 |
| 列出命中记录和实际打开的文件 | 响应/页面均展示命中记录列表与 `opened_files` 绝对路径 |
| 更正期间查询照常完成 | 查询不持写锁，只读不可变快照目录；更正持写锁且写的是新目录，最后原子发布 |
| 每次查询的读数和段范围来自同一版 | 查询入口固定一次 `Snapshot` 引用，段范围与 CSV 路径都指向同一个不可变版本目录 |
| 内置样例可在更正提交前暂停，试查后再提交或模拟失败 | `scripts/demo.py` 交互模式在提交前暂停；网页表单读取当前值后也可暂停去试查；更正表单含"模拟失败"勾选 |
| 更正失败后仍按旧读数和旧范围查询 | 失败时半成品目录整体清理、`CURRENT` 指针不切换，旧版本目录不可变 |
| 误删班次 CSV 后从网页重建 | 首页 ④ 面板选缺失段 + 祖先版本 → `POST /api/repair`；从祖先 CSV 回放后续更正并逐笔核对后发布新版本 |
| 修复前需要缺失段的查询报缺段，其余查询照常 | 查询按 manifest 剪枝；只在需要打开缺失段时返回 409 `missing_segment`，区间与缺失段不相交的查询正常完成 |
| 断档/核对不符/写入失败时提示原因并保留原状态 | `chain_broken` / `verification_failed` / `write_failed` 分类返回；`CURRENT`、旧版本与半成品目录均不动 |
| 修复后显示可查询版本，重启后仍可查 | 重建发布为新版本并切换 `CURRENT`；重启只读 `CURRENT` 指向的完整版本目录 |
| Docker Compose 启动、样例演示 | `docker compose up --build`；`python scripts/demo.py --repair-demo` 模拟误删后在网页重建 |

## 架构与关键设计

### 快照式版本存储（`app/store.py`）

```
data/
├── CURRENT                  # 纯文本，当前版本号；os.replace 原子切换
└── versions/
    ├── v000001/
    │   ├── manifest.json    # 该版本每段 filename/min_value/max_value/record_count
    │   ├── day.csv
    │   ├── evening.csv
    │   └── night.csv
    ├── v000002/             # 每次更正生成完整新版本（复制全部段 + 改写命中行）
    │   └── manifest.json    # 含 correction: {record_id, old_value, new_value, shift, ...}
    ├── v000003/             # 重建版本：含 repair: {ancestor_version, segments, verified_corrections, checks}
    └── .v000004.tmp-xxxx/   # 更正/重建半成品；失败即删除，绝不发布
```

- **查询一致性**：`SnapshotStore.query()` 开始时读取一次当前 `Snapshot`，随后剪枝用的
  段范围与实际打开的 CSV 同处一个版本目录，不存在"范围是新版、读数是旧版"的错配。
- **并发**：单进程多线程（gunicorn 1 worker × 8 线程）。查询无锁；更正由一把
  `threading.Lock` 串行化。新快照引用是带 GIL 保护的原子赋值，查询线程要么看到
  旧版要么看到新版，永远看不到半成品。
- **更正失败**：所有写入先在临时目录完成；模拟失败/校验失败/异常时删除临时目录，
  `CURRENT` 与旧版本目录完全不动。段 min/max 在新版本中由全量行重算。

### HTTP 接口

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 复核页面（查询、更正、段范围总览） |
| `GET /api/query?low=4&high=6` | 区间查询；返回 hits / opened_files / skipped_segments / considered_segments / version |
| `GET /api/segments` | 当前版本各段及其 min/max |
| `GET /api/records/<id>` | 按记录号读取当前值（更正前预览；记录可能在缺失段时返回 409） |
| `POST /api/correct` | body `{record_id, new_value, simulate_failure}`；成功 200，模拟失败 500，记录不存在 404，读数非法 400，当前版本缺段 409 |
| `GET /api/repair/candidates` | 当前版本缺失段 + 各祖先版本（是否可读、更正链是否完整、断档原因） |
| `POST /api/repair` | body `{ancestor_version, segments?, simulate_write_failure?}`；成功 200 并返回逐笔核对明细；断档/核对不符/写入失败 400，无需重建 409 |

### 缺失段重建（`SnapshotStore.repair_missing`）

当前版本的某个班次 CSV 被误删后，从原网页 ④ 面板选择缺失段与一个仍可读的祖先版本：

1. **读祖先 CSV**：从祖先版本目录读取要重建的段（不可读则 `chain_broken`）。
2. **校验更正链**：逐版检查 `v(ancestor+1)…v(current)` 的目录、manifest 可解析、
   `base_version` 连续、段布局一致、每次更正都有 `record_id/old_value/new_value`；
   任一不满足即 `chain_broken`，并指出断在哪个版本。
3. **逐笔回放并核对**：按版本顺序把每次更正应用到重建行上；应用前要求当前重建值
   == 该次更正的 `old_value`（否则 `verification_failed`），并与"更正发生前那一版"
   的实际 CSV 再核对一次（文件可读时）。
4. **核对当前清单**：对每个重建段重新计算行数/min/max，必须与当前版本 manifest
   完全一致，否则 `verification_failed`。
5. **原子发布**：把合并后的完整数据写入临时目录，`os.replace` 到新版本目录，
   再原子切换 `CURRENT`。写入失败（含页面勾选"模拟写入失败"）返回 `write_failed`，
   临时目录删除，`CURRENT` 与所有旧版本不变。

重建版本自身也可作为后续重建的链路中间版本（manifest 记录 `repair` 来源）；
多次"更正→误删→重建→再更正→再误删→再重建"均已覆盖测试。

缺失段的查询语义：按 manifest 的 min/max 剪枝后，**只有需要打开缺失段的区间**返回
409 `missing_segment` 并列出缺失段；与缺失段不相交的查询照常返回命中。更正与按记录号
读取需要完整当前版本，缺段时同样返回 409（提示先重建）。

### 内置样例数据（`app/sample_data.py`）

3 个班次段、12 条记录（R0001–R0012），振动值 2.4–9.1 mm/s，记录号全局唯一。
首次启动且数据目录无 `CURRENT` 时自动写入 v1；挂载卷已有数据时不会覆盖。

## 运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `vibration-data`；`docker compose down -v` 可清空并恢复样例。

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python run_server.py            # 或： flask --app 'app:create_app' run --port 8000
```

### 内置演示脚本（提交前暂停 / 模拟失败）

```bash
python scripts/demo.py                 # 交互模式：试查后暂停，回车提交 / n 取消
python scripts/demo.py --auto          # 自动成功路径
python scripts/demo.py --auto --fail   # 自动模拟失败路径
python scripts/demo.py --repair-demo --data-root ./data   # 模拟误删当前版 CSV，随后在网页 ④ 重建
```

### 自测

```bash
python -I run_tests.py    # 隔离模式；依赖位于 .pylibs 时也可直接运行
# 标准环境等价：PYTHONPATH=. python -m unittest discover -s tests -v
```

## 验证结果（本环境实测）

环境无 Docker 守护进程（`docker` 命令不存在，且无 root/userns 权限安装），因此
`docker compose build/up` **未在本环境实际执行**；已在临时 venv 安装 Flask/gunicorn，
用与容器**相同的 gunicorn 工厂启动方式**（`'app:create_app()'`，1 worker × 多线程，
直接执行 `docker/entrypoint.sh`）和 Flask 测试客户端完成全部功能验证。

- **单元/集成测试 34 项全部通过**（`tests/test_store.py`，含原有 14 项）：
  - 原有：样例播种与剪枝、跨入/跨出更正、旧版本不可变、模拟失败保留原状态、
    404/400、并发查询与更正版本一致；
  - **缺段查询**：需要缺失段的区间报 `MissingSegment`（409 语义）并列出缺失段；
    与缺失段不相交的区间照常返回命中；更正与按记录号读取在缺段时返回 409；
  - **多次更正后恢复**：4 次更正（含同段二次更正）→ 误删两个段 → 从 v1 重建，
    逐笔核对 4 次更正，行数/min/max 与当前清单一致，重建后可正常查询；
  - **多次重建**：重建发布 v6 后再更正、再误删、再从 v1 重建，重建版本在链路中
    被正确识别（v3/v5/v7 三次更正被回放）；
  - **断档拒绝**：删除中间版本 manifest 后从 v1 或 v3 重建均 `ChainBroken`，
    版本号与目录列表不变，缺段查询仍报缺段；
  - **核对不符拒绝**：篡改更正 `old_value`（与旧版 CSV 不符）或当前清单极值
    （与重建结果不符）均 `VerificationError`，不发布；
  - **写入失败**：`RepairWriteFailed`，无新目录、无半成品，版本不变；
  - **重启**：新建 store 从 `CURRENT` 读取，恢复的读数与版本仍可查询。
- **真实 HTTP 端到端**（gunicorn 27 实跑，经 entrypoint 同款启动）：
  - 4 次更正后删除 `v000005/evening.csv`：`[4,6]` 查询 409 `missing_segment`
    （晚班），`[7.5,10]` 查询 200（晚班被剪枝，仅夜班命中 R0011/R0012）；
  - 候选接口列出 v1–v4 均可重建；勾选模拟写入失败返回 `write_failed` 且版本仍 v5；
  - 从 v1 重建成功发布 v6，逐笔核对 v3 R0007 5.5→2.0、v5 R0006 4.2→6.9，
    行数 4/4、min 2.0/2.0、max 7.1/7.1 全部一致；R0006=6.9、R0007=2.0 可查；
  - **重启 gunicorn** 后同一查询仍返回 v6 与恢复后的读数；
  - 删除 `v000004/manifest.json` 后再重建返回 `chain_broken`，版本仍 v6，
    缺段查询仍 409；
  - `scripts/demo.py --repair-demo` 正确删除当前版 evening.csv 并给出网页操作提示；
    随后通过 HTTP 从 v1 重建成功；
  - 首页与静态资源 HTTP 200，前端 JS 通过 `node --check`。

## 未完成项 / 已知限制

1. **未在本环境实际执行 `docker compose build/up`**：本机无 Docker 守护进程，
   也无法安装（无 root / 不允许 user namespace）。Dockerfile、compose 与
   entrypoint 已按 gunicorn 27 写法给出，并以**直接执行同一 entrypoint.sh、同一
   gunicorn 工厂命令**在本地验证；需在有 Docker 的机器上做一次冒烟。
2. **单 worker 部署**：版本与写锁是进程内状态，Compose 固定 1 worker + 多线程。
   多副本/多机需要引入文件锁或把版本指针迁到数据库/S3 等共享存储，当前未实现。
   重建同样依赖这把进程内写锁，多进程并发重建不在保证范围内。
3. **重建要求一次性覆盖全部缺失段**：新版本必须包含当前版本所有段的可读内容，
   因此接口要求选中所有缺失段（只重建一部分会被拒绝）；缺的段必须有链路完整、
   CSV 可读的祖先版本，否则只能先找回旧文件。
4. 更正仅支持振动值字段，不支持新增/删除记录；CSV 解析依赖标准库 `csv`，
   未对异常格式（缺列、重复记录号）做专门导入校验。重建时若祖先 CSV 中记录号
   重复，只改写第一条命中的行。
5. 无鉴权与审计 UI；更正历史可在各版本 `manifest.json` 的 `correction` 字段追溯，
   重建记录在 `repair` 字段。没有提供页面化的历史回滚入口。
6. 前端未做端到端浏览器自动化测试，仅验证了页面/资源可加载、JS 语法与全部后端 API。

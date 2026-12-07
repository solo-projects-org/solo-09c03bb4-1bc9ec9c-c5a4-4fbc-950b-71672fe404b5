# 预制厂碳盘查 · 合格配方最小碳排差额分析（Flask + SQLite + Docker Compose）

碳盘查员上传整批核算数据（最多 **80 套**合格配方的每立方米用料、各材料**排放因子闭区间**、
参考配方用料与**核证总排放闭区间**），网页上反复勾选“入选配方”，系统对**每一套勾选配方**
求出：在所有约束下，它与入选配方最低排放之间**可能达到的最小差额**；并给出达到该差额的
**一组因子**与**当时全部入选配方的排放/逐项贡献**，供人工复算。差额为 0 的配方可以在某组
可行因子下达到最低排放（允许并列）。

## 0. 同名材料引用核对与歧义处置（本次新增）

旧批材料表里可能有两种材料**同名但编号不同**（例如两个 `id` 不同的材料都叫“水泥”）。
旧版按名称填的用量会被宽容解析静默记到其中一种材料。本版本用批次**留存的原 JSON**
（`batches.raw_json`）重做材料引用核对：

- **用量数组**按材料表顺序逐位识别（位置对应，同名不歧义）；
- **精确编号（`id`）优先**：引用恰好等于材料编号时直接命中，即使该字符串同时是另一材料的名称；
- 其余兼容写法（精确名称、忽略大小写/空格的归一化匹配、用量明细行的 `material`）
  必须**唯一匹配**；命中多个即判为歧义，返回**有歧义的配方、原引用、候选材料编号**
  （并标出旧解析器静默落点对应的材料列）。

两级阻断语义：

1. **勾选级**：当前勾选中仍有歧义配方时，本次分析返回 `status=selection_ambiguous`，
   **不给差额和复算 JSON**；盘查员取消勾选这些配方（可一键取消）后，同批其余配方立即恢复核算；
2. **整批级**：参考配方约束整批共用因子，**任一条参考引用有歧义**，或**旧批缺少留存原文**
   （`raw_json` 为空），该批任何分析都返回 `status=batch_halted`，整批停算。

核对结论按 `batch_id` 进程内缓存：**同批反复勾选不重读原文**；结论只对该批有效，
期间仍可上传新报换批。**新上传的 JSON 只要存在引用歧义就以 422 `ambiguous_references` 退回**
（响应带结构化核对结论），当前生效批次保持不变；修正为编号/顺序数组写法后即可正常入库。

网页工具栏提供两个一键演示批次（首启 `bootstrap` 也会把它们归档进 SQLite，但不切换生效批）：

- **🧪 旧批同名歧义演示**（`LEGACY-AMB-0001`，`sample/legacy_ambiguous.json`）：
  8 种材料中 `CEM-PO425` 与 `CEM-PC325` 同名“水泥”；`LEG-R1`（名称映射）、
  `LEG-R2`（明细行）按“水泥”引用均歧义，`LEG-R3~R6` 分别用精确编号/顺序数组/唯一名称，
  两条参考均无歧义。打开后全选即见阻断面板与候选编号；取消勾选 `LEG-R1/LEG-R2` 后
  立即恢复 4 套结果（其中 `LEG-R5/LEG-R6` 差额为 0 可并列最低）。
- **🧪 旧批缺原文停算演示**（`LEGACY-NORAW-0001`，`sample/legacy_missing_raw.json`）：
  模拟未留存原文的更早旧批，页面与 API 均表现为整批停算；此时点“载入内置样例”或上传
  干净新报即可换批恢复。

---

## 1. 数学模型

材料 `m` 的共用排放因子记为 `f_m`，满足闭区间 `lo_m ≤ f_m ≤ hi_m`。
配方 `k` 的每立方米用料向量为 `a_k`，总排放：

```
E_k(f) = Σ_m a_{k,m} · f_m
```

参考配方 `r`（用料 `b_r`，核证区间 `[L_r, U_r]`）要求：

```
L_r ≤ Σ_m b_{r,m} · f_m ≤ U_r      （所有参考配方同时满足）
```

因此可行因子集合 `F` 由材料区间与全部参考核证区间共同界定。对勾选集合 `S` 中的目标配方 `i`：

```
d_i* = min_{f ∈ F} ( E_i(f) − min_{j ∈ S} E_j(f) )
```

引入辅助变量 `δ`，等价为线性规划（SciPy `linprog` / HiGHS 求解）：

```
min δ
s.t. δ ≥ E_i(f) − E_j(f)        ∀ j ∈ S
     f_m ∈ [lo_m, hi_m]
     L_r ≤ b_r·f ≤ U_r           ∀ 参考配方 r
     δ ≥ 0
```

每套勾选配方**独立求解一次**，得到各自的最优因子向量 `f*`（不同配方的 `f*` 可以不同）；
页面与导出 JSON 同时给出该 `f*` 下所有入选配方的排放、逐项贡献与约束校验。

---

## 2. 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
```

启动后打开：

- 网页：<http://localhost:5000>
- 健康检查：<http://localhost:5000/healthz>
- 样例 JSON：<http://localhost:5000/sample.json>

容器启动时会自动初始化 SQLite（挂载卷 `carbon-data → /app/data`，重建容器不丢批次），
并把随仓库附带的 `sample/sample.json`（7 种材料、8 套配方、2 条核证参考）作为
**内置样例批次 `SAMPLE-0001`** 入库并设为唯一生效批次。打开网页即自动全选并算出 8 套结果。
启动引导同时把两个旧批核对演示（`LEGACY-AMB-0001`、`LEGACY-NORAW-0001`）归档入历史
但不切换生效批，需要时用工具栏按钮一键载入。

网页上还可以：

- **材料引用核对面板**：每个生效批次都附带基于留存原 JSON 的核对结论——同名材料组、
  有歧义配方/参考的原引用与候选编号；配方矩阵中同名列带“⚠ 同名”标记，歧义行高亮，
  旧解析静默记量的候选单元格以红框标出；
- **旧批核对演示**：工具栏“🧪 旧批同名歧义演示 / 🧪 旧批缺原文停算演示”一键换入内置旧批，
  可完整走查“全选被阻断（无差额/无复算 JSON）→ 取消勾选歧义配方 → 恢复核算”；
- **上传整批 JSON**：点击上传区/拖拽/选择文件，或展开“粘贴 JSON 文本上传”；
  新报有引用歧义时 422 退回并在页面列出候选，原生效批不变；
- **载入内置样例**：把样例作为一个新批次入库并生效（走完整上传校验链路）；
- **下载样例 JSON** 作为模板；
- **批次历史**：查看所有核算批次与唯一“生效中”标记（历史批次详情同样返回该批的核对结论）；
- 勾选/取消配方（防抖自动重算，也可点“重新计算差额”）、全选/清空；
- 每套结果展开“复算明细”：因子取值表、入选配方排放表、逐项贡献矩阵、参考区间校验；
- 复制单套复算 JSON，或导出全部结果 JSON。

> 换批语义：上传先在事务外完成解析与可行性（矛盾）判定，再在**一个 SQLite 事务**里
> 插入新批次并切换生效指针。数据矛盾（可行因子域为空）、格式错误或保存失败时，
> 接口返回 422/500 且**原生效批次保持不变**；WAL 模式保证换报写入期间查数请求照常服务。
> 任何分析请求都只读 `active_pointer` 指向的唯一生效批次，响应与页面均显示批次号。

---

## 3. 本地直接运行（无 Docker）

需要 Python 3.11+（开发验证使用 3.11；镜像使用 3.12）：

```bash
python3 -m pip install -r requirements.txt
python3 -m app.cli bootstrap          # 建表并播种样例（可选，Web 启动也会兜底）
# 方式 A：gunicorn（与容器相同的工厂命令）
CARBON_DATA_DIR=./data python3 -m gunicorn --bind 0.0.0.0:5000 \
    --workers 2 --threads 4 --timeout 180 'app.web:create_app()'
# 方式 B：Flask 开发服务器
CARBON_DATA_DIR=./data python3 -m flask --app app.web:create_app run --host 0.0.0.0 --port 5000
```

`CARBON_DATA_DIR` 可改 SQLite 目录，默认 `./data`（已在 `.gitignore`）。
其它命令：`python3 -m app.cli list` 查看批次。

---

## 4. 上传 JSON 格式

顶层对象：

| 字段 | 含义 |
|---|---|
| `materials` | 材料数组，≥1 种，每种含 `id`、`name` 与因子闭区间 |
| `recipes` | **1–80 套**合格配方，每套含 `id`、`name`、`usage`（每立方米用料，非负） |
| `references` | 参考配方数组（可为空），每条含 `usage` 与核证总排放闭区间 |
| `name`（可选） | 批次显示名称 |

推荐写法（与 `sample/sample.json` 一致）：

```json
{
  "name": "我的核算批次",
  "materials": [
    {"id": "cement", "name": "水泥", "unit": "kgCO2e/kg",
     "factor_min": 0.72, "factor_max": 0.95}
  ],
  "recipes": [
    {"id": "R1", "name": "C30", "usage": {"cement": 280}}
  ],
  "references": [
    {"id": "REF1", "name": "A 标段核证",
     "usage": {"cement": 300},
     "certified_min": 250, "certified_max": 310}
  ]
}
```

兼容写法（解析器对常见命名与结构做了别名兼容）：

- 区间：`"factor": [lo, hi]`、`"factor_range": {"min": lo, "max": hi}`、
  `factor_min/factor_max`、中英文键（`因子区间`、`下限/上限`、`核证区间` 等）；
- `usage`：① 与 `materials` 同序的数值数组 `[280, 60, ...]`（**按材料表顺序逐位识别**）；
  ② `{材料 id 或名称: 用量}` 对象（**精确 id 优先**；按名称匹配时若有多种材料同名则歧义）；
  ③ `[{"material": "cement", "quantity": 280}]` 明细（兼容引用同样须唯一匹配）；
- 顶层键也接受 `材料 / 合格配方 / 参考配方 / emission_factors / formulas` 等别名，
  或把整包放在 `data` / `batch` 信封里；
- 区间上下限必须满足 `下限 ≤ 上限`；配方超过 80 套、引用未声明材料、JSON 非法等均拒绝；
- **同名材料**：材料表允许同名（业务上可能是不同编号的两种材料），但任何按名称的引用
  若不能唯一确定材料，上传即判 `ambiguous_references` 退回；旧批分析时按第 0 节的
  两级阻断规则处理。

### HTTP API（均返回 JSON）

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 健康检查，回显当前生效批号 |
| `GET /api/active` | 当前唯一生效批次（摘要 + 归一化数据） |
| `GET /api/batches` | 批次历史（含 `is_active`） |
| `GET /api/batches/<id>` | 指定批次详情（历史只读） |
| `GET /sample.json` | 内置样例文件 |
| `POST /api/upload` | 上传整批：`application/json` 请求体，或 `multipart/form-data` 的 `file` 字段；引用歧义 → 422 `ambiguous_references`（`error.audit` 含歧义清单） |
| `POST /api/load-sample` | 把内置样例作为新批次入库并生效 |
| `POST /api/load-legacy-ambiguous` | 载入同名材料歧义旧批 `LEGACY-AMB-0001` 并生效（演示取消勾选恢复） |
| `POST /api/load-legacy-missing-raw` | 载入缺原文旧批 `LEGACY-NORAW-0001` 并生效（演示整批停算） |
| `POST /api/analyze` | `{"selected": [0, 2, "R-C40-01"]}`（下标或配方 id，可混合、自动去重排序） |

`GET /api/active` 与 `GET /api/batches/<id>` 的 `batch` 中额外返回：

- `raw_retained`：该批是否留存原始 JSON 文本；
- `audit`：引用核对结论（`materials` 材料表、`duplicate_name_groups` 同名组、
  `recipes[]/references[]` 每套的 `usage_form/status/findings[]`，
  finding 含 `reference` 原引用、`code/basis`、`candidate_ids/candidates` 候选编号、
  `assigned_index` 旧解析静默落点；以及 `recipe_ambiguity_indexes`、
  `reference_ambiguity_indexes`、`halted/halt_reasons`）。

`POST /api/analyze` 三种结局：

1. 正常：`status="ok"`，字段同下（`results[]` 每套含 `gap`、`optimal_gap`、`tie`、
   `factors[]`、`factor_checks[]`、`emissions[]`、`contributions[][]`、
   `min_emission`、`min_positions`、`reference_checks[]`）；
2. 勾选歧义：HTTP 200，`status="selection_ambiguous"`、`blocked=true`，
   `block.recipe_indexes` 与 `block.recipes[]` 给出歧义配方/原引用/候选编号，
   **响应中没有 `results`/`gap`**；
3. 整批停算：HTTP 200，`status="batch_halted"`，`block.code` 为
   `missing_raw_original` / `ambiguous_reference` / `raw_unparseable` 等，
   `block.reference_holders[]` 给出问题参考配方，同样**没有 `results`**。

分析响应关键字段（正常结局）：`batch_no`（本次使用的生效批次号）、`results[]`，每套含
`gap`（可复算的最小差额）、`optimal_gap`（LP 目标值）、`tie`（差额为 0/可并列）、
`factors[]`（达到差额的因子）、`factor_checks[]`（区间校验）、
`emissions[]`（各入选配方排放）、`contributions[][]`（逐项用量×因子）、
`min_emission`、`min_positions`、`reference_checks[]`（核证区间校验）。

错误约定：`400 bad_json/bad_selection/empty_upload`、
`422 invalid_data/contradiction/ambiguous_references`（数据问题，原批次保留；
`ambiguous_references` 的 `error.audit` 为结构化核对结论）、
`500 save_failed/analysis_failed`（保存失败已回滚，原批次保留）、
`503 no_active_batch`、`413` 超过 32 MiB。

---

## 5. 目录结构

```
.
├── app/
│   ├── schema.py           # 宽容解析/归一化/校验（≤80 套等业务规则）
│   ├── reference_audit.py  # 留存原 JSON 的材料引用核对：同名歧义/候选编号/两级阻断/按批缓存
│   ├── optimizer.py        # 可行域检查 + 最小差额 LP（SciPy/HiGHS）
│   ├── db.py               # SQLite  schema、批次事务、raw_json 原文、生效指针、审计记录
│   ├── services.py         # 上传换批/歧义退回/演示旧批/播种/分析编排与错误码
│   ├── web.py              # Flask 工厂与路由
│   └── cli.py              # `python -m app.cli bootstrap|list`（bootstrap 同时归档演示旧批）
├── templates/index.html
├── static/styles.css, static/app.js   # 原生 JS 单页，无 CDN 依赖
├── sample/sample.json                 # 随网页附带的干净样例（7 材料/8 配方/2 参考）
├── sample/legacy_ambiguous.json       # 旧批同名材料歧义演示原文（LEGACY-AMB-0001）
├── sample/legacy_missing_raw.json     # 旧批缺原文演示载荷（LEGACY-NORAW-0001，入库 raw_json=NULL）
├── scripts/selftest.py                # 161 项自动化自测
├── scripts/jsdom_smoke.cjs            # 38 项 jsdom 网页交互冒烟（需 jsdom，对接运行中的服务）
├── Dockerfile, docker-compose.yml, docker-entrypoint.sh, requirements.txt
└── README.md
```

---

## 6. 自测与验证

### 已自动化并通过（`python3 scripts/selftest.py`，161 项断言全过，退出码 0）

在原有 114 项覆盖（样例解析、别名/多写法、手工 LP 精确值、矛盾识别、Flask test client +
临时 SQLite 全链路、保存失败保旧批、3 线程读 + 1 线程换批并发、`node --check`）基础上，
新增第 7 组共 47 项断言，覆盖本次歧义需求：

- 引用解析规则：同名组候选编号、名称映射与明细行两种写法判歧义、原引用与候选下标、
  旧解析静默落点 `assigned_index`、顺序数组按位识别、唯一名称匹配、未声明引用、
  **精确 id 优先于重名名称**、忽略大小写归一化多匹配判歧义；
- 内置 `legacy_ambiguous.json` 原文核对：恰好 `LEG-R1/LEG-R2`（#0/#1）歧义、
  候选 `CEM-PO425/CEM-PC325`、两条参考无歧义、批次不 halt；缺原文结论
  `missing_raw_original` + `halted`；
- HTTP/服务全链路（临时库 + Flask test client）：`/api/active` 附 audit；
  两个演示端点 201 并切换生效批；全选 6 套返回 `selection_ambiguous` 且响应无
  `results`/`gap` 字段；只勾 `[2,3,4,5]` 恢复 4 套且差额自洽；混合勾选只列被勾中的歧义套；
  审计缓存命中（替换 `audit_raw_text` 计数为 0，证明同批反复勾选不重读原文）；
  缺原文批任意勾选返回 `batch_halted`；停算期间上传干净样例换批成功且新批核对干净；
  历史详情中 `LEGACY-AMB-0001` 结论随批保留；歧义 JSON 与 multipart 上传均 422
  `ambiguous_references` 且带 audit、生效批不变；修正为编号/数组后上传 201 且全选 6 套出结果；
  参考配方同名歧义（直插旧批）使干净勾选也整批 `batch_halted/ambiguous_reference`；
  演示载入幂等。

### 额外的真实运行验证（在本开发沙箱中实际执行）

- 用与容器相同的命令 `CARBON_DATA_DIR=/tmp/carbon-run-data python3 -m gunicorn
  --bind 127.0.0.1:5055 --workers 1 --threads 4 'app.web:create_app()'` 起真实 HTTP 服务
  （依赖按 `requirements.txt` 同版本安装：Flask 3.0.3 / scipy 1.14.1 / gunicorn 23.0.0，
  Python 3.11），并先执行 `python3 -m app.cli bootstrap` 验证首启播种 + 两个演示旧批归档；
- `curl` 走查完整业务流：`/healthz` 回显 `SAMPLE-0001`；载入 `LEGACY-AMB-0001` 后
  全选分析返回阻断与候选编号（`LEG-R1/LEG-R2` 原引用 `水泥` →
  `CEM-PO425/CEM-PC325`，静默落点第 2 列）；取消 #0/#1 后 `[2,3,4,5]` 得到
  `LEG-R3 gap≈5.2935`、`LEG-R4 gap≈56.5836`、`LEG-R5/R6 gap=0（tie）`，
  参考区间校验全部满足；载入 `LEGACY-NORAW-0001` 后分析为 `batch_halted/missing_raw_original`；
  歧义原文上传返回 422 `ambiguous_references`，生效批保持不变；
- 用 jsdom 24 加载**真实 `templates/index.html` + 服务端实际分发的 `/static/app.js`**
  对接上述 gunicorn 服务，执行 38 项交互冒烟全部通过、**全程无页面脚本错误**：
  初始样例 8 套结果；点“旧批同名歧义演示”后阻断面板/候选表/矩阵高亮
  （2 个 `row-ambiguous`、2 个 `mat-dup` 表头、`cell-assigned` 红框、歧义徽标）；
  “一键取消勾选”恢复 4 套且计数 4/6；手动重新勾选 `LEG-R1` 再次阻断（只列 1 套）、
  再点行取消后恢复；展开复算明细并复制复算 JSON 成功 toast；
  “缺原文停算演示”显示 halt 面板；停算中点“载入内置样例”换报恢复 8 套；
  粘贴歧义新报上传后 `#rejectAuditPanel` 渲染候选编号且提示沿用原批、批号不变。
  该冒烟已固化为 `scripts/jsdom_smoke.cjs`（需自行 `npm install jsdom@24`；
  服务在 5000 端口时直接 `node scripts/jsdom_smoke.cjs`，否则用
  `SMOKE_BASE=http://127.0.0.1:5055 node scripts/jsdom_smoke.cjs`）；
- `node --check static/app.js` 通过；`docker-compose.yml` 通过 YAML 解析与结构核对
  （服务/端口/命名卷/健康检查齐全）；`docker-entrypoint.sh` 通过 `sh -n` 语法检查；
- 既有满规模性能结论不变：80 套配方 × 12 材料 × 4 参考、全选求解 80 个 LP 约 0.18 秒；
  新增核对为 O(引用数 × 材料数) 的纯内存解析，开销可忽略。

### 已实现（对照需求）

- Flask 网页 + SQLite 核算批次持久化（`raw_json` 留存每批原文）；Docker Compose 一键启动；
  网页附干净样例（仓库文件 + 首启自动播种 + 页面按钮/下载）与两个旧批核对演示；
- **用留存原 JSON 核对材料引用**：数组按材料表顺序识别、精确编号优先、其余兼容写法须唯一匹配；
  明确指出有歧义的配方、原引用与候选编号（含旧解析静默落点列）；
- **勾选级恢复**：勾选中仍有歧义时不给差额和复算 JSON（200 结构化阻断），
  取消勾选（手动/一键）后同批其余配方正常比较；
- **整批停算**：任一参考配方引用歧义、或旧批缺原文/原文损坏，该批所有分析停算；
- **新报歧义退回**：上传链路在矛盾判定与换批事务之前做引用核对，422 并回传 audit，
  当前生效批不变；修正写法可正常换批；
- **结论按批有效 + 缓存**：核对结论随批次存储/返回，`batch_id` 级进程缓存使同批反复勾选
  不重读原文；停算/歧义期间仍可上传换报；
- 既有能力完整保留：JSON 宽容解析与 ≤80 套强校验、因子区间 + 参考核证区间共同界定可行域、
  上传即矛盾判定、逐套最小差额 LP、零差额并列、最优因子/校验/排放/逐项贡献/复制与导出、
  唯一生效指针与事务化换批、WAL 并发读、审计表。

### 未完成 / 环境限制（如实说明）

- 本沙箱**没有 Docker 守护进程、也没有 docker CLI 与 root**，因此未在此处实际执行
  `docker compose build/up`；已用与容器相同的 gunicorn 工厂命令、相同依赖版本
  （Flask 3.0.3 / scipy 1.14.1 / gunicorn 23.0.0；本机 Python 3.11，镜像为
  `python:3.12-slim`，这些依赖均提供 cp312 wheel）完成等价运行验证，
  Compose YAML 与 entrypoint 语法已校验，Dockerfile 拷贝清单包含新增的
  `app/reference_audit.py` 与 `sample/legacy_*.json`；
- 没有可用的无头浏览器，未做真实浏览器截图/视觉走查；前端交互由 jsdom 级
  DOM 冒烟（38 项，含真实服务端脚本）覆盖，CSS 实际渲染未在浏览器中目视；
- 按任务范围未实现登录鉴权、多用户与批次手动回切 UI（历史只读；
  演示按钮可把两个内置旧批切为生效批，失败自动保留原批次已满足“沿用原批次”语义）；
- 求解使用 SciPy/HiGHS 双精度线性规划；若上传数值量级极端（如 1e12 以上），
  建议先做单位归一化，当前容差面向常规 kg/m³、kgCO₂e/kg 量级；
- 审计缓存为单进程内存缓存（gunicorn 多 worker 各自缓存），批次不可变故无一致性问题；
  若未来允许原地修改批次，需要同步失效缓存。

# DMS 数据同步控制台与区域报表

本仓库隶属 **猛士售后智能管理** 平台，同时承载 **DMS 数据同步控制台（系统数据中台，`:9003`）** 与 **区域报表（`reportdb`，`:9013`）**：

- **DMS 数据同步控制台（`:9003`）**：全平台唯一托管 DMS 浏览器登录会话、会话保活、自动补登录与全系统 DMS 定时采集任务的数据中台，覆盖：
  - 每日 **08:30** 自动同步区域报表 7 表与保养提醒任务（供区域报表与 VIP 保养提醒消费）；
  - 每日 **09:50 / 16:50** 自动同步近 30 天事故维修工单（供事故车提醒消费）；
  - 每周定时（每周一 **03:30**）自动同步 DMS **车主档案（客户信息）、车辆档案与客户车辆关系**三表，供 **门店与用户分群（`:9016`）** 及 NSS 消费；
  - 通过共享中台目录 `MHERO_DMS_DATA_DIR` 与开放接口 `/api/v1/*` 分发标准化数据；后台全自动定时运行，**控制台前端已全面取消手动同步/刷新按钮**，并接入 **HeroClaw 统一通知管理（`/notifications`）**。
- **区域报表（`reportdb`，`:9013`）**：全国、区域与单店售后指标总览、明细数据、猛士周报及修正结果（原豁免）/ 整车剔除审批；接入全平台统一 `mh_sso` 认证与五级角色体系、HeroClaw 带一键审批交互按钮的飞书卡片、一店一路由 / 一车一路由直链穿透与固定浮层 `MheroFeedback` 反馈。
- **本地网页 / 桌面模式**：FastAPI 上传生成（`:8000`）与 `pywebview` 封装。

> 工具集总览 / 文档地图 / 依赖关系：[m-hero](https://github.com/kaisonlau8/m-hero)

| 项 | 值 |
|----|-----|
| DMS 数据同步控制台 | `http://127.0.0.1:9003` |
| 区域报表 | `http://127.0.0.1:9013` |
| 黄页（本地） | `http://127.0.0.1:9004` |
| 猛士联络人（本地） | `http://127.0.0.1:9015` |
| 门店与用户分群（本地） | `http://127.0.0.1:9016` |
| HeroClaw 通知中心（本地） | `http://127.0.0.1:9017` |
| DMS 会话与数据中台 | 本系统唯一托管 DMS 会话，向区域报表 / VIP / 事故车 / NSS / 门店与用户分群分发数据 |

## 文档导航

- 工具集：[m-hero](https://github.com/kaisonlau8/m-hero) · [共享浏览器](https://github.com/kaisonlau8/m-hero/blob/main/docs/SHARED_DMS_BROWSER.md)
- [区域报表架构与口径文档](docs/REPORTDB.md)
- [使用文档](docs/usage.md)
- [开发文档](docs/development.md)
- [打包与发版文档](docs/release.md)

如果只是第一次使用，建议先看“使用文档”。

如果要改需求、换模板、加规则、重新打包，建议先看“开发文档”和“打包与发版文档”。

## 项目能力

- 自动识别 7 份源报表文件，忽略每天变化的导出时间后缀。
- 自动清空并重写模板中的以下工作表：
  - `备件库存明细`
  - `招揽实施率`
  - `首保`
  - `二保`
  - `新保`
  - `续保`
- 模板包含 11 个工作表，其中公式驱动的工作表会自动重算：
  - `直营店指标` — 直营门店各项指标汇总
  - `区域指标排序` — 各区域指标排名
  - `直营店指标排序` — 直营门店指标排名
  - `总表` — 区域级指标汇总
  - `常备件备库率` — 经销商备库率明细（113 家经销商，7 个区域）
- 自动处理三条业务特殊规则：
  - “去年同期交付未新保车辆”会在 `E/F` 之间补 1 列空白后再写入 `续保`
  - “门店备件库存导出”的 `M` 列会转成数字格式
  - “首保”工作表的 `H` 列不再直接使用源报表结果，而是按 `I` 列“实际首保日期”是否有值判断为“是/否”
- 导出文件名自动命名为 `区域各指标情况一览MMDD.xlsx`
- 支持内置模板，也支持用户临时上传新的模板文件

## 快速开始

### 方式一：本地网页模式

```bash
cd /Users/i/myCode/m-hero/mhero_district_form
chmod +x start.command
./start.command
```

启动后打开：

- [http://127.0.0.1:8000](http://127.0.0.1:8000)

### 方式二：开发环境手动启动

```bash
cd /Users/i/myCode/m-hero/mhero_district_form
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 方式三：构建 macOS 桌面应用

```bash
cd /Users/i/myCode/m-hero/mhero_district_form
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install pyinstaller
python build_macos_app.py
```

构建结果：

- `dist/区域报表自动生成.app`
- `dist/mhero-district-form-macos-arm64.zip`

## 仓库结构

```text
app/
  assets/
    report_template.xlsx      默认模板
  static/
    index.html                页面结构
    app.js                    前端交互与上传/下载逻辑
    styles.css                页面样式
  main.py                     FastAPI 入口
  processor.py                Excel 处理核心逻辑
  runtime.py                  资源路径定位
desktop_app.py                macOS 桌面入口
build_macos_app.py            本地打包脚本
.github/workflows/release.yml GitHub Actions 打包与 Release 上传
```

## DMS 数据同步控制台（`:9003`）与定时自动采集

依赖共享浏览器会话：`DFMC_DMS_SESSION_HOME=/Users/i/dms-shared-session`（生产环境由统一守护进程维持会话保活与自动补登录）。

### 全平台统一 DMS 定时同步任务清单

共享时刻表：`$DFMC_DMS_SESSION_HOME/.runtime/crawl_schedule.json`  
完整说明：[m-hero/docs/SHARED_DMS_BROWSER.md](https://github.com/kaisonlau8/m-hero/blob/main/docs/SHARED_DMS_BROWSER.md)

| 任务 | 自动同步计划 | 消费系统 | 说明 |
|------|--------------|----------|------|
| 区域报表 7 表与保养提醒任务 | **每日 08:30** | 区域报表（`:9013`）、VIP 保养提醒 | 采集 7 份源表并更新日报/数据中台快照 |
| 事故维修工单（近 30 天） | **每日 09:50 / 16:50** | 事故车提醒 | 自动同步工单明细并发布至中台目录 |
| 车主档案 / 车辆档案 / 客户车辆关系三表 | **每周一 03:30** | 门店与用户分群（`:9016`）、NSS | 每周定时自动采集并触发分群中台刷新（亦支持后台导入本地表格） |

- 控制台前端全面采用**全自动定时运行**模式，**已取消前端「立即同步」「手动触发」「刷新」等手动同步按钮**，页面干净展示各业务数据集的自动同步周期、最新自动同步时间、记录规模、报表周期配置与最近执行摘要；
- 后台定时调度（`cron` / `launchd`）及命令行维护入口保持 100% 正常运行；
- 强刷保护：08:27 起禁强刷（`pre_minutes=3`），采集登记结束后恢复；若未开跑最长禁刷约 45 分钟（`await_start_minutes`）；各任务错峰运行避免并行导出。

| 项 | 值 |
|----|-----|
| 本地控制台 | `http://127.0.0.1:9003` |
| 通知管理 | `http://127.0.0.1:9003/notifications`（接入 HeroClaw 统一配置规则与全国收件人） |
| 联系人 | `http://127.0.0.1:9003/contacts`（门店联系人严格只读，同步自「猛士联络人 `:9015`」；列表仅展示姓名） |
| 报表下载 | `/api/report/latest` |

```bash
# 控制台：查看自动同步状态、配置报表周期与通知管理
./run.sh --console
# http://127.0.0.1:9003

# 命令行运行完整流水线（采集 7 份源表 → 生成区域报表）
./run.sh --pipeline --year 2026 --quarter 3

# 命令行仅用已下载文件生成报表
./run.sh --pipeline --skip-crawl
```

定时任务（`launchd` / 生产 `cron`）：

- `com.mhero-district-form.web` — 控制台常驻 `:9003`
- `com.mhero-district-form.pipeline` — 每天 **08:30** 跑 `run_pipeline.py`（读取 `config/crawl_settings.json` 的年/季度）
- `com.cloudflare.cloudflared.m-hero-district-form` — Tunnel 转发（公网域名仅放本机/服务器配置，不写入仓库）

同步结果、日报生成与会话异常告警统一接入 **HeroClaw 通知管理（`/notifications`）**，由 HeroClaw（`:9017`）下发带交互按钮的飞书卡片（含「查看同步状态」主按钮，成功时附带「查看区域报表」与「下载报表」按钮），并支持在通知管理页维护全国收件人（所有界面一律展示人员姓名、不展示手机号）。公网跳转根地址由环境变量 `MHERO_PUBLIC_BASE_URL`（如 `https://<your-hostname>`）配置，敏感凭据仅放本地 `.env`。

产物目录：`download/`（源表）、`output/`（`区域各指标情况一览MMDD.xlsx`）。

## 当前发布说明

- GitHub Release 中已经提供可下载的 macOS 安装包
- 当前产物是未签名应用
- 当前默认面向 Apple Silicon `arm64`

如果 macOS 首次打开时提示来源未知，可在 Finder 中对应用执行“右键 -> 打开”。

## 后续维护建议

后续如果需求变化，通常只需要优先关注以下文件：

- 业务映射或输出规则：`app/processor.py`
- 页面交互：`app/static/app.js`
- 桌面保存逻辑：`desktop_app.py`
- 打包产物命名：`build_macos_app.py`
- 自动发版：`.github/workflows/release.yml`

详细说明见：

- [开发文档](docs/development.md)
- [打包与发版文档](docs/release.md)


## 区域报表（`reportdb`，`:9013`）

`reportdb/` 将「区域各指标情况一览」的 5 张汇总表、门店指标、6 份源明细表与猛士周报转为 SQLite 计算 + FastAPI 网页服务（`MHERO_REPORT_ENGINE=reportdb` 为现行生产引擎，Excel 模板路径保留作历史对照与对账基准）：

- **统一认证与五级权限体系**：
  - 接入全平台统一 `mh_sso`（默认飞书验证码 OTP 登录，底部支持切换「通过飞书登录」一键登录与「通过密码登录」；首次注册尚未设置密码的新用户携带 `npw=true` 时自动拦截至 `/_auth/set-password` 完成设密，API 返回 `403 password_setup_required`）；
  - 执行全平台五级角色权限：**超级管理员（`admin`） / 只读管理员（`readonly_admin`） / 督导（`supervisor`） / 门店（`store`） / 用户（`user`）**，实时读取共享权限策略 `permissions-policy.json`；
  - 原本地用户管理 `/admin/users` 已停用全部写操作（返回 `403`），访问 `GET /admin/users*` 自动 `302` 跳转至黄页 **「权限与账号管理中心（`/admin/accounts`）」**。
- **豁免（修正结果）与整车剔除审批 + HeroClaw 交互卡片**：
  - 接入 HeroClaw 通知管理（`/notifications`），督导提交修正结果或整车剔除申请后，自动向管理员下发带 **`同意`（`primary`） / `驳回`（`danger`） / `查看详情`（`default`）** 3 枚结构化按钮的飞书卡片；
  - 「同意 / 驳回」直达签名一键审批落地页（`/admin/{exemptions,exclusions}/{id}/quick-action`，双重校验超级管理员登录态与 HMAC-SHA256 签名令牌；GET 只读防预加载误写库，POST 落库审批并自动回发带「查看审批结果」「查看区域报表」按钮的结果卡片）；区域日报/周报更新卡片附带「查看区域报表」主按钮。
- **一店一路由 / 一车一路由直链穿透与主数据协同**：
  - 门店、大区与服务督导主数据实时只读同步自 **猛士联络人（`:9015`）**，不在在网名单内的门店不计入指标；
  - 支持一店一路由（`/stores/{code}` 顶部集成 7 系统跨系统切换栏，可直达联络人、分群档案、超时、NSS、事故车、VIP 等）与一车一路由（明细/审批页 VIN 与车主直链 **门店与用户分群（`:9016`）** 专属档案页）。
- **脱敏、展示与交互规范**：
  - 明细展示与导出仅对 11 位手机号与 18 位身份证号脱敏；全系统员工、申请人、审批人及收件人界面**一律展示用户姓名，不展示手机号**；
  - 全站已移除手动同步/刷新按钮，所有操作结果提示与二次确认均采用固定浮层 `MheroFeedback`（零布局挤压、零滚动跳动）。

```bash
python -m reportdb.migrate                                   # 建库 + 初始化基础表结构
python -m reportdb.ingest --dir download --date 2026-10-09   # 7 份源报表入库并重算
python -m reportdb.webapp --port 9013                        # 启动区域报表 Web + /api（全站鉴权）
REPORTDB_SKIP_PARITY=1 pytest -q                             # 运行单测（跳过耗时逐格对账用例）
```

详细口径、表结构、审批流与对账方法见 [docs/REPORTDB.md](docs/REPORTDB.md)。

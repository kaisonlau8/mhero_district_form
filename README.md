# DMS 数据同步控制台与区域报表

本仓库同时承载 **DMS 数据同步控制台（系统数据中台，`:9003`）** 与 **区域报表（`:9013`）**：

- **DMS 数据同步控制台（`:9003`）**：唯一托管 DMS 浏览器登录会话、会话保活、自动补登录与全系统 DMS 数据采集任务（08:30 区域报表 7 表与保养提醒任务、09:50 / 16:50 事故维修工单），并通过共享中台目录 `MHERO_DMS_DATA_DIR` 及开放接口 `/api/v1/*` 向各业务系统提供标准化数据。
- **区域报表（`:9013`）**：全国与各区域售后指标总览、明细与豁免审批。
- **本地网页 / 桌面模式**：FastAPI 上传生成（`:8000`）与 `pywebview` 封装。

> 工具集总览 / 文档地图 / 依赖关系：[m-hero](https://github.com/kaisonlau8/m-hero)

| 项 | 值 |
|----|-----|
| DMS 数据同步控制台 | `http://127.0.0.1:9003` |
| 区域报表 | `http://127.0.0.1:9013` |
| 黄页（本地） | `http://127.0.0.1:9004` |
| DMS 会话与数据中台 | 本系统唯一托管 DMS 会话，向 VIP / 事故车 / 区域报表 / NSS 分发数据 |

## 文档导航

- 工具集：[m-hero](https://github.com/kaisonlau8/m-hero) · [共享浏览器](https://github.com/kaisonlau8/m-hero/blob/main/docs/SHARED_DMS_BROWSER.md)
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

## DMS 自动爬取 + 每天 08:30 出报表

依赖共享 Chromium 会话（与事故车/VIP 相同）：`DFMC_DMS_SESSION_HOME=/Users/i/dms-shared-session`。浏览器需已登录 DMS。

### 时刻表与强刷保护

共享时刻表：`$DFMC_DMS_SESSION_HOME/.runtime/crawl_schedule.json`  
完整说明：[m-hero/docs/SHARED_DMS_BROWSER.md](https://github.com/kaisonlau8/m-hero/blob/main/docs/SHARED_DMS_BROWSER.md)

| id | 计划时间 | owner | 说明 |
|----|----------|--------|------|
| `district-form` | **08:30** | `mhero_district_form` | launchd `com.mhero-district-form.pipeline` |

- **08:27** 起禁强刷（`pre_minutes=3`），爬取登记结束后恢复
- 若 08:30 后未开跑，最长禁刷约 45 分钟（`await_start_minutes`）
- 每次爬取结束后在当前标签打开 `https://m-dms.dfmc.com.cn/` 做一次整页跳转
- 错峰：VIP 09:00、事故车 10:00 / 17:00 — 勿并行导出

| 项 | 值 |
|----|-----|
| 本地控制台 | `http://127.0.0.1:9003` |
| Tunnel | `m-hero-district-form` → `:9003`（hostname 仅写本机） |
| 导出 | 完整公式版 Excel（`/api/report/latest`） |

```bash
# 控制台：配置年份/季度、上传默认模板、手动触发流水线
./run.sh --console
# http://127.0.0.1:9003

# 手动跑完整流水线（爬 7 份源表 → 生成区域报表）
./run.sh --pipeline --year 2026 --quarter 3

# 仅用已下载文件生成报表
./run.sh --pipeline --skip-crawl
```

定时任务（launchd）：

- `com.mhero-district-form.web` — 控制台常驻 `:9003`
- `com.mhero-district-form.pipeline` — 每天 **08:30** 跑 `run_pipeline.py`（读取 `config/crawl_settings.json` 的年/季度）
- `com.cloudflare.cloudflared.m-hero-district-form` — Cloudflare Tunnel

报表生成后（成功或失败）会通过飞书群机器人 Webhook 推送卡片；成功时可点「下载报表」。不发给门店。控制台「联系人」页只维护全国收件人，成功或失败时私聊同一张卡片，有 Excel 时附上文件。
下载链接前缀由 `.env` 的 `PUBLIC_BASE_URL` 配置（勿把生产域名写进仓库示例以外的提交）。私聊使用 HeroClaw 的 `APP_ID` / `APP_SECRET`，只放本地 `.env`。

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


## 区域报表（reportdb，系统计算；Excel 为默认旧路径）

`reportdb/` 把「区域各指标情况一览」的 5 张汇总表从 Excel 模板公式改为 SQLite 计算，并给每张表、每份明细一个独立网页（FastAPI）。
默认 Excel 流程不受影响。设 `MHERO_REPORT_ENGINE=reportdb` 后，日报改由系统入库、计算并导出（取代 Excel 模板公式，下线模板管理，飞书推送格式不变，详见 docs/REPORTDB.md 第 7c 节）；出口车等可按规则/督导申请从分子分母剔除。`MHERO_REPORTDB=1`（默认关闭）时，每天抓取、出 Excel、飞书推送都照旧做完后，会多一步：同步门店并把当天 7 张表存进区域报表、重算汇总，网页显示当天数据；失败只记日志。门店以多维表格为准，不在表内的门店不计入任何指标；网页需登录。

```
python -m reportdb.migrate                                   # 建库 + 从模板种子初始化门店/区域/备件清单
python -m reportdb.ingest --dir download --date 2026-10-09   # 7 份源报表入库并重算
python -m reportdb.users create-admin --username admin        # 创建首个管理员（交互输入密码）
python -m reportdb.webapp --port 9013                        # 网页 + /api（全站需登录）
python -m pytest                                             # 测试（对账测试约 40 秒/项，REPORTDB_SKIP_PARITY=1 可跳过）
```

口径、表结构、访问保护、对账方法见 [docs/REPORTDB.md](docs/REPORTDB.md)。

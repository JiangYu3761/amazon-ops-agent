# HOMA · 亚马逊运营工作台

源码主仓库：[JiangYu3761/amazon-ops-agent](https://github.com/JiangYu3761/amazon-ops-agent)。后续开发、代码同步和服务器升级以本仓库的 `main` 分支为准。

以产品型号为主线的运营项目工具。**v0.4仍不是全自动亚马逊运营Agent**；详细功能边界与验证记录见 [需求覆盖表](docs/requirements-coverage.md)，网页“功能覆盖与系统设置”也逐项列明。

新增 API 自动同步与统一经营计算：SP-API 逐日销售／流量、FBA 库存、Ads SP 商品报表只读适配器，持久队列、后台调度、参数版本与来源校验；九板块显示可计算指标及缺失依据。真实店铺授权待配置，SB／SD、实际净利润与售后队列尚未接入，详见 [数据自动化说明](docs/data-automation.md)。

广告日跟进和周复盘可使用离线分析工具 R2。它可读取 SP 推广商品原件，分解成熟窗口的 ACOS 变化。具备相应来源时，还可核查批量搜索词、连续转化监测、新客成本、预算组合、实验及候选规则的留出表现。运行入口、输入样例和验收方法见[广告算法说明](tools/ads_science/README.md)。

## 当前界面

- 「运营工作台 → 销量监控」按站点业务日自动巡检每个 SKU。打开异常可查看实际值、历史基线和排查证据，并直接进入对应板块。7 天和 28 天复盘汇总异常天数、首次出现日期、已核实板块和待跟进事项。[销量巡检规则](docs/data-automation.md#每日销量巡检)

- 全流程 SOP 事项详情升级为逐阶段审批单，包含业务表单、完整审批链、每阶段人员与计划／预计／实际时间、退回修订、附件及历史快照；入口保留产品和筛选上下文。见 [审批单说明](docs/approval-workflows.md)。

- 新增「流程协作」：可点击流程图、时间/地点/人员、动态填写项目、附件上传、指定人员会签/或签/顺序审核、版本和操作记录。只有流程管理员可配置字段与审核人。首次管理员设置与具体边界见 [流程协作说明](docs/process-collaboration.md)。
- 多产品 × 店铺、合规、Listing、广告、备货、活动、财务、售后、复盘九个板块的进度矩阵。
- 共享79项SOP；清单与看板；按状态、负责人、阶段、关键词筛选。
- 独立“产品交付清单”：四大分类 → 具体工作项与预期交付 → 对应文件链接；按型号查看文件准备情况和阶段状态，支持多个链接、版本历史、缺件筛选与CSV导出。
- 任务自建、责任分配、依赖、文字/链接证据与审批；更改交付要求后旧审批失效。
- 活动月历与任务截止日、成员工作负载、待审批队列。
- 销售/广告/库存/成本CSV：下载模板、先校验、预览有效行和错误行、再提交导入。
- 竞品监控支持五站点的搜索词、ASIN 与商品链接。每四小时按固定邮编采集，可回看变化、分派复核和创建任务。新增美国站三词前 17 页预设、逐页检查、当次完整截图与页面摘录、包含失败和未采页的 CSV 导出。服务器和运营电脑的可见浏览器共用原数据库保存证据。[运营上手说明](docs/amazon-search-monitor-quickstart.md) · [竞品监控说明](docs/competitor-monitor.md) · [本地浏览器配置与两页试采](docs/competitor-local-browser.md)
- 常驻Agent入口；默认型号+页面+筛选范围；示例使用规则摘要，服务端可配置外部模型。
- 「备货与库存」支持分批发货计划：按 SKU 的逐日预计销量、已排货与分次上架计算每批建议新增件数，显示首批可售前和下批延迟上架的缺口。[批次测算口径](docs/data-automation.md#分批备货)
- 登录后，经营指标由后端统一计算，支持日期范围、公式与输入查看；管理员可在系统设置配置数据源及补货／广告目标参数。SP 广告花费率与全渠道 TACOS、贡献估算与净利润分开说明。

## 运行模式

**桌面应用**。安装「HOMA 运营工作台」后，双击图标即可在独立窗口使用全部运营模块。可以连接本机或团队服务，也可以打开随应用提供的本机示例。[桌面版安装与启动说明](docs/desktop.md)

**静态预览**：无构建依赖。只使用当前浏览器的示例工作空间，顶部一直显示来源。内置的G11、S-CK024和HOMA Loom进度、成员与曲线是示例，不代表实际经营状态。旧浏览器演示数据保留在原存储键，本版使用独立的`homa.ops.workspace.v4`键。

```bash
cd frontend
python3 -m http.server 8080
```

Sites打包：`python scripts/build_frontend.py` 生成 `dist/`，不在静态托管内运行Python服务或PostgreSQL。

**完整后端**：FastAPI + PostgreSQL 16。环境依赖安装由Dockerfile完成。

```bash
cp .env.example .env
# 修改数据库密码，并同步DATABASE_URL。不要提交.env。
docker compose up --build -d
```

工作台地址为 `http://localhost:8080`，API 文档在 `http://localhost:8000/docs`。默认数据库只在 Compose 内部网络开放。本地浏览器模式通过附加 Compose 文件将数据库绑定到部署机的回环地址。已有数据库升级后须运行 `sh scripts/migrate.sh`。新建产品生成 79 项 SOP。旧模板可点击“补全新版SOP”，按旧任务映射保留证据和状态。

流程协作已提供个人登录、管理员配置权限和指定人员填写/审核。旧任务配置接口也要求管理员登录；已启用协作的节点通过流程接口处理。其他经营 API 尚未具备完整访问隔离；团队正式使用前仍应放在已有的私有访问网关后。系统升级沿用流程管理员的登录权限。具体权限边界见上面的流程协作说明。

## Agent页面范围

默认只传当前型号、当前页面及其任务筛选，不传其他页面数据。切换页面或型号切换对话范围；对话ID与产品绑定，拒绝跨产品复用。

显式范围：`@全局`、`@流程`、`@交付清单`（或`@资料`）、`@销量`、`@店铺`、`@页面`、`@广告`、`@库存`（或 `@备货`）、`@活动`、`@利润`、`@售后`、`@合规`、`@竞品`（或 `@排名`）、`@建议`、`@导入`、`@团队`。

服务端环境变量：

```env
LLM_API_BASE=https://api.openai.com/v1
LLM_API_KEY=
LLM_MODEL=
```

密钥不放在网页中。兼容Chat Completions接口，不保证所有模型都接受相同参数。外部模型与Amazon API尚未实机验收。

## 产品交付清单

选择型号后，按“店铺运营、Listing与素材、广告运营、供应链与交付”四类查看同一套79项SOP。表格前三列固定为大分类、具体工作项/预期交付、对应文件链接；后面显示准备情况、工作阶段状态与负责人。原九个专业工作台继续保留。

一项工作可以关联多个现有文件或文件夹，记录名称、版本、准备状态与备注。文件“已准备”是人工确认，不代表内容已审核或阶段已完成；更新交付会使任务原审批失效并重新验收，历史链接保留但不计入当前准备情况。模板中的预期文件名是交付建议，并非已存在的文件。

此功能保存文件索引，不上传、读取或更改原平台的文件权限。静态模式只存当前浏览器；服务端模式需执行`db/006_product_documents.sql`，通过PostgreSQL共享索引。Agent默认只读取当前型号和当前清单筛选后的记录，不读取链接中的文件正文。

## 数据导入

标准模板位于 `frontend/templates/`，不是Amazon原始报表自动映射器。日期使用`YYYY-MM-DD`、UTF-8编码、文件≤10 MB。必填值不可空，成本不得默认为0。币种、SKU、ASIN需与产品一致；同一业务键重复导入更新原行。

| 类型 | 必填列 |
|---|---|
| 销售 | date, sku, units_ordered, ordered_revenue |
| 广告 | date, campaign_name, impressions, clicks, spend, sales, orders |
| 库存 | date, sku, fulfillable, reserved, inbound, unsellable |
| 成本 | date, sku, product_cost, first_mile_cost, fba_fee, referral_fee, other_cost |

销售模板可选填 `day_complete`、`sessions` 和 `buy_box_percentage`。已核对整日的 SKU 填 `day_complete=true`，真实零销量填 0。空白或 false 会进入日报核对队列。一个产品的全部已配置 SKU 都齐报时，同一份销售数据也用于备货日均销量。

模板有示例行，导入真实数据前应替换。用户先看预校验结果，再决定提交有效行。后端会再次校验；产品或币种不一致会拒绝本批文件。销售额不等于回款，广告销售不加到总销售额里；退款、税费、仓储与期间费用未接全前不显示净利润。

## 系统升级

页面顶部和 SOP 审批单顶部均有「检查并升级」。已登录管理员点击一次后，系统自动检查 GitHub；没有更新则显示“已是最新版”，有更新则自动备份、构建、迁移、重启并检查运行状态。无需额外升级口令或再次确认。未登录时使用现有个人登录，登录成功后继续；普通成员不能发起升级，接口也验证管理员身份。

完整 Docker Compose 部署默认包含升级工作进程（`UPDATE_ENABLED=true`）。从项目根目录启动，项目宿主机绝对路径默认采用 `${PWD}`，不要求固定安装目录；Docker daemon 位于其他机器时应由部署人员在安装阶段设置 `APP_HOST_DIR`。使用公开主仓库的 HTTPS origin：`https://github.com/JiangYu3761/amazon-ops-agent.git`，无需 Deploy Key。只接受 `main` 的快进更新和干净的程序目录。

弹窗显示当前版本、目标版本、检查时间和执行进度。API 重启期间自动恢复查询；重复点击或关闭后重开会继续查看同一任务，不重复部署。工作进程离线、网络失败或构建失败会显示明确结果，静态预览会说明未连接升级服务。

升级前保存数据库、上传附件与初始化配置码备份，以及旧服务镜像。失败时恢复旧代码与镜像；备份和内部日志保存在忽略提交的 `backups/`，普通状态接口不公开路径和原始日志。数据库备份保留供恢复使用，不自动逆向执行已提交的数据库迁移；涉及不兼容数据库结构的版本仍需先做部署演练。

`updater`只从固定主仓库读取代码，挂载 Docker socket 以更新同一套服务，不能作为公共业务端口暴露。升级工作进程心跳、请求锁和中断恢复会防止离线排队、重复升级与中断后卡住。

## 开发验证

```bash
PYTHONPATH=backend python -m unittest discover -s backend/tests -v
node frontend/tests/operating-rules.cjs
node frontend/tests/competitor-evidence.cjs
python -m py_compile backend/app/*.py
node --check frontend/app.js
node --check frontend/sales-monitor.js
node --check frontend/process.js
node --check frontend/approvals.js
# 在运行的 Compose 开发栈上，创建并清理独立测试数据库：
bash scripts/test_process.sh
```

流程协作已在 PostgreSQL 16、FastAPI 与 nginx 开发容器中完成迁移、接口权限和浏览器协作检查；外部模型、Amazon API 与生产升级恢复仍需单独验收。

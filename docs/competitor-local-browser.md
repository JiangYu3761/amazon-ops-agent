# 用运营电脑的浏览器采集竞品

运营电脑负责打开亚马逊买家页面，HOMA 的 PostgreSQL 保存定时采集的快照、变化和跟进。运营人员可以独立完成前两节的设置、配送地核验和试采，这三步只使用本机浏览器及本机文件。第三、四节由获准访问团队数据库的部署管理员在选定的采集电脑上执行。

## 1. 准备有桌面的运营电脑

在已安装 Chrome 或 Chromium 的电脑上打开终端，进入与工作台同版本的项目根目录。项目容器使用 Python 3.12，下面的命令在已激活的 Python 虚拟环境中运行。工作台「竞品监控 → 本地浏览器设置」也可查看操作入口。

```sh
python -m pip install -r backend/requirements.txt
python scripts/competitor_local_browser.py setup --market US
```

在弹出的专用浏览器窗口进入配送地选择器，把美国站配送邮编设为 `10001`。确认页面显示纽约的配送地后，回到终端按提示完成设置。CLI 负责关闭窗口、保存此站点的浏览器会话。然后再次核实。

```sh
python scripts/competitor_local_browser.py check --market US
```

`check` 会重新打开页面检查实际配送地。英国和加拿大页面有时只显示邮编前半段。仅当页面的简写与预设地区相符时，CLI 才向站点再次提交完整邮编，取得地址有效的确认，再打开页面核对配送栏。只有城市名、邮编不符或站点无法确认时，终端会提示核验失败。

终端确认成功后继续试采。浏览器安装在自定义位置时，首次设置可用 `--browser-path` 指向浏览器可执行文件，用 `--profile-dir` 指向**新建的专用资料目录**。路径含空格时用引号包住。CLI 使用自己管理的浏览器资料目录，日常使用的 Chrome 资料目录不适用于此命令。

```sh
python scripts/competitor_local_browser.py setup --market US --browser-path "/path/to/chrome" --profile-dir "/path/to/new-homa-profile"
```

每个站点分别执行 `setup` 和 `check`，配送偏好留在运营电脑上的独立会话里。站点设置和试采文件默认保存在 Windows 的 `%LOCALAPPDATA%\HOMA\CompetitorMonitor`、macOS 的 `~/Library/Application Support/HOMA/CompetitorMonitor` 或 Linux 的 `${XDG_DATA_HOME:-~/.local/share}/HOMA/CompetitorMonitor`。工作台添加监控时，切换站点即可看到对应的取样城市和邮编。[选点依据](competitor-regions.md)

| 站点 | 工作台取样地区 | 配送邮编 |
| --- | --- | --- |
| US | 纽约 · 曼哈顿 | `10001` |
| CA | 多伦多 · 金融区 | `M5X 1A9` |
| UK | 伦敦 · 伦敦金融城 | `EC2V 7HH` |
| DE | 莱茵－鲁尔 · 杜塞尔多夫 | `40213` |
| JP | 东京 · 千代田区丸之内 | `100-0005` |

## 2. 先试采两页

```sh
python scripts/competitor_local_browser.py sample --market US --keyword "bluetooth speaker" --pages 2
```

查看终端给出的结果及 `samples/` 中的 JSON 清单。同名前缀的 `.assets` 目录保存这次访问取得的 JPEG 截图和清理后的 HTML 压缩文件；JSON 的 `evidence.local_artifacts` 列出相对文件名、页码、字节数和 SHA-256。移动或备份时把清单和目录一起保留，不改变相对位置。CLI 不覆盖已经存在的试采证据。

核对关键词、配送邮编、实际浏览的页码、各页采集时间、ASIN 顺序和可见的广告标记，并打开当次截图抽查。终端的“已达采集深度”表示采够本次指定的两页。“已到结果末页”表示已从页面确认结果提前结束。中途失败时，查看失败页、已通过页和未采集页；能取得的失败诊断附件同样保存。试采文件仅存在这台电脑，工作台的基线由正式采集建立。

## 3. 连接团队正在使用的数据库

在 **HOMA 部署机** 上，将现有项目目录更新到包含本地浏览器功能的分支或发布版本。确认项目根目录可见 `docker-compose.competitor-local.yml`，并保留原有的 `.env`、数据库连接和数据卷。把 `.env` 的 `COMPETITOR_WORKER_ENABLED` 设为 `false`。在同一项目目录使用附加配置重新构建并启动服务，再按项目的迁移步骤更新已有数据库。

```sh
docker compose -f docker-compose.yml -f docker-compose.competitor-local.yml up -d --build
sh scripts/migrate.sh
```

附加配置会关闭 API 容器内的竞品采集线程，并把数据库端口绑定到部署机的 `127.0.0.1:55432`。端口已被占用时，可在部署机 `.env` 设置 `COMPETITOR_DB_LOCAL_PORT` 并同步调整下文端口。以后重建服务时也使用这两个 Compose 文件。SP-API、Ads 等报表调度继续使用独立的 `SYNC_WORKER_ENABLED`。

如果 HOMA 部署在远端服务器，在**运营电脑**另开终端，用已有的 SSH 授权连接服务器。示例中的 `user@homa-server` 要换成部署人员提供的 SSH 账户及主机名。隧道在整个采集过程中需保持连接。

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:55432:127.0.0.1:55432 user@homa-server
```

在**运营电脑启动 CLI 的终端**里配置 `DATABASE_URL`。示例假定数据库用户和库名均为 `amazon_agent`，凭据已由数据库管理员通过 PostgreSQL 密码文件配置。macOS 和 Linux 使用权限为 `0600` 的 `~/.pgpass`，Windows 使用 `%APPDATA%\postgresql\pgpass.conf`。密码文件对应的主机、端口、库名和用户必须与连接串一致。数据库口令只用于本地 PostgreSQL 客户端。

```sh
# macOS / Linux
export DATABASE_URL='postgresql://amazon_agent@127.0.0.1:55432/amazon_agent'
```

```powershell
# Windows PowerShell
$env:DATABASE_URL = 'postgresql://amazon_agent@127.0.0.1:55432/amazon_agent'
```

部署机容器继续沿用原来的内部数据库连接地址。上面的回环地址仅供运营电脑上的 CLI 使用。

## 4. 启动排期，在工作台验收

1. 打开工作台，选择产品型号，进入「竞品监控 → 监控清单」。选择已在本机核实的站点，添加关键词或 ASIN，确认目标处于启用状态。搜索深度由该目标的监控配置决定。
2. 在运营电脑的同一 CLI 终端运行下面的命令。本地进程领取已设置站点的到期任务，数据库的领取和续租机制协调同一轮采集。只运行美站时，可用 `run --market US`。

   ```sh
   python scripts/competitor_local_browser.py run
   ```

3. 在「采集记录」确认本轮采集来源为「本地浏览器采集器」，核对首次成功时间、站点邮编、实采页数和页面证据。同一目标在本来源的首次成功记录建立基线，之后与同来源上一次成功记录比较。查看老板复盘时可以点开两次证据。每个启用目标每四小时计划一轮，每天六轮。
4. 保持运营电脑醒着、桌面用户已登录、CLI 正在运行，远端部署还需保持 SSH 隧道连接。关闭工作台网页后仍可采集。在 CLI 终端按 `Ctrl+C` 请求停止。再次运行 `run` 使用同一个排期和历史。机器在睡眠或停机期间的买家页面无法事后补拍。

## 常见情况

| 看到什么 | 如何处理 |
| --- | --- |
| 找不到浏览器、窗口无法打开 | 在当前登录的桌面会话运行 `setup`，用 `--browser-path` 指定已安装的浏览器。若提示资料目录被占用，先结束占用该专用目录的窗口或 CLI。 |
| 配送地核对失败 | 暂停本机 `run`，在对应站点重新运行 `setup` 和 `check`。观察买家页面上的配送地是否实际切换，然后重做两页试采。 |
| 试采收到 503、需要验证或明确拒绝 | 保留该次失败记录。如果专用窗口提示需要用户操作，先结束采集并在正常页面核对状态。只有配送地检查和试采再次成功，才恢复定时观测。 |
| 数据库连接失败 | 核对运营电脑的连接地址、密码文件及隧道，确认部署机用指定的附加 Compose 文件启动数据库。 |
| 更新后提示数据库迁移未完成 | 由部署管理员在原数据库上执行项目迁移，确认 `competitor_artifacts` 等表已可用；再启动同版本的本地 CLI。不要新建业务数据库替代原历史。 |
| 有心跳但暂时没有成功记录 | 查看所选型号的目标是否启用、该站点是否已在本机设置、下次计划时间和最近错误。失败轮次的缺口可在采集记录中查看。 |

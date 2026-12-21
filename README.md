# 竞技场建议

《HoshinoBot 公主连结竞技场查询与模拟对战插件》

★ 如果你喜欢的话，请给仓库点一个 Star 支持一下 23333 ★

本项目地址：
https://github.com/SonderXiaoming/huannai_arena

## 先看这里

**本插件和普通的 `arena` 插件冲突，请勿同时启用。** `怎么拆`、`jjc`、图片查询、`竞技场更新卡池` 等指令有重叠，同时加载可能重复回复或互相干扰。部署前请关闭原来的竞技场查询插件，包括 Hoshino 自带或改版的 `priconne/arena`、独立的 `arena` 等；如果它是被其他模块导入的，也要关闭对应的加载入口。

**本插件依赖摸轴器的模拟对战 API，下载插件后还需要配置服务端。**

**摸轴器已公开源码，请自行部署 [PCRCalculator](https://github.com/cc004/PCRCalculator) 服务端。** 本仓库不包含摸轴器服务端，也不附带公共 API 地址或密钥。

## 原理与功能

原理就是**让摸轴器模拟对战**：从作业网和本地记录中收集可能的进攻阵容，再交给摸轴器重复模拟，统计胜率后返回建议。并不是遍历所有角色组合，也不是拿到实战录像后反推解法。

- 竞技场建议：模拟候选解法，默认复用有效的模拟缓存。
- 竞技场模拟：指定进攻队和防守队，直接模拟对战。
- 竞技场矩阵：多支进攻队与多支防守队两两模拟，以矩阵图显示胜率。
- 普通查询：作业网查询、本地模拟记录查询、图片识别和多队无冲配队。
- 默认每组模拟 10 次；结果受摸轴器版本、游戏数据和默认练度影响，胜率仅供参考。

模拟相关指令目前按国服（B 服）区域处理；作业网查询支持全服、B 服、台服、日服。

## 部署教程

### 1. 下载插件、安装依赖

需要已有可用的 HoshinoBot / NoneBot 1 环境，本分支支持 Python 3.8。在 `HoshinoBot/hoshino/modules` 目录执行：

```bash
git clone --branch codex/3.8 https://github.com/dgkkjt/huannai_arena.git
cd huannai_arena
python -m pip install -r requirements.txt
```

支持 Pydantic 1.10.13 及以上的 1.x 和 Pydantic 2.x，已验证 2.5.3。已有环境需要保持 2.5.3 时，安装命令为 `python -m pip install -r requirements.txt "pydantic==2.5.3"`；使用 PostgreSQL 时将依赖文件替换为 `requirements-pgsql.txt`。安装后可运行 `python -m pip check` 检查其他机器人插件的依赖约束。

角色名解析、头像和点赞图标使用 Hoshino 的 `priconne` 资源，请先准备好角色别名与对应图片资源。

### 2. 配置摸轴器和游戏数据库

#### 部署摸轴器服务端

Linux x86_64 可直接使用 [PCRCalculator Releases](https://github.com/cc004/PCRCalculator/releases) 提供的 `PCRCalculator-<版本>-server-linux.zip` 服务端发布包。以下以 v2.11.1 和端口 8888 为例，在部署摸轴器的目录执行：

```bash
curl -fLO https://github.com/cc004/PCRCalculator/releases/download/v2.11.1/PCRCalculator-2.11.1-server-linux.zip
unzip PCRCalculator-2.11.1-server-linux.zip -d mzq
cd mzq/publish
chmod +x PCRCalculatorServer
./PCRCalculatorServer --server --host 127.0.0.1 --port 8888
```

如果使用 Windows，或者需要从源码构建服务端，请先安装 .NET 8 SDK，然后执行：

```bash
git clone --depth 1 --branch v2.11.1 https://github.com/cc004/PCRCalculator.git
cd PCRCalculator
dotnet publish PCRCalculatorServer/PCRCalculatorServer.csproj -c Release -o ./server
cd server
dotnet PCRCalculatorServer.dll --server --host 127.0.0.1 --port 8888
```

启动后等待服务端完成游戏数据及资源初始化。请选用和插件对应区服及游戏版本的摸轴器数据，并保留发布目录中的配套资源。上述命令通过 `--port` 将 HTTP 端口设为 8888。摸轴器原本默认监听 8080；如果与机器人分开部署，可将 `--host` 改为 `0.0.0.0`，并通过内网或防火墙控制访问范围。数据版本、缓存目录及更多启动参数参见 [PCRCalculatorServer API 文档](https://github.com/cc004/PCRCalculator/blob/master/PCRCalculatorServer/API.md)。

摸轴器采用非商业用途及源码共享许可证。部署和提供服务时请遵循上游 [许可条款](https://github.com/cc004/PCRCalculator/blob/master/LICENSE)。

#### 配置本插件

复制 `config.example.json` 为 `config.json`，然后填写：

```json
{
  "mzq": {
    "api": ["http://127.0.0.1:8888"],
    "client_key": "",
    "timeout": 10,
    "cache_ttl_hours": 168
  },
  "database": {
    "use_pgsql": false,
    "arena_pgsql_url": "",
    "migrate_to_pgsql": false
  }
}
```

- `mzq.api`：摸轴器服务根地址，默认是 `http://localhost:8080`。使用上述命令在本机部署时填 `http://127.0.0.1:8888`；异机部署时改为机器人能够访问的服务端地址。插件会自动拼接 `/simulate`，支持填写多个地址并依次重试。
- `mzq.client_key`：原版 PCRCalculatorServer 默认没有身份认证，此项留空。如果部署网关要求使用 `X-Client-Key` 请求头鉴权，再填写对应密钥。
- `mzq.timeout`：每组请求的基础超时时间（秒），批量请求按组数放大。
- `mzq.cache_ttl_hours` 设置竞技场模拟结果的有效小时数，默认 168 小时（7 天）。过期结果从推荐中剔除，旧阵容仍可用于重新模拟。

插件会自动下载公主连结国服 SQLite 游戏数据库，首次启动时保存为 `resources/data/pcr_cn.db`。启动时和每天 11:45 下载最新数据库，成功后自动刷新角色数据和图片识别卡池；也可发送 `竞技场更新数据库` 立即更新。定时时间以机器人进程配置为准。

下载源与 [kanna_note](https://github.com/SonderXiaoming/kanna_note/blob/master/base.py) 一致：`https://pcr.cialloworld.com/api/databases?region=cn&compression=br&download=1`。依赖中已包含解压所需的 Brotli。下载内容先进行解压完整性、SQLite 完整性及角色表检查，通过后关闭本插件的游戏库连接并原子替换文件；下载或校验失败保留原数据库。数据库更新成功但头像资源不全时，可准备好资源后执行 `竞技场更新卡池`。

旧部署如果只有 `resources/data/pcr_data.db`，会继续使用并更新该文件。显式配置的 `pcr_url` 始终优先；本仓库不附带游戏数据库文件。

如果已有 `pcr_wiki` 或其他来源的游戏数据库，可以在 `config.json` 的 `database` 中增加 `pcr_url`，直接使用已有文件：

```json
"pcr_url": "sqlite+aiosqlite:////absolute/path/to/pcr_cn.db"
```

Windows 绝对路径示例为 `sqlite+aiosqlite:///D:/HoshinoBot/data/pcr_cn.db`。自动更新写入 `pcr_url` 指定的文件；`pcr_update_path` 默认留空，如填写则必须指向同一文件。

如果这个游戏数据库由其他插件负责更新，可在 `database` 中增加 `"pcr_auto_update": false`，本插件将只读取本地库，手动指令仍可强制更新。多个实例应各自维护本机的游戏库；共用 PostgreSQL 的竞技场记录库不受此设置影响。

下载源和超时可通过 `database.pcr_download_url`、`database.pcr_download_timeout` 修改。自定义下载源须提供 Brotli 压缩的国服 SQLite 数据库，超时默认 60 秒（连接及每次读取）。

`config.json` 已加入忽略规则，请把实际地址、密钥和数据库密码放在这里，勿提交到仓库。未配置摸轴器 API 时，仍可使用作业网查询；模拟相关功能需要先配置 API。

### 3. 数据库选择：数据量大推荐 PostgreSQL

**本插件支持 PostgreSQL。默认使用 SQLite，但 SQLite 在数据量大时比较慢，模拟记录多或查询量大的开发者建议使用 PostgreSQL。**

默认的竞技场记录库是 `resources/data/arena.db`，启动时自动建表。它与上面的公主连结游戏数据库用途不同；切换 PostgreSQL 只影响竞技场记录和缓存，游戏数据仍从 `pcr_url` 指定的 SQLite 库读取。

使用 PostgreSQL 时，先创建好数据库和用户，然后安装驱动：

```bash
python -m pip install -r requirements-pgsql.txt
```

PostgreSQL 依赖将 `async-timeout` 限制在 `>=4.0.3,<5`，以兼容机器人环境中的 `aiohttp 3.8.x`。如果之前安装驱动后提示 `aiohttp 3.8.1` 与 `async-timeout 5.0.1` 冲突，重新执行上面的安装命令即可降回兼容版本，再运行 `python -m pip check` 检查环境依赖。

在 `config.json` 的 `database` 中配置：

```json
{
  "use_pgsql": true,
  "arena_pgsql_url": "postgresql+asyncpg://USER:PASSWORD@127.0.0.1:5432/huannai_arena",
  "migrate_to_pgsql": false,
  "arena_pool_size": 10,
  "arena_max_overflow": 20,
  "arena_pool_timeout": 60
}
```

请替换 `USER`、`PASSWORD` 和数据库地址；用户名、密码含特殊字符时请做 URL 编码。连接池参数可按实际负载调整。

已有 SQLite 数据需要迁移时，先备份并暂停机器人的写入，确认 `arena_url` 指向原来的 SQLite 库，再把 `migrate_to_pgsql` 设为 `true` 后启动一次，或在插件目录执行：

```bash
python database/migrate.py
```

迁移会按表分批复制，目标表已有数据时会跳过该表，不会合并或覆盖。完成后将 `migrate_to_pgsql` 改回 `false`；迁移失败时请查看日志并检查目标库是否已有部分数据，再决定如何处理。

新建竞技场库时会创建作业网查询索引。给已有库补建索引时，在插件目录运行以下命令。命令读取当前 `config.json` 选中的竞技场库，支持重复运行。PostgreSQL 使用并发建索引，SQLite 建索引期间需要写锁。

```bash
python database/migrate.py --query-indexes
```

### 4. 启用插件

在 Hoshino 配置文件（通常是 `hoshino/config/__bot__.py` 或 `hoshino/config/bot.py`）的 `MODULES_ON` 中加入：

```python
"huannai_arena",
```

再次确认已关闭普通 `arena`，然后重启 HoshinoBot。可以发送 `竞技场模拟练度` 检查摸轴器是否能够正常连接并返回练度信息。首次使用图片查询前发送 `竞技场更新卡池`，根据本机的角色头像生成识别库；之后每天 03:21 定时更新，时间以机器人进程配置为准。

## 指令

| 指令 | 说明 |
| --- | --- |
| `竞技场对战帮助` | 查看帮助 |
| `怎么拆 防守队角色名` | 查询作业网与本地模拟记录，也支持防守队截图 |
| `作业网查询 防守队角色名` | 只查询作业网 |
| `竞技场建议 防守队角色名` | 模拟候选阵容，使用有效缓存 |
| `#竞技场建议 防守队角色名` | 重新模拟候选阵容，不复用模拟缓存 |
| `竞技场模拟 进攻队vs防守队` | 指定双方阵容模拟对战 |
| `竞技场矩阵 进攻队#进攻队 vs 防守队#防守队` | 批量两两模拟，返回胜率矩阵，不复用缓存 |
| `#怎么拆` | 开始连续图片查询，随后连续发送截图 |
| `结束查询` | 结束连续图片查询 |
| `竞技场模拟练度` | 查询摸轴器默认练度与本地设定的职能精通 |
| `竞技场更新卡池` | 更新图片识别卡池 |
| `竞技场更新数据库` | 下载国服游戏数据库，刷新角色数据与识别卡池 |

例子：

```text
竞技场建议 环奈春环千爱瑠银莲雪菲
竞技场建议 环奈春环千爱瑠银莲雪菲#美空铃奈ams日和ue
竞技场模拟 环奈春环千爱瑠银莲雪菲vs美空铃奈ams日和ue
台作业网查询 美空铃奈ams日和ue
```

角色名或别名以你自己的 Hoshino 词库为准。`#` 用来分隔队伍，多队查询最多 3 队，矩阵两边各最多 8 队。作业网查询可加 `b`、`台`、`日` 前缀指定区域。模拟请提供完整的 5 人阵容；不使用缓存或批量模拟的请求较多，请按服务端承载能力使用。

## 说明

1. 默认练度相关设置在 `setting.py` 的 `DefaultProgressionConfig`，请按摸轴器和游戏版本调整。
2. 游戏数据缺角色、角色头像没有更新或别名缺失，都可能影响查询和图片识别。
3. 作业网接口或摸轴器服务波动时可能查询失败，稍后重试即可。
4. 本仓库只发布插件源码和必要的渲染资源，不发布本地配置、数据库、识别缓存或历史查询记录。
5. 有 bug 可以提 issue，最好直接 PR；也可以 QQ 或 Hoshino 群找雨中流浪汉。

开发者可在插件目录运行本地检查，不需要连接摸轴器或真实数据库：

```bash
python -m unittest discover -s tests -v
```

## 项目参考

- [HoshinoBot](https://github.com/Ice-Cirno/HoshinoBot)：机器人框架、角色解析与资源支持。
- [pcrdfans](https://www.pcrdfans.com/)：竞技场作业查询。
- Hoshino 的 arena 与图片查询改版：查询交互、头像识别及渲染参考。
- [PCRCalculator（摸轴器）](https://github.com/cc004/PCRCalculator)：模拟对战服务端及战斗计算代码。

代码沿用 HoshinoBot 的 GPL-3.0 许可证；字体与图片资源说明见 [NOTICE.md](NOTICE.md)。

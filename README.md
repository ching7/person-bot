# person-bot

跑在自己电脑上的飞书值班助手。它在飞书里接同事的请求，交给本机的 AI 编程 CLI（Claude Code、Codex 等）去查代码、答问题、改代码开 PR、总结群聊，再把结果回到原来的群或私聊。

- 单进程 Python 服务，唯一的第三方依赖是 `lark-oapi`，数据都在本机 SQLite。
- 每张工单是一个 tmux 会话，随时可以 attach 进去接管。
- 自带本机后台页面（Vue 3 + Element Plus，已内置，无需构建）。
- 设计参照 [deepseek-ai/dsh-superagent-prototype](https://github.com/deepseek-ai/dsh-superagent-prototype)（下称 superagent）的领域模型与分工。

> 这是从个人自用项目导出的脱敏版本。人名「林晓」、Gitee 域名 `gitee.example.com`、各类 ID 和内网地址都是占位值，部署前要按「接入自己的环境」一节换成你自己的。

## 架构

```
 飞书群 / 私聊                    Gitee（gitee.example.com）
     │ 长连接 + 历史补收              │ PR 评论轮询
     ▼                               ▼
┌──────────────────────────────── person-bot 服务（单进程）──────────────────────────────┐
│                                                                                         │
│  收件 intake ──► 准入 gate ──► 研判队列 ──► Relay ──────────────┐                       │
│   去重、扇出到已有工单、        白名单、@、群接收方式            │ 候选卡片              │
│   接续、恢复                                                      ▼                       │
│                                                   ┌──────────────────────────┐           │
│                                                   │ router（tmux 常驻 CLI）   │           │
│                                                   │ 只路由：接不接、什么类型、 │           │
│                                                   │ 标题、确认语；不读代码     │           │
│                                                   └────────────┬─────────────┘           │
│                                                     pb route / reply（HTTP 回调）         │
│                                                                ▼                         │
│  工单 tickets ◄──────────────────────────────────── 研判决定 evals                        │
│     │ launch / delivery 副作用（先落库再执行）                                           │
│     ▼                                                                                    │
│  执行器 executor：槽位、prompt.md + task.md（原文、附件路径、近期群聊）、专用 pb          │
│     │                                                                                    │
│     ▼                                                                                    │
│  ┌──────────────────────────────────────────────┐                                         │
│  │ worker（每张工单一个 tmux 会话）              │  可 attach 接管                         │
│  │ claude / codex / dsh，按工单类型配置 CLI      │                                         │
│  │ 自己判断在哪个仓库干（pb workspace）          │──► 本机代码目录、Gitee、飞书文档、         │
│  │ pb ack / step / answer / report               │    可访问的环境（SSH）                  │
│  └───────────────────────┬──────────────────────┘                                         │
│                          │ 最终结果（结论、依据、下一步、注意）                            │
│                          ▼                                                                │
│  流式卡片 cardsync / 出站 outbox ──────────────────────────────────────► 飞书、PR 评论     │
│                                                                                         │
│  后台 http://127.0.0.1:8787（待处理 / 工单 / 对话摘要 / 统计 / 配置）                   │
│  SQLite state/person-bot.db：所有线程之间只通过它通信                                    │
└─────────────────────────────────────────────────────────────────────────────────────────┘
```

### router 与 worker 的分工

与 superagent 一致：**router 只路由，技术判断全部归 worker**。

| 事情 | 谁定 |
| --- | --- |
| 接不接（accept / attach / stop / ignore）、工单类型（编码 / 问答 / 群总结）、标题、确认语、分类 | router |
| 用哪个 CLI、模型、思考强度 | 后台配置，按工单类型 |
| 在哪个仓库干、怎么查、怎么改 | worker（`pb workspace`；拿不准时问林晓） |
| 给人看的最终结果 | worker 写，卡片原样展示；router 只在没有卡片时（PR、纯文本）补一句 |
| 改配置 | 只有林晓在后台改，router 不能改；例外：林晓本人在飞书里让 bot 给人开通权限，worker 用 `pb grant` 只追加白名单（必须引用她本人那条消息） |

**两阶段启动**：编码工单先在空目录里「定位」，worker 判断好仓库后执行 `pb workspace`，程序在那个仓库里重新拉起 CLI，仓库的 `AGENTS.md` / `CLAUDE.md` 由 CLI 自动加载，交接说明附在任务后面。

### 一条群消息怎么走

1. 长连接收到消息，转成 Trigger，按消息 ID 去重。回复机器人消息的，挂回原来的话题。
2. 在进行中工单话题里的消息，直接交给那张工单的 worker（白名单的人的话会处理，其他人的只作上下文）。工单已结束时，@ 机器人的消息直接恢复工单，没 @ 的交给 router 判断是不是追问。
3. 群接收方式为「全部」时，白名单的人 30 分钟内在本群有工单，不 @ 的后续消息作为「接续候选」交给 router 判断。
4. 白名单的人 @ 机器人或私聊，进研判队列；其他消息只存下来，给 worker 当近期群聊背景。
5. router 收到候选卡片，用 `pb route` 决定；接单后程序建工单、开飞书卡片、排启动。
6. 执行器拉起 worker：图片、文件先下载到本地，路径写进 task.md；近期群聊只给 worker，不给 router。
7. worker 在卡片上实时显示思路与进展（`pb step`、`pb answer`），完成后 `pb report ready`。群里超过 800 字（群总结 1500）、私聊超过 1500 字会被退回重写。
8. 卡片收尾显示最终结果；编码工单绑定 PR 后，PR 上的新评论会回流给同一个 worker。

### 模块

| 目录 / 文件 | 职责 |
| --- | --- |
| `model.py` `store.py` `ids.py` | 领域模型（Trigger、Ticket、Assignment、Report 等）、SQLite 存储、幂等键 |
| `intake.py` `gate.py` | 收件、去重、扇出、接续、准入 |
| `evals.py` `router/` | 研判批次与超时、router 会话、卡片投递（Relay）、router 的 `pb` 命令 |
| `tickets.py` `workers.py` `repos.py` | 工单生命周期、三类工单的差异表（字数上限等）、Gitee 仓库目录与克隆 |
| `executor/` `agents/` | 槽位、工作目录（原目录 / worktree / 影子仓库）、提示词拼装、tmux 拉起、巡检；三种 CLI 的适配 |
| `effects.py` `outbox.py` `cards.py` `channels.py` | 副作用队列、出站队列、流式卡片状态机 |
| `feishu/` `gitee/` | 长连接与 REST、附件下载、CardKit 卡片、群事实同步；gcode 封装与 PR 轮询 |
| `environments.py` | 可访问环境的 ssh 命令、连通测试、专用密钥生成 |
| `pbapi.py` `http.py` `bin/pb` | worker / router 回调入口；`bin/pb` 是零依赖客户端 |
| `admin.py` `views.py` `web/` | 后台接口与页面（Vue 3 + Element Plus，已内置，无需构建） |
| `config.py` | 配置即规则版本：每次保存生成新版本，可回滚 |
| `prompts/` | router、worker 及三类工单的内置提示词；`team/` 是后台可改的团队段默认值 |

## 演练场

后台侧栏的「演练场」用来在网页上模拟群聊。先选一个群，对话会使用该群的设置和近期群聊上下文，由真实的 router 和 worker 处理，支持多轮。演练消息不会混入真实群聊上下文。每条已完成的回答可以手动选一个机器人所在的群发出去，页面显示排队、失败重试或已发送。需要选代码仓库时，到后台「待处理」操作。

## 后台配置

浏览器打开 <http://127.0.0.1:8787/#config>，左侧分四类：

| 分类 | 子页 | 管什么 |
| --- | --- | --- |
| 接入 | 白名单、群、续接与上下文 | 谁能找机器人；每个群的说明、默认目录、接收方式（全部 / 仅 @ / 关闭）；私聊和群聊续接窗口、近期群聊带几轮、研判超时 |
| 处理 | CLI 与模型、提示词、并发与会话 | router 和三类 worker 的 CLI、模型、思考强度，本机 CLI 探测；团队段提示词（沟通、范围、交付）与 router 补充规则；槽位、空闲退出、会话保留 |
| 资源 | 工作目录、Gitee 仓库、环境 | worker 可读的目录；仓库根目录与 PR 轮询；可登录的服务器（只存私钥路径，页面不收密码，可测连通、生成专用密钥） |
| 记录 | 版本历史 | 每次保存一个版本，可回滚 |

## 接入自己的环境

代码里有几处占位值，换成自己的才能跑起来：

| 位置 | 占位值 | 换成什么 |
| --- | --- | --- |
| `person_bot/config.py` 的 `OWNER_OPEN_ID` | `ou_0000…0001` | 你本人在这个飞书应用下的 open_id |
| `person_bot/config.py` 的 `bot_open_id`、`bot_app_id` | `ou_0000…0002`、`cli_0000…` | 机器人的 open_id 和应用 ID |
| `person_bot/feishu/api.py` 的 `DOMAIN` | `https://open.feishu.cn` | 私有化部署的飞书改成自己的开放平台域名 |
| `person_bot/gitee/api.py`、`person_bot/executor/launch.py`、`person_bot/probe.py` | `gitee.example.com` | 你的 Gitee 域名 |
| `person_bot/agents/codex.py` | `*.example.com` | Codex 沙箱里允许访问的内网域名 |
| `prompts/` 下的提示词，以及 `person_bot/` 里的提示文案和界面文字 | 林晓 | 你的名字（全局替换即可） |

另外有两个外部命令不在本仓库里，需要自己准备：

- `gcode`：私有化 Gitee 的命令行客户端，用来查仓库、开 PR、发 PR 评论。封装在 `person_bot/gitee/api.py`，换成别的代码托管要改这一层。
- `larkbot`：以机器人身份调用 `lark-cli` 的一层薄封装，群总结的 worker 用它读群消息。

飞书应用需要开通机器人能力和长连接事件订阅，凭证通过环境变量 `LARK_TWIN_APP_ID`、`LARK_TWIN_APP_SECRET` 提供，缺失时服务会从 `~/.zshrc` 的 `export` 行里读。问答 worker 以本人身份查飞书文档，用的是 `lark-cli` 和 `LARKSUITE_CLI_*` 变量。

## 运行

需要 Python 3.12 及以上，以及 `tmux`。

```bash
python3 -m venv .venv
.venv/bin/pip install lark-oapi pytest

bin/person-bot start                 # 后台启动；守护循环在异常退出 10 秒后自动重启
bin/person-bot status                # 进程、长连接、待发消息
bin/person-bot restart --when-idle   # 改了代码或提示词后用它重启：等没有执行中的回合、router 空闲再重启
bin/person-bot logs                  # 看日志
bin/person-bot router                # attach 进 router 会话（Ctrl-b d 退出）
bin/person-bot stop
```

- 重启一律用 `--when-idle`。直接 stop 或 kill router 会话，可能丢掉 router 正在写的回复。
- macOS 上项目放在 `~/Desktop`、`~/Documents`、`~/Downloads` 下时不要用 launchd 托管：launchd 拉起的进程没有这些目录的访问权限，会以退出码 78 结束。`bin/person-bot start` 用的是 nohup 守护循环。
- 本机还需要按配置用到的 CLI：`claude`、`codex`、`dst`，以及 `gcode`、`lark-cli`。服务启动时及每 30 分钟自动探测一次版本和身份，worker 用的 CLI 还会在临时目录里真跑一个回合。后台「CLI 与模型」页也可以手动探测。
- 接管工单：首页或工单页复制 `tmux attach -t pb-worker-<cli>-T-xxxx`，进去直接和 worker 对话。

### `state/` 目录

| 路径 | 内容 |
| --- | --- |
| `person-bot.db` | 全部业务数据（消息正文 7 天后抹掉） |
| `person-bot.log` / `.out` / `.pid` | 服务日志（不含正文）、进程输出、进程号 |
| `run/<工单>/` | 该工单的 `prompt.md`、`task.md`、专用 `pb`、CLI 配置 |
| `work/` | 不需要仓库的工单的工作目录、worktree |
| `shadow/` | 非 git 代码目录的影子仓库（改动另存一份记录） |
| `attachments/<消息>/` | 下载给 worker 的图片和文件，7 天后删除 |

`state/` 里有聊天内容和凭证相关的运行数据，已在 `.gitignore` 里，不要提交。

## 开发

```bash
.venv/bin/python -m pytest -q        # 全部测试，约 30 秒
```

改提示词、配置项或分工口径时，同步更新本 README。

## 已知边界

- 群聊接续（接收方式「全部」）是 superagent 里的 inferred 灰区：同一人 30 分钟内不 @ 的新话题也可能被 router 开成新工单，尚未实现 superagent 的 observe（只记录不接）。
- worker 运行在本人账号下、权限最高。可写范围靠提示词、工作目录和巡检约束，不是系统级隔离。
- 后台只监听 127.0.0.1，写操作带本机令牌。
- Gitee 和飞书的接入按作者自己的环境写成，域名和 ID 是代码里的常量，还没有做成配置项。

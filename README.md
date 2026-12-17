<p align="center">
  <img src="person_bot/web/logo.png" width="120" alt="person-bot">
</p>

<h1 align="center">person-bot</h1>

<p align="center">跑在自己电脑上的飞书值班助手：把同事的请求交给本机的 AI 编程 CLI 处理</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.12%2B-blue.svg" alt="Python 3.12+">
  <img src="https://img.shields.io/badge/platform-macOS-lightgrey.svg" alt="Platform: macOS">
</p>

person-bot 在飞书里接同事的请求，交给本机的 AI 编程 CLI（Claude Code、Codex、dsh-TUI）去查代码、答问题、改代码开 PR、总结群聊，再把结果回到原来的群或私聊。它的架构基于 [deepseek-ai/dsh-superagent-prototype](https://github.com/deepseek-ai/dsh-superagent-prototype)（下称 superagent），执行端换成了 tmux 加多种 CLI。

> [!NOTE]
> 这个仓库是从个人自用项目导出的脱敏版本。人名「林晓」、Gitee 域名 `gitee.example.com`、各类 ID 和内网地址都是占位值，域名和 ID 目前还是代码里的常量。直接克隆下来跑不起来，要先按[接入自己的环境](#接入自己的环境)替换。

## 目录

- [特性](#特性)
- [与 superagent 的关系](#与-superagent-的关系)
- [快速开始](#快速开始)
- [接入自己的环境](#接入自己的环境)
- [架构](#架构)
- [技术栈](#技术栈)
- [技术组件](#技术组件)
- [后台](#后台)
- [运维](#运维)
- [开发](#开发)
- [时间线](#时间线)
- [已知边界](#已知边界)
- [参与贡献](#参与贡献)
- [许可](#许可)
- [致谢](#致谢)

## 特性

- **三类工单**：编码（排查、改代码、开 PR）、问答（只读查代码和文档）、群总结。
- **router 只路由，worker 做技术判断**：router 决定接不接、哪类工单、标题和确认语；在哪个仓库干、怎么查、怎么改由 worker 自己判断。
- **多种 CLI**：router 和每类 worker 用哪个 CLI、模型、思考强度在后台配置，新增一种 CLI 只需写一个适配器文件。
- **随时接管**：router 和每张工单都是 tmux 会话，`tmux attach` 进去就能直接对话。
- **流式卡片**：处理过程和答案在一张飞书卡片上原地更新，不刷屏。
- **PR 评论回流**：编码工单绑定 PR 后，PR 上的新评论会像飞书消息一样送回同一个 worker。
- **重启可续**：启动、投递、发消息都先落库再执行，按幂等键去重；tmux 会话独立于服务，重启后重新接上。
- **文件交付**：worker 用 `pb file` 交付文件，程序传到本人云空间按群留档，在原话题里发链接；工作目录之外、疑似含口令密钥或超过 20 MB 的文件先拦下，由本人决定。
- **本人待办**：只有本人能决定的事，程序私聊本人并列进后台「待处理」，点按钮或回一句话就能处理。
- **事件日志与复盘**：业务事件单独记一份日志，不含消息正文；`bin/person-bot review` 汇总成一页复盘，每周一私聊本人。
- **CLI 自动探测与修复**：定时探测本机 CLI，失败先复测，再按固定配方修；修不了的由 claude 只读诊断，本人同意后才执行修复命令。
- **右下角立绘**：后台常驻 router 的立绘，随研判、派单、完成、异常等状态换姿势；每张进行中的工单出一个 worker 与它互动。可以关掉。
- **本机后台**：待处理、工单、对话摘要、统计、配置和演练场，只监听 127.0.0.1。worker 提的问题可以直接在待处理页回答。
- **依赖少**：单进程 Python 服务，运行时只依赖 `lark-oapi`，数据都在本机 SQLite。

## 与 superagent 的关系

superagent 是 DSH（DeepSeek Harness）的插件包，用 TypeScript 实现，面向单个 GitHub 仓库，于 2026-10-31 以 MIT 许可发布。person-bot 没有复用它的代码，而是用 Python 按它的领域模型和规则重新实现了一遍，再按自用场景做了改动。

沿用的部分：

| 方面 | 内容 |
| --- | --- |
| 领域模型 | Trigger、Mandate、Ticket、Assignment、Report、Attention、Input、Decision，以及话题、研判批次、订阅、处置记录，命名与 superagent 一致 |
| 准入 | 先过确定性的 gate（白名单、@、群设置），再由模型研判 |
| 研判 | 每个话题一批、串行研判、超时与规则版本作废 |
| 可靠性 | 消息按 ID 幂等，副作用先存后做，出站保序 |
| 分工 | 主会话只路由，技术判断归 worker |
| 说话规矩 | 接单说一句，只在出结果、要人拍板、卡住时开口；提示词由 superagent 的提示词改写成中文 |
| 团队提示词 | 沟通、范围、交付三段，可在后台编辑并带版本 |

改动的部分：

| 方面 | superagent | person-bot |
| --- | --- | --- |
| 宿主 | DSH 插件包 | 独立 Python 服务，自带本机后台 |
| 执行器 | 每张工单一个 DSH Session | 每张工单一个 tmux 会话，跑 Claude Code、Codex 或 dsh-TUI |
| 模型调用服务的方式 | 会话内注册的工具 | `pb` 命令，经本机 HTTP，按角色和令牌鉴权 |
| 工单种类 | 编码 | 编码、问答、群总结 |
| 代码托管 | 单个 GitHub 仓库 | 多个本地目录，各自对应 Gitee 仓库；worker 判断在哪个仓库干 |
| 目录准备 | 接单时按配置的命令准备 | 两阶段启动：worker 先定位，再在选定的仓库里重新拉起 |
| 主动接单 | 有推断候选、接单模式和规则集 | 只接明确请求，外加同群同发起人的接续候选 |
| 干活时是否出声 | 不出声 | 卡片上显示步骤和逐段生成的答案 |
| 数据保留 | 不清理 | 消息正文 7 天后抹掉，结束 30 天的工单清理会话 |

## 快速开始

### 前置条件

- macOS（Linux 没有测过）
- Python 3.12 及以上
- `tmux`
- 至少一种 AI 编程 CLI，并已登录：`claude`、`codex` 或 `dst`
- 一个开通了机器人能力和长连接事件订阅的飞书应用
- 可选：`lark-cli`（问答 worker 查飞书文档）、`gcode`（Gitee）、`larkbot`（群总结读群消息），见[外部命令](#外部命令)

### 安装

```bash
git clone https://github.com/ching7/person-bot.git
cd person-bot
python3 -m venv .venv
.venv/bin/pip install lark-oapi
```

### 配置

1. 按[接入自己的环境](#接入自己的环境)替换代码里的占位值。
2. 提供机器人凭证：

   ```bash
   export LARK_TWIN_APP_ID=cli_xxx
   export LARK_TWIN_APP_SECRET=xxx
   ```

   变量缺失时服务会从 `~/.zshrc` 的 `export` 行里读。

### 启动

```bash
bin/person-bot start     # 后台启动
bin/person-bot status    # 进程、长连接、待发消息
```

浏览器打开 <http://127.0.0.1:8787/>，在「配置」里加白名单、工作目录和各类工单用的 CLI，然后在飞书里 @ 机器人或私聊它。

## 接入自己的环境

| 位置 | 占位值 | 换成什么 |
| --- | --- | --- |
| `person_bot/config.py` 的 `OWNER_OPEN_ID` | `ou_0000…0001` | 你本人在这个飞书应用下的 open_id |
| `person_bot/config.py` 的 `bot_open_id`、`bot_app_id` | `ou_0000…0002`、`cli_0000…` | 机器人的 open_id 和应用 ID |
| `person_bot/feishu/api.py` 的 `DOMAIN` | `https://open.feishu.cn` | 私有化部署的飞书改成自己的开放平台域名 |
| `person_bot/gitee/api.py`、`person_bot/executor/launch.py`、`person_bot/probe.py` | `gitee.example.com` | 你的 Gitee 域名 |
| `person_bot/agents/codex.py` | `*.example.com` | Codex 沙箱里允许访问的内网域名 |
| `prompts/` 下的提示词，以及 `person_bot/` 里的提示文案和界面文字 | 林晓 | 你的名字（全局替换即可） |

### 外部命令

有两个命令不在本仓库里，需要自己准备：

- `gcode`：私有化 Gitee 的命令行客户端，用来查仓库、开 PR、发 PR 评论。封装在 `person_bot/gitee/api.py`，换成别的代码托管要改这一层。
- `larkbot`：以机器人身份调用 `lark-cli` 的一层薄封装，群总结的 worker 用它读群消息。

问答 worker 以本人身份查飞书文档，用的是 `lark-cli` 和 `LARKSUITE_CLI_*` 环境变量。

## 架构

### 架构图

```mermaid
flowchart TB
    subgraph EXT["外部"]
        FS["飞书群 / 私聊"]
        GT["Gitee PR"]
    end

    subgraph SVC["person-bot 服务（单进程 Python）"]
        direction TB
        IN["收件 intake<br/>去重、扇出、接续、恢复"]
        GATE["准入 gate<br/>白名单、@、群接收方式"]
        EV["研判 evals + Relay<br/>候选卡片"]
        TK["工单 tickets"]
        EFF["副作用队列 effects"]
        EX["执行器 executor<br/>槽位、工作目录、提示词"]
        OUT["出站 outbox<br/>流式卡片 cardsync"]
        API["本机 HTTP<br/>pb 回调 / 后台接口"]
        DB[("SQLite<br/>state/person-bot.db")]
    end

    subgraph TMUX["tmux 会话"]
        RT["router<br/>常驻 CLI，只路由"]
        WK["worker<br/>每张工单一个 CLI"]
    end

    subgraph RES["worker 可用的资源"]
        CODE["本机代码目录 / worktree"]
        DOC["飞书文档"]
        ENV["可访问的环境（SSH）"]
    end

    WEB["后台页面<br/>Vue 3 + Element Plus"]

    FS -- "长连接 + 历史补收" --> IN
    GT -- "PR 评论轮询" --> IN
    IN --> GATE --> EV
    IN -- "工单话题上的后续消息" --> TK
    EV -- "粘贴候选卡片" --> RT
    RT -- "pb route / reply" --> API
    API --> TK
    TK --> EFF --> EX
    EX -- "拉起、投递" --> WK
    WK -- "pb ack / step / answer / report" --> API
    WK --> CODE
    WK --> DOC
    WK --> ENV
    WK -- "gcode 开 PR" --> GT
    TK --> OUT
    OUT -- "卡片、消息" --> FS
    OUT -- "PR 评论" --> GT
    WEB <--> API
    IN -.- DB
    TK -.- DB
    EFF -.- DB
    OUT -.- DB
```

服务里的各个线程不直接互相调用，都读写同一个 SQLite。router 和 worker 是独立的 CLI 进程，只通过 `pb` 回调服务。

### 处理流程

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

与 superagent 一致：router 只路由，技术判断全部归 worker。

| 事情 | 谁定 |
| --- | --- |
| 接不接（accept / attach / stop / ignore）、工单类型（编码 / 问答 / 群总结）、标题、确认语、分类 | router |
| 用哪个 CLI、模型、思考强度 | 后台配置，按工单类型 |
| 在哪个仓库干、怎么查、怎么改 | worker（`pb workspace`；拿不准时问林晓） |
| 给人看的最终结果 | worker 写，卡片原样展示；router 只在没有卡片时（PR、纯文本）补一句 |
| 改配置 | 只有林晓在后台改，router 不能改；例外：林晓本人在飞书里让 bot 给人开通权限，worker 用 `pb grant` 只追加白名单（必须引用她本人那条消息） |

两阶段启动：编码工单先在空目录里「定位」，worker 判断好仓库后执行 `pb workspace`，程序在那个仓库里重新拉起 CLI，仓库的 `AGENTS.md` / `CLAUDE.md` 由 CLI 自动加载，交接说明附在任务后面。

### 一条群消息怎么走

1. 长连接收到消息，转成 Trigger，按消息 ID 去重。回复机器人消息的，挂回原来的话题。
2. 在进行中工单话题里的消息，直接交给那张工单的 worker（白名单的人的话会处理，其他人的只作上下文）。工单已结束时，@ 机器人的消息直接恢复工单，没 @ 的交给 router 判断是不是追问。
3. 群接收方式为「全部」时，白名单的人 30 分钟内在本群有工单，不 @ 的后续消息作为「接续候选」交给 router 判断。
4. 白名单的人 @ 机器人或私聊，进研判队列；@ 林晓本人（没 @ 机器人）只有群接收方式为「全部」时才进研判，默认「仅 @bot」的群不触发；其他消息只存下来，给 worker 当近期群聊背景。
5. router 收到候选卡片，用 `pb route` 决定；接单后程序建工单、开飞书卡片、排启动。
6. 执行器拉起 worker：图片、文件先下载到本地，路径写进 task.md；近期群聊只给 worker，不给 router。
7. worker 在卡片上实时显示思路与进展（`pb step`、`pb answer`），完成后 `pb report ready`。群里超过 800 字（群总结 1500）、私聊超过 1500 字会被退回重写。
   - 交付物是文件时用 `pb file <路径>`：程序把文件传到本人云空间「机器人对话文件/<群名>/」（该群成员可读；私聊工单只授权给对方本人），在原话题里发链接，不往群里发文件消息。云文档不可用时才退回发文件消息。
   - 不在工作目录、疑似含口令密钥、超过 20 MB 的文件会被拦下，由程序直接问本人（两个选项：放行 / 不发）。本人放行后程序自己上传并发链接，不再经过 worker。
   - 只有本人能决定的事用 `pb report … --owner-todo "<一句话>" [--options "A|B"]`：程序私聊本人，并在后台「待处理」列一条「等你处理」。每条待办两个选项，本人在后台点按钮，或私聊回「1 / 2」「确认 / 不发」（可带工单号，不带时处理最近一条）。worker 给了选项的，本人的选择会送回工单；不给时默认「已处理 / 不处理」。工单照常结束，待办独立保留。结果正文里写了「林晓：」「需要林晓」却没带这个参数的报告会被退回。
   - 后台页面的脚本更新后，开着的标签页会自己刷新一次。
8. 卡片收尾显示最终结果；编码工单绑定 PR 后，PR 上的新评论会回流给同一个 worker。

## 技术栈

| 层 | 选型 | 说明 |
| --- | --- | --- |
| 语言与运行时 | Python 3.12+ | 单进程、多线程，线程之间只通过数据库通信 |
| 第三方依赖 | `lark-oapi` | 飞书长连接与 REST；这是唯一的运行时依赖 |
| 存储 | SQLite（WAL 模式） | 标准库 `sqlite3`，每行存一份 JSON，一个文件 `state/person-bot.db` |
| HTTP 服务 | 标准库 `http.server`（`ThreadingHTTPServer`） | 只监听 127.0.0.1，承载后台页面、后台接口和 `pb` 回调 |
| 前端 | Vue 3.5.13 + Element Plus 2.9.1 | 文件已放在 `person_bot/web/vendor/`，浏览器直接加载，没有构建步骤 |
| 会话托管 | tmux | router 一个常驻会话，每张工单一个 worker 会话 |
| AI 编程 CLI | Claude Code、Codex、dsh-TUI | 通过 `person_bot/agents/` 的适配层接入，按工单类型在后台配置 |
| 消息卡片 | 飞书 CardKit 流式卡片 | 进度和答案边生成边更新 |
| 代码托管 | Gitee（经 `gcode` 命令行） | 查仓库、克隆、开 PR、PR 评论回流 |
| 进程托管 | bash + nohup 守护循环 | `bin/person-bot`，异常退出 10 秒后重启 |
| 测试 | pytest | 页面相关的少数用例需要 Node.js，没有时自动跳过 |

## 技术组件

| 组件 | 形态 | 作用 |
| --- | --- | --- |
| 收件与准入 | 服务内线程 | 飞书长连接收消息、历史补收，去重后按白名单和群设置决定进不进研判 |
| 研判队列与 Relay | 服务内线程 | 把待研判的消息拼成候选卡片，保序粘贴进 router 会话并确认送达 |
| router | tmux 常驻 CLI 会话 | 只做路由：接不接、哪类工单、标题和确认语 |
| 工单 | 数据库里的状态机 | 一件事一张工单，记录输入、派工、报告和结束原因 |
| 执行器 | 服务内线程 | 管槽位、准备工作目录、拼提示词、拉起和巡检 worker |
| worker | 每张工单一个 tmux CLI 会话 | 查代码、答问题、改代码开 PR、总结群聊 |
| `pb` | 零依赖命令行客户端 | router 和 worker 用它经本机 HTTP 回调服务（接单、进度、汇报） |
| 副作用队列 | 数据库表 + 服务内线程 | 启动、投递、取消、克隆先落库再执行，重启后可续 |
| 出站队列与卡片同步 | 数据库表 + 服务内线程 | 把确认语、结果和卡片更新发到飞书或 PR，失败重试，按幂等键去重 |
| PR 轮询 | 服务内线程 | 把绑定 PR 上的新评论当作消息送回同一张工单 |
| 后台 | 本机网页 | 待处理、工单、对话摘要、统计、配置、演练场 |
| 配置版本 | 数据库表 | 每次保存生成一个版本，可回滚 |

代码目录与职责的对应关系：

| 目录 / 文件 | 职责 |
| --- | --- |
| `model.py` `store.py` `ids.py` | 领域模型（Trigger、Ticket、Assignment、Report 等）、SQLite 存储、幂等键 |
| `intake.py` `gate.py` | 收件、去重、扇出、接续、准入 |
| `evals.py` `router/` | 研判批次与超时、router 会话、卡片投递（Relay）、router 的 `pb` 命令 |
| `tickets.py` `workers.py` `repos.py` | 工单生命周期、三类工单的差异表（字数上限等）、Gitee 仓库目录与克隆 |
| `executor/` `agents/` | 槽位、工作目录（原目录 / worktree / 影子仓库）、提示词拼装、tmux 拉起、巡检；三种 CLI 的适配 |
| `effects.py` `outbox.py` `cards.py` `channels.py` | 副作用队列、出站队列、流式卡片状态机 |
| `feishu/` `gitee/` | 长连接与 REST、附件下载、CardKit 卡片、群事实同步；gcode 封装与 PR 轮询 |
| `files.py` | worker 交付文件（`pb file`）：准入检查、敏感内容扫描、发回原话题、云空间留档 |
| `events.py` `review.py` | 业务事件日志；读事件日志出复盘（`bin/person-bot review`、每周一私聊本人） |
| `probe.py` `repair.py` | 本机 CLI 探测；探测失败后的复测、固定配方和只读诊断 |
| `playground.py` | 后台演练场：复用收件、工单和出站队列 |
| `environments.py` | 可访问环境的 ssh 命令、连通测试、专用密钥生成 |
| `pbapi.py` `http.py` `bin/pb` | worker / router 回调入口；`bin/pb` 是零依赖客户端 |
| `admin.py` `views.py` `web/` | 后台接口与页面（Vue 3 + Element Plus，已内置，无需构建） |
| `config.py` | 配置即规则版本：每次保存生成新版本，可回滚 |
| `prompts/` | router、worker 及三类工单的内置提示词；`team/` 是后台可改的团队段默认值 |

## 后台

浏览器打开 <http://127.0.0.1:8787/>。页面包括待处理、工单、对话摘要、统计、配置和演练场。

### 待处理

首页列出需要本人处理的事：选仓库、回答 worker 的问题、worker 报上来的本人待办（「等你处理」，两个选项点一个），以及被拦下、等本人放行的文件。worker 提问时，可以在「等你回答」卡片里直接填答案，答案作为本人的话交给 worker 继续处理；在飞书话题里回复也可以，两边先到的生效，后到的会提示已有人回答。

### 配置

| 分类 | 子页 | 管什么 |
| --- | --- | --- |
| 接入 | 白名单、群、续接与上下文 | 谁能找机器人；每个群的说明、默认目录、接收方式（全部 / 仅 @bot / 关闭）；私聊和群聊续接窗口、近期群聊带几轮、研判超时 |
| 处理 | CLI 与模型、提示词、并发与会话 | router 和三类 worker 的 CLI、模型、思考强度，本机 CLI 探测；团队段提示词（沟通、范围、交付）与 router 补充规则；槽位、空闲退出、会话保留 |
| 资源 | 工作目录、Gitee 仓库、环境 | worker 可读的目录；仓库根目录与 PR 轮询；可登录的服务器（只存私钥路径，页面不收密码，可测连通、生成专用密钥） |
| 记录 | 版本历史 | 每次保存一个版本，可回滚 |

群的接收方式有三档。「全部」：@ 机器人、@ 本人、同群接续都接。「仅 @bot」：只接 @ 机器人的消息，@ 本人不触发；没设置过的群按这一档处理。「关闭」：不接新请求，已有工单话题里的消息照常送达。

### 演练场

后台侧栏的「演练场」在网页上模拟某个群里的对话：用该群的设置和近期群聊上下文，走真实的 router 和 worker，回复只留在网页里，不会自动发到群。演练消息不会混入真实群聊上下文。

- **左边是会话列表**：历史对话都留着，可以切换、重命名、删除（删除只是从列表里去掉，已经开出的工单还在「工单」页）。新建对话时选要模拟的群。
- **中间是仿群聊的消息流**：你的消息在右，bot 的回复在左，按飞书卡片的样子显示确认语、步骤进度、流式正文，Markdown 正常渲染。每条完成的回答可以「发送到群」（选一个机器人所在的群，进出站队列）或复制。
- **可以发图片和文件**：粘贴截图、把文件拖进来，或点「图片或文件」选。一次最多 6 个，每个不超过 10 MB、合计不超过 25 MB。附件存到 `state/attachments/<消息 ID>/`，和飞书附件走同一条路交给 worker（本地路径写进任务），7 天后一起清理。
- **右边是「幕后」**：选中那条消息 router 是怎么判的（结果、耗时、分类、理由），开了哪张工单（类型、CLI、目录、状态、`tmux attach` 命令），以及 worker 报过的每一步。点任意一条消息切换，可以收起。
- **等你处理的事直接在对话里处理**：worker 提问、要你选仓库、报了本人待办时，对话末尾出现和「待处理」页同样的卡片，不用跳走。

### 右下角的立绘

后台每个页面右下角常驻 router 的立绘「值班助手」；每张进行中的工单再出一个 worker，立绘按它用的 CLI 换（claude / codex / dsh）。

<img src="person_bot/web/mascot/router-poses.gif" width="150" alt="值班助手的各个姿势">

| 发生了什么 | 立绘 |
| --- | --- |
| 空闲 | router 捧着杯子，偶尔眨眼；每隔十几到三十秒随机做个小动作（喝一口、伸懒腰、听歌、看书、吃饼干、张望、逗猫、看手机） |
| router 研判中 | 托腮看写字板 |
| 接单 | router 递出工单卡片，对应 CLI 的 worker 入场 |
| worker 处理中 / 排队、克隆 | worker 打字或拿放大镜查资料，两种姿势来回换 / 抱着沙漏等，变灰 |
| worker 等你回答、等选仓库、受阻 | worker 举手提问，router 挥手，气泡写明哪张工单在等什么 |
| 工单完成 | worker 举着打勾的文件把结果交回 router，router 欢呼并报用时 |
| 有事等你处理 | router 挥手，点气泡跳到「待处理」 |
| CLI 跑不通或未安装 | router 举扳手，点气泡跳到「CLI 与模型」（只是身份异常不常驻提醒，点开时提一句） |
| 长连接断开、router 不在线、回复发送失败 | router 慌张，气泡写原因 |
| 已暂停处理 | router 举暂停牌 |
| 深夜或 20 分钟没动静 | router 打瞌睡 |

点一下 router 看当前概况，连戳三下有反应；按住可以拖到别处，位置记在浏览器里。不想看可以关掉：侧栏底部的「右下角立绘」开关，或右键菜单里的「关闭立绘」，选择记在浏览器里。右键菜单里还有「收起」（缩成右下角的小头像，带待处理数）、「演示各状态」（用假数据把上面的状态过一遍，可暂停和单步）和「回到右下角」。系统开了「减少动态效果」时只换图不做动画。

router 的图是本项目原创，在 `person_bot/web/mascot/`。仓库里不带 worker 的图，没有图时 worker 显示成写着 CLI 名字的小牌子；想配图，按该目录 `CREDITS.md` 里的文件名放进去即可。

## 运维

```bash
bin/person-bot start                 # 后台启动；守护循环在异常退出 10 秒后自动重启
bin/person-bot status                # 进程、长连接、待发消息
bin/person-bot restart --when-idle   # 等没有执行中的回合、router 空闲再重启
bin/person-bot logs                  # 看运行日志
bin/person-bot review --since 7d     # 读事件日志出复盘，不需要服务在运行
bin/person-bot router                # attach 进 router 会话（Ctrl-b d 退出）
bin/person-bot stop
bin/person-bot help                  # 全部命令和选项
```

- 改了代码或提示词后，重启一律用 `--when-idle`。直接 stop 或 kill router 会话，可能丢掉 router 正在写的回复。
- 项目放在 `~/Desktop`、`~/Documents`、`~/Downloads` 下时不要用 launchd 托管：launchd 拉起的进程没有这些目录的访问权限，会以退出码 78 结束。`bin/person-bot start` 用的是 nohup 守护循环。
- 服务启动时及每 30 分钟自动探测一次本机 CLI 的版本和身份，worker 用的 CLI 还会在临时目录里真跑一个回合。后台「CLI 与模型」页也可以手动探测。除 AI CLI 外还探测 `tmux`、`git`、`ssh`、`python3`、`node`、`gcode`、`larkbot`，`lark-cli` 会查本人身份是否可用；身份检查失败或连不上只标「身份异常」，不触发自动修复。要探测自己的工具，在 `person_bot/probe.py` 的 `PROBES` 里加一行。
- 如果规定对外的 `claude` 和 `codex` 必须经本机代理出网，把 `person_bot/config.py` 的 `LOCAL_PROXY_ONLY` 设成 `True`：claude 认它自己 `settings.json` 里配的代理（必须是本机地址且端口能连上），codex 只经包装脚本 `~/.cx-line/cxline run <参数>` 启动；代理没配、端口不通或脚本不在，探测直接判「跑不通」，worker 也不退回直连。默认 `False`；这时有该脚本就经它启动 codex，没有就直接调用。
- 探测失败会自动修复：先复测排除偶发，再按固定配方修（`person_bot/repair.py` 的 `RECIPES`）；修不了的由 claude 只读诊断（提示词 `prompts/repair.md`），把原因和修复命令私聊给本人，回「同意」或在后台点同意后才执行。每次处理都记在「CLI 与模型」页的「修复记录」里。
- 接管工单：首页或工单页复制 `tmux attach -t pb-worker-<cli>-T-xxxx`，进去直接和 worker 对话。

### `state/` 目录

| 路径 | 内容 |
| --- | --- |
| `person-bot.db` | 全部业务数据（消息正文 7 天后抹掉） |
| `person-bot.log` / `.out` / `.pid` | 运行日志（不含正文，10 MB 滚动保留 5 份，重复的网络告警 10 分钟合并一条）、进程输出、进程号 |
| `events/events-YYYYMM.jsonl` | 业务事件日志：一行一个事件，带工单号和群名，不含消息正文。复盘用，见下节 |
| `bot-files.json` | 云空间留档目录的 token（根目录和各群子文件夹）及已授权记录，新进的群首次留档时自动建文件夹并授权 |
| `run/<工单>/` | 该工单的 `prompt.md`、`task.md`、专用 `pb`、CLI 配置 |
| `work/` | 不需要仓库的工单的工作目录、worktree |
| `shadow/` | 非 git 代码目录的影子仓库（改动另存一份记录） |
| `attachments/<消息>/` | 下载给 worker 的图片和文件，7 天后删除 |

`state/` 里有聊天内容和凭证相关的运行数据，已在 `.gitignore` 里，不要提交。

### 事件日志与复盘

运行日志只管服务本身（连接、轮询、报错）。一张工单从头到尾发生了什么，看 `state/events/`，用工单号就能串起来：

| 事件 | 含义 | 谁记 |
| --- | --- | --- |
| `route` | router 的决定（接、挂、忽略）和耗时 | 程序 |
| `ticket_open` / `ticket_end` | 开单、结束（原因、总耗时、轮数） | 程序 |
| `turn` / `report` | worker 一轮结束、一次汇报（状态、字数、是否带问题或本人待办） | 程序 |
| `owner_todo` | 本人待办的创建和完成（含响应时长） | 程序 |
| `owner_step_in` | 本人在别人的工单话题里发话 | 程序 |
| `followup` | 请求人在结果之后再次发话 | 程序 |
| `file` | 文件交付：发出、拦下、留档是否成功 | 程序 |
| `notify_fail` | 通知或回复没送达 | 程序 |
| `gap` | worker 说自己做不到某件事（`pb gap`） | worker |
| `effect` | worker 在工作目录之外留下痕迹（`pb effect`） | worker |

`bin/person-bot review --since 7d` 把这些汇成一页：工单量与用时、本人下场和被追问的比例、本人待办的响应时长和未处理项、能力缺口排行、文件交付、工单之外的动作、没送达的通知。服务每周一 9 点后把过去 7 天的复盘私聊给本人。

迭代规则：同一类 `gap` 一周出现 2 次及以上，或本人下场的工单比例超过 20%，就立一项改进；改完看下一期同一指标有没有降。

## 开发

```bash
.venv/bin/pip install pytest
.venv/bin/python -m pytest -q        # 全部测试，约 30 秒
```

- 测试不联网，飞书、Gitee 和 CLI 都用假实现。少数页面用例需要 Node.js，没有时自动跳过；tmux 相关用例在没有 tmux 时跳过。
- 改提示词、配置项或分工口径时，同步更新本 README。

## 时间线

| 日期 | 事件 |
| --- | --- |
| 2026-10-31 | 上游 dsh-superagent-prototype 发布 |
| 2026-11-06 | 项目启动。写完设计文档后，当天完成存储与领域模型、准入、收件、研判、工单状态机、副作用队列和出站队列；接上飞书收发、tmux 执行器（Claude Code、Codex、dsh-TUI）、router 常驻会话、Gitee PR 绑定与评论回流、本机后台；随后做了一轮后端重构（CLI 适配器、出站 Channel），加上 Gitee 仓库定位、克隆和选仓库 |
| 2026-11-07 | 飞书流式卡片：问答和群总结改走卡片，worker 用 `pb step` 报步骤；飞书与 Gitee 出站分线程 |
| 2026-11-10 | 对照 superagent 做架构评审，把分工收敛为「router 只路由，技术判断归 worker」，引入两阶段启动；加入群聊接续、群设置、团队段提示词、可访问的环境、worker 巡检和等空闲重启；清理后定为 1.0.0 |
| 2026-11 至 2026-12 | 自用期间加入演练场、在飞书里给人开通权限（`pb grant`）、无权限提示 |
| 2026-12-14 | 修复「引用结果卡片对同事说话会重开工单」；导出脱敏版并开源 |
| 2026-12-15 | 同步自用版的两项更新：后台「等你回答」卡片可以直接回答 worker 的问题；群接收方式默认改为「仅 @bot」，@ 本人只在设为「全部」的群里触发 |
| 2026-12-16 | 同步自用版的更新：文件交付（`pb file`）、本人待办（`pb report --owner-todo`）、业务事件日志与每周复盘（`bin/person-bot review`）、CLI 探测失败后的自动修复、运行日志滚动与降噪 |
| 2026-12-17 | 同步自用版的更新：后台右下角的立绘（router 与 worker 互动）、图标按立绘角色重做并补齐各尺寸、CLI 探测加 `ssh` / `python3` / `node` 和 `lark-cli` 本人身份检查；演练场重构（会话列表、发图片和文件、Markdown 渲染、幕后面板）；worker 立绘头顶显示执行进度；可选的「只走本机代理」开关 |

## 已知边界

- Gitee 和飞书的接入按作者自己的环境写成，域名和 ID 是代码里的常量，还没有做成配置项。
- 只在 macOS 上用过。
- 群聊接续（接收方式「全部」）是 superagent 里的 inferred 灰区：同一人 30 分钟内不 @ 的新话题也可能被 router 开成新工单，尚未实现 superagent 的 observe（只记录不接）。
- worker 运行在本人账号下、权限最高。可写范围靠提示词、工作目录和巡检约束，不是系统级隔离。
- 后台只监听 127.0.0.1，写操作带本机令牌。
- `pb file` 的敏感内容扫描只是起步清单，会漏报，不能当成安全保证。云空间留档的群文件夹对该群成员可读（把群加为文件夹的阅读协作者，里面的文件自动继承），私聊的留档仅本人可见；不开「组织内可读」。
- `gap` 和 `effect` 靠 worker 自己上报，会有漏记；程序记录的其余事件不依赖模型自觉。
- 自动修复里访问外网的代理地址（`person_bot/repair.py` 的 `VPN`）是作者本机的设置，用之前改成自己的。

## 参与贡献

欢迎提 Issue 和 Pull Request。

- 提交前跑一遍 `.venv/bin/python -m pytest -q`，修 bug 时先补一条会失败的用例。
- 不要提交 `state/` 目录，也不要把真实的人名、域名、open_id、内网地址写进代码、测试和文档。
- 新增依赖、配置项或抽象层之前，先在 Issue 里说明为什么非加不可。

## 许可

[MIT](LICENSE)

## 致谢

- [deepseek-ai/dsh-superagent-prototype](https://github.com/deepseek-ai/dsh-superagent-prototype)：领域模型、准入与研判规则、分工和说话规矩的来源，MIT 许可。
- [lark-oapi](https://github.com/larksuite/oapi-sdk-python)、[Vue](https://vuejs.org/)、[Element Plus](https://element-plus.org/)。

"""python -m person_bot serve [--state PATH]：常驻收发飞书消息（第 2 份计划；router 与 worker 在第 3 份）。"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from .admin import Admin
from .config import ConfigStore
from .evals import Evals
from .events import Events
from .files import Archive, FileDelivery
from .executor.runner import Cloner, Executor
from .executor.tmux import Tmux
from .effects import Effects
from .feishu.api import FeishuApi
from .channels import OutboxDispatcher
from .feishu.channel import FeishuChannel
from .feishu.cardsync import CardSync
from .cards import Cards
from .feishu.live import DISCONNECT_LIMIT_S, LiveFeed
from .feishu.attachments import Attachments, purge_attachments
from .feishu.groups import GroupReconciler
from .feishu.poll import HistoryPoller, fill_chat_names, fill_user_names
from .gitee.api import GiteeApi
from .gitee.channel import GiteeChannel
from .gitee.poll import PrPoller
from .http import start_http_server
from .intake import Intake
from .outbox import Outbox
from .playground import Playground, WebChannel
from .repos import RepoCatalog
from .router.commands import RouterCommands
from .router.relay import Relay
from .router.session import RouterSession
from .pbapi import Hooks, PbApi
from .sources import Source
from .store import Store
from .tickets import Tickets
from .views import Views
from .probe import TICK_S as PROBE_TICK_S, probe_all, probe_due
from .repair import Repairs
from . import review

ROOT = Path(__file__).resolve().parents[1]
WEB = Path(__file__).resolve().parent / "web"
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
WATCHDOG_S = 30


class RedactQuery(logging.Filter):
    """去掉日志里 URL 的查询串（长连接地址里带 access_key、ticket）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = re.sub(r"(wss?://[^\s?]+)\?\S*", r"\1?<redacted>", record.getMessage())
        record.args = None
        return True
log = logging.getLogger("person_bot")


def load_credentials() -> tuple[str, str] | None:
    """飞书变量缺失时从 ~/.zshrc 的 `export LARKSUITE_CLI_*=` / `export LARK_TWIN_*=` 行补进进程环境，已有的不覆盖。

    后台进程不一定有 shell 环境；补进来后，由本服务拉起的 tmux server 及其中的 worker 才能继承本人身份的 lark-cli 变量。
    返回机器人凭证 (app_id, secret)，缺失时返回 None。
    """
    zshrc = Path(os.environ.get("HOME", "~")).expanduser() / ".zshrc"
    if zshrc.exists():
        for line in zshrc.read_text(errors="ignore").splitlines():
            m = re.match(r"\s*export\s+(LARKSUITE_CLI_\w+|LARK_TWIN_\w+)=(.*)$", line)
            if m and not os.environ.get(m.group(1)):
                os.environ[m.group(1)] = m.group(2).strip().strip("'\"")
    app_id, secret = os.environ.get("LARK_TWIN_APP_ID"), os.environ.get("LARK_TWIN_APP_SECRET")
    return (app_id, secret) if app_id and secret else None


NOISY_LOGGERS = ("Lark", "person_bot.feishu.poll", "person_bot.feishu.groups", "person_bot.feishu.live")
NOISE_WINDOW_S = 600
LOG_MAX_BYTES, LOG_BACKUPS = 10 * 1024 * 1024, 5


class RateLimit(logging.Filter):
    """飞书重连、轮询失败这类重复告警限频：同一类 10 分钟只写第一条，下一条写出时带上期间合并的条数。

    同一类 = 同一个 logger、同一级别、抹掉数字和各种 ID 后相同的消息。ERROR 及以上只对 SDK（Lark）限频，
    本项目自己的错误一律照写。放在 RedactQuery 之后，拿到的 record.msg 已是最终文本。
    """

    def __init__(self, window_s: float = NOISE_WINDOW_S, clock: Callable[[], float] = time.time):
        super().__init__()
        self.window_s, self.clock = window_s, clock
        self.seen: dict[tuple, list] = {}  # 类别 → [窗口起点, 被合并的条数]

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.name.startswith(NOISY_LOGGERS):
            return True
        if record.levelno >= logging.ERROR and not record.name.startswith("Lark"):
            return True
        text = record.getMessage()
        shape = re.sub(r"\d+", "N", re.sub(r"\b(?:o[cu]|om)_?[0-9a-zA-Z_]{8,}|[0-9a-f]{16,}", "<id>", text))[:120]
        k, now = (record.name, record.levelno, shape), self.clock()
        slot = self.seen.get(k)
        if slot is not None and now - slot[0] < self.window_s:
            slot[1] += 1
            return False
        if slot is not None and slot[1]:
            record.msg = f"{text}（此前 {int(self.window_s // 60)} 分钟内同类 {slot[1]} 条已合并）"
            record.args = None
        self.seen[k] = [now, 0]
        if len(self.seen) > 500:  # 防止类别无限增长
            for old in [x for x, v in self.seen.items() if now - v[0] >= self.window_s]:
                del self.seen[old]
        return True


def configure_logging(state: Path) -> None:
    """日志写 state/person-bot.log，按大小滚动。所有处理器（含 SDK 自带的终端处理器）都抹掉 URL 查询串里的凭证，
    并对重复的网络告警限频。业务过程另见 state/events/（events.py）。"""
    from logging.handlers import RotatingFileHandler
    if not logging.getLogger().handlers:  # 与 basicConfig 一致：根日志器已有处理器时不再加，也不白开文件
        handler = RotatingFileHandler(state / "person-bot.log", maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
                                      encoding="utf-8", delay=True)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    for name in ("", "Lark"):
        for h in logging.getLogger(name).handlers:
            if not any(isinstance(f, RedactQuery) for f in h.filters):
                h.addFilter(RedactQuery())
            if not any(isinstance(f, RateLimit) for f in h.filters):
                h.addFilter(RateLimit())


def every(seconds: float, name: str, fn: Callable[[float], object]) -> None:
    def loop() -> None:
        while True:
            try:
                fn(time.time())
            except Exception:
                log.exception("%s 出错", name)
            time.sleep(seconds)
    threading.Thread(target=loop, name=name, daemon=True).start()


def build(state: Path, port: int, creds: tuple[str, str]) -> SimpleNamespace:
    """装配全部组件（不启动线程、不连网），serve 和测试共用。"""
    state.mkdir(parents=True, exist_ok=True)
    app = SimpleNamespace(state=state, port=port)
    app.store = Store(state)
    app.configs = ConfigStore(app.store)
    app.effects = Effects(app.store)
    app.outbox = Outbox(app.store, app.effects)
    app.relay = Relay(app.store)
    app.gitee_api = GiteeApi()
    app.repos = RepoCatalog(app.store, app.configs, app.gitee_api)
    app.cards = Cards(app.store, app.effects, app.outbox)
    app.events = Events(state)
    app.outbox.events = app.events
    app.tickets = Tickets(app.store, app.configs, app.effects, app.outbox, relay=app.relay, repos=app.repos,
                          cards=app.cards, events=app.events)
    probe = lambda name: probe_all(app.store, time.time(), only=name, models=app.configs.current().probe_model)
    app.probe = probe
    app.repairs = Repairs(app.store, app.configs, app.outbox, probe, prompt=ROOT / "prompts" / "repair.md")
    app.intake = Intake(app.store, app.configs, app.tickets, repairs=app.repairs)
    app.playground = Playground(app.store, app.configs, app.intake, app.outbox, files_root=state / "attachments")
    app.evals = Evals(app.store, app.configs, app.tickets, app.outbox, repos=app.repos, cards=app.cards)
    app.api = FeishuApi(*creds)
    app.cardsync = CardSync(app.store, app.cards, app.effects, app.api)
    app.feed = LiveFeed(app.store, app.configs, app.intake, *creds)
    tmux = Tmux()
    app.executor = Executor(app.store, app.configs, app.tickets, app.effects, tmux, state=state, port=port,
                            pb=ROOT / "bin" / "pb", prompts=ROOT / "prompts", repos=app.repos,
                            attachments=Attachments(app.store, app.api, state / "attachments"))
    app.cloner = Cloner(app.store, app.configs, app.tickets, app.effects, app.repos)
    app.router = RouterSession(app.store, app.configs, tmux, app.relay, app.evals, app.tickets, state=state,
                               port=port, pb=ROOT / "bin" / "pb", prompts=ROOT / "prompts")
    app.router_commands = RouterCommands(app.store, app.configs, app.evals, app.tickets, app.outbox,
                                       cards=app.cards)
    app.pbapi = PbApi(app.store, app.tickets, router=app.router_commands, is_router=app.router.is_router_token,
                      cards=app.cards)
    app.files = FileDelivery(app.store, app.tickets, app.api, Archive(state), outbox=app.outbox)
    app.pbapi.files = app.files
    app.pbapi.attachments = app.executor.attachments
    app.hooks = Hooks(app.store, app.tickets, screen=lambda s: tmux.capture(s, 200), router=app.router)
    app.pr_poller = PrPoller(app.store, app.configs, app.intake, app.tickets, app.outbox, app.gitee_api)
    app.sources: list[Source] = [HistoryPoller(app.store, app.configs, app.intake, app.api), app.pr_poller]
    app.group_reconciler = GroupReconciler(app.store, app.api)  # 机器人所在群的对账：不产生消息，不算来源
    # 飞书、Gitee 各一个发送线程：慢的 Gitee 调用不拖住飞书回复
    app.dispatchers = {"feishu": OutboxDispatcher(app.outbox, [FeishuChannel(app.api, app.store), WebChannel()]),
                       "gitee": OutboxDispatcher(app.outbox, [GiteeChannel(app.gitee_api)])}
    started = time.time()

    def snapshot() -> dict:
        now = time.time()
        with app.store.tx() as tx:
            chats = len(tx.kv_get("feishu-chats") or {})
        return {"live": app.feed.check(), "pid": os.getpid(), "started_at": started, "uptime_s": int(now - started),
                "chats": chats, "outbox_sendable": len(app.outbox.sendable(now)),
                "outbox_problems": len(app.outbox.problems()),
                "running_turns": {p: app.executor.running_turns(p) for p in ("auto", "human")},
                "router_alive": tmux.has(app.router.session_name()) and tmux.pane_alive(app.router.session_name()),
                "relay_pending": len(app.relay.pending()),
                "router_busy": bool(app.router.info().get("busy")),       # router 正在处理一轮（含刚收到的报告）
                "evaluating": len(app.evals.outstanding())}
    app.snapshot = snapshot
    app.views = Views(app.store, app.configs, app.tickets, app.relay, router_info=app.router.info,
                      running_turns=app.executor.running_turns, snapshot=snapshot,
                      sessions=tmux.sessions)
    app.playground.views = app.views
    app.admin = Admin(app.store, app.evals, app.tickets, configs=app.configs, shadow=app.executor.shadow,
                      outbox=app.outbox, relay=app.relay, views=app.views, router_commands=app.router_commands,
                      probe=probe, repairs=app.repairs, tmux=tmux,
                      feishu_api=app.api, gitee_api=app.gitee_api, reconcile=app.group_reconciler.run_once, playground=app.playground)
    app.pbapi.grant = app.admin.grant
    app.admin_token = secrets.token_hex(16)
    return app


def serve(state: Path, port: int = 8787) -> None:
    for k in PROXY_VARS:
        os.environ.pop(k, None)
    creds = load_credentials()
    if creds is None:
        print("缺少 LARK_TWIN_APP_ID / LARK_TWIN_APP_SECRET", file=sys.stderr)
        raise SystemExit(2)
    state.mkdir(parents=True, exist_ok=True)
    configure_logging(state)
    app = build(state, port, creds)
    log.info("person-bot 启动，状态目录 %s", state)
    try:
        http = start_http_server(port, snapshot=app.snapshot, pb=app.pbapi.handle, hook=app.hooks.handle,
                                 admin=app.admin.handle, api_get=app.admin.get, api_post=app.admin.post,
                                 admin_token=app.admin_token, page=WEB / "admin.html", static=WEB)
    except OSError as e:
        log.error("端口 %s 无法监听：%s", port, e)
        print(f"端口 {port} 无法监听（{e}），换一个端口：--port <端口> 或 PERSON_BOT_PORT", file=sys.stderr)
        app.store.close()
        raise SystemExit(3)
    log.info("本机接口 http://127.0.0.1:%s（后台页面 /，/healthz、/pb、/hook、/admin、/api）", port)
    resumed = app.executor.recover(time.time())
    if resumed:
        log.info("重启恢复：%s 张工单带恢复说明续跑", resumed)
    for src in app.sources:
        every(src.interval_s, src.name, src.run_once)
    for name, d in app.dispatchers.items():
        every(2, f"outbox-{name}", d.run_once)
    every(1, "cards", app.cardsync.run_once)      # 回复卡片单独一个线程：按已生成的内容更新卡片，不拖住普通回话
    every(2, "executor", app.executor.run_once)
    every(5, "clone", app.cloner.run_once)        # 克隆最长 10 分钟，单独一个线程，不拖住派工和投递
    every(2, "router", app.router.run_once)
    every(PROBE_TICK_S, "probe", lambda now: probe_due(app.store, app.configs.current(), now, lambda: app.probe(None)))  # 配置里打开定时检测才跑，默认关
    every(30, "repair", app.repairs.run_once)   # 探测失败的 CLI：复测、配方、诊断；诊断要几分钟，单独一个线程
    every(600, "cleanup", app.executor.cleanup)
    every(600, "chat-names", lambda now: fill_chat_names(app.store, app.api, now))
    every(app.group_reconciler.interval_s, "groups", app.group_reconciler.run_once)  # 启动即对账一次，之后每小时
    every(3600, "user-names", lambda now: fill_user_names(app.store, app.api, now))
    every(60, "owner-asks", app.tickets.remind_owner_asks)   # 私聊问过本人半小时没答复：再私聊提醒一次
    every(60, "owner-todos", app.tickets.remind_owner_todos)  # 留给本人的待办同样只提醒一次
    every(3, "file-release", app.files.run_once)   # 本人放行的文件：上传云文档并把链接发到原话题
    every(600, "review", lambda now: weekly_review(app, now))   # 每周一 9 点（北京时间）后把复盘私聊给本人
    every(86400, "purge", app.intake.purge_text)
    every(86400, "purge-attachments", lambda now: purge_attachments(state / "attachments", now))  # 附件同正文，7 天后删

    def watchdog(now: float) -> None:
        if not app.feed.check():
            log.error("飞书长连接断开超过 %s 秒，退出进程等待重启", DISCONNECT_LIMIT_S)
            logging.shutdown()
            os._exit(1)
    every(WATCHDOG_S, "watchdog", watchdog)
    try:
        app.feed.start()
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("飞书长连接启动失败")
        raise
    finally:
        http.shutdown()
        http.server_close()
        app.store.close()


def accept(port: int, body: dict) -> int:
    """调试接单：把请求转给运行中的服务（数据库由服务独占）。"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/admin/accept", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "person-bot"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"接单失败：{e.code} {e.read().decode(errors='ignore')}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"连不上服务（端口 {port}）：{e}", file=sys.stderr)
        return 1
    print(f"已接单 {data['ticket_id']}，接管：tmux attach -t {data['session']}")
    return 0


def weekly_review(app: SimpleNamespace, now: float) -> bool:
    """每周一次：把截至本周一 9 点（北京时间）的 7 天复盘私聊给本人，与后台「统计」里那一期是同一段。
    发没发过记在 kv 里，重启不重复发。"""
    with app.store.tx() as tx:
        if not review.weekly_due(now, tx.kv_get("review-week")):
            return False
        until = review.week_start(now)
        since, week = until - 7 * 86400, review.week_id(until)
        text = review.render(review.build(app.events.read(0), since, until, now), since, until)
        app.outbox.queue(tx, key=f"review:{week}", ticket_id=None, worker=None,
                         channel=f"user:{app.configs.current().owner_open_id}", purpose="notice", text=text,
                         reply_to=None, now=now, limit=len(text))
        tx.kv_set("review-week", week)
    return True


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="person_bot")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="常驻收发飞书消息")
    s.add_argument("--state", type=Path, default=Path("state"), help="状态目录（数据库、日志），默认 ./state")
    s.add_argument("--port", type=int, default=int(os.environ.get("PERSON_BOT_PORT", "8787")),
                   help="本机 HTTP 端口（健康检查 /healthz，后续 pb 与后台页面复用），默认 8787 或 PERSON_BOT_PORT")
    a = sub.add_parser("accept", help="调试：对某话题待研判的消息直接接单（需服务在运行）")
    a.add_argument("--thread", required=True, help="话题键，如 oc_xxx:om_xxx（见 disposition / trigger 表）")
    a.add_argument("--worker", default="coding", choices=["coding", "qa", "summary"])
    a.add_argument("--directory")
    a.add_argument("--title")
    a.add_argument("--port", type=int, default=int(os.environ.get("PERSON_BOT_PORT", "8787")))
    r = sub.add_parser("review", help="读事件日志出复盘（不需要服务在运行）")
    r.add_argument("--state", type=Path, default=Path("state"))
    r.add_argument("--since", default="7d", help="回看多久：7d、24h、90m，默认 7d")
    args = p.parse_args(argv)
    if args.cmd == "review":
        now = time.time()
        since = now - review.parse_since(args.since)
        print(review.render(review.build(Events(args.state).read(0), since, now, now), since, now))
        return
    if args.cmd == "serve":
        serve(args.state, args.port)
    elif args.cmd == "accept":
        raise SystemExit(accept(args.port, {"thread": args.thread, "worker": args.worker,
                                            "directory": args.directory, "title": args.title}))


if __name__ == "__main__":
    main()

"""配置与规则版本：每次保存生成不可变的新版本，版本号即规则版本（spec §11）。"""
from __future__ import annotations

import dataclasses
from typing import Literal

from .agents import adapter_for
from .model import Json
from .store import Store

# 只影响之后启动的 CLI（含 worker 才读的「交付」团队段）：改了不作废进行中的研判
LAUNCH_SETTINGS = {"router_cli", "router_model", "router_effort", "worker_cli", "worker_model", "worker_effort",
                   "team_delivery", "environments", "probe_model", "probe_auto"}
TEAM_PROMPT_LIMIT = 2000
AUTO_CLI = "auto"   # worker_cli 的特殊值：接单时按近期探测耗时选最快的 CLI

# 对外的 AI CLI（claude、codex）是否必须经本机代理出网。True：代理没配、端口不通或 codex 专线脚本不在时，
# 探测直接判「跑不通」，worker 也不退回直连。没有本机代理的环境设成 False。
LOCAL_PROXY_ONLY = False
OWNER_OPEN_ID = "ou_00000000000000000000000000000001"


class ConfigConflict(RuntimeError):
    """保存时基于的版本已不是最新。"""


@dataclasses.dataclass(frozen=True)
class Person(Json):
    name: str
    open_id: str
    gitee: str | None = None


@dataclasses.dataclass(frozen=True)
class Directory(Json):
    path: str
    kind: Literal["code", "doc"]
    description: str                  # 给 worker 看：这里放的是什么
    worktree: bool
    gitee_repo: str | None = None


@dataclasses.dataclass(frozen=True)
class Environment(Json):
    """worker 可以登录查看的环境（测试机、客户现场跳板等）。只存私钥路径，不存私钥内容。"""
    name: str
    host: str                         # 主机名或 IP；不走 SSH 的环境也可以填网址
    user: str = ""
    port: int = 22
    key: str = ""                     # 私钥文件路径，空则用本机默认密钥 / ~/.ssh/config
    note: str = ""                    # 这台机器是什么、日志在哪、允许做什么


ENV_NOTE_LIMIT = 500
GROUP_NOTE_LIMIT = 300
RECEIVE_MODES = ("all", "mention", "off")


@dataclasses.dataclass(frozen=True)
class GroupSetting(Json):
    """一个群的人工设置（规则层）。没有设置的群默认仅 @bot。"""
    chat_id: str
    note: str = ""                    # 群说明：给 router 判断要不要接、给 worker 了解背景
    directory: str | None = None      # 默认工作目录：只给 worker 参考
    receive: str = "mention"          # all：@bot、@本人、同群接续都接；mention：只接 @bot；off：不接新请求（已有工单话题照常送达）


@dataclasses.dataclass(frozen=True)
class Config(Json):
    version: int = 1
    owner_open_id: str = OWNER_OPEN_ID
    bot_open_id: str = "ou_00000000000000000000000000000002"
    bot_app_id: str = "cli_0000000000000000"
    whitelist: tuple[Person, ...] = (Person("林晓", OWNER_OPEN_ID, None),)
    directories: tuple[Directory, ...] = ()
    clis: tuple[str, ...] = ("claude", "codex", "dsh")
    router_cli: str = "claude"
    router_model: str = ""
    router_effort: str = ""
    worker_model: dict = dataclasses.field(default_factory=dict)
    worker_effort: dict = dataclasses.field(default_factory=dict)
    worker_cli: dict = dataclasses.field(default_factory=dict)   # 值为 CLI 名，或 auto：接单时取近期探测最快的
    probe_model: dict = dataclasses.field(default_factory=lambda: {"claude": "haiku"})  # 探测用的便宜模型；留空用 CLI 默认
    probe_auto: bool = False           # 每小时自动探测本机 CLI；默认关，只在后台手动探测
    slots_auto: int = 4
    slots_human: int = 2
    idle_keep_s: int = 7200
    session_keep_s: int = 30 * 86400   # 工单结束后 tmux 会话保留时长
    dm_window_s: int = 1800
    group_window_s: int = 1800       # 同群同发起人的任务候选窗口；0 关闭
    followup_window_s: int = 0       # 引用追问自动接续窗口；0 不限
    group_context_window_s: int = 1800
    group_context_rounds: int = 10   # 一条群成员发言及其已有机器人回复算一轮；0 关闭
    eval_timeout_s: int = 120
    router_rules: str = ""
    team_communication: str = ""     # 团队段「沟通」：router 与 worker
    team_scope: str = ""             # 团队段「范围」：router 与 worker
    team_delivery: str = ""          # 团队段「交付」：只给 worker
    gitee_poll_s: int = 60
    repos_root: str = "~/repos"   # 新克隆的仓库放这里；也扫描其下一级目录找已有克隆
    groups: tuple[GroupSetting, ...] = ()
    environments: tuple[Environment, ...] = ()   # 给编码、问答 worker：可访问的环境与 SSH 密钥

    def is_whitelisted(self, actor: str) -> bool:
        return any(actor in (p.open_id, p.gitee) for p in self.whitelist if actor)

    def directory(self, path: str) -> Directory | None:
        return next((d for d in self.directories if d.path == path), None)

    def group(self, chat_id: str | None) -> GroupSetting:
        return next((g for g in self.groups if g.chat_id == chat_id), None) or GroupSetting(chat_id or "")


def _validate(c: Config) -> None:
    for name in ("group_window_s", "followup_window_s", "group_context_window_s"):
        value = getattr(c, name)
        if type(value) is not int or not 0 <= value <= 7 * 86400:
            raise ValueError(f"{name} 须为 0–604800 的整数秒")
    if type(c.group_context_rounds) is not int or not 0 <= c.group_context_rounds <= 20:
        raise ValueError("group_context_rounds 须为 0–20 的整数")
    for name in ("team_communication", "team_scope", "team_delivery"):
        if not isinstance(getattr(c, name), str) or len(getattr(c, name)) > TEAM_PROMPT_LIMIT:
            raise ValueError(f"{name} 须为不超过 {TEAM_PROMPT_LIMIT} 字的文本")
    seen = set()
    for g in c.groups:
        if not g.chat_id or g.chat_id in seen:
            raise ValueError(f"群设置的 chat_id 为空或重复：{g.chat_id!r}")
        seen.add(g.chat_id)
        if g.receive not in RECEIVE_MODES:
            raise ValueError(f"接收方式须为 {'/'.join(RECEIVE_MODES)}：{g.receive}")
        if len(g.note) > GROUP_NOTE_LIMIT:
            raise ValueError(f"群说明最多 {GROUP_NOTE_LIMIT} 字")
        if g.directory and c.directory(g.directory) is None:
            raise ValueError(f"默认目录不在工作目录配置里：{g.directory}")
    names = set()
    for e in c.environments:
        if not e.name.strip() or not e.host.strip():
            raise ValueError("环境的名称和地址不能为空")
        if e.name in names:
            raise ValueError(f"环境名称重复：{e.name}")
        names.add(e.name)
        if type(e.port) is not int or not 1 <= e.port <= 65535:
            raise ValueError(f"{e.name} 的端口须为 1–65535")
        if "PRIVATE KEY" in e.key or "\n" in e.key:
            raise ValueError(f"{e.name}：这里填私钥文件的路径，不要粘贴私钥内容")
        if len(e.note) > ENV_NOTE_LIMIT:
            raise ValueError(f"环境备注最多 {ENV_NOTE_LIMIT} 字")
    if not 30 <= c.eval_timeout_s <= 600:
        raise ValueError("eval_timeout_s 须在 30–600 秒")
    if c.slots_auto < 0 or c.slots_human < 0:
        raise ValueError("槽位不能为负")
    if c.idle_keep_s < 0 or c.session_keep_s < 0:
        raise ValueError("保留时长不能为负")
    if not isinstance(c.worker_cli, dict):
        raise ValueError("worker_cli 必须是按工单类型配置的对象")
    for kind, cli in c.worker_cli.items():
        if kind not in ("coding", "qa", "summary") or (cli and cli != AUTO_CLI and cli not in c.clis):
            raise ValueError(f"worker_cli 不合法：{kind} → {cli}")
    if (not isinstance(c.probe_model, dict) or set(c.probe_model) - set(c.clis)
            or any(not isinstance(v, str) or len(v) > 200 or any(ch in v for ch in "\n\r\x00 ") for v in c.probe_model.values())):
        raise ValueError("probe_model 须为 CLI → 模型名 的对象，模型名不含空白")
    if type(c.probe_auto) is not bool:
        raise ValueError("probe_auto 须为 true 或 false")
    adapter_for(c.router_cli).validate_options(c.router_model, c.router_effort)
    for values in (c.worker_model, c.worker_effort):
        if (not isinstance(values, dict) or set(values) - {"coding", "qa", "summary"}
                or any(not isinstance(v, str) for v in values.values())):
            raise ValueError("worker 模型设置包含未知类型")
    for kind in ("coding", "qa", "summary"):
        model, effort = c.worker_model.get(kind, ""), c.worker_effort.get(kind, "")
        cli = c.worker_cli.get(kind)
        if (not cli or cli == AUTO_CLI) and (model or effort):
            raise ValueError(f"{kind} 指定模型或思考强度前，请先固定 CLI")
        if cli and cli != AUTO_CLI:
            adapter_for(cli).validate_options(model, effort)
    router = adapter_for(c.router_cli)
    if not router.restricted_ok:  # 必须实现 router 启动、回调及权限配置
        raise ValueError(f"{c.router_cli} 不能当 router：{router.restricted_why}")


class ConfigStore:
    def __init__(self, store: Store):
        self.store = store

    def current(self) -> Config:
        with self.store.tx() as tx:
            return self._current(tx)

    def _current(self, tx) -> Config:
        rows = tx.select("config_version", order="version DESC LIMIT 1")
        if rows:
            return Config.from_json(rows[0]["config"])
        c = Config()
        tx.put("config_version", "1", {"version": 1, "config": c.to_json(), "note": "默认", "at": 0.0, "base": 0}, version=1)
        return c

    def save(self, changes: dict, base_version: int, note: str, now: float) -> Config:
        with self.store.tx() as tx:
            cur = self._current(tx)
            if base_version != cur.version:
                raise ConfigConflict(f"当前版本 v{cur.version}，保存基于 v{base_version}")
            data = cur.to_json() | changes | {"version": cur.version + 1}
            new = Config.from_json(data)
            _validate(new)
            tx.put("config_version", str(new.version),
                   {"version": new.version, "config": new.to_json(), "note": note, "at": now, "base": base_version},
                   version=new.version)
            return new

    def at(self, version: int) -> Config:
        """某个历史版本的配置（工单按接单时的版本拼团队段）；版本不存在时用当前。"""
        with self.store.tx() as tx:
            row = tx.get("config_version", str(version))
            return Config.from_json(row["config"]) if row else self._current(tx)

    def history(self) -> list[dict]:
        with self.store.tx() as tx:
            self._current(tx)
            return tx.select("config_version", order="version DESC")

    def rollback(self, version: int, base_version: int, now: float) -> Config:
        with self.store.tx() as tx:
            row = tx.get("config_version", str(version))
        if row is None:
            raise KeyError(version)
        old = dict(row["config"])
        old.pop("version")
        return self.save(old, base_version, f"回滚到 v{version}", now)

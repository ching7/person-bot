"""本机管理操作：命令行的 /admin/*（调试接单），后台页面的 /api/*（读：Views；写：post）。"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

import dataclasses

from .config import Config, ConfigConflict, Environment, OWNER_OPEN_ID, LAUNCH_SETTINGS
from .environments import check, keygen
from .effects import Effect
from .executor.launch import worker_base_prompt
from .executor.shadow import check_directory
from .feishu.groups import groups as feishu_groups
from .ids import worker_session
from .ids import key
from .model import AssignmentState, Input, TicketState, WorkerKind
from .router.cards import policy_card
from .router.session import router_prompt
from .store import Store, set_paused
from .repair import AlreadyDecided
from . import review, version
from .tickets import AlreadyResolved

log = logging.getLogger(__name__)
PROMPTS = Path(__file__).resolve().parents[1] / "prompts"
ANSWER_LIMIT = 2000  # 后台回答工单问题的字数上限

# 后台可改的配置项（目录保存前逐个检测；版本走 rollback）
EDITABLE = {"whitelist", "directories", "router_cli", "router_model", "router_effort", "worker_model", "worker_effort", "worker_cli", "probe_model", "probe_auto", "router_rules", "idle_keep_s", "dm_window_s", "session_keep_s",
            "slots_auto", "slots_human", "gitee_poll_s", "eval_timeout_s", "repos_root",
            "group_window_s", "followup_window_s", "group_context_window_s", "group_context_rounds",
            "team_communication", "team_scope", "team_delivery", "groups", "environments"}
TEAM_LABELS = {"team_communication": "沟通", "team_scope": "范围"}   # 「交付」只给 worker，不送 router


class Admin:
    def __init__(self, store: Store, evals, tickets, clock: Callable[[], float] = time.time, configs=None,
                 shadow=None, *, outbox=None, relay=None, views=None, router_commands=None,
                 probe: Callable[[str | None], list] | None = None, tmux=None, feishu_api=None, gitee_api=None,
                 reconcile: Callable[[float], dict] | None = None, playground=None, repairs=None):
        self.store, self.evals, self.tickets, self.clock = store, evals, tickets, clock
        self.configs = configs or evals.configs
        self.shadow = shadow
        self.outbox, self.relay, self.views, self.router_commands, self.probe = \
            outbox, relay, views, router_commands, probe
        self.tmux = tmux
        self.feishu_api, self.gitee_api = feishu_api, gitee_api
        self.playground = playground
        self.repairs = repairs
        self.reconcile = reconcile  # 机器人所在群的对账（后台「立即对账」）
        self._people_at = None
        self._people_lock = threading.Lock()
        self._people_warning = ""

    # ---- 配置唯一入口（spec §11：配置即规则版本） ----
    def save_config(self, changes: dict, base_version: int, note: str) -> tuple[int, dict]:
        now = self.clock()
        current = self.configs.current().to_json()
        changed = {k for k, v in changes.items() if current.get(k) != v}
        if "groups" in changes:  # 群设置只能落在已知的群上（含已退出的）
            known = feishu_groups(self.store)
            unknown = [g.get("chat_id") for g in changes["groups"] or [] if g.get("chat_id") not in known]
            if unknown:
                return 400, {"error": f"不认识的群：{'、'.join(map(str, unknown))}"}
        try:
            saved = self.configs.save(changes, base_version, note, now)
        except ConfigConflict:
            return 409, {"error": f"已被别人改过（当前 v{self.configs.current().version}），请刷新后再改"}
        except (ValueError, TypeError, KeyError) as e:
            return 400, {"error": str(e)}
        if "router_rules" in changes:  # router 只在启动时读提示词文件：新规则随卡片送到正在运行的会话
            rules = (changes["router_rules"] or "").strip() or "（已清空）"
            note = f"{note}；补充规则改为：{rules[:1500]}"
        for field, label in TEAM_LABELS.items():  # router 只在启动时读提示词：新段落随规则变更卡送到运行中的会话
            if field in changed:
                note = f"{note}；团队约定「{label}」改为：{(changes[field] or '').strip() or '（恢复默认）'}"
        if changed - LAUNCH_SETTINGS:
            self._policy_changed(saved.version, note, now)
        elif changed & {"router_cli", "router_model", "router_effort"} and self.relay is not None:
            # 旧会话没有 busy 记录时，用正常通知取得一次 Stop 回调，不猜测它是否空闲。
            with self.store.tx() as tx:
                self.relay.enqueue(tx, f"pol-{saved.version}",
                                   policy_card(saved.version, "router 启动设置已更新，请完成当前研判后正常结束本轮，后台随后应用新配置。"),
                                   "policy", {}, now)
        return 200, {"version": saved.version}

    def _policy_changed(self, version: int, note: str, now: float) -> None:
        self.evals.policy_changed(version, now)
        with self.store.tx() as tx:
            affected = self.tickets.notify_policy_changed(tx, version, now)
            if self.relay is not None:
                self.relay.enqueue(tx, f"pol-{version}", policy_card(version, note), "policy", {}, now)
        if affected:
            log.info("规则 v%s：%s 张工单收到规则变更", version, len(affected))

    @staticmethod
    def _check_whitelist(people: list) -> str | None:
        if not any(p.get("open_id") == OWNER_OPEN_ID for p in people):
            return "不能把本人从白名单里删掉"
        for p in people:
            if not (p.get("name") or "").strip():
                return "姓名不能为空"
            if not str(p.get("open_id") or "").startswith("ou_"):
                return f"{p.get('name')} 的 open_id 必须以 ou_ 开头"
        if len({p["open_id"] for p in people}) != len(people):
            return "open_id 重复"
        return None

    @staticmethod
    def _check_environments(envs: list) -> tuple[list, str | None]:
        """去掉首尾空白；私钥要是本机存在、只有本人可读的文件（否则 ssh 会拒绝使用）。"""
        out = []
        for e in envs:
            e = {k: (v.strip() if isinstance(v, str) else v) for k, v in e.items()}
            key = e.get("key") or ""
            if key and "PRIVATE KEY" not in key:
                path = Path(key).expanduser()
                if not path.is_absolute():
                    return [], f"{e.get('name')}：私钥路径须为绝对路径"
                if not path.is_file():
                    return [], f"{e.get('name')}：私钥文件不存在：{key}"
                if path.stat().st_mode & 0o077:
                    return [], f"{e.get('name')}：私钥权限过宽，ssh 会拒绝使用，请先 chmod 600 {key}"
            out.append(e)
        return out, None

    def _environment_action(self, name: str, row: dict) -> tuple[int, dict]:
        """测连通 / 生成专用密钥：用页面上还没保存的这一行。从不接收密码。"""
        row = {k: (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        if not row.get("host"):
            return 400, {"error": "先填地址"}
        try:
            env = Environment.from_json({**row, "name": row.get("name") or row["host"], "port": int(row.get("port") or 22)})
        except (TypeError, ValueError):
            return 400, {"error": "端口须为数字"}
        if name == "env-keygen":
            try:
                return 200, keygen(env)
            except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                return 400, {"error": str(e)}
        _, err = self._check_environments([row])
        return 200, ({"ok": False, "detail": err} if err else check(env))

    @staticmethod
    def _check_directories(dirs: list) -> tuple[list, list, str | None]:
        """工作目录逐个检测，有不通过的整次保存都不做。返回（规整后的目录，检测结果，错误）。"""
        checks = [check_directory(d["path"]) for d in dirs]
        bad = [f"{c['path']}：{c['error']}" for c in checks if not c["ok"]]
        value = [{"path": d["path"], "kind": d.get("kind", "code"), "description": d.get("description", ""),
                  "worktree": bool(d.get("worktree", False)), "gitee_repo": d.get("gitee_repo") or None} for d in dirs]
        return value, checks, ("有目录检测不通过：" + "；".join(bad)) if bad else None

    def _warm_later(self, dirs: list, checks: list) -> None:
        """保存后在后台为非 git 的代码目录预热影子仓库。"""
        if self.shadow is not None:
            todo = [Path(d["path"]).expanduser() for d, c in zip(dirs, checks) if d["kind"] == "code" and not c["git"]]
            threading.Thread(target=self._warm, args=(todo,), name="shadow-warm", daemon=True).start()

    def _warm(self, paths: list[Path]) -> None:
        for p in paths:
            try:
                if not self.shadow.ready(p):
                    self.shadow.snapshot(p, "person-bot 首次快照")
            except Exception:
                logging.getLogger(__name__).exception("影子仓库预热失败 %s", p)

    def _people(self) -> dict[str, dict]:
        # 群成员由机器人权限读取；本部署的全员姓名搜索接口不可用。
        # 不把网络调用放进数据库事务，不把域账号猜成 Gitee 账号。
        with self.store.tx() as tx:
            names = tx.kv_get("feishu-user-names") or {}
            chats = tx.kv_get("feishu-chats") or {}
        now = self.clock()
        with self._people_lock:
            if self.feishu_api is not None and (self._people_at is None or now - self._people_at > 60):
                errors = 0
                for chat, kind in chats.items():
                    if kind == "p2p":
                        continue
                    try:
                        names.update(self.feishu_api.chat_members(chat))
                    except Exception:
                        errors += 1
                self._people_warning = "部分群成员暂时无法刷新，当前包含缓存结果" if errors else ""
                self._people_at = now
                with self.store.tx() as tx:
                    names = {**(tx.kv_get("feishu-user-names") or {}), **names}
                    tx.kv_set("feishu-user-names", names)
            else:
                with self.store.tx() as tx:
                    names = tx.kv_get("feishu-user-names") or {}
        people = {}
        for oid, display in names.items():
            parts = display.strip().rsplit(None, 1)
            account = parts[-1] if len(parts) == 2 and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", parts[-1]) else ""
            people[oid] = {"name": parts[0] if account else display.strip(), "open_id": oid, "account": account}
        for person in self.configs.current().whitelist:
            people.setdefault(person.open_id, {"name": person.name, "open_id": person.open_id, "account": ""})
        return people

    def _find_people(self, q: dict) -> tuple[int, dict]:
        query = str(q.get("q") or "").strip()
        if not query:
            return 200, {"people": []}
        if len(query) > 80:
            return 400, {"error": "姓名过长"}
        matches = [p for p in self._people().values() if query.casefold() in p["name"].casefold()]
        matches.sort(key=lambda p: (p["name"] != query, p["name"], p["account"], p["open_id"]))
        return 200, {"people": matches[:50], "more": len(matches) > 50, "warning": self._people_warning}

    def _resolve_person(self, q: dict) -> tuple[int, dict]:
        person = self._people().get(q.get("open_id"))
        if person is None:
            return 404, {"error": "查不到此人，请重新按姓名查询并选择"}
        existing = next((p for p in self.configs.current().whitelist if p.open_id == person["open_id"]), None)
        account = person["account"]
        gitee = existing.gitee if existing else None
        warning = ""
        if account and self.gitee_api is not None:
            try:
                found = self.gitee_api.user(account)
                if found and found.get("username") == account:
                    gitee = account
                elif not gitee:
                    warning = "未查到对应的 Gitee 账号，已留空；飞书白名单仍可保存"
            except Exception:
                warning = "Gitee 暂时无法查询，保留已有账号，新成员暂留空"
        elif not gitee:
            warning = "未取得可核对的 Gitee 账号，已留空；飞书白名单仍可保存"
        return 200, {"person": {"name": person["name"], "open_id": person["open_id"], "gitee": gitee},
                     "warning": warning}

    # ---- 林晓在飞书里让 bot 加白名单（pb grant） ----
    def grant(self, trigger: dict, who: list[str], now: float) -> tuple[int, dict]:
        """trigger：工单里林晓本人发的那条消息（由 pbapi 核对属于该工单）。
        who 为空：只列出本群一天内 @ 过 bot 但被拦下的人，不改配置。"""
        from .intake import DENY_RECENT_KEEP_S
        config = self.configs.current()
        if (trigger.get("source") != "feishu" or trigger.get("actor_kind") != "person"
                or not config.owner_open_id or trigger.get("actor") != config.owner_open_id):
            return 403, {"error": "只有林晓本人发的消息才能授权，请引用她的那条消息的 trigger_id"}
        chat = trigger.get("chat_id") or ""
        with self.store.tx() as tx:
            recent = [r for r in tx.kv_get(f"deny-recent:{chat}") or [] if now - r["at"] < DENY_RECENT_KEEP_S]
        people = self._people()
        name_of = lambda oid: (people.get(oid) or {}).get("name") or oid
        latest = {}
        for r in recent:
            latest[r["actor"]] = r
        candidates = [{"name": name_of(a), "open_id": a, "at": r["at"]} for a, r in latest.items()
                      if not config.is_whitelisted(a)]
        if not who:
            return 200, {"candidates": candidates}
        chosen, errors = {}, []
        for w in (x.strip().lstrip("@") for x in who if x.strip()):
            if w.startswith("ou_"):
                hits = [w]
            else:
                hits = [c["open_id"] for c in candidates if c["name"] == w] or \
                       [p["open_id"] for p in people.values() if p["name"] == w]
            if len(hits) == 1:
                chosen[hits[0]] = name_of(hits[0]) if hits[0] in people else w
            elif not hits:
                errors.append(f"找不到「{w}」，请用 open_id 或群里的显示名")
            else:
                errors.append(f"「{w}」有重名：{'、'.join(hits)}，请改用 open_id")
        if errors:
            return 400, {"error": "；".join(errors), "candidates": candidates}
        add = [{"name": n, "open_id": oid, "gitee": None} for oid, n in chosen.items() if not config.is_whitelisted(oid)]
        version = config.version
        if add:
            bad = [p["open_id"] for p in add if not p["open_id"].startswith("ou_") or not (p["name"] or "").strip()]
            if bad:
                return 400, {"error": f"open_id 不合法：{'、'.join(bad)}"}
            wl = [p.to_json() for p in config.whitelist] + add  # 只追加，不动已有成员
            code, data = self.save_config({"whitelist": wl}, config.version,
                                          f"林晓在飞书里让 bot 加白名单：{'、'.join(p['name'] for p in add)}")
            if code != 200:
                return code, data
            version = data["version"]
        requeued = []
        if self.router_commands is not None:  # 一小时内被拦的那条 @：开通后直接重新研判，不用对方再 @ 一次
            for oid in chosen:
                r = latest.get(oid)
                if r and now - r["at"] < 3600 and self.router_commands.cmd_requeue({"trigger_id": r["trigger_id"]}, now)[0] == 200:
                    requeued.append(chosen[oid])
        return 200, {"version": version, "added": [p["name"] for p in add],
                     "already": [n for oid, n in chosen.items() if config.is_whitelisted(oid)], "requeued": requeued}

    # ---- 后台 /api ----
    def get(self, name: str, q: dict) -> tuple[int, dict | str]:
        if name == "playground":
            return self.playground.read(q.get("session"))
        if name == "playground/share-status":
            return self.playground.share_status(q.get("session"), q.get("key"))
        if name == "playground/groups":
            return self.playground.groups()
        if name == "playground/sessions":
            return self.playground.sessions()
        if name == "playground/file":
            return self.playground.file(q.get("session"), q.get("trigger"), q.get("name"))
        if name == "repairs":  # 配置页「模型与 CLI」的修复记录
            return 200, {"repairs": self.repairs.history() if self.repairs else []}
        if name == "people":
            return self._find_people(q)
        if name == "person":
            return self._resolve_person(q)
        if name == "repos/list":  # 配置页「仓库」的列表
            if self.tickets.repos is None:
                return 200, {"repos": [], "at": None, "error": "未接入仓库目录"}
            now = self.clock()
            repos = self.tickets.repos.all(now)
            rows = [{"path": r.path, "namespace": r.path.rpartition("/")[0], "name": r.path.rpartition("/")[2],
                     "desc": r.desc, "http": r.http, "active_at": r.active_at, "local": r.local} for r in repos]
            return 200, {"repos": rows, **self._repos_status(repos, now)}
        if name == "repos":  # 选仓库卡片的搜索框
            repos = self.tickets.repos.search(q.get("q") or "", self.clock()) if self.tickets.repos else []
            return 200, {"repos": [{"path": r.path, "desc": r.desc, "local": r.local} for r in repos[:10]]}
        if name == "version":
            return 200, version.info()
        v = self.views
        if name == "ticket":  # 工作台中间那一栏。只有这里给原文，规则见 Views.ticket
            found = v.ticket(q.get("id"))
            return (200, found) if found else (404, {"error": "没有这张工单"})
        days = int(q.get("days") or 7) if str(q.get("days") or "7").isdigit() else 7
        # 保留 home 接口，网页使用 workbench
        pages = {"home": lambda: v.home(), "workbench": lambda: v.workbench(), "missed": lambda: v.missed(days),
                 "stats": lambda: v.stats(days), "stats.csv": lambda: v.stats_csv(days),
                 "config": lambda: v.config(), "reviews": lambda: v.reviews(q.get("period"))}
        if name not in pages:
            return 404, {"error": f"未知页面 {name}"}
        return 200, pages[name]()

    def post(self, name: str, body: dict) -> tuple[int, dict]:
        now = self.clock()
        try:
            if name == "playground/send":
                return self.playground.send(body, now)
            if name == "playground/share":
                return self.playground.share(body, now)
            if name == "playground/rename":
                return self.playground.rename(body)
            if name == "playground/delete":
                return self.playground.delete(body)
            if name == "config":
                changes = body.get("changes") or {}
                bad = set(changes) - EDITABLE
                if bad:
                    return 400, {"error": f"这些配置项不能在这里改：{', '.join(sorted(bad))}"}
                if "whitelist" in changes:
                    err = self._check_whitelist(changes["whitelist"])
                    if err:
                        return 400, {"error": err}
                if "environments" in changes:
                    envs, err = self._check_environments(changes["environments"] or [])
                    if err:
                        return 400, {"error": err}
                    changes = changes | {"environments": envs}
                if "repos_root" in changes:
                    root = str(changes["repos_root"] or "").strip()
                    if root and not Path(root).expanduser().is_absolute():  # 相对路径随进程工作目录漂移
                        return 400, {"error": "仓库根目录必须是绝对路径"}
                    if not root or not Path(root).expanduser().is_dir():
                        return 400, {"error": f"目录不存在：{root}"}
                    changes = changes | {"repos_root": root}
                checks = None
                if "directories" in changes:
                    dirs, checks, err = self._check_directories(changes["directories"] or [])
                    if err:
                        return 400, {"error": err, "checks": checks}
                    changes = changes | {"directories": dirs}
                code, res = self.save_config(changes, int(body["base_version"]), body.get("note") or "后台修改配置")
                if code == 200 and checks is not None:
                    self._warm_later(changes["directories"], checks)
                return code, res
            if name == "repos/refresh":  # 不开事务：RepoCatalog 自己分段读写，拉取期间不占库
                if self.tickets.repos is None:
                    return 404, {"error": "未接入仓库目录"}
                return 200, self._repos_status(self.tickets.repos.all(now, refresh=True), now)
            if name == "rollback":
                try:
                    saved = self.configs.rollback(int(body["version"]), int(body["base_version"]), now)
                except ConfigConflict:
                    return 409, {"error": f"已被别人改过（当前 v{self.configs.current().version}），请刷新后再改"}
                self._policy_changed(saved.version, f"回滚到 v{body['version']}", now)
                return 200, {"version": saved.version}
            if name in ("env-test", "env-keygen"):
                return self._environment_action(name, body.get("environment") or {})
            if name == "check-dirs":
                return 200, {"checks": [check_directory(d["path"]) for d in body.get("directories") or []]}
            if name == "pause":
                with self.store.tx() as tx:
                    took = set_paused(tx, bool(body.get("on")), now)
                    if not body.get("on"):
                        self.tickets.resume_deferred(tx, now)
                if took:
                    self.evals.shift_delivered(took)
                return 200, {"paused": bool(body.get("on"))}
            if name == "stop":
                with self.store.tx() as tx:
                    self.tickets.stop(tx, body["ticket_id"], by_person=True, now=now)
                return 200, {"ok": True}
            if name == "close-session":
                return self._close_session(body["ticket_id"])
            if name == "end":  # 「等你审阅」卡片上的结束工单：人确认已完成，不再等 PR
                with self.store.tx() as tx:
                    self.tickets.end(tx, body["ticket_id"], "completed", now)
                return 200, {"ok": True}
            if name == "retry":
                return self._retry(body["ticket_id"], now)
            if name == "choose-repo":
                return self._choose_repo(body, now)
            if name == "answer":
                return self._answer(body, now)
            if name == "owner-reply":
                return self._owner_reply(body, now)
            if name == "missed-take":
                return self._missed_take(body, now)
            if name == "requeue":
                results = [self.router_commands.cmd_requeue({"trigger_id": t}, now) for t in body["trigger_ids"]]
                errors = [r[1]["error"] for r in results if r[0] != 200]
                if errors and len(errors) == len(results):
                    return 400, {"error": "；".join(errors)}
                if body.get("decision_id"):
                    self._dismiss(body["decision_id"])
                return 200, {"ok": True}
            if name == "groups/reconcile":
                if self.reconcile is None:
                    return 400, {"error": "没有接入群对账"}
                return 200, self.reconcile(now)
            if name == "prompt-preview":  # 只拼装不保存：用当前配置叠上未保存的改动
                changes = {k: v for k, v in (body.get("changes") or {}).items() if k in EDITABLE}
                preview = Config.from_json(self.configs.current().to_json() | changes)
                return 200, {"router": router_prompt(preview, PROMPTS, "<pb>"),
                             "workers": {k.value: worker_base_prompt(k, preview, PROMPTS) for k in WorkerKind}}
            if name in ("relay-retry", "relay-dismiss"):
                with self.store.tx() as tx:
                    dropped = tx.kv_get("relay-dropped") or []
                    x = next((x for x in dropped if x["msg_id"] == body["msg_id"]), None)
                    if x is None:
                        return 400, {"error": "这条消息已处理过"}
                    tx.kv_set("relay-dropped", [y for y in dropped if y is not x])
                    if name == "relay-retry":  # 换新 msg id：旧 id 已记为完成，且 router 按 [msg:id] 确认送达
                        new = f"{x['msg_id']}-re{int(now)}"
                        self.relay.enqueue(tx, new, x["text"].replace(f"[msg:{x['msg_id']}]", f"[msg:{new}]", 1),
                                           x["kind"], x["ref"], now)
                return 200, {"ok": True}
            if name == "dismiss":
                self._dismiss(body["decision_id"])
                return 200, {"ok": True}
            if name == "outbox-retry":
                with self.store.tx() as tx:
                    row = tx.get("outbox", body["key"])
                    if row is None or row["state"] != "pending":
                        return 400, {"error": "这条回复已不在待发队列"}
                    row.update(failures=0, error=None)
                    tx.put("outbox", row["key"], row, ticket=row["ticket_id"], channel=row["channel"],
                           state=row["state"], seq=row["seq"])
                    e = tx.get("effect", f"reply:{row['key']}")
                    if e:
                        cur = Effect.from_json(e)
                        self.outbox.effects._put(tx, dataclasses.replace(cur, due=now, attempts=0, error=None))
                return 200, {"ok": True}
            if name == "owner-todo-done":
                with self.store.tx() as tx:
                    hit = self.tickets.finish_owner_todo(tx, now, "web", todo_id=body["todo_id"],
                                                         choice=1 if body.get("choice") else 0)
                return (200, {"ok": True}) if hit else (404, {"error": "这条待办已经处理过了"})
            if name == "review-item":  # 统计页「复盘」：记本人对一条建议的结论，只进事件日志
                k, state, note = str(body.get("key") or ""), body.get("state"), str(body.get("note") or "").strip()
                if not review.ITEM_KEY.fullmatch(k) or state not in review.STATES:
                    return 400, {"error": "没有这条建议，或结论不在可选项里"}
                if len(note) > review.NOTE_LIMIT:
                    return 400, {"error": f"备注最多 {review.NOTE_LIMIT} 字"}
                self.tickets.events.log("review_item", now, actor="owner", key=k, state=state, note=note or None)
                return 200, {"ok": True}
            if name == "outbox-drop":
                self.outbox.gone(body["key"], "后台手动丢弃", now)
                return 200, {"ok": True}
            if name == "probe":
                if self.probe is None:
                    return 404, {"error": "未接入 CLI 探测"}
                return 200, {"clis": self.probe(body.get("name"))}
            if name in ("repair", "repair-decide") and self.repairs is None:
                return 404, {"error": "未接入 CLI 修复"}
            if name == "repair":  # 手动要求诊断一个探测失败的 CLI（不受冷却限制），修复线程下一轮处理
                try:
                    self.repairs.request(body["name"])
                except ValueError as e:
                    return 400, {"error": str(e)}
                return 200, {"ok": True}
            if name == "repair-decide":  # 与本人私聊回复先到者生效，后到的 409
                try:
                    with self.store.tx() as tx:
                        self.repairs.decide(tx, body["id"], bool(body["approve"]), "后台", now)
                except AlreadyDecided as e:
                    return 409, {"error": f"已处理（{e}）"}
                return 200, {"ok": True}
        except KeyError as e:
            return 400, {"error": f"缺少或找不到：{e}"}
        return 404, {"error": f"未知操作 {name}"}

    def _repos_status(self, repos: list, now: float) -> dict:
        with self.store.tx() as tx:
            cache, err = tx.kv_get("gitee-repos"), tx.kv_get("gitee-repos-error")
        return {"count": len(repos), "at": cache["at"] if cache else None, "error": err["error"] if err else None}

    def _choose_repo(self, body: dict, now: float) -> tuple[int, dict]:
        """后台「选仓库」卡片：与林晓的私聊回复先到者生效，后到的 409。"""
        choice = {k: body[k] for k in ("repo", "directory", "no_code", "give_up") if body.get(k)}
        if len(choice) != 1:
            return 400, {"error": "repo / directory / no_code / give_up 只能选一个"}
        try:
            with self.store.tx() as tx:
                self.tickets.resolve_repo(tx, body["ticket_id"], choice, now)
        except AlreadyResolved:
            return 409, {"error": "已处理"}
        except ValueError as e:
            return 400, {"error": str(e)}
        return 200, {"ok": True}

    def _answer(self, body: dict, now: float) -> tuple[int, dict]:
        """后台「等你回答」卡片：答案送给 worker。飞书话题里已有人回复、或工单已结束时 409。"""
        text = body.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > ANSWER_LIMIT:
            return 400, {"error": f"请输入不超过 {ANSWER_LIMIT} 字的回答"}
        try:
            with self.store.tx() as tx:
                self.tickets.answer(tx, body["ticket_id"], text.strip(), now)
        except AlreadyResolved:
            return 409, {"error": "这个问题已经有人回答，或工单已结束"}
        return 200, {"ok": True}

    def _owner_reply(self, body: dict, now: float) -> tuple[int, dict]:
        """工作台答复受阻的工单：和本人在飞书私聊里答复走同一条路（Tickets.owner_reply），她的话送回 worker。"""
        text = body.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > ANSWER_LIMIT:
            return 400, {"error": f"请输入不超过 {ANSWER_LIMIT} 字的答复"}
        try:
            with self.store.tx() as tx:
                t = self.tickets.load(tx, body["ticket_id"])
                asking = t.attention is not None or self.tickets._waits_for_person(t)
                if not asking:
                    raise AlreadyResolved(t.id)
                self.tickets.owner_reply(tx, t.id, text.strip(), now, via="后台")
        except AlreadyResolved:
            return 409, {"error": "这张工单已经不在等你答复"}
        return 200, {"ok": True}

    def _missed_take(self, body: dict, now: float) -> tuple[int, dict]:
        """工作台「没接的消息」：重新研判一条没接的消息；grant 时先把发消息的人加进白名单（只追加，与 pb grant 同一套做法）。"""
        with self.store.tx() as tx:
            row = tx.get("trigger", body["trigger_id"])
        if row is None:
            return 404, {"error": "找不到这条消息"}
        config, added = self.configs.current(), None
        if body.get("grant") and not config.is_whitelisted(row["actor"]):
            person = self._people().get(row["actor"])
            if person is None or not str(row["actor"]).startswith("ou_"):
                return 400, {"error": "查不到这个人的姓名，请到「配置 → 白名单」里添加"}
            people = [p.to_json() for p in config.whitelist] + [{"name": person["name"], "open_id": row["actor"], "gitee": None}]
            code, res = self.save_config({"whitelist": people}, config.version, f"在工作台把 {person['name']} 加入白名单")
            if code != 200:
                return code, res
            added = person["name"]
        code, res = self.router_commands.cmd_requeue({"trigger_id": row["id"]}, now)
        if code != 200 and not added:
            return code, res
        return 200, {"added": added, "requeued": code == 200, "why": None if code == 200 else res["error"]}

    def _retry(self, ticket_id: str, now: float) -> tuple[int, dict]:
        """重试：投递失败的立刻重投；worker 还活着就送一条「人工要求重试」，否则续跑。"""
        with self.store.tx() as tx:
            t = self.tickets.load(tx, ticket_id)
            if t.state != TicketState.open:
                return 400, {"error": "工单已结束，不能重试"}
            fx = self.tickets.effects
            redelivering = False
            for row in tx.select("effect", "kind='delivery'"):
                e = Effect.from_json(row)
                if e.payload.get("ticket_id") == t.id and e.attempts:
                    payload = dict(e.payload)
                    if payload.pop("await_retry", False):
                        tx.kv_set(f"pastes:{e.key}", 0)
                        redelivering = True
                    fx.enqueue(tx, e.kind, e.key, payload, now)
            a = t.assignments[-1] if t.assignments else None
            if a is not None and a.state == AssignmentState.running and a.cli_alive:
                if redelivering:
                    return 200, {"ok": True, "how": "已安排重新投递原消息"}
                self.tickets._add_input(tx, t, Input(key("input", t.id, "retry", repr(now)), "note", None,
                                                     "人工要求重试：请检查刚才卡住或失败的原因，继续处理，"
                                                     "结束时用 pb report 汇报。", now), now)
                return 200, {"ok": True, "how": "已给正在运行的 worker 发送重试要求"}
            # manual：人工重试不受自动拉起上限限制（同 key 覆盖排队中的自动 launch）
            fx.enqueue(tx, "launch", t.id, {"ticket_id": t.id, "resume": True, "pool": "human", "manual": True}, now)
        return 200, {"ok": True, "how": "已安排续跑 worker"}

    def _close_session(self, ticket_id: str) -> tuple[int, dict]:
        """手动关闭已结束工单的 tmux 会话，不等 session_keep_s 到期。有人连着就不关。"""
        if self.tmux is None:
            return 404, {"error": "未接入 tmux"}
        with self.store.tx() as tx:
            t = self.tickets.load(tx, ticket_id)
        if t.state != TicketState.ended:
            return 400, {"error": "工单还没结束，先停止再关会话"}
        s = t.assignments[-1].session if t.assignments else None
        if not s or not self.tmux.has(s):
            return 200, {"ok": True, "how": "会话已经不在了"}
        if self.tmux.attached(s):
            return 409, {"error": "有人正连着这个会话，先退出再关"}
        self.tmux.kill(s)
        return 200, {"ok": True, "how": "已关闭会话"}

    def _dismiss(self, decision_id: str) -> None:
        with self.store.tx() as tx:
            d = tx.kv_get("dismissed") or []
            if decision_id not in d:
                tx.kv_set("dismissed", (d + [decision_id])[-500:])

    def handle(self, cmd: str, body: dict) -> tuple[int, dict]:
        if cmd == "accept":
            return self.accept(body)
        return 404, {"error": f"未知操作 {cmd}"}

    def accept(self, body: dict) -> tuple[int, dict]:
        """等价于 router 的一条 accept：接该话题最新的一条待研判消息，其余同批消息忽略。"""
        # 同批旧消息的合并也必须回滚，否则无效目录会留下一个无人投递的研判批次。
        try:
            with self.store.tx():
                return self._accept(body)
        except ValueError as e:
            return 400, {"error": str(e)}

    def _accept(self, body: dict) -> tuple[int, dict]:
        now = self.clock()
        batch = self.evals.start_thread(body["thread"], now)
        if batch is None:
            return 404, {"error": "该话题没有待研判的消息"}
        *older, latest = batch.trigger_ids
        items = [{"trigger_id": t, "kind": "ignore", "reason": "人工接单时合并", "category": "其他"} for t in older]
        # 人工接单可以直接指定目录（by_person）；CLI 和 router 一样按配置
        items.append({"trigger_id": latest, "kind": "accept", "worker": body.get("worker", "coding"),
                      "directory": body.get("directory"), "by_person": True,
                      "title": body.get("title") or "人工接单", "worktree_name": body.get("worktree_name"),
                      "ack": body.get("ack") or "", "category": body.get("category") or "其他",
                      "reason": "人工接单"})
        results = self.evals.decide(batch.eval_id, items, now)
        r = results[-1]
        if not r["ok"]:
            raise ValueError(r["error"])
        with self.store.tx() as tx:
            t = self.tickets.load(tx, r["ticket_id"])
        return 200, {"ticket_id": t.id, "session": worker_session(t.cli, t.id, t.seq)}

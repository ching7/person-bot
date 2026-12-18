import json
import subprocess
from types import SimpleNamespace

import pytest

from person_bot import repair
from person_bot.repair import AlreadyDecided, Repairs, parse_plan
from tests.conftest import ME, FakeOutbox, trig

BROKEN = {"name": "dsh", "use": "worker", "path": "/x/dst", "version": "tui 0.21.3", "identity": None,
          "status": "broken", "detail": "进程已退出：Plugin tui@0.21.3 is incompatible with dsh 0.3.0-rc.3: requirement", "at": 100.0}
OK = {**BROKEN, "status": "ok", "detail": None}
PLAN = {"cause": "引擎升到 rc.3，插件只支持到 rc.2", "commands": ["echo one", "echo two"], "risk": "改 profile 依赖"}


class World:
    """probes：每次复测依次返回的行；shell：{命令: 退出码}；diag：claude 诊断的 (退出码, 输出)；npm：npm view 的输出。"""
    def __init__(self, store, probes, diag=(0, json.dumps(PLAN, ensure_ascii=False)), shell=None, npm=None, row=BROKEN):
        self.store, self.probes, self.diag, self.shell, self.npm = store, list(probes), diag, shell or {}, npm
        self.ran, self.now = [], 200.0
        self.outbox = FakeOutbox()
        configs = SimpleNamespace(current=lambda: SimpleNamespace(owner_open_id=ME))
        self.repairs = Repairs(store, configs, self.outbox, self.probe, prompt=repair.Path(__file__).parents[1] / "prompts" / "repair.md",
                               run=self.run, clock=lambda: self.now)
        self.set_row(row)

    def set_row(self, row):
        with self.store.tx() as tx:
            tx.kv_set("cli-probe", [row])

    def probe(self, name):
        row = {**self.probes.pop(0), "at": self.now - 1}
        self.set_row(row)
        return [row]

    def run(self, argv, **kw):
        assert kw["stdin"] == subprocess.DEVNULL
        if argv[0] == "npm":
            return SimpleNamespace(returncode=0 if self.npm else 1, stdout=json.dumps(self.npm or {}), stderr="")
        if argv[0] == "/bin/zsh":
            self.ran.append(argv[2])
            return SimpleNamespace(returncode=self.shell.get(argv[2], 0), stdout=f"out of {argv[2]}", stderr="")
        assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "dontAsk"   # 诊断只读
        assert BROKEN["detail"] in argv[2]
        return SimpleNamespace(returncode=self.diag[0], stdout=self.diag[1], stderr="boom")

    def tick(self, dt=30):
        self.now += dt
        self.repairs.run_once(self.now)
        return self.repairs.history()

    def texts(self):
        return [q["text"] for q in self.outbox.queued]

    def reply(self, text, msg="m1"):
        t = trig(msg, chat_type="p2p", text=text, at=self.now)
        with self.store.tx() as tx:
            return self.repairs.dm_reply(tx, t, SimpleNamespace(owner_open_id=ME), self.now)


def test_parse_plan_takes_json_from_chatter_and_rejects_bad_commands():
    assert parse_plan('调查完了 {"x": 1}\n```json\n' + json.dumps(PLAN) + "\n```")["commands"] == ["echo one", "echo two"]
    assert parse_plan("没有结论") is None
    assert parse_plan('{"cause": "c", "commands": [1]}') is None
    assert parse_plan('{"cause": "c"}') == {"cause": "c", "commands": [], "risk": ""}


def test_flaky_failure_is_closed_by_reprobe_without_bothering_owner(store):
    w = World(store, [OK])
    (rec,) = w.tick()
    assert rec["state"] == "fixed" and rec["how"] == "复测" and rec["id"] == "R-0001"
    assert w.texts() == [] and w.ran == []


def test_diagnosis_asks_owner_and_runs_only_after_approval(store):
    w = World(store, [BROKEN, OK])
    (rec,) = w.tick()
    assert rec["state"] == "pending" and rec["commands"] == PLAN["commands"] and w.ran == []
    ask = w.texts()[0]
    assert "1. echo one" in ask and "2. echo two" in ask and "回复「同意」" in ask and PLAN["risk"] in ask
    assert w.outbox.queued[0]["channel"] == f"user:{ME}"
    assert w.tick()[0]["state"] == "pending" and w.ran == [] and len(w.texts()) == 1   # 没确认前不执行、不重复问
    assert w.reply("同意")[0] == "repair"
    (rec,) = w.tick()
    assert w.ran == ["echo one", "echo two"]
    assert rec["state"] == "fixed" and rec["via"] == "私聊" and "out of echo two" in rec["log"]
    assert "恢复正常" in w.texts()[-1]


def test_rejection_stops_and_cools_down_until_manual_request(store):
    w = World(store, [BROKEN, BROKEN, BROKEN])
    w.tick()
    assert w.reply("拒绝 R-1")[0] == "repair"
    assert w.tick()[0]["state"] == "rejected" and w.ran == []
    w.set_row({**BROKEN, "at": w.now + 1})          # 下一次定时探测还是坏的：冷却期内不再诊断
    assert len(w.tick()) == 1
    w.repairs.request("dsh")                         # 后台手动再诊断
    assert [r["state"] for r in w.tick()] == ["pending", "rejected"]
    with pytest.raises(ValueError, match="R-0002"):
        w.repairs.request("dsh")


def test_failed_command_stops_the_rest_and_reports(store):
    w = World(store, [BROKEN, BROKEN], shell={"echo one": 3})
    w.tick()
    with store.tx() as tx:
        w.repairs.decide(tx, "R-0001", True, "后台", w.now)
        with pytest.raises(AlreadyDecided):          # 后台与私聊先到者生效
            w.repairs.decide(tx, "R-0001", False, "私聊", w.now)
    (rec,) = w.tick()
    assert w.ran == ["echo one"] and rec["state"] == "failed" and "[退出码 3]" in rec["log"]
    assert "仍然跑不通" in w.texts()[-1]


def test_no_plan_or_broken_claude_goes_to_manual(store):
    w = World(store, [BROKEN], diag=(1, ""))
    (rec,) = w.tick()
    assert rec["state"] == "manual" and "自动诊断没有成功" in rec["cause"] and "需要你手动处理" in w.texts()[0]
    assert w.reply("同意") is None                  # 没有可确认的修复：照常当普通私聊处理
    claude = {**BROKEN, "name": "claude", "detail": "退出码 1"}
    w2 = World(store, [claude], row=claude)
    assert w2.tick()[0]["cause"].startswith("claude 自身跑不通")


def test_pending_closes_when_cli_recovers_on_its_own(store):
    w = World(store, [BROKEN])
    w.tick()
    w.set_row({**OK, "at": w.now + 1})
    assert w.tick()[0]["state"] == "resolved"
    assert "已处理过" in w.reply("同意 R-0001")[1]


def test_dsh_recipe_upgrades_only_when_npm_declares_engine_support(store):
    peers = {"@deepseek-ai/dsh-agent": "0.3.0-rc.2 || 0.3.0-rc.3"}
    w = World(store, [BROKEN, OK], npm={"version": "0.21.4", "peerDependencies": peers})
    (rec,) = w.tick()
    assert rec["state"] == "fixed" and rec["how"] == "配方：升级 dsh-TUI"
    assert w.ran[0].endswith("dst update") and w.ran[1].endswith("@deepseek-harness-tui/dsh-tui@0.21.4")
    assert "已自动修复" in w.texts()[0]
    w = World(store, [BROKEN], npm={"version": "0.21.3", "peerDependencies": {"@deepseek-ai/dsh-agent": "0.3.0-rc.2"}},
              row={**BROKEN, "at": 500.0})           # 修好之后的又一次探测
    assert w.tick()[0]["how"] == "诊断" and w.ran == []   # 没有兼容版本：不动，交给诊断和人工


def test_ordinary_dm_and_other_people_are_not_intercepted(store):
    w = World(store, [BROKEN])
    w.tick()
    assert w.reply("同意这个方案，继续") is None
    other = trig("m9", actor="ou_other", chat_type="p2p", text="同意")
    with store.tx() as tx:
        assert w.repairs.dm_reply(tx, other, SimpleNamespace(owner_open_id=ME), w.now) is None


def test_boundary_old_dm_does_not_approve_a_new_repair(store):
    w = World(store, [BROKEN])
    (rec,) = w.tick()
    msg = trig("old", actor=ME, chat_type="p2p", text="同意", at=rec["at"] - 1)
    with store.tx() as tx:
        w.repairs.dm_reply(tx, msg, SimpleNamespace(owner_open_id=ME), w.now)
    assert w.repairs.history()[0]["state"] == "pending"

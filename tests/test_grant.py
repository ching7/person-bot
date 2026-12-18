"""林晓在飞书里让 bot 给人开通权限（pb grant → Admin.grant）。"""
from types import SimpleNamespace

from tests.conftest import trig
from tests.test_admin import env  # noqa: F401
from tests.test_views import env as venv  # noqa: F401
from tests.test_views import NOW

from person_bot.model import Addressed
from person_bot.pbapi import PbApi


def blocked_and_ask(env):
    with env.store.tx() as tx:
        tx.kv_set("feishu-user-names", {"ou_x": "赵敏 zhaomin"})
    out = trig("om_x", actor="ou_x", addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_x", at=NOW - 60)
    assert env.intake.receive(out, now=NOW - 60) == "filtered"
    ask = trig("om_me", actor=env.configs.current().owner_open_id, addressed=Addressed.mention_bot, chat="oc_g", thread="oc_g:om_me", at=NOW)
    env.intake.receive(ask, now=NOW)
    with env.store.tx() as tx:
        return out, tx.get("trigger", ask.id)


def test_list_then_grant_recent_person_and_requeue(env):
    out, ask = blocked_and_ask(env)
    code, res = env.admin.grant(ask, [], NOW)
    assert code == 200 and [c["open_id"] for c in res["candidates"]] == ["ou_x"]
    assert env.configs.current().is_whitelisted("ou_x") is False   # 只列出，不改配置
    code, res = env.admin.grant(ask, ["@赵敏"], NOW)
    assert code == 200 and res["added"] == ["赵敏"] and res["requeued"] == ["赵敏"]
    assert env.configs.current().is_whitelisted("ou_x")
    with env.store.tx() as tx:
        assert out.id in tx.get("thread", "oc_g:om_x")["pending"]


def test_grant_needs_owner_message(env):
    out, _ = blocked_and_ask(env)
    with env.store.tx() as tx:
        row = tx.get("trigger", out.id)
    code, res = env.admin.grant(row, ["ou_x"], NOW)
    assert code == 403 and not env.configs.current().is_whitelisted("ou_x")


def test_grant_unknown_name_changes_nothing(env):
    _, ask = blocked_and_ask(env)
    version = env.configs.current().version
    code, res = env.admin.grant(ask, ["不存在的人"], NOW)
    assert code == 400 and "找不到" in res["error"] and env.configs.current().version == version


def test_pb_grant_only_accepts_this_tickets_messages(store):
    pb = PbApi(store, tickets=None)
    calls = []
    pb.grant = lambda trigger, who, now: (calls.append(who) or (200, {"ok": True}))
    t = SimpleNamespace(mandate=SimpleNamespace(trigger_id="t_open"),
                        inputs=(SimpleNamespace(kind="trigger", trigger_id="t_follow"),))
    assert pb._grant(t, {"trigger_id": "t_other", "who": ["ou_x"]}, 1.0)[0] == 403
    assert pb._grant(t, {"trigger_id": "t_follow", "who": ["ou_x"]}, 1.0)[0] == 200
    assert calls == [["ou_x"]]


def test_playground_cannot_grant_real_access(env):
    out, ask = blocked_and_ask(env)
    simulated = {**ask, "source": "web", "threads": ["web:simulation"]}
    assert env.admin.grant(simulated, ["ou_x"], NOW)[0] == 403
    assert not env.configs.current().is_whitelisted("ou_x")
    with env.store.tx() as tx:
        assert out.id not in (tx.get("thread", "oc_g:om_x") or {}).get("pending", [])

"""人工选仓库：林晓的后台卡片与飞书私聊，先到者生效（第 7 份 Task 4）。"""
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.conftest import ME, trig

from person_bot.admin import Admin
from person_bot.config import OWNER_OPEN_ID, ConfigStore
from person_bot.effects import Effects
from person_bot.ids import short
from person_bot.intake import Intake
from person_bot.model import Addressed, TicketState
from person_bot.outbox import Outbox
from person_bot.repos import Repo
from person_bot.tickets import Tickets

DM = f"user:{OWNER_OPEN_ID}"


class FakeRepos:
    def __init__(self):
        self.local = {}

    def local_dir(self, path, config):
        return Path(self.local[path]) if path in self.local else None

    def cached(self, path):
        return Repo(path, "描述", f"https://gitee.example.com/{path}.git", "")

    def search(self, keyword, now, limit=10):   # 同真实实现：空关键词返回空
        if not keyword.split():
            return []
        return [Repo(f"ns/{keyword}{i}", f"描述{i}", "", "", "/r/x" if i == 0 else None) for i in range(15)][:limit]


@pytest.fixture
def env(store):
    cs = ConfigStore(store)
    c = cs.current()
    cs.save({"whitelist": [p.to_json() for p in c.whitelist] + [{"name": "王磊", "open_id": ME}],
             "directories": [{"path": "~/work/billing", "kind": "code", "description": "计费",
                              "default_cli": "claude", "worktree": False}]}, c.version, "t", 0.0)
    fx = Effects(store)
    ob = Outbox(store, fx)
    tk = Tickets(store, cs, fx, ob, repos=FakeRepos())
    e = SimpleNamespace(store=store, configs=cs, effects=fx, outbox=ob, tickets=tk, intake=Intake(store, cs, tk))
    e.admin = Admin(store, None, tk, clock=lambda: 50.0, configs=cs, outbox=ob)
    return e


def waiting(env, msg="om_src", candidates=("ns/a", "ns/b"), now=1.0):
    t = trig(msg, actor=ME, chat="oc_g", thread=f"oc_g:{msg}", addressed=Addressed.mention_bot, at=now)
    item = {"eval_id": f"ev-{msg}", "kind": "accept", "worker": "coding", "cli": "claude", "directory": None,
            "title": "修登录", "category": "产品 bug"}
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        ticket = env.tickets.accept(tx, trigger=t, item=item, policy_version=2, now=now)
    # 定位阶段的 worker 拿不准仓库：pb workspace --ask 去问林晓（router 不再选仓库）
    assert env.tickets.request_workspace(ticket.id, {"ask": "登录是哪个端？", "candidates": list(candidates)}, now)[0] == 200
    with env.store.tx() as tx:
        return env.tickets.load(tx, ticket.id)


def outbox(env):
    with env.store.tx() as tx:
        return tx.select("outbox", order="seq")


def load(env, tid):
    with env.store.tx() as tx:
        return env.tickets.load(tx, tid)


def dm(env, text, msg="om_dm", actor=OWNER_OPEN_ID, now=10.0):
    t = trig(msg, actor=actor, chat="oc_p", chat_type="p2p", thread=f"oc_p:{msg}", addressed=Addressed.direct,
             at=now, text=text)
    result = env.intake.receive(t, now)
    with env.store.tx() as tx:
        return result, tx.get("disposition", t.id), tx.get("thread", f"oc_p:{msg}")


def launches(env, tid):
    with env.store.tx() as tx:
        return [r for r in tx.select("effect", "kind='launch'") if r["payload"].get("ticket_id") == tid]


def test_choose_repo_sends_owner_dm(env):
    t = waiting(env)
    [row] = outbox(env)
    assert (row["channel"], row["purpose"], row["reply_to"]) == (DM, "attention", None)
    assert row["text"] == (f"工单 {short(t.id, t.seq)}「修登录」要的仓库我定不下来（登录是哪个端？）。回复编号选择：\n"
                           "1. ns/a\n2. ns/b\n"
                           "回复「不涉及代码」改为问答处理，回复「放弃」不处理。也可以在后台「待处理」里选。")
    with env.store.tx() as tx:
        assert tx.kv_get(f"repo-choice:{OWNER_OPEN_ID}") == {"ticket_id": t.id, "candidates": ["ns/a", "ns/b"], "at": 1.0}


def test_latest_waiting_ticket_wins_dm(env):
    waiting(env)
    t2 = waiting(env, msg="om_2", candidates=("ns/c",))
    result, disp, _ = dm(env, "1")
    assert result == "repo-choice" and disp["ticket_ids"] == [t2.id]
    assert load(env, t2.id).gitee_repo == "ns/c"


def test_dm_number_resolves(env):
    t = waiting(env)
    result, disp, thread = dm(env, " 2 ")
    assert result == "repo-choice" and disp["result"] == "repo-choice" and thread is None   # 不进研判
    got = load(env, t.id)
    assert (got.gitee_repo, got.waiting) == ("ns/b", "cloning")


def test_dm_candidate_path_resolves(env):
    t = waiting(env)
    env.tickets.repos.local["ns/a"] = "/r/a"
    assert dm(env, "ns/a")[0] == "repo-choice"
    got = load(env, t.id)
    assert (got.directory, got.waiting) == ("/r/a", None) and launches(env, t.id)


def test_dm_give_up_ends_and_tells_requester(env):
    t = waiting(env)
    assert dm(env, "放弃")[0] == "repo-choice"
    got = load(env, t.id)
    assert (got.state, got.end_reason) == (TicketState.ended, "dropped")
    [m] = [r for r in outbox(env) if r["purpose"] == "result"]
    assert (m["text"], m["channel"], m["reply_to"]) == ("这件事先不处理", "oc_g:om_src", "om_src")


def test_dm_no_code_switches_to_qa(env):
    t = waiting(env)
    assert dm(env, "不涉及代码")[0] == "repo-choice"
    got = load(env, t.id)
    assert (got.worker.value, got.directory, got.waiting) == ("qa", None, None) and launches(env, t.id)


def test_second_choice_rejected(env):
    t = waiting(env)
    assert env.admin.post("choose-repo", {"ticket_id": t.id, "no_code": True}) == (200, {"ok": True})
    result, disp, _ = dm(env, "1")
    assert result == "repo-choice" and disp["reason"] == "已在后台处理"
    [m] = [r for r in outbox(env) if r["purpose"] == "notice"]
    assert (m["channel"], m["text"]) == (DM, "已在后台处理")
    assert load(env, t.id).worker.value == "qa"
    # 反过来：先私聊，后台再选 → 409
    t2 = waiting(env, msg="om_2")
    assert dm(env, "放弃", msg="om_dm2")[0] == "repo-choice"
    assert env.admin.post("choose-repo", {"ticket_id": t2.id, "repo": "ns/a"}) == (409, {"error": "已处理"})


def test_unparsable_dm_goes_to_eval(env):
    t = waiting(env)
    result, disp, thread = dm(env, "3")          # 超出编号
    assert result == "queued" and thread["pending"]
    assert dm(env, "帮我看下这个报错", msg="om_x")[0] == "queued"
    assert dm(env, "1", msg="om_g", actor=ME)[0] != "repo-choice"   # 不是本人
    t3 = trig("om_grp", actor=OWNER_OPEN_ID, chat="oc_g", thread="oc_g:om_grp", addressed=Addressed.mention_bot,
              text="1")
    assert env.intake.receive(t3, 11.0) != "repo-choice"              # 不是私聊
    assert load(env, t.id).waiting == "choose_repo"


def test_dm_without_pending_record_falls_through(env):
    assert dm(env, "放弃")[0] == "queued"


def test_admin_choose_repo_variants(env):
    t = waiting(env)
    assert env.admin.post("choose-repo", {"ticket_id": t.id, "directory": "/nope"})[0] == 400
    assert env.admin.post("choose-repo", {"ticket_id": t.id})[0] == 400
    assert env.admin.post("choose-repo", {"ticket_id": t.id, "directory": "~/work/billing"}) == (200, {"ok": True})
    assert load(env, t.id).directory == "~/work/billing"


def test_admin_repo_search(env):
    code, res = env.admin.get("repos", {"q": "pay"})
    assert code == 200 and len(res["repos"]) == 10
    assert res["repos"][0] == {"path": "ns/pay0", "desc": "描述0", "local": "/r/x"}
    assert env.admin.get("repos", {})[1] == {"repos": []}


def test_cloner_failure_also_dms_owner(env):
    """克隆三次失败转人工：同样发私聊、记等待记录。"""
    t = trig("om_c", actor=ME, chat="oc_g", thread="oc_g:om_c", addressed=Addressed.mention_bot)
    item = {"eval_id": "ev-c", "kind": "accept", "worker": "coding", "cli": "claude", "directory": None,
            "title": "修", "category": "产品 bug"}
    with env.store.tx() as tx:
        tx.put("trigger", t.id, t.to_json(), at=t.at)
        tk = env.tickets.accept(tx, trigger=t, item=item, policy_version=2, now=1.0)
    assert env.tickets.request_workspace(tk.id, {"gitee": "ns/x"}, 1.0) == (200, {"status": "pending", "reason": "cloning"})
    from person_bot.executor.runner import CLONE_ATTEMPTS, Cloner
    cl = Cloner(env.store, env.configs, env.tickets, env.effects, env.tickets.repos)
    with env.store.tx() as tx:
        [row] = tx.select("effect", "kind='clone'")
    from person_bot.effects import Effect
    e = Effect.from_json(row)
    import dataclasses
    cl._failed(dataclasses.replace(e, attempts=CLONE_ATTEMPTS - 1), "ns/x", "超时", 5.0)
    [m] = [r for r in outbox(env) if r["channel"] == DM]
    assert "1. ns/x" in m["text"] and "克隆 ns/x 失败" in m["text"]
    with env.store.tx() as tx:
        assert tx.kv_get(f"repo-choice:{OWNER_OPEN_ID}")["ticket_id"] == tk.id


def test_router_attention_reply_refused_while_waiting(env):
    from person_bot.router.commands import RouterCommands
    t = waiting(env)
    rc = RouterCommands(env.store, env.configs, None, env.tickets, env.outbox, clock=lambda: 5.0)
    code, res = rc.cmd_reply({"purpose": "attention", "ticket_id": t.id, "human_action": "登录是哪个端？"}, 5.0)
    assert code == 400 and "仓库" in res["error"]
    assert [r["channel"] for r in outbox(env)] == [DM]


def test_feishu_channel_routes_user_prefix():
    from person_bot.feishu.api import Sent
    from person_bot.feishu.channel import FeishuChannel
    calls = []

    class Api:
        def send_to_user(self, open_id, text, uuid):
            calls.append((open_id, text, uuid))
            return Sent(True, False, 0, "", "m1")

    ch = FeishuChannel(Api())
    assert ch.owns("user:ou_x") and ch.owns("oc_a:om") and not ch.owns("gitee:x")
    assert ch.send({"key": "k", "channel": "user:ou_x", "text": "hi", "reply_to": None}).state == "sent"
    assert calls == [("ou_x", "hi", "k")]


# ---- fix round 1：等待记录的有效期、选择回执 ----
def notices(env):
    return [r["text"] for r in outbox(env) if r["purpose"] == "notice"]


def record(env):
    with env.store.tx() as tx:
        return tx.kv_get(f"repo-choice:{OWNER_OPEN_ID}")


def test_admin_resolve_marks_record_and_window_reply(env):
    t = waiting(env)
    env.admin.post("choose-repo", {"ticket_id": t.id, "repo": "ns/a"})   # clock=50
    assert record(env)["resolved_at"] == 50.0
    result, disp, _ = dm(env, "1", now=50.0 + 1800)
    assert (result, disp["reason"]) == ("repo-choice", "已在后台处理")
    assert notices(env) == ["已在后台处理"] and record(env) is None


def test_admin_resolve_then_dm_after_window_routes_normally(env):
    t = waiting(env)
    env.admin.post("choose-repo", {"ticket_id": t.id, "repo": "ns/a"})
    result, _, thread = dm(env, "1", now=50.0 + 1801)
    assert result == "queued" and thread["pending"] and notices(env) == []
    assert record(env) is None


def test_admin_give_up_still_marks_record(env):
    t = waiting(env)
    env.admin.post("choose-repo", {"ticket_id": t.id, "give_up": True})
    assert record(env)["resolved_at"] == 50.0
    assert dm(env, "1", now=60.0)[0] == "repo-choice"


def test_stopped_while_waiting_dm_not_intercepted(env):
    t = waiting(env)
    with env.store.tx() as tx:
        env.tickets.stop(tx, t.id, by_person=True, now=5.0)
    assert record(env) is None
    assert dm(env, "1")[0] == "queued" and notices(env) == []


def test_dm_choice_confirms_to_owner(env):
    t = waiting(env)
    dm(env, "2")
    t2 = waiting(env, msg="om_2")
    dm(env, "不涉及代码", msg="om_d2")
    t3 = waiting(env, msg="om_3")
    dm(env, "放弃", msg="om_d3")
    assert notices(env) == ["已选 ns/b，开始处理", "已改为问答处理", "已放弃"]
    assert all(r["channel"] == DM for r in outbox(env) if r["purpose"] == "notice")


def test_old_numeric_reply_does_not_choose_a_new_repository(env):
    ticket = waiting(env, now=30)
    assert dm(env, "1", now=12)[0] == "filtered"
    assert load(env, ticket.id).waiting == "choose_repo"


def test_number_ambiguous_between_file_and_repo_requires_specific_choice(env):
    ticket = waiting(env, now=30)
    with env.store.tx() as tx:
        env.tickets.add_owner_todo(tx, ticket, "确认文件", 31, options=("发", "不发"),
                                    action={"type":"file","path":"/tmp/test"})
    assert dm(env, "1", now=32)[0] == "ambiguous"
    assert load(env, ticket.id).waiting == "choose_repo"
    with env.store.tx() as tx:
        assert not tx.kv_get("file-releases")
        assert len(env.tickets.open_owner_todos(tx)) == 1

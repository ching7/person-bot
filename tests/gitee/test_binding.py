from tests.test_tickets import accepted_ticket, env, load  # noqa: F401

from person_bot.model import Report, ReportState

URL = "https://gitee.example.com/osc/_source/team/x/-/pull_requests/12"


def binding(env, k):
    with env.store.tx() as tx:
        return tx.kv_get(f"gitee-pr:{k}"), tx.kv_get("gitee-prs") or []


def test_report_pr_binds_and_subscribes(env):
    t = accepted_ticket(env)
    env.tickets.report(t.id, Report(ReportState.progress, "PR 已开", 5.0, pr=URL), 5.0)
    b, keys = binding(env, "team/x!12")
    assert b["repo"] == "team/x" and b["iid"] == 12 and b["state"] == "opened" and b["bound_at"] == 5.0
    assert b["tickets"] == [t.id] and keys == ["team/x!12"]
    assert "gitee:team/x!12" in load(env, t.id).subscriptions


def test_same_pr_two_tickets_both_listed(env):
    a, b = accepted_ticket(env, msg="om_a"), accepted_ticket(env, msg="om_b")
    env.tickets.report(a.id, Report(ReportState.progress, "s", 5.0, pr=URL), 5.0)
    env.tickets.report(b.id, Report(ReportState.progress, "s", 6.0, pr=URL), 6.0)
    bd, keys = binding(env, "team/x!12")
    assert bd["tickets"] == [a.id, b.id] and bd["bound_at"] == 5.0 and keys == ["team/x!12"]


def test_unparseable_pr_kept_without_binding(env):
    t = accepted_ticket(env)
    env.tickets.report(t.id, Report(ReportState.progress, "s", 5.0, pr="见分支 fix-1"), 5.0)
    assert load(env, t.id).prs == ("见分支 fix-1",)
    assert binding(env, "x")[1] == []

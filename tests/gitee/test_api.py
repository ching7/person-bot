import json
import subprocess
from types import SimpleNamespace

import pytest

from person_bot.gitee.api import MARK, GiteeApi, GiteeError, parse_pr, pr_thread


def test_parse_pr_forms():
    assert parse_pr("https://gitee.example.com/osc/_source/team/project/-/pull_requests/48") == \
        ("team/project", 48)
    assert parse_pr("https://gitee.example.com/team/x/-/merge_requests/12") == ("team/x", 12)
    assert parse_pr("https://gitee.example.com/team/x/pulls/7") == ("team/x", 7)
    assert parse_pr("team/x!3") == ("team/x", 3)
    assert parse_pr("随便写的") is None
    assert pr_thread("team/x", 3) == "gitee:team/x!3"


class FakeRun:
    def __init__(self, *outputs, where="stderr"):
        self.outputs, self.where, self.calls = list(outputs), where, []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))
        out = self.outputs.pop(0)
        out = out if isinstance(out, str) else json.dumps(out)
        return SimpleNamespace(returncode=0, stdout=out if self.where == "stdout" else "",
                               stderr=("2026/11/06 WARN RESTY Get latest.json\n" + out) if self.where == "stderr" else "")


def test_api_reads_json_from_stderr():
    run = FakeRun({"iid": 3, "state": "opened", "title": "t", "web_url": "u"})
    assert GiteeApi(run=run).pr("team/x", 3)["state"] == "opened"


def test_api_reads_json_from_stdout():
    run = FakeRun({"iid": 3, "state": "merged"}, where="stdout")
    assert GiteeApi(run=run).pr("team/x", 3)["state"] == "merged"


def test_notes_unwraps_data_and_pages():
    run = FakeRun({"data": [{"id": 1, "note": "a"}], "meta": {"current_page": 1, "total_pages": 2}},
                  {"data": [{"id": 2, "note": "b"}], "meta": {"current_page": 2, "total_pages": 2}})
    assert [n["id"] for n in GiteeApi(run=run).notes("team/x", 3)] == [1, 2]
    assert "page=2" in run.calls[1][0][-1]
    assert GiteeApi(run=FakeRun({"data": None, "meta": {"total_pages": 0}})).notes("r/x", 1) == []


def test_text_error_raises_gone():
    with pytest.raises(GiteeError) as e:
        GiteeApi(run=FakeRun("错误: 请求失败: PullRequest未找到")).pr("r/x", 1)
    assert e.value.gone
    with pytest.raises(GiteeError) as e:
        GiteeApi(run=FakeRun({"ok": False, "error": "dial tcp: lookup gitee.example.com: no such host"})).pr("r/x", 1)
    assert not e.value.gone


def test_api_env_and_stdin(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://x")
    monkeypatch.setenv("http_proxy", "http://x")
    run = FakeRun({"iid": 3})
    GiteeApi(run=run, gcode="/g").pr("team/x", 3)
    argv, kw = run.calls[0]
    assert argv == ["/g", "api", "/api/gitlab/projects/team%2Fx/merge_requests/3"]
    assert kw["stdin"] == subprocess.DEVNULL
    assert not {"HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "https_proxy"} & set(kw["env"])


def test_comment_appends_mark():
    run = FakeRun({"ok": True})
    GiteeApi(run=run, gcode="/g").comment("team/x", 3, "已修复")
    argv = run.calls[0][0]
    assert argv[:6] == ["/g", "pr", "comment", "3", "-R", "team/x"]
    assert argv[6] == "--body" and argv[7].startswith("已修复") and argv[7].endswith(MARK)


def test_comment_non_json_success_is_not_error():
    GiteeApi(run=FakeRun("评论成功")).comment("r/x", 1, "hi")
    with pytest.raises(GiteeError):
        GiteeApi(run=FakeRun("错误: 请求失败: 无权限")).comment("r/x", 1, "hi")


def test_comment_json_error_raises():
    with pytest.raises(GiteeError):
        GiteeApi(run=FakeRun({"ok": False, "error": "request failed: dial tcp"})).comment("r/x", 1, "hi")

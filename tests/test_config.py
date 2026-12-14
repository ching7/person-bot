import pytest

from person_bot.config import ConfigConflict, ConfigStore
from person_bot.model import Report, ReportState


def test_default_config_is_version_1(store):
    c = ConfigStore(store).current()
    assert c.version == 1 and c.slots_auto == 4 and c.slots_human == 2 and c.dm_window_s == 1800


def test_save_bumps_version_and_keeps_history(store):
    cs = ConfigStore(store)
    c = cs.save({"slots_auto": 6}, base_version=1, note="槽位", now=10.0)
    assert c.version == 2 and c.slots_auto == 6
    assert [h["version"] for h in cs.history()] == [2, 1]


def test_save_with_stale_base_conflicts(store):
    cs = ConfigStore(store)
    cs.save({"slots_auto": 6}, 1, "a", 1.0)
    with pytest.raises(ConfigConflict):
        cs.save({"slots_auto": 7}, 1, "b", 2.0)


def test_save_rejects_bad_timeout(store):
    with pytest.raises(ValueError):
        ConfigStore(store).save({"eval_timeout_s": 10}, 1, "x", 1.0)


def test_rollback_creates_new_version(store):
    cs = ConfigStore(store)
    cs.save({"slots_auto": 6}, 1, "a", 1.0)
    c = cs.rollback(1, base_version=2, now=2.0)
    assert c.version == 3 and c.slots_auto == 4


def test_whitelist_matches_open_id_and_gitee(store):
    c = ConfigStore(store).save({"whitelist": [{"name": "王磊", "open_id": "ou_w", "gitee": "wanglei"}]}, 1, "w", 1.0)
    assert c.is_whitelisted("ou_w") and c.is_whitelisted("wanglei") and not c.is_whitelisted("ou_x")


def test_model_json_roundtrip():
    r = Report(state=ReportState.ready, summary="s", at=1.0, pr="https://x/pr/1")
    assert Report.from_json(r.to_json()) == r


@pytest.mark.parametrize('changes', [
    {'worker_model': {'qa': 'opus'}},
    {'worker_cli': {'qa': 'dsh'}, 'worker_model': {'qa': 'custom'}},
    {'worker_cli': {'qa': 'claude'}, 'worker_effort': {'qa': 'bogus'}},
    {'router_effort': 'bogus'},
    {'worker_model': {'other': 'opus'}},
])
def test_launch_settings_reject_unsupported_combinations(store, changes):
    with pytest.raises(ValueError):
        ConfigStore(store).save(changes, 1, 'model', 1)


def test_launch_settings_persist_and_rollback(store):
    cs = ConfigStore(store)
    c = cs.save({'router_model': 'opus', 'router_effort': 'high', 'worker_cli': {'qa': 'claude'},
                 'worker_model': {'qa': 'sonnet'}, 'worker_effort': {'qa': 'low'}}, 1, 'model', 1)
    assert cs.current() == c and c.router_effort == 'high' and c.worker_model['qa'] == 'sonnet'
    old = cs.rollback(1, 2, 2)
    assert old.router_effort == '' and old.worker_model == {}


def test_conversation_defaults_save_and_rollback(store):
    cs = ConfigStore(store)
    c = cs.current()
    assert c.group_window_s == 1800 and c.followup_window_s == 0
    assert c.group_context_window_s == 1800 and c.group_context_rounds == 10
    saved = cs.save({"group_window_s": 600, "followup_window_s": 1200,
                     "group_context_window_s": 3600, "group_context_rounds": 5}, 1, "会话规则", 1)
    assert cs.current() == saved
    assert cs.rollback(1, 2, 2).group_context_rounds == 10


@pytest.mark.parametrize("changes", [
    {"group_window_s": -1}, {"followup_window_s": True}, {"group_context_window_s": "30"},
    {"group_context_rounds": 21}, {"group_context_rounds": 1.5}, {"group_window_s": 604801},
])
def test_invalid_conversation_settings(store, changes):
    with pytest.raises(ValueError):
        ConfigStore(store).save(changes, 1, "错误配置", 1)


@pytest.mark.parametrize("groups", [
    [{"chat_id": "oc_g", "receive": "maybe"}],
    [{"chat_id": "oc_g", "note": "字" * 301}],
    [{"chat_id": "oc_g", "directory": "/not/configured"}],
    [{"chat_id": ""}],
    [{"chat_id": "oc_g"}, {"chat_id": "oc_g"}],
])
def test_invalid_group_settings(store, groups):
    with pytest.raises(ValueError):
        ConfigStore(store).save({"groups": groups}, 1, "群", 1)


def test_group_settings_save_and_lookup(store, tmp_path):
    cs = ConfigStore(store)
    c = cs.save({"directories": [{"path": str(tmp_path), "kind": "code", "description": "d", "default_cli": "claude",
                                  "worktree": False}],
                 "groups": [{"chat_id": "oc_g", "note": "消保项目群", "directory": str(tmp_path), "receive": "mention"}]},
                1, "群", 1)
    g = c.group("oc_g")
    assert g.note == "消保项目群" and g.receive == "mention" and g.directory == str(tmp_path)
    assert c.group("oc_other").receive == "mention"   # 没设置的群默认仅 @


def test_explicit_group_receive_modes_are_preserved(store):
    cs = ConfigStore(store)
    cs.save({"groups": [{"chat_id": "oc_all", "receive": "all"},
                        {"chat_id": "oc_off", "receive": "off"}]}, 1, "群", 1)
    assert cs.current().group("oc_all").receive == "all"
    assert cs.current().group("oc_off").receive == "off"


def test_team_prompt_sections_limits_and_version_lookup(store):
    cs = ConfigStore(store)
    with pytest.raises(ValueError):
        cs.save({"team_scope": "字" * 2001}, 1, "团队段", 1)
    c = cs.save({"team_communication": "说话简短"}, 1, "团队段", 1)
    assert cs.at(1).team_communication == "" and cs.at(c.version).team_communication == "说话简短"
    assert cs.at(999).version == c.version   # 版本不存在时用当前


def test_team_delivery_only_affects_new_workers():
    from person_bot.config import LAUNCH_SETTINGS
    assert "team_delivery" in LAUNCH_SETTINGS
    assert not {"team_communication", "team_scope"} & LAUNCH_SETTINGS

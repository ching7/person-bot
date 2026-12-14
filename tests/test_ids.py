from person_bot.ids import key, short


def test_key_is_deterministic_and_part_sensitive():
    assert key("feishu", "om_1") == key("feishu", "om_1")
    assert key("feishu", "om_1") != key("feishu", "om_2")
    assert key("a", "bc") != key("ab", "c")
    assert len(key("x")) == 24


def test_short():
    assert short("anything", 142) == "T-0142"

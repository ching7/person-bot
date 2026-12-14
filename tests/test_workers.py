from person_bot import outbox
from person_bot.model import WorkerKind
from person_bot.workers import PROFILES, profile


def test_profiles_match_spec():
    rows = {k.value: (p.label, p.prompt, p.reply_limit, p.result_limit, p.writes) for k, p in PROFILES.items()}
    assert rows == {
        "coding": ("编码", "worker-coding.md", 100, 800, True),
        "qa": ("问答", "worker-qa.md", 500, 800, False),
        "summary": ("群总结", "worker-summary.md", 1000, 1500, False),
    }
    assert profile("qa") is PROFILES[WorkerKind.qa]
    assert profile(None) is None


def test_outbox_limits_come_from_profiles():
    assert outbox.LIMITS["qa"] == profile("qa").reply_limit
    assert outbox.LIMITS[None] == 100

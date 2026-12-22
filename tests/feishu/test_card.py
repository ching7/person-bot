import json

from person_bot.feishu.card import CLOSE_TEXT, render


def row(**kw):
    base = dict(trigger_id="tr", ack="收到，查一下", steps=[], phase="running", answer=None, note=None,
                started_at=0.0, ended_at=None)
    return base | kw


def text_of(card):
    return json.dumps(card, ensure_ascii=False)


def test_running_blue_with_ack_and_marked_steps():
    c = render(row(steps=["理解问题", "查知识库：找到 2 篇"]), now=58.0)
    assert c["schema"] == "2.0" and c["header"]["template"] == "blue"
    assert c["config"]["update_multi"] is True and c["config"]["streaming_mode"] is False
    assert c["header"]["title"]["content"] == "正在处理 · 0:58"
    s = text_of(c)
    assert "收到，查一下" in s and "✅ **1. 已完成**" in s and "🔄 **2. 查知识库**" in s and "找到 2 篇" in s


def test_only_last_8_steps():
    s = text_of(render(row(steps=[f"s{i}" for i in range(11)]), now=1.0))
    assert "前面还有 3 步" in s and "s2\\n" not in s and "✓ s2" not in s and "🔄 **11. 当前处理**" in s and "s10" in s


def test_done_green_folded_with_total_time():
    c = render(row(phase="done", answer="答案", steps=["a", "b", "c"], ended_at=112.0), now=999.0)
    assert c["header"]["template"] == "green"
    assert c["header"]["title"]["content"] == "已完成 · 3 步 · 用时 1分52秒"
    panel = c["body"]["elements"][0]
    assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
    assert "✅ **3. 已完成**" in text_of(panel) and "🔄" not in text_of(panel)
    answer, hr, ask = c["body"]["elements"][-3:]                              # 结果下面是请人评价的一行
    assert answer == {"tag": "markdown", "element_id": "answer", "content": "答案"}
    assert hr == {"tag": "hr"} and ask["element_id"] == "feedback"


def test_failed_red_and_closed_grey():
    c = render(row(phase="failed", note="原因"), 1.0)
    assert c["header"]["template"] == "red" and c["header"]["title"]["content"] == "没能完成"
    assert c["body"]["elements"][-1]["content"] == "原因"
    c = render(row(phase="closed", note=CLOSE_TEXT["stopped"]), 1.0)
    assert c["header"]["template"] == "grey" and c["header"]["title"]["content"] == "已停止"


def test_waiting_shows_question_step():
    c = render(row(phase="waiting", note="用哪个环境？", steps=["a"]), 1.0)
    assert c["header"]["title"]["content"] == "等待回复"
    s = text_of(c)
    assert "✅ **1. 已完成**" in s and "⏳ **等待回复**" in s and "用哪个环境？" in s


def test_close_texts():
    assert CLOSE_TEXT == {"stopped": "已停止", "dropped": "已有人处理，无需回复", "handback": "已转到其他话题处理"}


def test_running_card_shows_generated_answer_before_completion():
    c = render(row(answer="目前查到的第一段", steps=["思路：先核对现象", "正在读取资料"]), 2.0)
    assert c["header"]["template"] == "blue"
    assert c["body"]["elements"][-1]["content"] == "目前查到的第一段"
    assert "思路与进展" in text_of(c)


def test_worker_step_cannot_mention_people():
    s = text_of(render(row(steps=['看这里 <at id=all></at> <a href="x">y</a>']), 1.0))
    assert "<at" not in s and "<a " not in s


def test_structured_steps_and_agent_footer_preserve_markdown():
    answer = "### 满足度\n\n| 状态 | 条数 |\n| --- | ---: |\n| 满足 | **14** |\n\n> 按最新修订统计"
    c = render(row(phase="done", agent="codex", model="secret-model", answer=answer,
                   steps=["思路：先核对最新表格", "核对完成：45 条需求"]), 4.0)
    elements = c["body"]["elements"]
    assert next(e for e in elements if e.get("element_id") == "answer")["content"] == answer
    assert next(e for e in elements if e.get("element_id") == "agent")["content"] == "🤖 **输出 Agent：Codex**"
    text = text_of(c)
    assert "✅ **1. 思路**" in text and "✅ **2. 核对完成**" in text
    assert "secret-model" not in text


def test_running_step_has_own_paragraph_and_progress_icon():
    text = text_of(render(row(steps=["先核对表头", "正在查询：最新修订记录"]), 3.0))
    assert "🔄 **2. 正在查询**" in text and "\n\n" in json.loads(text)["body"]["elements"][0]["content"]

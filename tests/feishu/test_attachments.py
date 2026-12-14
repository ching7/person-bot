"""群聊附件（图片、文件）要交给 worker：转换时记下附件标识，交给 worker 前下载到本地，写明路径（11-10 T-0014）。"""
import json
from pathlib import Path

import pytest

from person_bot.feishu.attachments import Attachments, purge_attachments
from person_bot.feishu.translate import attachments_of, from_rest
from tests.feishu.fixtures import CFG, REST_USER

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 100
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


def test_attachments_extracted_from_image_file_and_post():
    assert attachments_of("image", json.dumps({"image_key": "img_1"})) == [{"kind": "image", "key": "img_1", "name": None}]
    assert attachments_of("file", json.dumps({"file_key": "f_1", "file_name": "app.log"})) == \
        [{"kind": "file", "key": "f_1", "name": "app.log"}]
    post = {"title": "压测报错", "content": [[{"tag": "text", "text": "见图"}, {"tag": "img", "image_key": "img_2"}],
                                         [{"tag": "media", "file_key": "f_2", "image_key": "img_t"}]]}
    assert attachments_of("post", json.dumps(post)) == [{"kind": "image", "key": "img_2", "name": None},
                                                        {"kind": "media", "key": "f_2", "name": None}]
    assert attachments_of("text", json.dumps({"text": "hi"})) == []


def test_trigger_text_and_meta_mark_attachments():
    item = REST_USER | {"msg_type": "image", "body": {"content": json.dumps({"image_key": "img_1"})}}
    t = from_rest(item, "group", CFG)
    assert t.text == "[图片]" and t.meta["attachments"] == [{"kind": "image", "key": "img_1", "name": None}]
    post = {"content": [[{"tag": "text", "text": "图里有报错"}, {"tag": "img", "image_key": "img_2"}]]}
    t2 = from_rest(REST_USER | {"msg_type": "post", "body": {"content": json.dumps(post)}}, "group", CFG)
    assert t2.text == "图里有报错[图片]"
    t3 = from_rest(REST_USER | {"msg_type": "file", "body": {"content": json.dumps({"file_key": "f", "file_name": "a.log"})}},
                   "group", CFG)
    assert t3.text == "[文件 a.log]"


class Api:
    def __init__(self, data=None, fail=None, message=None):
        self.data, self.fail, self.message, self.calls = data or {}, fail, message, []

    def download_resource(self, message_id, key, kind):
        self.calls.append((message_id, key, kind))
        if self.fail:
            raise self.fail
        return self.data[key]

    def get_message(self, message_id):
        return self.message


def put_trigger(store, mid, mtype="image", attachments=None, source="feishu"):
    row = {"id": "t-" + mid, "source": source, "source_ref": mid, "meta": {"message_type": mtype}}
    if attachments is not None:
        row["meta"]["attachments"] = attachments
    with store.tx() as tx:
        tx.put("trigger", row["id"], row, at=1.0)
    return row["id"]


def test_download_once_and_name_by_content(store, tmp_path):
    tid = put_trigger(store, "om_1", attachments=[{"kind": "image", "key": "img_1", "name": None},
                                                  {"kind": "file", "key": "f_1", "name": "../压测 日志.log"}])
    api = Api({"img_1": JPEG, "f_1": b"log"})
    a = Attachments(store, api, tmp_path / "att")
    first = a.local(tid)
    assert [p.name for p in first] == ["img_1.jpg", "压测_日志.log"]   # 图片按内容补扩展名；文件名去掉路径
    assert all(p.parent == tmp_path / "att" / "om_1" for p in first) and first[0].read_bytes() == JPEG
    assert a.local(tid) == first and len(api.calls) == 2                 # 已下载的不再下载
    assert api.calls[0] == ("om_1", "img_1", "image") and api.calls[1] == ("om_1", "f_1", "file")


def test_old_trigger_without_meta_looks_up_message(store, tmp_path):
    """上线前收到的消息没记附件标识：按消息 ID 回飞书查原始内容（T-0014 的截图就是这种）。"""
    tid = put_trigger(store, "om_old")
    api = Api({"img_9": PNG}, message={"msg_type": "image", "body": {"content": json.dumps({"image_key": "img_9"})}})
    [p] = Attachments(store, api, tmp_path).local(tid)
    assert p.name == "img_9.png"


def test_failures_are_reported_not_raised(store, tmp_path):
    tid = put_trigger(store, "om_2", attachments=[{"kind": "image", "key": "img_x", "name": None}])
    a = Attachments(store, Api(fail=RuntimeError("230002 bot not in chat")), tmp_path)
    assert a.local(tid) == []
    assert "下载失败" in a.describe(tid) and "230002" in a.describe(tid)
    assert Attachments(store, Api(), tmp_path).local(put_trigger(store, "gh", source="gitee")) == []


def test_describe_lists_local_paths(store, tmp_path):
    tid = put_trigger(store, "om_3", attachments=[{"kind": "image", "key": "img_1", "name": None}])
    text = Attachments(store, Api({"img_1": JPEG}), tmp_path).describe(tid)
    assert "图片" in text and str(tmp_path / "om_3" / "img_1.jpg") in text


def test_purge_removes_folders_older_than_seven_days(tmp_path):
    import os
    old, new = tmp_path / "om_old", tmp_path / "om_new"
    old.mkdir(); new.mkdir(); (old / "a.jpg").write_bytes(b"x")
    os.utime(old, (1000, 1000))
    assert purge_attachments(tmp_path, now=1000 + 8 * 86400) == 1
    assert not old.exists() and new.exists()

import http.client
import json

import pytest

from person_bot.http import start_http_server


@pytest.fixture
def srv(tmp_path):
    page = tmp_path / "admin.html"
    page.write_text('<meta name="admin-token" content="{{TOKEN}}"><div id="app"></div>')
    (tmp_path / "app.js").write_text("console.log(1)")
    calls = []

    def api_get(name, q):
        calls.append(("get", name, q))
        return (200, "a,b\n1,2\n") if name == "stats.csv" else (200, {"name": name, "q": q})

    def api_post(name, body):
        calls.append(("post", name, body))
        return 200, {"ok": True}

    s = start_http_server(0, snapshot=lambda: {"live": True}, api_get=api_get, api_post=api_post,
                          admin_token="tok123", page=page, static=tmp_path)
    port = s.server_address[1]
    yield port, calls
    s.shutdown()
    s.server_close()


def req(port, method, path, body=None, headers=None, host=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
    r = c.getresponse()
    return r.status, r.getheader("Content-Type") or "", r.read().decode()


def test_root_serves_page_with_token(srv):
    port, _ = srv
    code, ctype, text = req(port, "GET", "/")
    assert code == 200 and "text/html" in ctype and 'content="tok123"' in text


def test_api_get_json(srv):
    port, calls = srv
    code, _, text = req(port, "GET", "/api/tickets?state=working&search=T-1")
    assert code == 200 and json.loads(text)["q"] == {"state": "working", "search": "T-1"}


def test_api_get_csv(srv):
    port, _ = srv
    code, ctype, text = req(port, "GET", "/api/stats.csv?days=7")
    assert code == 200 and "text/csv" in ctype and text.lstrip("\ufeff").startswith("a,b")


def test_api_post_requires_token(srv):
    port, calls = srv
    j = {"Content-Type": "application/json"}
    assert req(port, "POST", "/api/pause", {"on": True}, j)[0] == 403
    assert req(port, "POST", "/api/pause", {"on": True}, {**j, "X-Admin-Token": "bad"})[0] == 403
    assert req(port, "POST", "/api/pause", {"on": True}, {**j, "X-Admin-Token": "tok123"})[0] == 200
    assert calls[-1] == ("post", "pause", {"on": True})


def test_api_rejects_foreign_host(srv):
    port, _ = srv
    assert req(port, "GET", "/api/home", host=f"evil.com:{port}")[0] == 403
    assert req(port, "GET", "/", host=f"evil.com:{port}")[0] == 403
    assert req(port, "GET", "/api/home", host=f"localhost:{port}")[0] == 200


def test_static_serves_and_blocks_traversal(srv):
    port, _ = srv
    code, ctype, text = req(port, "GET", "/static/app.js")
    assert code == 200 and "javascript" in ctype
    assert req(port, "GET", "/static/../admin.html")[0] == 404
    assert req(port, "GET", "/static/%2e%2e/admin.html")[0] == 404


def test_root_favicon_served_from_static(srv, tmp_path):
    port, _ = srv
    (tmp_path / "favicon.ico").write_bytes(b"\x00\x00\x01\x00")
    assert req(port, "GET", "/favicon.ico")[0] == 200


def test_page_load_burst_is_not_reset(srv, tmp_path):
    """浏览器开页面时会同时发起多个请求。排队上限太小时，macOS 会直接重置多出来的连接，页面整页空白。"""
    import threading
    port, _ = srv
    (tmp_path / "big.js").write_bytes(b"x" * 1_500_000)
    count, results = 48, []
    gate = threading.Barrier(count)

    def load():
        gate.wait()
        try:
            results.append(req(port, "GET", "/static/big.js")[0])
        except OSError as e:
            results.append(type(e).__name__)

    threads = [threading.Thread(target=load) for _ in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * count

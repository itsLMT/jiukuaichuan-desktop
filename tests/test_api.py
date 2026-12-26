# -*- coding: utf-8 -*-
"""JiuFast API 集成测试：真实启动服务端进程，覆盖设备发现、直传、分片、收件箱、下载、Range、安全与口令。"""
import concurrent.futures as cf
import hashlib
import json
import os
import queue
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
TMP_ROOT = os.path.join(os.path.dirname(PROJECT), "data", "tmp")
TMP_ROOT = os.path.abspath(TMP_ROOT)
os.makedirs(TMP_ROOT, exist_ok=True)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Server:
    def __init__(self, inbox, extra=None, port=None):
        self.port = port or free_port()
        self.inbox = inbox
        cmd = [sys.executable, os.path.join(PROJECT, "jiufast.py"), "--port", str(self.port), "--dir", inbox]
        if extra:
            cmd += extra
        self.proc = subprocess.Popen(cmd, cwd=PROJECT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                     encoding="utf-8", errors="replace")
        self.lines = []
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self.base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited early:\n" + "".join(self.lines))
            try:
                r = requests.get(self.base + "/api/info", timeout=0.5)
                if r.ok:
                    self.info = r.json()
                    return
            except Exception:
                time.sleep(0.1)
        raise RuntimeError("server did not start:\n" + "".join(self.lines))

    def _read(self):
        for line in self.proc.stdout:
            self.lines.append(line)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.reader.join(timeout=2)


class Sse:
    def __init__(self, base, params, headers=None):
        self.q = queue.Queue()
        self.resp = requests.get(base + "/api/events", params=params, headers=headers or {}, stream=True, timeout=(5, 120))
        if self.resp.status_code != 200:
            raise AssertionError(f"SSE status {self.resp.status_code}: {self.resp.text}")
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        event = None
        data = []
        try:
            for raw in self.resp.iter_lines(chunk_size=1, decode_unicode=True):
                if raw is None:
                    continue
                if raw == "":
                    if data:
                        try:
                            payload = json.loads("\n".join(data))
                        except Exception:
                            payload = None
                        self.q.put((event, payload))
                    event = None
                    data = []
                elif raw.startswith(":"):
                    continue
                elif raw.startswith("event:"):
                    event = raw[6:].strip()
                elif raw.startswith("data:"):
                    data.append(raw[5:].strip())
        except Exception as e:  # noqa
            self.q.put(("__error__", repr(e)))

    def wait(self, pred, timeout=12, what="event"):
        deadline = time.time() + timeout
        seen = []
        while time.time() < deadline:
            try:
                ev = self.q.get(timeout=max(0.05, deadline - time.time()))
            except queue.Empty:
                break
            if ev[0] == "__error__":
                raise AssertionError(f"SSE error while waiting {what}: {ev}")
            if pred(ev):
                return ev
            seen.append(ev[0] or "?")
        raise AssertionError(f"timeout waiting for {what}; saw events: {seen}")

    def close(self):
        try:
            self.resp.close()
        except Exception:
            pass


def wait_for(fn, timeout=10, interval=0.05, what="condition"):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa
            last = e
        time.sleep(interval)
    raise AssertionError(f"timeout waiting for {what}: {last}")


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def rand_bytes(n, seed=1):
    r = random.Random(seed)
    return r.randbytes(n)


def make_direct(session, base, to, frm, name, data, mime="application/octet-stream"):
    return session.put(base + "/api/upload/direct", params={"to": to, "from": frm, "name": name, "mime": mime, "size": len(data)},
                       data=data, headers={"Content-Type": "application/octet-stream"}, timeout=60)


def make_chunks(session, base, to, frm, name, data, mime="application/octet-stream", workers=4, fail_at=None):
    r = session.post(base + "/api/upload/init", json={"to": to, "from": frm, "name": name, "size": len(data), "mime": mime}, timeout=10)
    assert r.status_code == 200, r.text
    info = r.json()
    uid, chunk = info["uploadId"], info["chunkSize"]
    total = info["total"]

    def put(idx):
        part = data[idx * chunk:(idx + 1) * chunk]
        rr = session.put(base + "/api/upload/part", params={"uploadId": uid, "index": idx}, data=part, timeout=120)
        assert rr.status_code == 200, f"part {idx}: {rr.status_code} {rr.text}"
        return idx

    if fail_at is not None:
        for idx in range(total):
            if idx == fail_at:
                break
            put(idx)
        return uid, chunk, info
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(put, range(total)))
    c = session.post(base + "/api/upload/complete", json={"uploadId": uid}, timeout=30)
    assert c.status_code == 200, c.text
    return c.json(), uid, info


def test_main():
    inbox = os.path.join(TMP_ROOT, "inbox_api")
    shutil.rmtree(inbox, ignore_errors=True)
    srv = Server(inbox)
    base = srv.base
    # 本机局域网 IP，用于模拟“其它设备”访问（非回环 → local=false）
    lan_ip = None
    for ip in srv.info["ips"]:
        if not ip.startswith("127."):
            lan_ip = ip
            break
    lan_base = f"http://{lan_ip}:{srv.port}" if lan_ip else None
    other = requests.Session()
    local = requests.Session()
    try:
        print("[1] info / index / 静态页面")
        assert srv.info["name"] == "JiuFast" and srv.info["hostId"] == "host" and srv.info["pinRequired"] is False
        assert isinstance(srv.info["ips"], list) and len(srv.info["ips"]) >= 1
        r = requests.get(base + "/")
        assert r.status_code == 200 and "啾快传" in r.text and "JiuFastQR" in r.text
        import re as _re
        assert not _re.search(r"<script[^>]+src=", r.text), "页面不应引用外部脚本"
        assert not _re.search(r"<link[^>]+href=[\"']https?://", r.text), "页面不应引用外部样式/字体"
        assert "@import" not in r.text and "fonts.googleapis" not in r.text
        assert r.headers.get("content-security-policy", "").find("default-src 'self'") >= 0
        assert requests.get(base + "/nope").status_code == 404
        if lan_ip:
            try:
                rr = other.get(lan_base + "/api/info", timeout=3)
                assert rr.ok, rr.text
                print(f"    模拟手机走局域网地址 {lan_base}（local 应为 false）")
            except requests.RequestException as e:
                print(f"    [提示] 无法直连本机局域网 IP {lan_ip}: {e}；退回回环地址模拟")
                lan_base = None
        else:
            lan_base = None

        mob_base = lan_base or base
        # 两个“手机”设备 + 一个本机页面
        H = {"Content-Type": "application/json"}
        A_ID, B_ID, C_ID = "testphonea0001", "testphoneb0002", "localpc00000003"
        ra = other.post(mob_base + "/api/hello", json={"id": A_ID, "name": "测试手机 A", "kind": "phone"}).json()
        assert ra["ok"] and ra["id"] == A_ID
        assert ra["local"] is (lan_base is None)
        rb = other.post(mob_base + "/api/hello", json={"id": B_ID, "name": "测试手机 B", "kind": "phone"}).json()
        assert rb["id"] == B_ID
        rc = local.post(base + "/api/hello", json={"id": C_ID, "name": "电脑页面", "kind": "desktop"}).json()
        assert rc["local"] is True and rc["inbox"] == inbox
        ids = [d["id"] for d in rc["devices"]]
        assert "host" in ids and A_ID in ids and B_ID in ids and C_ID in ids, ids

        print("[2] SSE 设备列表 / 收件箱实时推送")
        sse_a = Sse(mob_base, {"id": A_ID, "name": "测试手机 A", "kind": "phone"})
        sse_b = Sse(mob_base, {"id": B_ID, "name": "测试手机 B", "kind": "phone"})
        sse_c = Sse(base, {"id": C_ID, "name": "电脑页面", "kind": "desktop"})
        ev = sse_a.wait(lambda e: e[0] == "devices" and any(d["id"] == B_ID for d in e[1]["devices"]), what="devices list")
        assert not any(k == "pin" for k in ev[1])
        # 非法设备 id 不能冒充 host
        assert requests.get(mob_base + "/api/events", params={"id": "host"}, stream=True, timeout=3).status_code == 400

        print("[3] 小文件直传：A → B（中文 / 空格 / 特殊字符文件名）")
        small = rand_bytes(300_000, 7)
        fname = "假期 照片 [2026] (最终版) 😀.bin"
        r = make_direct(other, mob_base, B_ID, A_ID, fname, small)
        assert r.status_code == 200, r.status_code and r.text
        rec = r.json()["file"]
        assert rec["name"] == fname and rec["size"] == len(small) and rec["fromName"] == "测试手机 A" and rec["to"] == B_ID
        ev = sse_b.wait(lambda e: e[0] == "file" and e[1]["id"] == rec["id"], what="B receives file event")
        assert ev[1]["preview"] is False
        # A 不应收到自己的文件事件；C 也不应收到（发给 B 的）
        inbox_b = other.get(mob_base + "/api/inbox", params={"id": B_ID}).json()
        assert any(i["id"] == rec["id"] for i in inbox_b["items"]) and inbox_b["includeHost"] is False
        inbox_c = local.get(base + "/api/inbox", params={"id": C_ID}).json()
        assert all(i["id"] != rec["id"] for i in inbox_c["items"])
        dl = other.get(mob_base + f"/api/download/{rec['id']}")
        assert dl.status_code == 200 and dl.content == small
        cd = dl.headers.get("content-disposition", "")
        assert cd.startswith("attachment;") and "filename*=UTF-8''" in cd
        assert dl.headers.get("x-content-type-options") == "nosniff"
        assert dl.headers.get("accept-ranges") == "bytes"

        print("[4] 手机 → 电脑常驻收件箱；本机页面实时收到并落在硬盘")
        med = rand_bytes(150_000, 8)
        r = make_direct(other, mob_base, "host", A_ID, "手机拍的视频.mp4", med, "video/mp4")
        assert r.status_code == 200, r.text
        rec_host = r.json()["file"]
        ev = sse_c.wait(lambda e: e[0] == "file" and e[1]["id"] == rec_host["id"], what="local page receives host-targeted file")
        assert ev[1]["fromName"] == "测试手机 A"
        inbox_c = local.get(base + "/api/inbox", params={"id": C_ID}).json()
        assert any(i["id"] == rec_host["id"] for i in inbox_c["items"]) and inbox_c["includeHost"] is True
        assert not any(i["id"] == rec_host["id"] for i in inbox_b["items"])
        inbox_a = other.get(mob_base + "/api/inbox", params={"id": A_ID}).json()
        assert all(i["to"] != "host" for i in inbox_a["items"]), "非本机设备看不到发给 host 的记录"
        all_files = []
        for root, dirs, files in os.walk(inbox):
            for f in files:
                if not f.startswith("."):
                    all_files.append(os.path.join(root, f))
        stored = [p for p in all_files if os.path.basename(p) == "手机拍的视频.mp4"]
        assert len(stored) == 1 and open(stored[0], "rb").read() == med, stored
        # 预览白名单
        pv = other.get(mob_base + f"/api/download/{rec_host['id']}", params={"inline": "1"})
        assert pv.status_code == 200 and pv.headers.get("content-disposition", "").startswith("inline")
        assert pv.headers.get("content-type", "").startswith("video/mp4")

        print("[5] 0 字节文件 / 重名文件自动改名 / 路径穿越清洗")
        z = make_direct(other, mob_base, "host", A_ID, "empty.txt", b"", "text/plain")
        assert z.status_code == 200 and z.json()["file"]["size"] == 0
        zrec = z.json()["file"]
        dl = local.get(base + f"/api/download/{zrec['id']}")
        assert dl.status_code == 200 and dl.content == b"" and dl.headers["content-length"] == "0"
        assert local.get(base + f"/api/download/{zrec['id']}", params={"inline": "1"}).headers["content-type"].startswith("text/plain")
        r1 = make_direct(other, mob_base, "host", A_ID, "same.txt", b"first").json()["file"]
        r2 = make_direct(other, mob_base, "host", A_ID, "same.txt", b"second").json()["file"]
        assert r1["name"] == "same.txt" and r2["name"] == "same (1).txt", (r1["name"], r2["name"])
        r3 = make_direct(other, mob_base, "host", A_ID, "..\\..\\..\\evil<>name?.txt", b"x")
        assert r3.status_code == 200, r3.text
        evil = r3.json()["file"]
        assert evil["name"] == "evil__name_.txt", evil["name"]
        assert not os.path.exists(os.path.join(os.path.dirname(inbox), "evil__name_.txt"))
        # 内联 HTML 永远不能作为页面执行
        html_rec = make_direct(other, mob_base, "host", A_ID, "x.html", b"<script>alert(1)</script>", "text/html").json()["file"]
        hr = local.get(base + f"/api/download/{html_rec['id']}", params={"inline": "1"})
        assert hr.headers["content-disposition"].startswith("attachment")
        assert html_rec["preview"] is False
        svg_rec = make_direct(other, mob_base, "host", A_ID, "x.svg", b"<svg onload=alert(1)>", "image/svg+xml").json()["file"]
        assert svg_rec["preview"] is False
        # 拒绝超长 Content-Length 不一致
        bad = other.put(mob_base + "/api/upload/direct", params={"to": "host", "name": "bad.bin", "size": 10, "from": A_ID}, data=b"12345")
        assert bad.status_code == 400 and bad.json()["error"] == "SIZE_MISMATCH"

        print("[6] 大文件分片并发上传：A → host（40 MB，6 片）")
        big = rand_bytes(40 * 1024 * 1024 + 123, 9)
        payload, uid, uinfo = make_chunks(other, mob_base, "host", A_ID, "大文件 视频.mkv", big, "video/x-matroska", workers=4)
        assert uinfo["chunkSize"] == 8 * 1024 * 1024 and uinfo["total"] == 6, uinfo
        rec_big = payload["file"]
        assert rec_big["size"] == len(big) and rec_big["name"] == "大文件 视频.mkv"
        ev = sse_c.wait(lambda e: e[0] == "file" and e[1]["id"] == rec_big["id"], what="host receives chunked file")
        dl = local.get(base + f"/api/download/{rec_big['id']}", stream=True)
        h = hashlib.sha256()
        for chunk in dl.iter_content(1024 * 1024):
            h.update(chunk)
        assert h.hexdigest() == sha256_bytes(big), "下载内容哈希不一致"
        # complete 幂等：响应丢失后重试同一 uploadId 仍返回同一记录
        again = other.post(mob_base + "/api/upload/complete", json={"uploadId": uid})
        assert again.status_code == 200 and again.json()["file"]["id"] == rec_big["id"], again.text

        print("[7] 分片异常：漏片 / 越界 / 缺参 / abort")
        uid2, chunk2, info2 = make_chunks(other, mob_base, "host", A_ID, "incomplete.bin", rand_bytes(20 * 1024 * 1024, 10), fail_at=2)
        rr = other.post(mob_base + "/api/upload/complete", json={"uploadId": uid2})
        assert rr.status_code == 409 and rr.json()["error"] == "UPLOAD_INCOMPLETE", rr.text
        assert other.put(mob_base + "/api/upload/part", params={"uploadId": uid2, "index": 99}, data=b"x").status_code == 400
        assert other.put(mob_base + "/api/upload/part", params={"uploadId": uid2, "index": 0}, data=b"short").status_code == 400
        assert other.post(mob_base + "/api/upload/abort", json={"uploadId": uid2}).json()["ok"] is True
        assert other.put(mob_base + "/api/upload/part", params={"uploadId": uid2, "index": 0}, data=b"x" * chunk2).status_code == 404
        assert other.post(mob_base + "/api/upload/complete", json={"uploadId": uid2}).status_code == 404
        # 不存在的目标离线
        rr = other.post(mob_base + "/api/upload/init", json={"to": "nobody000000", "from": A_ID, "name": "x", "size": 1, "mime": ""})
        assert rr.status_code == 404 and rr.json()["error"] == "TARGET_OFFLINE"
        rr = other.put(mob_base + "/api/upload/direct", params={"to": "nobody000000", "from": A_ID, "name": "x", "size": 1}, data=b"a")
        assert rr.status_code == 404 and rr.json()["error"] == "TARGET_OFFLINE"

        print("[8] Range 下载（断点 / 视频拖动）")
        rng = other.get(mob_base + f"/api/download/{rec_big['id']}", headers={"Range": "bytes=1048570-1048600"})
        assert rng.status_code == 206 and rng.content == big[1048570:1048601]
        assert rng.headers["content-range"] == f"bytes 1048570-1048600/{len(big)}" and rng.headers["content-length"] == "31"
        tail = other.get(mob_base + f"/api/download/{rec_big['id']}", headers={"Range": "bytes=-16"})
        assert tail.status_code == 206 and tail.content == big[-16:] and tail.headers["content-range"].startswith(f"bytes {len(big) - 16}-")
        openr = other.get(mob_base + f"/api/download/{rec_big['id']}", headers={"Range": "bytes=100-"})
        assert openr.status_code == 206 and openr.content == big[100:]
        badr = other.get(mob_base + f"/api/download/{rec_big['id']}", headers={"Range": "bytes=999999999999-"})
        assert badr.status_code == 416 and badr.headers.get("content-range") == f"bytes */{len(big)}"
        head = other.head(mob_base + f"/api/download/{rec_big['id']}")
        assert head.status_code == 200 and head.headers["content-length"] == str(len(big)) and head.content == b""

        print("[9] 文字速递：A → B 及 A → host（本机页面可见）")
        rt = other.post(mob_base + "/api/text", json={"to": B_ID, "from": A_ID, "text": "你好 B！\n第二行 <b>不是标签</b> https://example.com/?a=1&b=2"})
        assert rt.status_code == 200, rt.text
        trec = rt.json()["item"]
        ev = sse_b.wait(lambda e: e[0] == "text" and e[1]["id"] == trec["id"], what="B receives text")
        assert ev[1]["text"] == "你好 B！\n第二行 <b>不是标签</b> https://example.com/?a=1&b=2" and ev[1]["kind"] == "text"
        rt = other.post(mob_base + "/api/text", json={"to": "host", "from": A_ID, "text": "电脑收件箱的文字"})
        assert rt.status_code == 200
        ev = sse_c.wait(lambda e: e[0] == "text" and e[1]["text"] == "电脑收件箱的文字", what="local page receives host text")
        assert any(i["kind"] == "text" and i["text"] == "电脑收件箱的文字" for i in local.get(base + "/api/inbox", params={"id": C_ID}).json()["items"])
        assert other.post(mob_base + "/api/text", json={"to": B_ID, "from": A_ID, "text": "   "}).status_code == 400
        assert other.post(mob_base + "/api/text", json={"to": "nobody000000", "from": A_ID, "text": "x"}).status_code == 404

        print("[10] reveal 仅允许本机请求（本机可定位，不存在记录 404）")
        rv = other.post(mob_base + "/api/reveal", json={"id": rec_host["id"]})
        assert rv.status_code in (403, 200 if lan_base is None else 403), rv.text
        rv = local.post(base + "/api/reveal", json={"id": "0" * 32})
        assert rv.status_code == 404

        print("[11] SSE 断开后设备自动下线并广播；重连自动恢复")
        sse_b.close()
        # 主动断开客户端；服务端写心跳最多 5 秒后发现并广播
        ev = sse_c.wait(lambda e: e[0] == "devices" and all(d["id"] != B_ID for d in e[1]["devices"]), timeout=20, what="B offline broadcast")
        assert other.get(mob_base + "/api/devices").json()["devices"]
        # 刷新场景：不带 hello 直接重连 events 也能恢复设备
        sse_b2 = Sse(mob_base, {"id": B_ID, "name": "测试手机 B", "kind": "phone"})
        ev = sse_c.wait(lambda e: e[0] == "devices" and any(d["id"] == B_ID for d in e[1]["devices"]), what="B back online")
        sse_b2.close()

        print("[12] 并发/历史持久化：重启后收件箱与下载仍可用")
        names_before = len(local.get(base + "/api/inbox", params={"id": C_ID}).json()["items"])
        assert names_before >= 5
        sse_a.close(); sse_c.close()
        srv.stop()
        log = "".join(srv.lines)
        assert "内部错误" not in log, log
        srv2 = Server(inbox, port=srv.port)
        try:
            rc = local.post(base + "/api/hello", json={"id": C_ID, "name": "电脑页面", "kind": "desktop"}).json()
            items = local.get(base + "/api/inbox", params={"id": C_ID}).json()["items"]
            assert len(items) >= names_before, (len(items), names_before)
            assert any(i["id"] == rec_big["id"] for i in items)
            got = local.get(base + f"/api/download/{rec_big['id']}")
            assert got.status_code == 200 and sha256_bytes(got.content) == sha256_bytes(big)
            # 重启后 EventSource 自动重连注册（不调用 hello）
            sse_x = Sse(base, {"id": "reconnected00001", "name": "重启后的设备", "kind": "phone"})
            r = local.get(base + "/api/devices").json()
            assert any(d["id"] == "reconnected00001" for d in r["devices"])
            sse_x.close()
            txt_history = [i for i in items if i["kind"] == "text"]
            assert any(i["text"] == "电脑收件箱的文字" for i in txt_history)
        finally:
            srv2.stop()
            log2 = "".join(srv2.lines)
            assert "内部错误" not in log2, log2

        print("[13] 并发上传同名文件：互不覆盖")
        inbox3 = os.path.join(TMP_ROOT, "inbox_concurrent")
        shutil.rmtree(inbox3, ignore_errors=True)
        srv3 = Server(inbox3)
        try:
            b3 = srv3.base
            local.post(b3 + "/api/hello", json={"id": C_ID, "name": "电脑", "kind": "desktop"})
            payloads = [rand_bytes(20000, 100 + i) for i in range(12)]

            def one(i):
                s = requests.Session()
                r = make_direct(s, b3, "host", C_ID, "同名 文件.dat", payloads[i])
                assert r.status_code == 200, r.text
                return r.json()["file"]

            with cf.ThreadPoolExecutor(max_workers=8) as ex:
                recs = list(ex.map(one, range(12)))
            fnames = sorted(r["name"] for r in recs)
            assert len(set(fnames)) == 12, fnames
            for rec, data in zip(recs, payloads):
                got = local.get(b3 + f"/api/download/{rec['id']}").content
                assert got == data
            items = local.get(b3 + "/api/inbox", params={"id": C_ID}).json()["items"]
            assert len(items) == 12, len(items)
        finally:
            srv3.stop()
        print("ALL MAIN TESTS PASSED")
    finally:
        for _name in ("sse_a", "sse_b", "sse_b2", "sse_c"):
            _obj = locals().get(_name)
            if _obj is not None:
                try:
                    _obj.close()
                except Exception:
                    pass
        srv.stop()
        other.close()
        local.close()


def test_pin():
    inbox = os.path.join(TMP_ROOT, "inbox_pin")
    shutil.rmtree(inbox, ignore_errors=True)
    srv = Server(inbox, extra=["--pin", "246810"])
    base = srv.base
    try:
        print("[PIN] 口令模式")
        info = requests.get(base + "/api/info").json()
        assert info["pinRequired"] is True and "246810" not in json.dumps(info)
        assert requests.get(base + "/").status_code == 200
        assert requests.get(base + "/api/devices").status_code == 401
        assert requests.get(base + "/api/devices", headers={"X-Pin": "000000"}).status_code == 401
        assert requests.get(base + "/api/devices", headers={"X-Pin": "246810"}).status_code == 200
        assert requests.get(base + "/api/devices", params={"pin": "246810"}).status_code == 200
        H = {"X-Pin": "246810"}
        r = requests.post(base + "/api/hello", headers=H, json={"id": "pinlocal00000001", "name": "本机", "kind": "desktop"})
        assert r.status_code == 200 and r.json()["local"] is True
        r = requests.post(base + "/api/hello", json={"id": "x", "name": "x", "kind": "phone"})
        assert r.status_code == 401 and r.json()["error"] == "PIN_REQUIRED"
        # 上传未带口令被拒
        rr = requests.put(base + "/api/upload/direct", params={"to": "host", "name": "a.txt", "size": 3}, data=b"abc")
        assert rr.status_code == 401
        assert requests.put(base + "/api/upload/direct", params={"to": "host", "name": "a.txt", "size": 3, "pin": "246810"}, data=b"abc").status_code == 200
        rid = requests.get(base + "/api/devices", headers=H).json()["devices"]
        # SSE 带错口令 → 401
        bad = requests.get(base + "/api/events", params={"id": "pinlocal00000001", "pin": "wrong"}, stream=True, timeout=3)
        assert bad.status_code == 401
        sse = Sse(base, {"id": "pinlocal00000001", "name": "本机", "kind": "desktop", "pin": "246810"})
        # 下载：无口令 401，有口令成功（支持 query pin，供 <a href> 使用）
        item = [i for i in requests.get(base + "/api/inbox", headers=H, params={"id": "pinlocal00000001"}).json()["items"] if i["kind"] == "file"][0]
        assert requests.get(base + f"/api/download/{item['id']}").status_code == 401
        assert requests.get(base + f"/api/download/{item['id']}", params={"pin": "wrong"}).status_code == 401
        assert requests.get(base + f"/api/download/{item['id']}", params={"pin": "246810"}).content == b"abc"
        sse.close()
        assert "内部错误" not in "".join(srv.lines), "".join(srv.lines)
        print("PIN TESTS PASSED")
    finally:
        srv.stop()


def test_cli():
    print("[CLI] --version / 端口占用处理")
    r = subprocess.run([sys.executable, os.path.join(PROJECT, "jiufast.py"), "--version"], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0 and "JiuFast 1.0.3" in r.stdout
    inbox = os.path.join(TMP_ROOT, "inbox_cli")
    shutil.rmtree(inbox, ignore_errors=True)
    srv = Server(inbox)
    try:
        r = subprocess.run([sys.executable, os.path.join(PROJECT, "jiufast.py"), "--port", str(srv.port), "--dir", inbox],
                           capture_output=True, text=True, encoding="utf-8", timeout=15)
        assert r.returncode == 0 and "已经在运行" in r.stdout, (r.returncode, r.stdout, r.stderr)
        r = subprocess.run([sys.executable, os.path.join(PROJECT, "jiufast.py"), "--port", "99999"],
                           capture_output=True, text=True, encoding="utf-8", timeout=15)
        assert r.returncode == 2
    finally:
        srv.stop()
    print("CLI TESTS PASSED")


if __name__ == "__main__":
    failed = False
    for fn in (test_main, test_pin, test_cli):
        try:
            fn()
        except Exception:
            failed = True
            traceback.print_exc()
    sys.exit(1 if failed else 0)

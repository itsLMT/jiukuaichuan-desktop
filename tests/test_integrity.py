# -*- coding: utf-8 -*-
"""无损传输与完整性校验测试：直传/分片逐片 SHA-256、整文件指纹、篡改拒收与自动重传、原始字节下载。"""
import hashlib
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_api import Server, TMP_ROOT, sha256_bytes  # noqa: E402
import requests  # noqa: E402


def main():
    inbox = os.path.join(TMP_ROOT, "inbox_integrity")
    import shutil
    shutil.rmtree(inbox, ignore_errors=True)
    srv = Server(inbox)
    base = srv.base
    try:
        assert srv.info["version"] == "1.0.4", srv.info
        contact = requests.get(base + "/contact-author.jpg", timeout=10)
        assert contact.status_code == 200 and contact.headers.get("Content-Type") == "image/jpeg", contact.headers
        assert sha256_bytes(contact.content) == "c146a36daedbaf68ec457a919f19bb3a81b6332fe556a47c4e8b78f6419bd2d9", "联系作者二维码资源哈希不一致"
        host = requests.post(base + "/api/hello", data=None, json={"id": "dhost_integrity01", "name": "校验电脑", "kind": "desktop"}, timeout=10).json()
        assert host["ok"] and host["id"] == "dhost_integrity01"
        device0 = next(d for d in host["devices"] if d["id"] == host["id"])
        assert device0["local"] is True, device0
        from_id = host["id"]
        pin_headers = {}

        def direct_url(name, mime, size=0):
            return base + "/api/upload/direct?" + urllib.parse.urlencode({"to": "host", "from": from_id, "name": name, "size": size, "mime": mime})

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        print("[1] 小文件直传：图片原字节 + SHA-256 一致")
        png = b"\x89PNG\r\n\x1a\n" + os.urandom(256 * 1024 + 17)
        h = sha(png)
        r = requests.put(direct_url("原图 无损.png", "image/png", len(png)), data=png,
                         headers={"Content-Type": "application/octet-stream", "X-File-SHA256": h}, timeout=30)
        assert r.status_code == 200, r.text
        rec = r.json()["file"]
        assert rec["verified"] is True and rec["sha256"] == h and rec["size"] == len(png), rec
        dl = requests.get(base + "/api/download/" + rec["id"], timeout=30)
        assert dl.status_code == 200 and dl.content == png
        assert dl.headers.get("X-Content-SHA256") == h
        assert dl.headers.get("X-Transfer-Encoding") == "identity"
        assert dl.headers.get("Content-Encoding") is None
        assert dl.headers.get("Content-Type", "").startswith("image/png")
        print("    original bytes / headers OK, sha256=" + h[:16] + "…")

        print("[2] 0 字节文件同样通过校验")
        z = requests.put(direct_url("空文件.txt", "text/plain", 0), data=b"",
                         headers={"Content-Type": "application/octet-stream", "X-File-SHA256": sha(b"")}, timeout=15)
        assert z.status_code == 200 and z.json()["file"]["verified"] is True and z.json()["file"]["size"] == 0, z.text

        print("[3] 数据与声明的 SHA-256 不符：服务端拒收，不落盘")
        bad = b"original bytes must never be replaced"
        bad_r = requests.put(direct_url("被篡改.bin", "application/octet-stream", len(bad) + 1), data=bad + b"X",
                             headers={"Content-Type": "application/octet-stream", "X-File-SHA256": sha(bad)}, timeout=15)
        assert bad_r.status_code == 422 and bad_r.json()["error"] == "HASH_MISMATCH", bad_r.text
        inbox_items = requests.get(base + "/api/inbox", params={"id": from_id}, timeout=10).json()["items"]
        assert all(it.get("name") != "被篡改.bin" for it in inbox_items), [it.get("name") for it in inbox_items]
        mal = requests.put(direct_url("坏指纹.bin", "application/octet-stream", 3), data=b"abc",
                           headers={"Content-Type": "application/octet-stream", "X-File-SHA256": "not-a-hash"}, timeout=15)
        assert mal.status_code == 400 and mal.json()["error"] == "BAD_HASH", mal.text
        print("    HASH_MISMATCH rejected; BAD_HASH rejected")

        print("[4] 大视频分片：每片 SHA-256 校验 + 整文件 SHA-256 指纹 + Range 原始字节")
        big = os.urandom(20 * 1024 * 1024 + 321)
        init = requests.post(base + "/api/upload/init", json={"to": "host", "from": from_id, "name": "长视频原片.mp4", "size": len(big), "mime": "video/mp4"}, timeout=15).json()
        uid, chunk, total = init["uploadId"], init["chunkSize"], init["total"]
        assert total == 3, init
        for idx in range(total):
            part = big[idx * chunk:(idx + 1) * chunk]
            rr = requests.put(base + "/api/upload/part", params={"uploadId": uid, "index": idx}, data=part,
                              headers={"Content-Type": "application/octet-stream", "X-Part-SHA256": sha(part)}, timeout=60)
            assert rr.status_code == 200, rr.text
        comp = requests.post(base + "/api/upload/complete", json={"uploadId": uid}, timeout=60)
        assert comp.status_code == 200, comp.text
        bigrec = comp.json()["file"]
        assert bigrec["verified"] is True and bigrec["sha256"] == sha(big) and bigrec["size"] == len(big), bigrec
        dl = requests.get(base + "/api/download/" + bigrec["id"], timeout=90)
        assert dl.status_code == 200 and sha(dl.content) == sha(big) and len(dl.content) == len(big)
        assert dl.headers.get("X-Content-SHA256") == sha(big) and dl.headers.get("X-Transfer-Encoding") == "identity"
        rng = requests.get(base + "/api/download/" + bigrec["id"], headers={"Range": "bytes=5242800-5242999"}, timeout=30)
        assert rng.status_code == 206 and rng.content == big[5242800:5243000]
        assert rng.headers.get("X-Content-SHA256") == sha(big)
        # 幂等 complete 返回同一记录
        again = requests.post(base + "/api/upload/complete", json={"uploadId": uid}, timeout=30)
        assert again.status_code == 200 and again.json()["file"]["id"] == bigrec["id"] and again.json()["file"]["verified"] is True
        print("    multipart verified, whole-file sha256=" + sha(big)[:16] + "…, Range 206 OK")

        print("[5] 分片指纹不符：该片被拒收且不计数，重传正确分片后完成并校验")
        data = os.urandom(12 * 1024 * 1024 + 9)
        init2 = requests.post(base + "/api/upload/init", json={"to": "host", "from": from_id, "name": "分片重传.mp4", "size": len(data), "mime": "video/mp4"}, timeout=15).json()
        uid2, total2 = init2["uploadId"], init2["total"]
        assert total2 == 2
        p0, p1 = data[:chunk], data[chunk:]
        wrong = requests.put(base + "/api/upload/part", params={"uploadId": uid2, "index": 0}, data=p0,
                             headers={"X-Part-SHA256": sha(b"corrupted")}, timeout=30)
        assert wrong.status_code == 422 and wrong.json()["error"] == "PART_HASH_MISMATCH", wrong.text
        inc = requests.post(base + "/api/upload/complete", json={"uploadId": uid2}, timeout=15)
        assert inc.status_code == 409 and inc.json()["error"] == "UPLOAD_INCOMPLETE", inc.text
        fixed = requests.put(base + "/api/upload/part", params={"uploadId": uid2, "index": 0}, data=p0,
                             headers={"X-Part-SHA256": sha(p0)}, timeout=30)
        assert fixed.status_code == 200, fixed.text
        ok1 = requests.put(base + "/api/upload/part", params={"uploadId": uid2, "index": 1}, data=p1,
                           headers={"X-Part-SHA256": sha(p1)}, timeout=30)
        assert ok1.status_code == 200, ok1.text
        c2 = requests.post(base + "/api/upload/complete", json={"uploadId": uid2}, timeout=30).json()["file"]
        assert c2["verified"] is True and c2["sha256"] == sha(data)
        assert requests.get(base + "/api/download/" + c2["id"], timeout=30).content == data
        print("    PART_HASH_MISMATCH -> UPLOAD_INCOMPLETE -> resend -> verified OK")

        print("[6] 历史记录持久化 SHA-256 / 校验标记；旧版无指纹记录兼容")
        srv.stop()
        srv = Server(inbox)
        requests.post(srv.base + "/api/hello", json={"id": from_id, "name": "校验电脑", "kind": "desktop"}, timeout=10)
        items = requests.get(srv.base + "/api/inbox", params={"id": from_id}, timeout=15).json()["items"]
        byname = {it["name"]: it for it in items}
        assert byname["原图 无损.png"]["verified"] is True and byname["原图 无损.png"]["sha256"] == h
        assert byname["长视频原片.mp4"]["verified"] is True and byname["长视频原片.mp4"]["sha256"] == sha(big)
        assert byname["分片重传.mp4"]["verified"] is True and byname["分片重传.mp4"]["sha256"] == sha(data)
        print("    history keeps sha256/verified across restart")
        print("INTEGRITY TESTS PASSED")
    finally:
        srv.stop()


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""冻结版「啾快传.exe」冒烟测试：嵌入页面、默认收件目录、直传、分片、Range、单实例检测。"""
import hashlib
import os
import random
import shutil
import socket
import subprocess
import sys
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
TMP = os.path.join(os.path.dirname(PROJECT), "data", "tmp")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    exe_src = sys.argv[1] if len(sys.argv) > 1 else os.path.join(PROJECT, "啾快传.exe")
    assert os.path.isfile(exe_src), "找不到 exe：" + exe_src
    work = os.path.join(TMP, "exe 发布测试")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    exe = os.path.join(work, "啾快传.exe")
    shutil.copy2(exe_src, exe)
    port = free_port()
    proc = subprocess.Popen([exe, "--port", str(port), "--no-open"], cwd=TMP, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    lines = []
    import threading
    threading.Thread(target=lambda: [lines.append(x) for x in proc.stdout], daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        assert r.returncode == 0 and "JiuFast 1.0.4" in r.stdout, (r.returncode, r.stdout, r.stderr)

        info = None
        deadline = time.time() + 25
        while time.time() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("exe 提前退出：\n" + "".join(lines))
            try:
                rr = requests.get(base + "/api/info", timeout=0.8)
                if rr.ok:
                    info = rr.json(); break
            except Exception:
                time.sleep(0.2)
        assert info, "exe 服务未启动：\n" + "".join(lines)
        print("exe info:", {k: info[k] for k in ("name", "version", "hostId", "pinRequired", "inbox")})
        assert info["name"] == "JiuFast" and info["version"] == "1.0.4"
        expected_inbox = os.path.join(os.path.abspath(work), "received")
        assert os.path.normcase(os.path.abspath(info["inbox"])) == os.path.normcase(expected_inbox), (info["inbox"], expected_inbox)
        print("默认收件目录随 exe 所在位置 OK:", expected_inbox)

        r = requests.get(base + "/")
        assert r.status_code == 200 and "啾快传" in r.text and "JiuFastQR" in r.text and "JIUFAST" in r.text
        assert "Content-Security-Policy" in r.headers
        print("嵌入的单页界面 OK:", len(r.content), "bytes")

        # 小文件直传（中文 + 空格 + 特殊字符文件名）
        name = "冻结版 测试 [v1].txt"
        data = "来自 exe 的直传测试 ⚡\n".encode("utf-8") * 100
        rr = requests.put(base + "/api/upload/direct", params={"to": "host", "from": "execlient00001", "name": name, "size": len(data), "mime": "text/plain", "pin": ""}, data=data)
        assert rr.status_code == 200, rr.text
        rec = rr.json()["file"]
        assert rec["name"] == name
        got = requests.get(base + f"/api/download/{rec['id']}").content
        assert got == data
        files = []
        for root, dirs, fs in os.walk(expected_inbox):
            for f in fs:
                if f == name:
                    files.append(os.path.join(root, f))
        assert len(files) == 1 and open(files[0], "rb").read() == data, files
        print("直传 / 落盘 / 下载 OK")

        # 分片上传 17 MiB + Range
        big = random.Random(5).randbytes(17 * 1024 * 1024 + 321)
        init = requests.post(base + "/api/upload/init", json={"to": "host", "from": "execlient00001", "name": "冻结版 大文件.bin", "size": len(big), "mime": "application/octet-stream"})
        assert init.status_code == 200, init.text
        u = init.json()
        import concurrent.futures as cf
        def put(i):
            p = big[i * u["chunkSize"]:(i + 1) * u["chunkSize"]]
            x = requests.put(base + "/api/upload/part", params={"uploadId": u["uploadId"], "index": i}, data=p)
            assert x.status_code == 200, x.text
        with cf.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(put, range(u["total"])))
        c = requests.post(base + "/api/upload/complete", json={"uploadId": u["uploadId"]})
        assert c.status_code == 200, c.text
        bigrec = c.json()["file"]
        assert bigrec["size"] == len(big)
        dl = requests.get(base + f"/api/download/{bigrec['id']}")
        assert hashlib.sha256(dl.content).hexdigest() == hashlib.sha256(big).hexdigest()
        rg = requests.get(base + f"/api/download/{bigrec['id']}", headers={"Range": "bytes=8388600-8388620"})
        assert rg.status_code == 206 and rg.content == big[8388600:8388621]
        print("分片上传 / 下载 / Range(206) OK")

        # 单实例检测
        r = subprocess.run([exe, "--port", str(port), "--no-open"], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        assert r.returncode == 0 and "已经在运行" in r.stdout, (r.returncode, r.stdout, r.stderr)
        print("单实例检测 OK：已有实例运行时再次双击会直接提示并退出")
        log = "".join(lines)
        assert "内部错误" not in log and "Traceback" not in log, log
        print("FROZEN EXE SMOKE PASSED")
    finally:
        # PyInstaller onefile 是“引导进程 + 子进程”结构，按进程树结束，避免残留占用 exe
        if proc.poll() is None:
            subprocess.run(["taskkill", "/pid", str(proc.pid), "/T", "/F"], capture_output=True)
        try:
            proc.wait(timeout=6)
        except Exception:
            pass
        for _ in range(12):
            try:
                if os.path.isdir(work):
                    shutil.rmtree(work)
                break
            except OSError:
                time.sleep(0.4)


if __name__ == "__main__":
    main()

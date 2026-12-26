# -*- coding: utf-8 -*-
"""JiuFast 吞吐基准：1 GiB 文件经真实 HTTP 栈（8 MB 分片 × 4 并发）上传，再流式下载，校验 SHA-256。"""
import concurrent.futures as cf
import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(HERE)
TMP = os.path.join(os.path.dirname(PROJECT), "data", "tmp")
RESULT_FILE = os.path.join(TMP, "bench_result.json")
SIZE = 1024 * 1024 * 1024                 # 1 GiB
PATTERN = 64 * 1024 * 1024                # 64 MiB 伪随机周期
PATTERN_REPEAT = SIZE // PATTERN
WORKERS = 4


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    port = free_port()
    inbox = os.path.join(TMP, "inbox_bench")
    shutil.rmtree(inbox, ignore_errors=True)
    os.makedirs(inbox, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-u", os.path.join(PROJECT, "jiufast.py"), "--port", str(port), "--dir", inbox],
                            cwd=PROJECT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    lines = []
    threading.Thread(target=lambda: [lines.append(l) for l in proc.stdout], daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 15
        info = None
        while time.time() < deadline:
            try:
                r = requests.get(base + "/api/info", timeout=0.5)
                if r.ok:
                    info = r.json(); break
            except Exception:
                time.sleep(0.1)
        assert info, "服务端未启动"
        lan = next((ip for ip in info["ips"] if not ip.startswith("127.")), None)
        endpoint = f"http://{lan}:{port}" if lan else base
        print(f"服务端 {base}，基准请求经 {endpoint}")
        print("生成 64 MiB 伪随机周期数据（重复 16 次 = 1 GiB，不压缩、无特殊重复压缩收益）…")
        rng = random.Random(20261227)
        pattern = rng.randbytes(PATTERN)
        mv = memoryview(pattern)
        expected = hashlib.sha256()
        for _ in range(PATTERN_REPEAT):
            expected.update(pattern)
        expected_hex = expected.hexdigest()
        print("期望 SHA-256:", expected_hex)

        # 预热连接 / 磁盘缓存（32 MiB 小文件）
        session = requests.Session()
        for _ in range(2):
            warm = requests.Session()
            r = warm.post(endpoint + "/api/upload/init", json={"to": "host", "from": "benchmarkphone1", "name": "warmup.bin", "size": PATTERN // 2, "mime": "application/octet-stream"})
            assert r.status_code == 200, r.text
            wu = r.json()
            upd = wu["uploadId"]
            for wi in range(wu["total"]):
                wp = warm.put(endpoint + "/api/upload/part", params={"uploadId": upd, "index": wi},
                              data=mv[wi * wu["chunkSize"]:(wi + 1) * wu["chunkSize"]])
                assert wp.status_code == 200, wp.text
            c = warm.post(endpoint + "/api/upload/complete", json={"uploadId": upd})
            assert c.status_code == 200, c.text
            g = warm.get(endpoint + "/api/download/" + c.json()["file"]["id"], stream=True)
            for _ in g.iter_content(4 * 1024 * 1024):
                pass

        # 分片会话
        r = requests.post(endpoint + "/api/upload/init", json={"to": "host", "from": "benchmarkphone1", "name": "bench-1GiB.bin", "size": SIZE, "mime": "application/octet-stream"})
        assert r.status_code == 200, r.text
        u = r.json()
        uid, chunk, total = u["uploadId"], u["chunkSize"], u["total"]
        assert chunk == 8 * 1024 * 1024 and total == SIZE // chunk, u
        parts_per_pattern = PATTERN // chunk
        session_headers = {"Content-Type": "application/octet-stream"}
        first_error = []

        def put(idx):
            part = mv[(idx % parts_per_pattern) * chunk:(idx % parts_per_pattern + 1) * chunk]
            rr = requests.put(endpoint + "/api/upload/part", params={"uploadId": uid, "index": idx}, data=part, headers=session_headers, timeout=180)
            if rr.status_code != 200:
                first_error.append((idx, rr.status_code, rr.text[:200]))
                raise RuntimeError(rr.text[:200])
            return idx

        print(f"开始上传：{total} 个分片 × {chunk // (1024 * 1024)} MiB，并发 {WORKERS} …")
        t0 = time.perf_counter()
        with cf.ThreadPoolExecutor(max_workers=WORKERS) as ex:
            list(ex.map(put, range(total)))
        c = requests.post(endpoint + "/api/upload/complete", json={"uploadId": uid}, timeout=120)
        up_elapsed = time.perf_counter() - t0
        assert c.status_code == 200, c.text
        rec = c.json()["file"]
        assert rec["size"] == SIZE
        print(f"上传完成：{up_elapsed:.3f} s  =>  {SIZE / up_elapsed / 1024 / 1024:.1f} MiB/s")

        print("开始下载并计算 SHA-256 …")
        t1 = time.perf_counter()
        g = requests.get(endpoint + f"/api/download/{rec['id']}", stream=True, timeout=180)
        assert g.status_code == 200 and g.headers["content-length"] == str(SIZE) and g.headers["accept-ranges"] == "bytes"
        h = hashlib.sha256()
        got = 0
        for block in g.iter_content(4 * 1024 * 1024):
            h.update(block)
            got += len(block)
        down_elapsed = time.perf_counter() - t1
        assert got == SIZE, got
        assert h.hexdigest() == expected_hex, "下载内容 SHA-256 不匹配"
        print(f"下载完成：{down_elapsed:.3f} s  =>  {SIZE / down_elapsed / 1024 / 1024:.1f} MiB/s  （SHA-256 校验通过）")

        up_mib = SIZE / up_elapsed / 1024 / 1024
        down_mib = SIZE / down_elapsed / 1024 / 1024
        result = {
            "size_bytes": SIZE, "chunk_bytes": chunk, "parts": total, "concurrency": WORKERS,
            "sha256": expected_hex, "upload_seconds": round(up_elapsed, 3), "upload_MiB_per_s": round(up_mib, 1),
            "upload_Gbit_per_s": round(up_mib * 8 * 1024 * 1024 / 1e9, 2),
            "download_seconds": round(down_elapsed, 3), "download_MiB_per_s": round(down_mib, 1),
            "download_Gbit_per_s": round(down_mib * 8 * 1024 * 1024 / 1e9, 2),
            "endpoint": endpoint, "python": sys.version.split()[0], "platform": sys.platform,
            "note": "本机回环基准，不代表真实 Wi-Fi/网线速度；真实速度受无线链路、设备与磁盘限制。",
        }
        with open(RESULT_FILE, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=1)
        print(json.dumps(result, ensure_ascii=False, indent=1))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        time.sleep(0.2)
        shutil.rmtree(inbox, ignore_errors=True)


if __name__ == "__main__":
    main()

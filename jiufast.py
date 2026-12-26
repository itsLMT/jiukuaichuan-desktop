#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
JiuFast · 啾快传 —— 局域网不限速快传服务端

一台电脑运行本程序，手机（Android / iPhone / iPad）和其它电脑用浏览器打开页面即可互传。
- 只依赖 Python 标准库，可跨平台运行（Windows / macOS / Linux）
- 文件流式直写磁盘，不限大小、不限数量、不限速；大文件自动分片并发上传
- 电脑端常驻“收件箱”：手机随时可以把文件丢到电脑硬盘，无需电脑页面保持打开
- 可选访问口令（--pin）

用法：  python jiufast.py [--port 8654] [--dir PATH] [--pin [PIN]] [--open | --no-open]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.4"
HOST_ID = "host"
CHUNK_SIZE = 8 * 1024 * 1024          # 分片上传的分片大小：8 MB
MAX_FILE_SIZE = 4 * 1024 ** 4          # 单文件上限 4 TiB（仅防御异常请求）
MAX_RECORDS = 2000                     # 内存中保留的历史记录条数
UPLOAD_STALE_SECONDS = 1800            # 未完成分片上传的清理时间
IO_BUF = 1024 * 1024                   # 1 MB 流式读写缓冲
SEND_CHUNK = 128 * 1024 * 1024         # sendfile 单次调用上限
SEND_BLOCK = 4 * 1024 * 1024           # Windows 下载发送块：4 MB（bench 实测优于 8/16/32 MB；系统自动调优 socket 缓冲最快）
DRAIN_LIMIT = 32 * 1024 * 1024         # 提前拒绝请求时，最多排空多少请求体以让错误响应可靠送达
ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MIME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+\-]{0,60}/[A-Za-z0-9][A-Za-z0-9.+\-]{0,60}$")
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL",
                  *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}
CONN_ERRORS = (ConnectionError, TimeoutError)
SAFE_DOC_MIMES = {"application/pdf"}

IS_WINDOWS = os.name == "nt"


class ApiError(Exception):
    """带 HTTP 状态码与机器可读错误码的业务异常。"""

    def __init__(self, status: int, message: str, code: str = "BAD_REQUEST"):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #
def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def web_dir() -> str:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        p = os.path.join(sys._MEIPASS, "web")
        if os.path.isdir(p):
            return p
    return os.path.join(app_dir(), "web")


def human_size(n: float) -> str:
    n = float(n)
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} TB"


def get_lan_ips(include_hostnames: bool = True) -> list:
    """枚举本机 IPv4 地址，默认出口地址排最前，过滤回环与 169.254 链路本地地址。

    include_hostnames=False 时只做无阻塞的路由探测（毫秒级），不查询主机名/DNS；
    完整枚举（可能较慢）交给后台线程定时刷新，/api/info 永远直接读缓存。
    """
    ips: list = []

    def add(ip):
        if not ip or ip.startswith("127.") or ip.startswith("169.254.") or ip == "0.0.0.0":
            return
        try:
            socket.inet_aton(ip)
        except OSError:
            return
        if ip not in ips:
            ips.append(ip)

    for target in ("10.255.255.255", "192.0.2.1", "8.8.8.8"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.1)
            s.connect((target, 1))
            add(s.getsockname()[0])
        except OSError:
            pass
        finally:
            s.close()
    if include_hostnames or not ips:
        try:
            for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
                add(res[4][0])
        except OSError:
            pass
    return ips or ["127.0.0.1"]


def safe_filename(raw) -> str:
    """只保留文件名本身，清除路径分隔符、控制字符和 Windows 非法字符。"""
    s = str(raw if raw is not None else "")
    s = s.replace("\\", "/").split("/")[-1]
    s = re.sub(r"[\x00-\x1f\x7f<>:\"|?*]", "_", s)
    s = s.strip().rstrip(". ")
    if not s or s in (".", ".."):
        s = "file"
    stem, ext = os.path.splitext(s)
    if len(s) > 120:
        if ext and len(ext) <= 20:
            s = stem[: 120 - len(ext)] + ext
        else:
            s = s[:120]
    if s.split(".")[0].upper() in RESERVED_NAMES:
        s = "_" + s[:119]
    return s or "file"


def unique_path(directory: str, name: str) -> str:
    stem, ext = os.path.splitext(name)
    candidate = os.path.join(directory, name)
    i = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{stem} ({i}){ext}")
        i += 1
    return candidate


def clean_mime(raw) -> str:
    m = str(raw or "").strip().lower()
    return m if MIME_RE.match(m) else ""


def inline_mime(rec: dict):
    """返回允许在浏览器内联预览的 MIME；其余类型一律作为附件下载，避免同源脚本执行。"""
    name = rec.get("name") or ""
    declared = clean_mime(rec.get("mime"))
    guess = mimetypes.guess_type(name)[0] or ""
    for m in (guess, declared):
        if not m:
            continue
        if m in ("image/svg+xml", "image/svg") or "svg" in m:
            continue
        if m.startswith(("image/", "video/", "audio/")):
            return m
        if m in SAFE_DOC_MIMES:
            return m
    if declared.startswith("text/plain") or guess.startswith("text/plain"):
        return "text/plain"
    return None


def sse_bytes(event: str, data) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


def public_record(rec: dict) -> dict:
    if rec.get("kind") == "text":
        return {k: rec.get(k) for k in ("id", "kind", "text", "from", "fromName", "to", "toName", "time", "size")}
    out = {k: rec.get(k) for k in ("id", "kind", "name", "size", "mime", "from", "fromName", "to", "toName", "time")}
    out["sha256"] = rec.get("sha256") or ""
    out["verified"] = bool(rec.get("verified") and rec.get("sha256"))
    out["preview"] = inline_mime(rec) is not None
    return out


def file_sha256(path: str) -> str:
    """流式读取落盘文件并计算 SHA-256；优先用 C 实现的 hashlib.file_digest。"""
    with open(path, "rb", buffering=4 * 1024 * 1024) as f:
        try:
            return hashlib.file_digest(f, "sha256").hexdigest()
        except AttributeError:
            h = hashlib.sha256()
            while True:
                b = f.read(4 * 1024 * 1024)
                if not b:
                    break
                h.update(b)
            return h.hexdigest()


# --------------------------------------------------------------------------- #
# 服务状态：设备、收件记录、上传会话
# --------------------------------------------------------------------------- #
class State:
    def __init__(self, inbox: str, pin: str, hostname: str):
        self.lock = threading.RLock()
        self.print_lock = threading.Lock()
        self.inbox = os.path.abspath(inbox)
        self.parts_dir = os.path.join(self.inbox, ".parts")
        self.history_path = os.path.join(self.inbox, ".jiufast_history.json")
        self.pin = pin or ""
        self.hostname = hostname
        self.port = 0
        # 网卡地址缓存：页面启动 / 打开二维码时直接读取，毫秒级返回
        self.ips: list = get_lan_ips(include_hostnames=False)
        os.makedirs(self.inbox, exist_ok=True)
        self._clean_parts_dir()
        self.devices: dict = {
            HOST_ID: {
                "id": HOST_ID, "name": f"{hostname} · 收件箱", "kind": "desktop",
                "host": True, "queues": [], "last": time.time(), "remote": "", "is_local": False,
            }
        }
        self.records: list = []
        self.records_by_id: dict = {}
        self.uploads: dict = {}
        self.completed: dict = {}          # uploadId -> 已完成的公开记录（complete 幂等重试）
        self._load_history()

    # ---------------- 基础 ----------------
    def log(self, msg: str):
        with self.print_lock:
            try:
                print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)
            except Exception:
                pass

    def _clean_parts_dir(self):
        try:
            if os.path.isdir(self.parts_dir):
                for entry in os.scandir(self.parts_dir):
                    try:
                        if entry.is_file():
                            os.remove(entry.path)
                    except OSError:
                        pass
            else:
                os.makedirs(self.parts_dir, exist_ok=True)
        except OSError:
            os.makedirs(self.parts_dir, exist_ok=True)

    # ---------------- 历史记录 ----------------
    def _load_history(self):
        if not os.path.isfile(self.history_path):
            return
        root = os.path.realpath(self.inbox)
        try:
            with open(self.history_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        raw = data.get("records") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            return
        for old in raw[-MAX_RECORDS:]:
            if not isinstance(old, dict):
                continue
            rid = old.get("id")
            if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid) or rid in self.records_by_id:
                continue
            kind = old.get("kind")
            base = {
                "id": rid, "kind": kind,
                "from": str(old.get("from") or ""), "fromName": str(old.get("fromName") or "设备"),
                "to": str(old.get("to") or ""), "toName": str(old.get("toName") or "设备"),
                "time": float(old.get("time") or 0), "size": int(old.get("size") or 0),
            }
            if kind == "text":
                text = old.get("text")
                if not isinstance(text, str):
                    continue
                base["text"] = text
                base["size"] = len(text.encode("utf-8"))
            elif kind == "file":
                rel = str(old.get("path") or "")
                if not rel or rel.startswith("/") or "\\" in rel or ":" in rel:
                    continue
                full = os.path.realpath(os.path.join(root, *rel.split("/")))
                if not full.startswith(root + os.sep) or not os.path.isfile(full):
                    continue
                try:
                    real_size = os.path.getsize(full)
                except OSError:
                    continue
                base.update({
                    "name": str(old.get("name") or os.path.basename(full)),
                    "mime": clean_mime(old.get("mime")),
                    "path": os.path.relpath(full, root).replace(os.sep, "/"),
                    "size": real_size,
                })
                old_hash = str(old.get("sha256") or "").lower()
                if SHA256_RE.match(old_hash):
                    base["sha256"] = old_hash
                    base["verified"] = bool(old.get("verified"))
            else:
                continue
            self.records.append(base)
            self.records_by_id[rid] = base

    def _save_history_locked(self):
        try:
            tmp = self.history_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"v": 1, "records": self.records}, f, ensure_ascii=False)
            os.replace(tmp, self.history_path)
        except OSError as e:
            self.log(f"历史记录写入失败：{e}")

    def _trim_locked(self):
        if len(self.records) > MAX_RECORDS:
            removed = self.records[:-MAX_RECORDS]
            self.records = self.records[-MAX_RECORDS:]
            for r in removed:
                self.records_by_id.pop(r.get("id"), None)

    # ---------------- 设备 ----------------
    def device_list_locked(self) -> list:
        out = []
        for did, d in self.devices.items():
            out.append({
                "id": did, "name": d["name"], "kind": d.get("kind", "desktop"),
                "host": bool(d.get("host")), "online": True, "local": bool(d.get("is_local")),
            })
        return out

    def broadcast_devices_locked(self):
        msg = sse_bytes("devices", {"devices": self.device_list_locked()})
        self._fanout_locked(msg, self.devices.keys())

    def _fanout_locked(self, msg: bytes, target_ids):
        for tid in target_ids:
            dev = self.devices.get(tid)
            if not dev:
                continue
            for q in list(dev.get("queues", [])):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass

    def broadcast_devices(self):
        with self.lock:
            self.broadcast_devices_locked()

    def register_device(self, raw_id, raw_name, raw_kind, remote: str, local: bool) -> str:
        kind = raw_kind if raw_kind in ("phone", "tablet", "desktop") else "desktop"
        name = re.sub(r"[\x00-\x1f\x7f]", "", str(raw_name or "")).strip()[:40]
        if not name:
            name = {"phone": "手机", "tablet": "平板", "desktop": "电脑"}.get(kind, "设备")
        with self.lock:
            dev_id = raw_id if isinstance(raw_id, str) and ID_RE.match(raw_id) and raw_id != HOST_ID else uuid.uuid4().hex
            dev = self.devices.get(dev_id)
            if dev is None:
                self.devices[dev_id] = {
                    "id": dev_id, "name": name, "kind": kind, "host": False,
                    "queues": [], "last": time.time(), "remote": remote, "is_local": bool(local),
                }
            else:
                dev["name"] = name
                dev["kind"] = kind
                dev["last"] = time.time()
                dev["remote"] = remote
                dev["is_local"] = bool(local)
            self.broadcast_devices_locked()
            return dev_id

    def from_name_locked(self, from_id: str) -> str:
        dev = self.devices.get(from_id)
        return dev["name"] if dev else "未知设备"

    def require_target_locked(self, to_id: str):
        if to_id == HOST_ID:
            return
        if to_id not in self.devices:
            raise ApiError(404, "目标设备已离线，请重新选择", "TARGET_OFFLINE")

    def delivery_targets_locked(self, to_id: str) -> set:
        targets = set()
        if to_id in self.devices:
            targets.add(to_id)
        if to_id == HOST_ID:
            # 发给“电脑收件箱”的文件，同时实时推送给在电脑本机打开的页面
            for did, d in self.devices.items():
                if d.get("is_local"):
                    targets.add(did)
        return targets

    # ---------------- 收件记录 ----------------
    def finalize_file(self, tmp_path: str, orig_name: str, size: int, mime: str,
                      from_id: str, from_name: str, to_id: str, t0: float,
                      sha256: str = "", verified: bool = False) -> dict:
        now = time.time()
        day = datetime.fromtimestamp(now).strftime("%Y%m%d")
        name = safe_filename(orig_name)
        clean = clean_mime(mime) or (mimetypes.guess_type(name)[0] or "application/octet-stream")
        with self.lock:
            day_dir = os.path.join(self.inbox, day)
            os.makedirs(day_dir, exist_ok=True)
            final = unique_path(day_dir, name)
            os.replace(tmp_path, final)
            rel = os.path.relpath(final, self.inbox).replace(os.sep, "/")
            to_name = self.devices.get(to_id, {}).get("name") or ("收件箱" if to_id == HOST_ID else "设备")
            rec = {
                "id": uuid.uuid4().hex, "kind": "file",
                "name": os.path.basename(final), "size": int(size), "mime": clean,
                "from": from_id, "fromName": from_name, "to": to_id, "toName": to_name,
                "time": now, "path": rel,
                "sha256": sha256 or "", "verified": bool(verified and sha256),
            }
            self.records.append(rec)
            self.records_by_id[rec["id"]] = rec
            self._trim_locked()
            self._save_history_locked()
            targets = self.delivery_targets_locked(to_id)
            self._fanout_locked(sse_bytes("file", public_record(rec)), targets)
        dt = max(now - t0, 1e-6)
        mark = " · SHA-256 无损校验通过" if rec.get("verified") else ""
        self.log(f"收到「{rec['name']}」{human_size(size)}  {from_name} → {to_name}{mark}  "
                 f"用时 {dt:.2f}s  均速 {human_size(size / dt)}/s")
        return rec

    def add_text(self, text: str, from_id: str, to_id: str) -> dict:
        with self.lock:
            self.require_target_locked(to_id)
            rec = {
                "id": uuid.uuid4().hex, "kind": "text", "text": text,
                "size": len(text.encode("utf-8")),
                "from": from_id, "fromName": self.from_name_locked(from_id),
                "to": to_id, "toName": self.devices.get(to_id, {}).get("name") or ("收件箱" if to_id == HOST_ID else "设备"),
                "time": time.time(),
            }
            self.records.append(rec)
            self.records_by_id[rec["id"]] = rec
            self._trim_locked()
            self._save_history_locked()
            targets = self.delivery_targets_locked(to_id)
            self._fanout_locked(sse_bytes("text", public_record(rec)), targets)
        return rec

    def inbox_for(self, dev_id: str, include_host: bool) -> list:
        with self.lock:
            items = [
                public_record(r) for r in self.records
                if r.get("to") == dev_id or (include_host and r.get("to") == HOST_ID)
            ]
        return items[-600:]

    def info(self) -> dict:
        with self.lock:
            ips = list(self.ips)
        return {
            "name": "JiuFast", "displayName": "啾快传", "version": VERSION, "hostname": self.hostname,
            "port": self.port, "ips": ips, "hostId": HOST_ID,
            "pinRequired": bool(self.pin), "inbox": self.inbox, "separator": os.sep,
        }


# --------------------------------------------------------------------------- #
# HTTP 处理
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"JiuFast/{VERSION}"
    sys_version = ""
    timeout = 120                     # 单次 socket 读操作的空闲超时（秒）
    rbufsize = -1
    wbufsize = 0

    # 抑制默认的逐请求访问日志（关键事件由 State.log 输出）
    def log_message(self, fmt, *args):
        pass

    def log_request(self, code="-", size="-"):
        pass

    # ---------------- 响应工具 ----------------
    def _send_json(self, obj, status: int = 200):
        if self._responded:
            return
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._responded = True
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str, status: int = 200):
        if self._responded:
            return
        self._responded = True
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_empty(self, status: int = 204):
        self._responded = True
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    @property
    def state(self) -> State:
        return self.server.state

    def _is_local(self) -> bool:
        addr = self.client_address[0] if self.client_address else ""
        return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _check_pin(self, qs):
        expected = self.state.pin
        if not expected:
            return
        supplied = self.headers.get("X-Pin")
        if supplied is None:
            supplied = (qs.get("pin") or [""])[0]
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            raise ApiError(401, "需要访问口令", "PIN_REQUIRED")

    def _content_length(self, required: bool = True):
        raw = self.headers.get("Content-Length")
        if raw is None:
            if required:
                raise ApiError(411, "缺少 Content-Length", "LENGTH_REQUIRED")
            return None
        try:
            n = int(raw)
        except (TypeError, ValueError):
            raise ApiError(400, "Content-Length 非法", "BAD_LENGTH")
        if n < 0:
            raise ApiError(400, "Content-Length 非法", "BAD_LENGTH")
        return n

    def _read_json(self, limit: int = 128 * 1024) -> dict:
        n = self._content_length(required=False)
        if n is None:
            n = 0
        if n > limit:
            raise ApiError(413, "请求体过大", "BODY_TOO_LARGE")
        data = b""
        if n:
            data = self.rfile.read(n)
            self._body_read = getattr(self, "_body_read", 0) + len(data)
            if len(data) != n:
                raise ApiError(400, "请求体不完整", "BODY_INCOMPLETE")
        if not data:
            return {}
        try:
            obj = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "JSON 格式错误", "BAD_JSON")
        if not isinstance(obj, dict):
            raise ApiError(400, "JSON 必须是对象", "BAD_JSON")
        return obj

    @staticmethod
    def _qs_one(qs, key, default=""):
        vals = qs.get(key)
        if not vals:
            return default
        return vals[0]

    def _qs_int(self, qs, key, required: bool = True):
        raw = self._qs_one(qs, key, "")
        if raw == "":
            if required:
                raise ApiError(400, f"缺少参数 {key}")
            return None
        try:
            n = int(raw)
        except ValueError:
            raise ApiError(400, f"参数 {key} 必须是整数")
        if n < 0:
            raise ApiError(400, f"参数 {key} 不能为负数")
        return n

    def _remove_quiet(self, path: str):
        try:
            os.remove(path)
        except OSError:
            pass

    def _drain_request_body(self):
        """错误响应前把尚未读取的小请求体排空，避免客户端在发送中途被重置而看不到错误原因。"""
        try:
            cl = int(self.headers.get("Content-Length") or "")
        except (TypeError, ValueError):
            return
        if cl <= 0:
            return
        remaining = cl - getattr(self, "_body_read", 0)
        if remaining <= 0 or remaining > DRAIN_LIMIT:
            return
        try:
            while remaining > 0:
                chunk = self.rfile.read(min(IO_BUF, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    # ---------------- 路由入口 ----------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def _dispatch(self, method: str):
        self._responded = False
        self._body_read = 0
        try:
            if method in ("GET", "HEAD"):
                self._do_get()
            elif method == "POST":
                self._do_post()
            elif method == "PUT":
                self._do_put()
            else:
                raise ApiError(405, "不支持的请求方法", "METHOD_NOT_ALLOWED")
        except ApiError as e:
            if not self._responded:
                try:
                    self._drain_request_body()
                    self._send_json({"ok": False, "error": e.code, "message": e.message}, e.status)
                except OSError:
                    pass
        except CONN_ERRORS:
            pass
        except Exception as e:  # noqa: BLE001
            self.state.log(f"内部错误 {method} {self.path.split('?')[0]}: {e!r}")
            try:
                traceback.print_exc()
            except Exception:
                pass
            if not self._responded:
                try:
                    self._send_json({"ok": False, "error": "INTERNAL", "message": "服务器内部错误"}, 500)
                except OSError:
                    pass

    # ---------------- GET ----------------
    def _do_get(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        if path in ("/", "/index.html"):
            return self._serve_index()
        if path == "/favicon.ico":
            return self._serve_asset("favicon.ico", "image/x-icon")
        if path == "/icon.png":
            return self._serve_asset("icon.png", "image/png")
        if path == "/contact-author.jpg":
            return self._serve_asset("contact-author.jpg", "image/jpeg")
        if path == "/api/info":
            if self._qs_one(qs, "refresh", "0") in ("1", "true"):
                # 仅在用户手动点“刷新地址”时同步重扫一次；普通打开弹窗走缓存
                try:
                    fresh = get_lan_ips(include_hostnames=True)
                    with self.state.lock:
                        self.state.ips = fresh
                except Exception:
                    pass
            return self._send_json({"ok": True, **self.state.info()})

        if path.startswith("/api/"):
            self._check_pin(qs)
            if path == "/api/devices":
                with self.state.lock:
                    return self._send_json({"ok": True, "devices": self.state.device_list_locked()})
            if path == "/api/events":
                return self._events(qs)
            if path == "/api/inbox":
                dev_id = self._qs_one(qs, "id", "")
                if not ID_RE.match(dev_id):
                    return self._send_json({"ok": True, "items": []})
                include_host = False
                if self._is_local():
                    with self.state.lock:
                        dev = self.state.devices.get(dev_id)
                        include_host = bool(dev and dev.get("is_local"))
                items = self.state.inbox_for(dev_id, include_host)
                return self._send_json({"ok": True, "items": items, "includeHost": include_host})
            if path.startswith("/api/download/"):
                return self._download(path[len("/api/download/"):], qs)

        raise ApiError(404, "未找到该资源", "NOT_FOUND")

    def _serve_index(self):
        index = os.path.join(web_dir(), "index.html")
        try:
            with open(index, "rb") as f:
                body = f.read()
        except OSError:
            raise ApiError(500, "页面文件缺失：web/index.html", "UI_MISSING")
        self._responded = True
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_asset(self, filename: str, content_type: str):
        """提供随程序打包的静态品牌资源（favicon.ico / icon.png）。"""
        target = os.path.join(web_dir(), filename)
        try:
            with open(target, "rb") as f:
                body = f.read()
        except OSError:
            if filename == "favicon.ico":
                return self._send_empty(204)
            raise ApiError(404, "图标资源不存在", "NOT_FOUND")
        self._responded = True
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _events(self, qs):
        raw_id = self._qs_one(qs, "id", "")
        if not ID_RE.match(raw_id) or raw_id == HOST_ID:
            raise ApiError(400, "设备标识非法", "BAD_DEVICE")
        state = self.state
        local = self._is_local()
        remote = self.client_address[0] if self.client_address else ""
        dev_id = raw_id
        with state.lock:
            dev = state.devices.get(dev_id)
            if dev is None:
                # 服务器重启或断线重连后，EventSource 自动重连时自动恢复设备
                kind = self._qs_one(qs, "kind", "desktop")
                dev_id = state.register_device(raw_id, self._qs_one(qs, "name", ""), kind, remote, local)
                dev = state.devices[dev_id]
            else:
                dev["last"] = time.time()
                if dev.get("is_local") != local:
                    dev["is_local"] = local
                    state.broadcast_devices_locked()
            q: queue.Queue = queue.Queue(maxsize=4000)
            dev.setdefault("queues", []).append(q)
            first = sse_bytes("devices", {"devices": state.device_list_locked()})
            state.broadcast_devices_locked()

        self._responded = True
        self.close_connection = True
        try:
            self.connection.settimeout(30)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(first)
            self.wfile.flush()
            while not self.server.stopping.is_set():
                try:
                    msg = q.get(timeout=5.0)
                except queue.Empty:
                    msg = b": ping\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (OSError, ValueError):
            pass
        finally:
            removed = False
            with state.lock:
                d = state.devices.get(dev_id)
                if d is not None and q in d.get("queues", []):
                    d["queues"].remove(q)
                    if not d.get("queues") and not d.get("host"):
                        state.devices.pop(dev_id, None)
                        removed = True
                # 设备可能已重新注册为新的 dev_id（极少见），按队列兜底清理
                if not removed:
                    for did, dd in list(state.devices.items()):
                        if dd.get("host"):
                            continue
                        for qq in list(dd.get("queues", [])):
                            if qq is q:
                                dd["queues"].remove(qq)
                                if not dd["queues"]:
                                    state.devices.pop(did, None)
                                    removed = True
            if removed:
                state.broadcast_devices()

    def _download(self, file_id: str, qs):
        file_id = file_id.strip("/")
        with self.state.lock:
            rec = self.state.records_by_id.get(file_id)
            rec = dict(rec) if rec and rec.get("kind") == "file" else None
        if not rec:
            raise ApiError(404, "文件记录不存在（可能是服务重启前的旧链接）", "FILE_NOT_FOUND")
        root = os.path.realpath(self.state.inbox)
        full = os.path.realpath(os.path.join(root, *str(rec.get("path", "")).split("/")))
        if not full.startswith(root + os.sep):
            raise ApiError(404, "文件记录异常", "FILE_NOT_FOUND")
        try:
            f = open(full, "rb")
        except OSError:
            raise ApiError(404, "文件已被移动或删除", "FILE_GONE")

        inline = self._qs_one(qs, "inline", "0") in ("1", "true")
        inline_type = inline_mime(rec) if inline else None
        if inline_type:
            content_type = inline_type + ("; charset=utf-8" if inline_type == "text/plain" else "")
            disposition = "inline"
        else:
            content_type = clean_mime(rec.get("mime")) or mimetypes.guess_type(rec.get("name", ""))[0] or "application/octet-stream"
            disposition = "attachment"

        name = rec.get("name") or "file"
        ascii_name = re.sub(r"[^A-Za-z0-9._\- ]", "_", name).strip() or "file"
        quoted = urllib.parse.quote(name, safe="")
        disp_header = f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"

        try:
            size = os.fstat(f.fileno()).st_size
            start, end, status = 0, size - 1, 200
            range_header = self.headers.get("Range")
            if range_header and size > 0:
                m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
                valid = bool(m) and (m.group(1) != "" or m.group(2) != "")
                if valid:
                    a, b = m.group(1), m.group(2)
                    if a == "":
                        suffix = int(b)
                        if suffix == 0:
                            valid = False
                        else:
                            start = max(0, size - suffix)
                            end = size - 1
                    else:
                        start = int(a)
                        end = int(b) if b != "" else size - 1
                    if valid and (start >= size or start > end):
                        valid = False
                if not valid:
                    f.close()
                    self._responded = True
                    self.close_connection = True
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return
                end = min(end, size - 1)
                status = 206
            length = 0 if size == 0 else (end - start + 1)

            self._responded = True
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Disposition", disp_header)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if rec.get("sha256"):
                self.send_header("X-Content-SHA256", str(rec["sha256"]))
            self.send_header("X-Transfer-Encoding", "identity")
            if inline_type:
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; img-src 'self' data:; media-src 'self'; style-src 'unsafe-inline'; sandbox")
            self.send_header("Connection", "close")
            self.end_headers()

            if self.command == "HEAD" or length == 0:
                return
            self.wfile.flush()
            if IS_WINDOWS:
                # Windows 没有 os.sendfile；标准库 socket.sendfile 会退化为 64 KB 小块同步发送，
                # 这里用 4 MB 块 + sendall 跑满本地链路（回环实测可提升数倍）。
                f.seek(start)
                remaining = length
                buf = bytearray(SEND_BLOCK)
                mv = memoryview(buf)
                while remaining > 0:
                    want = SEND_BLOCK if remaining > SEND_BLOCK else remaining
                    nread = f.readinto(mv[:want])
                    if not nread:
                        break
                    self.connection.sendall(mv[:nread])
                    remaining -= nread
            else:
                # Linux / macOS 使用 os.sendfile 零拷贝
                sent = 0
                while sent < length:
                    part = min(length - sent, SEND_CHUNK)
                    n = self.connection.sendfile(f, start + sent, part)
                    if not n:
                        break
                    sent += n
        except (OSError, ValueError):
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass

    # ---------------- POST ----------------
    def _do_post(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if not path.startswith("/api/"):
            raise ApiError(404, "未找到该资源", "NOT_FOUND")
        self._check_pin(qs)
        if path == "/api/hello":
            return self._hello()
        if path == "/api/text":
            return self._handle_text()
        if path == "/api/upload/init":
            return self._upload_init()
        if path == "/api/upload/complete":
            return self._upload_complete()
        if path == "/api/upload/abort":
            return self._upload_abort()
        if path == "/api/reveal":
            return self._reveal()
        raise ApiError(404, "接口不存在", "NOT_FOUND")

    def _hello(self):
        body = self._read_json()
        remote = self.client_address[0] if self.client_address else ""
        local = self._is_local()
        dev_id = self.state.register_device(body.get("id"), body.get("name"), body.get("kind"), remote, local)
        with self.state.lock:
            devices = self.state.device_list_locked()
        self._send_json({
            "ok": True, "id": dev_id, "local": local, "hostId": HOST_ID,
            "devices": devices, "inbox": self.state.inbox if local else None,
            "version": VERSION,
        })

    def _handle_text(self):
        body = self._read_json()
        to_id = str(body.get("to") or "")
        from_id = str(body.get("from") or "")
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ApiError(400, "消息内容为空", "EMPTY_TEXT")
        if len(text) > 20000:
            raise ApiError(413, "文字消息最多 20000 个字符", "TEXT_TOO_LONG")
        if not to_id:
            raise ApiError(400, "请先选择接收设备", "NO_TARGET")
        rec = self.state.add_text(text, from_id, to_id)
        self._send_json({"ok": True, "item": public_record(rec)})

    def _upload_init(self):
        body = self._read_json()
        state = self.state
        to_id = str(body.get("to") or "")
        from_id = str(body.get("from") or "")
        name = str(body.get("name") or "file")
        mime = clean_mime(body.get("mime"))
        size = body.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ApiError(400, "文件大小非法", "BAD_SIZE")
        if size > MAX_FILE_SIZE:
            raise ApiError(413, "文件超过 4 TiB 上限", "TOO_LARGE")
        if not to_id:
            raise ApiError(400, "请先选择接收设备", "NO_TARGET")
        with state.lock:
            state.require_target_locked(to_id)
            from_name = state.from_name_locked(from_id)
            uid = uuid.uuid4().hex
            total = max(1, (size + CHUNK_SIZE - 1) // CHUNK_SIZE)
            path = os.path.join(state.parts_dir, uid + ".part")
            try:
                # 预分配最终大小；各分片上传时各自打开句柄按偏移写入，不共享文件指针
                with open(path, "wb") as f:
                    f.truncate(size)
            except OSError as e:
                self._remove_quiet(path)
                raise ApiError(507, f"创建临时文件失败：{e.strerror or e}", "WRITE_FAILED")
            state.uploads[uid] = {
                "id": uid, "path": path, "size": size, "chunk": CHUNK_SIZE, "total": total,
                "recv": bytearray(total), "done": False, "lock": threading.Lock(), "part_verified": set(),
                "name": name, "mime": mime, "from": from_id, "fromName": from_name, "to": to_id,
                "created": time.time(), "last": time.time(),
            }
            active = len(state.uploads)
        self._send_json({"ok": True, "uploadId": uid, "chunkSize": CHUNK_SIZE, "total": total, "active": active})

    def _upload_complete(self):
        body = self._read_json()
        uid = str(body.get("uploadId") or "")
        state = self.state
        cached = None
        with state.lock:
            u = state.uploads.get(uid)
            if u is None:
                cached = state.completed.get(uid)
                if cached is None:
                    raise ApiError(404, "上传会话不存在或已结束", "UPLOAD_NOT_FOUND")
            if u is not None:
                with u["lock"]:
                    if u["done"]:
                        raise ApiError(409, "上传会话已结束", "UPLOAD_DONE")
                    received = u["recv"].count(1)
                    if received != u["total"]:
                        raise ApiError(409, f"还有 {u['total'] - received} 个分片未到达", "UPLOAD_INCOMPLETE")
                    u["done"] = True
                state.uploads.pop(uid, None)
                try:
                    # 逐片校验完成后，再计算整文件 SHA-256 作为文件指纹
                    try:
                        digest = file_sha256(u["path"])
                    except OSError as e:
                        self._remove_quiet(u["path"])
                        raise ApiError(507, f"读取上传文件失败：{e.strerror or e}", "WRITE_FAILED")
                    all_verified = len(u.get("part_verified", ())) == u["total"]
                    rec = state.finalize_file(
                        tmp_path=u["path"], orig_name=u["name"], size=u["size"], mime=u["mime"],
                        from_id=u["from"], from_name=u["fromName"], to_id=u["to"], t0=u["created"],
                        sha256=digest, verified=all_verified,
                    )
                except OSError as e:
                    self._remove_quiet(u["path"])
                    raise ApiError(507, f"保存文件失败：{e.strerror or e}", "WRITE_FAILED")
                cached = public_record(rec)
                state.completed[uid] = cached
                while len(state.completed) > 500:
                    state.completed.pop(next(iter(state.completed)))
        self._send_json({"ok": True, "file": cached})

    def _reveal(self):
        """仅允许运行服务的本机浏览器请求：在系统文件管理器中定位刚收到的文件。"""
        if not self._is_local():
            raise ApiError(403, "只有运行服务的这台电脑可以打开文件夹", "LOCAL_ONLY")
        body = self._read_json()
        fid = str(body.get("id") or "")
        with self.state.lock:
            rec = self.state.records_by_id.get(fid)
            rec = dict(rec) if rec and rec.get("kind") == "file" else None
        if not rec:
            raise ApiError(404, "文件记录不存在", "FILE_NOT_FOUND")
        root = os.path.realpath(self.state.inbox)
        full = os.path.realpath(os.path.join(root, *str(rec.get("path", "")).split("/")))
        if not full.startswith(root + os.sep) or not os.path.isfile(full):
            raise ApiError(404, "文件已被移动或删除", "FILE_GONE")
        try:
            if IS_WINDOWS:
                subprocess.Popen(f'explorer.exe /select,"{full}"')
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", full], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(full)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            raise ApiError(500, f"打开文件管理器失败：{e}", "REVEAL_FAILED")
        self._send_json({"ok": True})

    def _upload_abort(self):
        body = self._read_json()
        uid = str(body.get("uploadId") or "")
        u = None
        with self.state.lock:
            u = self.state.uploads.pop(uid, None)
        if u is not None:
            closed_here = False
            with u["lock"]:
                if not u["done"]:
                    u["done"] = True
                    closed_here = True
            if closed_here:
                self._remove_quiet(u["path"])
        self._send_json({"ok": True})

    # ---------------- PUT ----------------
    def _do_put(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if not path.startswith("/api/"):
            raise ApiError(404, "未找到该资源", "NOT_FOUND")
        self._check_pin(qs)
        if path == "/api/upload/part":
            return self._upload_part(qs)
        if path == "/api/upload/direct":
            return self._upload_direct(qs)
        raise ApiError(404, "接口不存在", "NOT_FOUND")

    def _pump_to_path(self, path: str, length: int, offset: int, hasher=None):
        """从请求体精确读取 length 字节并写入文件的指定偏移。

        每个请求使用独立的文件句柄：POSIX 与 Windows 行为一致，并发写不同分片互不干扰，
        也不需要落盘后再合并（分片直接写入最终位置）。
        """
        remaining = length
        buf = bytearray(IO_BUF)
        mv = memoryview(buf)
        with open(path, "r+b", buffering=IO_BUF) as f:
            f.seek(offset)
            while remaining > 0:
                want = IO_BUF if remaining > IO_BUF else remaining
                n = self.rfile.readinto(mv[:want])
                if not n:
                    raise ConnectionError("client closed connection during upload")
                self._body_read += n
                f.write(mv[:n])
                if hasher is not None:
                    hasher.update(mv[:n])
                remaining -= n

    def _pump_to_file(self, f, length: int, hasher=None):
        remaining = length
        buf = bytearray(IO_BUF)
        mv = memoryview(buf)
        while remaining > 0:
            want = IO_BUF if remaining > IO_BUF else remaining
            n = self.rfile.readinto(mv[:want])
            if not n:
                raise ConnectionError("client closed connection during upload")
            self._body_read += n
            f.write(mv[:n])
            if hasher is not None:
                hasher.update(mv[:n])
            remaining -= n

    def _upload_part(self, qs):
        state = self.state
        uid = self._qs_one(qs, "uploadId", "")
        index = self._qs_int(qs, "index")
        cl = self._content_length(required=True)
        expected_hash = (self.headers.get("X-Part-SHA256") or "").strip().lower()
        if expected_hash and not SHA256_RE.match(expected_hash):
            raise ApiError(400, "分片校验值格式错误", "BAD_HASH")
        with state.lock:
            u = state.uploads.get(uid)
            if u is None:
                raise ApiError(404, "上传会话不存在或已过期", "UPLOAD_NOT_FOUND")
            chunk, total, size = u["chunk"], u["total"], u["size"]
            if index >= total:
                raise ApiError(400, "分片序号越界", "BAD_INDEX")
            if index < total - 1:
                expected = chunk
            else:
                expected = size - (total - 1) * chunk
            if cl != expected:
                raise ApiError(400, f"分片大小不符：期望 {expected}，收到 {cl}", "BAD_PART_SIZE")
            try:
                with u["lock"]:
                    if u["done"]:
                        raise ApiError(409, "上传会话已结束", "UPLOAD_DONE")
                    hasher = hashlib.sha256() if expected_hash else None
                    self._pump_to_path(u["path"], cl, index * chunk, hasher=hasher)
                    if expected_hash and hasher.hexdigest() != expected_hash:
                        # 分片内容与发送端指纹不一致：撤销该片完成标记，让客户端自动重传
                        u["recv"][index] = 0
                        u["part_verified"].discard(index)
                        raise ApiError(422, "分片 SHA-256 校验不一致，正在自动重传该分片", "PART_HASH_MISMATCH")
                    if expected_hash:
                        u["part_verified"].add(index)
                    else:
                        u["part_verified"].discard(index)
                    u["recv"][index] = 1
                    u["last"] = time.time()
            except ApiError:
                raise
            except OSError as e:
                if isinstance(e, CONN_ERRORS):
                    raise
                raise ApiError(507, f"写入磁盘失败：{e.strerror or e}", "WRITE_FAILED")
        self._send_json({"ok": True, "index": index})

    def _upload_direct(self, qs):
        state = self.state
        size = self._qs_int(qs, "size")
        to_id = self._qs_one(qs, "to", "")
        from_id = self._qs_one(qs, "from", "")
        name = self._qs_one(qs, "name", "file")
        mime = self._qs_one(qs, "mime", "")
        expected_hash = (self.headers.get("X-File-SHA256") or "").strip().lower()
        if expected_hash and not SHA256_RE.match(expected_hash):
            raise ApiError(400, "文件校验值格式错误", "BAD_HASH")
        if not to_id:
            raise ApiError(400, "请先选择接收设备", "NO_TARGET")
        if size > MAX_FILE_SIZE:
            raise ApiError(413, "文件超过 4 TiB 上限", "TOO_LARGE")
        cl = self._content_length(required=True)
        if cl != size:
            raise ApiError(400, "Content-Length 与声明的文件大小不一致", "SIZE_MISMATCH")
        with state.lock:
            state.require_target_locked(to_id)
            from_name = state.from_name_locked(from_id)
        tmp = os.path.join(state.parts_dir, "d_" + uuid.uuid4().hex + ".part")
        t0 = time.time()
        hasher = hashlib.sha256()
        try:
            with open(tmp, "wb", buffering=IO_BUF) as f:
                self._pump_to_file(f, size, hasher=hasher)
        except OSError as e:
            self._remove_quiet(tmp)
            if isinstance(e, CONN_ERRORS):
                raise
            raise ApiError(507, f"写入磁盘失败：{e.strerror or e}", "WRITE_FAILED")
        digest = hasher.hexdigest()
        if expected_hash and digest != expected_hash:
            self._remove_quiet(tmp)
            raise ApiError(422, "文件 SHA-256 校验不一致：收到的数据与源文件不符，请重试", "HASH_MISMATCH")
        try:
            rec = state.finalize_file(tmp_path=tmp, orig_name=name, size=size, mime=mime,
                                      from_id=from_id, from_name=from_name, to_id=to_id, t0=t0,
                                      sha256=digest, verified=bool(expected_hash))
        except OSError as e:
            self._remove_quiet(tmp)
            raise ApiError(507, f"保存文件失败：{e.strerror or e}", "WRITE_FAILED")
        self._send_json({"ok": True, "file": public_record(rec)})


class JiuFastServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128
    allow_reuse_address = not IS_WINDOWS   # Windows 上关闭地址复用，确保端口占用能被发现


# --------------------------------------------------------------------------- #
# 后台清理线程
# --------------------------------------------------------------------------- #
def _janitor(server: JiuFastServer):
    state = server.state
    while not server.stopping.wait(20.0):
        now = time.time()
        stale = []
        with state.lock:
            for uid, u in list(state.uploads.items()):
                if now - u.get("last", 0) > UPLOAD_STALE_SECONDS:
                    state.uploads.pop(uid, None)
                    stale.append(u)
        for u in stale:
            closed_here = False
            with u["lock"]:
                if not u["done"]:
                    u["done"] = True
                    closed_here = True
            if closed_here:
                try:
                    os.remove(u["path"])
                except OSError:
                    pass
                state.log(f"已清理超时未完成的上传会话 {u['id'][:8]}…")


def _ip_refresher(server: JiuFastServer):
    """后台每 8 秒刷新一次本机局域网 IP 缓存（含可能较慢的主机名解析），不阻塞任何请求。"""
    state = server.state
    while not server.stopping.is_set():
        try:
            fresh = get_lan_ips(include_hostnames=True)
            with state.lock:
                state.ips = fresh
        except Exception:
            pass
        if server.stopping.wait(8.0):
            break


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="JiuFast", description="啾快传 · 局域网不限速快传（手机 / 电脑浏览器直接使用）",
    )
    p.add_argument("--port", type=int, default=8654, help="监听端口（默认 8654）")
    p.add_argument("--dir", dest="inbox", default=None, help="收到文件的保存目录（默认：程序目录下 received）")
    p.add_argument("--pin", nargs="?", const="", default=None, metavar="PIN",
                   help="访问口令；只写 --pin 不写值则随机生成 6 位数字")
    p.add_argument("--open", action="store_true", help="启动后自动用默认浏览器打开本机页面")
    p.add_argument("--no-open", action="store_true", help="不自动打开浏览器（打包后的 exe 默认会自动打开）")
    p.add_argument("--version", action="version", version=f"JiuFast {VERSION}")
    return p.parse_args(argv)


def _probe_existing(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/info", timeout=1.2) as r:
            data = json.loads(r.read(65536).decode("utf-8"))
            return isinstance(data, dict) and data.get("name") == "JiuFast"
    except Exception:
        return False


def _setup_stdio():
    """统一使用 UTF-8 输出：Windows 控制台切到 65001，管道/重定向时也输出 UTF-8。"""
    if IS_WINDOWS:
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            ctypes.windll.kernel32.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass


def main(argv=None) -> int:
    _setup_stdio()
    args = parse_args(argv)
    auto_open = bool(args.open or (getattr(sys, "frozen", False) and not args.no_open))
    if not (0 <= args.port <= 65535):
        print("端口必须在 0-65535 之间。", file=sys.stderr)
        return 2

    inbox = os.path.abspath(os.path.expanduser(args.inbox or os.path.join(app_dir(), "received")))
    pin = ""
    pin_generated = False
    if args.pin is not None:
        pin = args.pin or f"{secrets.randbelow(1000000):06d}"
        pin_generated = args.pin == ""
    hostname = (socket.gethostname() or "电脑").strip() or "电脑"

    try:
        state = State(inbox=inbox, pin=pin, hostname=hostname)
    except OSError as e:
        print(f"无法使用保存目录 {inbox}：{e}", file=sys.stderr)
        return 2

    try:
        server = JiuFastServer(("0.0.0.0", args.port), Handler)
    except OSError as e:
        code = getattr(e, "winerror", None) or e.errno
        if args.port and _probe_existing(args.port):
            url = f"http://127.0.0.1:{args.port}/"
            print(f"啾快传已经在运行：{url}")
            if auto_open:
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
            return 0
        print(f"无法监听端口 {args.port}（{e}）。可能被其它程序占用，或端口被系统保留。", file=sys.stderr)
        print(f"请换一个端口重试，例如：python jiufast.py --port {args.port + 1}", file=sys.stderr)
        _ = code
        return 2

    server.state = state
    server.stopping = threading.Event()
    state.port = server.server_address[1]
    port = state.port
    local_url = f"http://127.0.0.1:{port}/"
    ips = state.info()["ips"]

    bar = "=" * 60
    print(bar)
    print(f"  JiuFast 啾快传 v{VERSION}  ·  局域网不限速快传")
    print(bar)
    print(f"  本机页面 : {local_url}")
    lan_ips = [ip for ip in ips if ip != "127.0.0.1"]
    if lan_ips:
        for ip in lan_ips:
            print(f"  手机访问 : http://{ip}:{port}/    （与电脑连接同一个 Wi-Fi / 局域网）")
    else:
        print("  手机访问 : 未检测到局域网 IP，请确认电脑已连接 Wi-Fi 或插好网线")
    print(f"  保存目录 : {inbox}")
    if pin:
        print(f"  访问口令 : {pin}" + ("    （随机生成，每次启动会变化）" if pin_generated else ""))
    else:
        print("  访问口令 : 未设置（同一局域网内打开链接即可使用）")
    print("  状态     : 运行中。保持此窗口开启；按 Ctrl+C 停止服务")
    print(bar)
    state.log("打开电脑页面后，用手机扫描页面右上角的二维码即可开始互传")

    janitor = threading.Thread(target=_janitor, args=(server,), daemon=True, name="jiufast-janitor")
    janitor.start()
    ip_thread = threading.Thread(target=_ip_refresher, args=(server,), daemon=True, name="jiufast-ips")
    ip_thread.start()
    if auto_open:
        threading.Timer(0.8, lambda: _open_browser(local_url)).start()
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\n正在停止啾快传 …")
    finally:
        server.stopping.set()
        try:
            server.server_close()
        except Exception:
            pass
    print("已停止。")
    return 0


def _open_browser(url: str):
    try:
        webbrowser.open(url)
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())

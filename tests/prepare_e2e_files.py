# -*- coding: utf-8 -*-
"""为浏览器端到端测试生成真实的图片 / 文本 / 大文件样本（含中文与空格文件名），并输出 sha256 清单。"""
import hashlib
import json
import os
import shutil

from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(os.path.dirname(ROOT), "data", "tmp", "e2e_files")


def make_gradient_image(path, w, h, title):
    img = Image.new("RGB", (w, h))
    px = img.load()
    for y in range(h):
        for x in range(w):
            t = x / max(1, w - 1)
            u = y / max(1, h - 1)
            r = int(40 + 110 * t + 30 * (1 - u))
            g = int(90 + 40 * (1 - t) + 30 * u)
            b = int(235 - 25 * u)
            px[x, y] = (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))
    d = ImageDraw.Draw(img, "RGBA")
    d.ellipse((w * 0.6, -h * 0.25, w * 1.15, h * 0.5), fill=(255, 255, 255, 38))
    d.ellipse((-w * 0.15, h * 0.55, w * 0.35, h * 1.1), fill=(255, 255, 255, 26))
    for i in range(5):
        x0 = w * 0.08 + i * w * 0.075
        y0 = h - h * (0.12 + 0.09 * (i % 3))
        d.rounded_rectangle((x0, y0, x0 + w * 0.045, h - h * 0.07), radius=12, fill=(255, 255, 255, 205 - i * 26))
    d.text((w * 0.08, h * 0.12), title, fill=(255, 255, 255, 255))
    d.text((w * 0.08, h * 0.12 + 24), "JiuFast E2E sample image", fill=(235, 240, 255, 235))
    img.save(path, "PNG", optimize=True)


def make_mp4(path):
    """生成一段真实的 H.264/MP4 短视频（2 秒，320×180），用于图片/视频多选与无损校验测试。"""
    import cv2
    import numpy as np
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 24, (320, 180))
    if not writer.isOpened():
        raise RuntimeError("OpenCV 无法创建 MP4 测试视频")
    for i in range(48):
        frame = np.zeros((180, 320, 3), dtype=np.uint8)
        frame[:, :, 0] = 40 + i * 3
        frame[:, :, 1] = 80 + (i * 2) % 150
        frame[:, :, 2] = 220 - i * 2
        cv2.circle(frame, (40 + i * 5, 90), 26, (255, 255, 255), -1)
        cv2.putText(frame, "JiuFast %02d" % i, (150, 100), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
        writer.write(frame)
    writer.release()


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    os.makedirs(OUT, exist_ok=True)
    specs = []

    def add(key, name, data=None, writer=None, mime="application/octet-stream"):
        path = os.path.join(OUT, name)
        if writer is not None:
            writer(path)
        else:
            with open(path, "wb") as f:
                f.write(data)
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        specs.append({"key": key, "name": name, "path": os.path.abspath(path), "size": os.path.getsize(path),
                      "sha256": h.hexdigest(), "mime": mime})

    add("photo", "手机照片 样片.png", writer=lambda p: make_gradient_image(p, 960, 600, "JiuFast"), mime="image/png")
    add("photo2", "手机照片 第二张.png", writer=lambda p: make_gradient_image(p, 640, 480, "Photo 2"), mime="image/png")
    add("videoClip", "手机视频 短片.mp4", writer=make_mp4, mime="video/mp4")
    add("phoneTxt", "手机小文件.txt",
        data="来自 iPhone 的小文件\n第二行：你好，电脑！\nemoji: 📱 → 💻 ⚡\nURL: http://192.168.1.5:8654/\n".encode("utf-8"),
        mime="text/plain")
    add("phoneBig", "手机视频_160MB.bin", data=os.urandom(160 * 1024 * 1024 + 777))
    add("desktopDoc", "电脑文档_报告.txt",
        data=("JiuFast 啾快传 · 端到端测试文档\n"
              "====================================\n"
              "这是一份从电脑发往 iPhone 的文本文件。\n"
              "第一段：不限速、不限大小、不限数量。\n"
              "第二段：支持中文、emoji 和换行。\n"
              "链接：http://example.com/path?a=1&b=2\n"
              "结束。\n").encode("utf-8"), mime="text/plain")
    add("desktopBig", "电脑大文件_30MB.mp4", data=os.urandom(30 * 1024 * 1024 + 5), mime="video/mp4")
    add("phoneToDesktop", "手机发电脑.png", writer=lambda p: make_gradient_image(p, 480, 320, "Phone to PC"), mime="image/png")
    with open(os.path.join(OUT, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(specs, f, ensure_ascii=False, indent=1)
    for s in specs:
        print(f"{s['key']:16s} {s['name']:28s} {s['size']:>12,d} bytes  {s['sha256'][:16]}…")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""用 OpenCV 解码 QR 单元测试矩阵：验证版本 1–10、纠错与掩码选择的真实可扫性。"""
import json
import os
import sys

import cv2
import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CASE_FILE = os.path.join(os.path.dirname(ROOT), "data", "tmp", "qr_cases.json")


def render_matrix(rows, module_px=8, quiet=4):
    n = len(rows)
    total = (n + quiet * 2) * module_px
    img = np.full((total, total), 255, dtype=np.uint8)
    for r, row in enumerate(rows):
        for c, ch in enumerate(row):
            if ch == "1":
                y0 = (r + quiet) * module_px
                x0 = (c + quiet) * module_px
                img[y0:y0 + module_px, x0:x0 + module_px] = 0
    return img


def main():
    if not os.path.isfile(CASE_FILE):
        print("missing qr_cases.json — 先运行 qr_unit.mjs")
        return 2
    data = json.load(open(CASE_FILE, encoding="utf-8"))
    print("versions covered:", data["versions"], "| tooLong:", data["tooLong"])
    detectors = [("std", cv2.QRCodeDetector()), ("aruco", cv2.QRCodeDetectorAruco())]
    failed = 0
    count = 0
    for case in data["cases"]:
        if "error" in case:
            print("  [FAIL] encode error:", case)
            failed += 1
            continue
        count += 1
        rows = case["rows"]
        assert len(rows) == case["size"] and all(len(r) == case["size"] for r in rows)
        # OpenCV 的经典检测器对个别掩码/尺寸组合比较挑剔；以 ArUco 检测器作为
        # 独立交叉验证（两者都按 ISO 18004 解码真实像素）。任一解码结果与原文
        # 完全一致即判定可扫；若解码出不同文本则直接判失败。
        decoded_ok = False
        wrong = []
        used = ""
        for dname, det in detectors:
            for px in (8, 10, 6):
                img = render_matrix(rows, module_px=px, quiet=4)
                try:
                    text, _, _ = det.detectAndDecode(img)
                except Exception:
                    text = ""
                if text == case["text"]:
                    decoded_ok = True
                    used = f"{dname}@{px}px"
                    break
                if text:
                    wrong.append(f"{dname}@{px}px:{text[:20]!r}")
            if decoded_ok:
                break
        if not decoded_ok:
            failed += 1
            print(f"  [FAIL] v{case['version']} mask{case['mask']} bytes={case['bytes']} wrong={wrong}")
        else:
            print(f"  [ OK ] v{case['version']} mask{case['mask']} size={case['size']} bytes={case['bytes']} via {used}")
    assert data["versions"] == list(range(1, 11)), f"需要覆盖版本 1–10，实际 {data['versions']}"
    assert data["tooLong"], "超过容量应报错"
    print(f"QR decode passed {count - failed}/{count}; failed={failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

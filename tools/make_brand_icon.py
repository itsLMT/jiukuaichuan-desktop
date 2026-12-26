# -*- coding: utf-8 -*-
"""啾快传品牌图标生成器（与桌面『啾链接』『啾录屏』『啾啾科技』同一橙色家族）。

设计：饱和的橙红渐变圆角方形 + 单一白色粗线符号。
      白色「⇄」双向快传箭头为主形，右上角三声啾鸣呼应啾啾科技 logo，
      与啾链接（链接 + 箭头）和啾录屏（录制圆环）保持同一套极简图形语言。
输出：
  jiufast-icon.png / jiufast.ico / web/icon.png / web/favicon.ico
  installer/welcome.bmp（NSIS 安装向导 164x314 侧边图）
"""
from PIL import Image, ImageDraw, ImageChops, ImageFont
import numpy as np
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S = 1024
SS = 2
W = S * SS
WHITE = (255, 255, 255, 255)


def build_master():
    y, x = np.mgrid[0:S, 0:S].astype(np.float32) / (S - 1)
    t = np.clip(0.30 * x + 0.70 * y, 0, 1)
    top = np.array([255, 148, 48], dtype=np.float32)   # 暖橙（贴近啾录屏左上高光）
    bot = np.array([249, 76, 8], dtype=np.float32)     # 饱和橙红（贴近啾链接右下）
    rgb = top[None, None, :] * (1 - t[..., None]) + bot[None, None, :] * t[..., None]
    d2 = (x - 0.22) ** 2 + (y - 0.12) ** 2
    rgb = rgb + (255 - rgb) * (np.exp(-d2 / 0.12) * 0.055)[..., None]
    d2b = (x - 0.5) ** 2 + (y - 0.5) ** 2
    rgb = rgb * (1 - 0.05 * np.clip((d2b - 0.25) / 0.25, 0, 1))[..., None]
    arr = np.dstack([np.clip(rgb, 0, 255).astype(np.uint8), np.full((S, S), 255, dtype=np.uint8)])
    bg = Image.fromarray(arr, "RGBA")

    def stroke(draw, pts, width, fill=255):
        w = int(round(width * SS))
        sp = [(int(round(px * SS)), int(round(py * SS))) for px, py in pts]
        draw.line(sp, fill=fill, width=w, joint="curve")
        r = w / 2.0
        for (cx, cy) in sp:
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=fill)

    # 白色粗线：双向快传箭头（上右、下左）+ 右上角三声啾鸣
    gm = Image.new("L", (W, W), 0)
    dg = ImageDraw.Draw(gm)
    sw = 84
    # 上箭头向右
    stroke(dg, [(218, 432), (672, 432)], sw)
    stroke(dg, [(576, 346), (676, 432), (576, 518)], sw)
    # 下箭头向左
    stroke(dg, [(806, 650), (352, 650)], sw)
    stroke(dg, [(448, 564), (348, 650), (448, 736)], sw)
    # 三声『啾』：由短到长，呼应啾啾科技 logo 右上方的小鸣叫
    stroke(dg, [(806, 204), (832, 146)], 46)
    stroke(dg, [(858, 212), (922, 168)], 46)
    stroke(dg, [(888, 244), (962, 236)], 46)
    glyph = gm.resize((S, S), Image.LANCZOS)

    white = Image.new("RGBA", (S, S), WHITE)
    bg.alpha_composite(Image.composite(white, Image.new("RGBA", (S, S), (0, 0, 0, 0)), glyph))
    r, g, b, a = bg.split()
    mask = Image.new("L", (W, W), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, W - 1, W - 1), radius=224 * SS, fill=255)
    mask = mask.resize((S, S), Image.LANCZOS)
    a = ImageChops.multiply(a, mask)
    return Image.merge("RGBA", (r, g, b, a)), glyph


def make_sidebar(master_glyph, out_path):
    """MUI2 欢迎/完成页侧栏 164x314（2x 超采样后输出 24 位 BMP）。"""
    scale = 2
    w, h = 164 * scale, 314 * scale
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    x /= (w - 1)
    y /= (h - 1)
    top = np.array([255, 150, 52], dtype=np.float32)
    bot = np.array([246, 74, 12], dtype=np.float32)
    t = np.clip(0.30 * x + 0.70 * y, 0, 1)
    rgb = top[None, None, :] * (1 - t[..., None]) + bot[None, None, :] * t[..., None]
    d2 = (x - 0.28) ** 2 + (y - 0.08) ** 2
    rgb = rgb + (255 - rgb) * (np.exp(-d2 / 0.10) * 0.10)[..., None]
    # 装饰同心弧光
    cx, cy = 0.88, 0.30
    rr = np.sqrt((x - cx) ** 2 + ((y - cy) * (w / h) * 0.34) ** 2)
    rings = (np.sin(rr * 55) * 0.5 + 0.5) * 0.045
    rgb = rgb + (255 - rgb) * rings[..., None]
    img = Image.fromarray(np.clip(rgb, 0, 255).astype(np.uint8), "RGB")
    d = ImageDraw.Draw(img)

    # 白色图形（从主图标 alpha 中提取白色部分；主图标白色区域即 glyph）
    glyph = master_glyph.resize((124 * scale, 124 * scale), Image.LANCZOS)
    # 仅截取图形主体区域并居中放置：新主图形 bbox 约为 (176..985, 123..778)
    crop = (round(160 / 1024 * glyph.width), round(110 / 1024 * glyph.height), round(1000 / 1024 * glyph.width), round(792 / 1024 * glyph.height))
    g = glyph.crop(crop)
    target_w = 108 * scale
    target_h = int(round(g.height * target_w / g.width))
    g = g.resize((target_w, target_h), Image.LANCZOS)
    white = Image.new("RGB", g.size, (255, 255, 255))
    img.paste(white, ((w - target_w) // 2 - 3 * scale, 28 * scale), g)

    def font(name, size):
        for path in (os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name), name):
            try:
                return ImageFont.truetype(path, int(size * scale))
            except Exception:
                continue
        return ImageFont.load_default()

    f_title = font("msyhbd.ttc", 31)
    f_sub = font("msyh.ttc", 10.5)
    f_en = font("segoeui.ttf", 8.5)
    f_small = font("msyh.ttc", 9.5)

    def center_text(txt, fnt, y_px, fill):
        bb = d.textbbox((0, 0), txt, font=fnt)
        tw = bb[2] - bb[0]
        d.text(((w - tw) // 2, y_px), txt, font=fnt, fill=fill)

    # 标题（白字，轻微投影）
    for dx, dy, col in ((0, 2 * scale, (170, 45, 0)), (0, scale, (190, 55, 5)), (0, 0, (255, 255, 255))):
        bb = d.textbbox((0, 0), "啾快传", font=f_title)
        tw = bb[2] - bb[0]
        d.text(((w - tw) // 2 + dx, 145 * scale + dy), "啾快传", font=f_title, fill=col)
    center_text("LAN · 不限速快传", f_sub, int(194 * scale), (255, 247, 235))
    # 细分隔线
    d.line([(48 * scale, 218 * scale), (116 * scale, 218 * scale)], fill=(255, 255, 255), width=scale)
    center_text("JIUFAST", f_en, int(226 * scale), (255, 240, 225))
    # 底部团队签名
    center_text("广西啾啾科技团队", f_small, int(286 * scale), (255, 246, 235))

    img = img.resize((164, 314), Image.LANCZOS)
    img.save(out_path, "BMP")
    return img


def main():
    master, glyph = build_master()
    master.save(os.path.join(ROOT, "jiufast-icon.png"))
    sizes = [(256, 256), (128, 128), (64, 64), (48, 48), (40, 40), (32, 32), (24, 24), (16, 16)]
    ico_path = os.path.join(ROOT, "jiufast.ico")
    master.save(ico_path, format="ICO", sizes=sizes)
    web = os.path.join(ROOT, "web")
    os.makedirs(web, exist_ok=True)
    master.resize((256, 256), Image.LANCZOS).save(os.path.join(web, "icon.png"), "PNG", optimize=True)
    master.save(os.path.join(web, "favicon.ico"), format="ICO", sizes=sizes)
    inst = os.path.join(ROOT, "installer")
    os.makedirs(inst, exist_ok=True)
    sb = make_sidebar(glyph, os.path.join(inst, "welcome.bmp"))
    sb.save(os.path.join(inst, "welcome-preview.png"))
    # 各尺寸预览图
    frames = [master.resize((s, s), Image.LANCZOS) for s in (256, 128, 64, 48, 32, 24, 16)]
    sheet = Image.new("RGBA", (900, 310), (245, 246, 250, 255))
    x = 24
    for f in frames:
        sheet.alpha_composite(f, (x, 24))
        x += f.width + 24
    sheet.convert("RGB").save(os.path.join(inst, "sizes-preview.png"))
    print("brand icon written:", ico_path, os.path.getsize(ico_path), "bytes")
    print("welcome bmp:", sb.size, sb.mode, os.path.getsize(os.path.join(inst, "welcome.bmp")), "bytes")


if __name__ == "__main__":
    main()

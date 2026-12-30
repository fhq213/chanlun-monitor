"""生成「缠论监测」图标（方案三 · 缠绕入枢）。

设计（96 单位坐标系，按目标尺寸等比缩放）：
  * 外框＝**中枢**（横向圆角箱体，雾蓝描边）—— 小尺寸下提供可辨识的轮廓；
  * 内里＝**缠绕**（柔砖红 / 柔松绿双线相互缠绕，正中为枢）—— 大尺寸下提供个性；
  * 右上＝**信号点**（琥珀色）—— 买卖点 / 背驰的落点。
配色取自 `theme.py` 的柔和色板，与面板视觉统一。

用法：
    python scripts/make_icon.py            # 输出 assets/缠论监测.ico + 预览图
    python scripts/make_icon.py --out-dir X

为什么用脚本而不是塞一个 .ico 二进制进仓库：
  ① 可复现、可改色（改一个常量即可重出全套尺寸）；
  ② 与 `tray.py` 现画托盘图标的做法一致（项目不引外部素材文件）；
  ③ 不产生"来源不明的二进制资产"。
"""
from __future__ import annotations

import argparse
import os

from PIL import Image, ImageDraw

# ---- 配色（与 theme.py 柔和色板同源）----
TILE_BG = (255, 255, 255, 255)      # 圆角底
TILE_BORDER = (217, 212, 202, 255)  # #D9D4CA
PIVOT = (126, 147, 172, 255)        # #7E93AC 雾蓝 —— 中枢箱体
UP = (178, 85, 73, 255)             # #B25549 柔砖红
DOWN = (61, 122, 96, 255)           # #3D7A60 柔松绿
SIGNAL = (142, 111, 44, 255)        # #8E6F2C 琥珀 —— 信号点

UNIT = 96                            # 设计坐标系边长
MASTER = 1024                        # 主图边长（4× 于最大输出，降采样质量好）
ICO_SIZES = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
             (128, 128), (256, 256)]


def _bezier(p0, p1, p2, p3, steps: int = 48):
    """三次贝塞尔采样成折线（Pillow 无原生曲线，用密集折线近似）。"""
    out = []
    for i in range(steps + 1):
        t = i / steps
        u = 1 - t
        x = (u ** 3) * p0[0] + 3 * (u ** 2) * t * p1[0] \
            + 3 * u * (t ** 2) * p2[0] + (t ** 3) * p3[0]
        y = (u ** 3) * p0[1] + 3 * (u ** 2) * t * p1[1] \
            + 3 * u * (t ** 2) * p2[1] + (t ** 3) * p3[1]
        out.append((x, y))
    return out


def _stroke(draw: ImageDraw.ImageDraw, pts, color, width: float, s: float) -> None:
    """画一条带**圆头**的折线（Pillow 的 line 无 cap 样式，端点补圆）。"""
    w = max(1, int(round(width * s)))
    draw.line([(x * s, y * s) for x, y in pts], fill=color, width=w,
              joint="curve")
    r = w / 2
    for (x, y) in (pts[0], pts[-1]):
        draw.ellipse((x * s - r, y * s - r, x * s + r, y * s + r), fill=color)


def render_master(size: int = MASTER) -> Image.Image:
    """按设计坐标系绘制主图（RGBA）。"""
    s = size / UNIT
    # 4× 超采样再降采样 ⇒ 边缘干净（Pillow 的圆弧抗锯齿较差）
    ss = 4
    img = Image.new("RGBA", (size * ss, size * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    k = s * ss

    # ① 底：圆角方（在 4× 画布上）
    d.rounded_rectangle((0, 0, UNIT * k, UNIT * k), radius=20 * k,
                        fill=TILE_BG, outline=TILE_BORDER,
                        width=max(1, int(round(3 * k))))

    # ② 外框＝中枢（横向圆角箱体）
    d.rounded_rectangle((8 * k, 28 * k, 88 * k, 72 * k), radius=13 * k,
                        outline=PIVOT, width=max(1, int(round(6 * k))))

    # ③ 内里＝缠绕（两条相位相反的 S 形曲线，交叉成"缠"）
    tangle_a = (_bezier((20, 50), (32, 30), (40, 30), (48, 50))
                + _bezier((48, 50), (56, 70), (64, 70), (76, 50)))
    tangle_b = (_bezier((20, 50), (32, 70), (40, 70), (48, 50))
                + _bezier((48, 50), (56, 30), (64, 30), (76, 50)))
    _stroke(d, tangle_a, UP, 5, k)
    _stroke(d, tangle_b, DOWN, 5, k)

    # ④ 右上＝信号点
    r = 7 * k
    d.ellipse((82 * k - r, 21 * k - r, 82 * k + r, 21 * k + r), fill=SIGNAL)

    return img.resize((size, size), Image.LANCZOS)


def build(out_dir: str) -> tuple[str, str, str]:
    os.makedirs(out_dir, exist_ok=True)
    master = render_master()

    ico_path = os.path.join(out_dir, "缠论监测.ico")
    # 逐尺寸用 LANCZOS 降采样后打包（Pillow 的 ICO 插件会按 sizes 逐帧缩放）
    master.save(ico_path, format="ICO", sizes=ICO_SIZES)

    png_path = os.path.join(out_dir, "缠论监测-512.png")
    master.resize((512, 512), Image.LANCZOS).save(png_path, format="PNG")

    # 尺寸预览条（给人和 AI 都能一眼看清小尺寸是否可辨）
    tiles = [master.resize(sz, Image.LANCZOS) for sz in
             [(256, 256), (128, 128), (64, 64), (48, 48),
              (32, 32), (24, 24), (16, 16)]]
    pad, gap = 12, 10
    W = pad * 2 + sum(t.width for t in tiles) + gap * (len(tiles) - 1)
    H = pad * 2 + max(t.height for t in tiles)
    sheet = Image.new("RGB", (W, H), (247, 246, 242))
    x = pad
    for t in tiles:
        sheet.paste(t, (x, pad + (H - pad * 2 - t.height) // 2), t)
        x += t.width + gap
    sheet_path = os.path.join(out_dir, "icon_preview_sizes.png")
    sheet.save(sheet_path, format="PNG")
    return ico_path, png_path, sheet_path


def main() -> int:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(description="生成「缠论监测」图标（方案三）")
    ap.add_argument("--out-dir", default=os.path.join(here, "assets"))
    a = ap.parse_args()
    ico, png, sheet = build(a.out_dir)
    for p in (ico, png, sheet):
        print(f"已生成 {p}  ({os.path.getsize(p)} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

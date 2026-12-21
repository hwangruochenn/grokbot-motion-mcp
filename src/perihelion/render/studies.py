"""Six reference studies. Run from repo root with python -m perihelion.render.studies."""

import itertools
import json
import math
import random
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import font_path
from .styles import numeral

src = Path("demo_outputs/m61-picks")
out = Path("demo_outputs/m61-six-v2")
ink = "#141319"
violet = "#d6bdff"
purple = "#8854dc"
white = "#ffffff"
names = {1: "露营三件事", 4: "隔夜燕麦", 5: "跑步记录", 6: "骑行改道", 7: "租房需求", 8: "夜景细节"}
cuts = {
    1: [
        (0, "第一次去露营，先别急着买装备。"),
        (2.7, "咱们就看三件事。"),
        (4.25, "第一，晚上睡哪儿。"),
        (6, "第二，吃饭怎么解决。"),
        (8.17, "第三，天气突然变了，"),
        (10.7, "你能不能马上撤。"),
    ],
    4: [
        (0, "把燕麦倒进去，"),
        (1.5, "加点牛奶、酸奶，"),
        (3.45, "最后铺一层蓝莓。"),
        (5.47, "放冰箱一晚，"),
        (6.8, "明早的早餐就做好了。"),
    ],
    5: [
        (0, "看跑步记录，"),
        (1.65, "先看配速，"),
        (3.45, "再看心率、步频和爬升。"),
        (5.63, "四项得放一起看。"),
    ],
    6: [
        (0, "这条骑行路线大部分都挺舒服，"),
        (2.75, "唯独中间这一段货车特别多。"),
        (5.4, "把它换成河边的绿道，"),
        (8.3, "再接回原来的路线就行了。"),
    ],
    7: [(0, "你说想租个近点的房子。"), (2.6, "关键是近哪儿？"), (4.2, "离公司近，还是离地铁近？")],
    8: [
        (0, "这四张夜景，咱们挨个放大看。"),
        (3.67, "注意第三张，"),
        (5.1, "尤其是右上角那盏路灯，"),
        (7.12, "连灯罩上的纹路都能看清。"),
    ],
}


def e(t, a, d=0.36):
    v = max(0, min(1, (t - a) / d))
    return v * v * (3 - 2 * v)


def lerp(a, b, p):
    return a + (b - a) * p


def gray(n):
    return (int(n),) * 3


@lru_cache(None)
def font(sz):
    return ImageFont.truetype(font_path(), sz)


def txt(im, x, y, s, z, c=ink, align="mm"):
    f = font(round(z))
    ImageDraw.Draw(im).text((x, y), s, font=f, fill=c, anchor=align)


def box(im, x, y, w, h, c, r=12):
    if min(w, h) > 1:
        ImageDraw.Draw(im).rounded_rectangle(
            (x - w / 2, y - h / 2, x + w / 2, y + h / 2), min(r, w / 2, h / 2), fill=c
        )


def panel(w, h, c=white, r=14):
    im = Image.new("RGBA", (w, h))
    box(im, w / 2, h / 2, w, h, c, r)
    return im


def paste(im, p, x, y, s=1, a=1, shadow=True):
    if a <= 0 or s <= 0:
        return
    if s != 1:
        p = p.resize(
            (max(1, round(p.width * s)), max(1, round(p.height * s))), Image.Resampling.LANCZOS
        )
    pos = round(x - p.width / 2), round(y - p.height / 2)
    mask = p.getchannel("A")
    if a < 1:
        mask = mask.point(lambda v: v * a)
    if shadow:
        m = Image.new("L", (p.width + 48, p.height + 48))
        m.paste(mask, (24, 24))
        im.paste(
            (20, 17, 32),
            (pos[0] - 24, pos[1] - 14, pos[0] + p.width + 24, pos[1] + p.height + 34),
            m.filter(ImageFilter.GaussianBlur(10)).point(lambda v: v * 0.14),
        )
    im.paste(p, pos, mask)


def one(im, t):
    a = e(t, 2.05)
    txt(im, 480, 177 + 30 * a, "第一次露营", 66, gray(20 + 235 * a))
    txt(im, 410, 297, "3", 110, ("#9558de" if a == 0 else gray(135 + 120 * a)))
    txt(im, 530, 300, "件事", 66, gray(20 + 235 * a))
    q = e(t, 6) + e(t, 8.17)
    for i, (name, detail) in enumerate(
        zip(
            ["住在哪里", "吃什么", "怎么撤离"],
            ["营地与睡袋", "炉具与食材", "备用路线"],
            strict=True,
        )
    ):
        f = max(0, 1 - abs(q - i))
        p = panel(320, 258, gray(240 - 220 * f))
        d = ImageDraw.Draw(p)
        col = violet if f > 0.5 else "#bcbcbc"
        for j, v in enumerate(f"0{i + 1}"):
            numeral(d, v, 24 + j * 53, 25, 80, col)
        txt(p, 23, 157, name, 36, gray(150 + 105 * f), "lm")
        if t > [4.67, 6.48, 11.4][i] and f > 0.45:
            txt(p, 23, 216, detail, 20, "#ccc5d6", "lm")
        x = 480 + 214 * (i - 1) + (i - q) * 58
        paste(im, p, x, 254 + 25 * (1 - a), 0.61 + 0.39 * f, a)


@lru_cache(None)
def icon(i):
    p = panel(148, 148, "#09090c", 20)
    d = ImageDraw.Draw(p)
    if i == 0:
        for x, y in [(47, 62), (84, 45), (84, 87), (48, 99)]:
            d.ellipse((x - 12, y - 19, x + 12, y + 19), outline=violet, width=5)
    if i == 1:
        d.line(
            [
                (47, 112),
                (47, 54),
                (60, 37),
                (60, 27),
                (88, 27),
                (88, 37),
                (101, 54),
                (101, 112),
                (47, 112),
            ],
            fill=violet,
            width=5,
        )
        box(p, 74, 80, 51, 24, violet, 1)
    if i == 2:
        d.line([(34, 55), (48, 112), (100, 112), (114, 55), (34, 55)], fill=violet, width=5)
        d.line([(76, 55), (95, 25)], fill=violet, width=6)
        d.ellipse((65, 70, 85, 90), fill=violet)
    if i == 3:
        for x, y in [(52, 57), (96, 57), (74, 95)]:
            d.ellipse((x - 21, y - 21, x + 21, y + 21), outline=violet, width=4)
            d.ellipse((x - 4, y - 9, x + 4, y - 1), fill=violet)
    return p


def four(im, t):
    m = e(t, 5.47, 0.82)
    show = e(t, 6.58, 0.62)
    for i, name in enumerate(["燕麦", "牛奶", "酸奶", "蓝莓"]):
        x = 480 + (i - 1.5) * 194 * (1 - m)
        y = 227 - 61 * e(t, 1.63) + 75 * m
        a = e(t, 0.20 + i * 0.29)
        l = e(t, 0.85 + i * 0.25) * (1 - e(t, 5.13, 0.34))
        h = e(t, 1.08 + i * 0.85)
        if l:
            box(im, x, 274, 3, 84 * l, "#b2a7c5")
            box(im, x, 365, 151 * l, 68, ink, 34)
            if h > 0.25 and l > 0.7:
                txt(im, x, 364, name, 31, violet)
        p = panel(148, 148, "#09090c", 20)
        if h:
            p = Image.blend(p, icon(i), h)
        paste(im, p, x, y, a * (1 - 0.13 * m), 1 - show)
    if show:
        p = panel(620, 354, "#f2dfbf", 19)
        d = ImageDraw.Draw(p)
        rng = random.Random(6)
        for r, c in [(152, "#dcbf9c"), (147, "#fffdf8"), (135, "#ded2b8"), (131, "#fbf2df")]:
            d.ellipse((414 - r, 176 - r, 414 + r, 176 + r), fill=c)
        for _ in range(275):
            x = rng.randint(-120, 120)
            y = rng.randint(-120, 120)
            if x * x + y * y < 15000:
                d.ellipse(
                    (414 + x, 176 + y, 419 + x, 184 + y),
                    fill=rng.choice(["#e1b675", "#f6daad", "#ca9956"]),
                )
        for j in range(13):
            x = 400 + int(math.sin(j * 2.4) * math.sqrt(j) * 27)
            y = (
                160
                + int(math.cos(j * 2.4) * math.sqrt(j) * 27)
                - int(75 * (1 - e(t, 7.08 + j * 0.1)))
            )
            d.ellipse((x - 19, y - 19, x + 19, y + 19), fill="#35325b")
            d.ellipse((x - 11, y - 13, x - 1, y - 4), fill="#7f80b6")
        txt(p, 55, 104, "08:00", 24, "#84532a", "lm")
        txt(p, 54, 162, "隔夜燕麦", 42, ink, "lm")
        txt(p, 55, 215, "蓝莓  ×  酸奶", 22, ink, "lm")
        paste(im, p, 480, 241, 0.24 + 0.76 * show, show)


@lru_cache(None)
def graph(i):
    p = panel(450, 206)
    d = ImageDraw.Draw(p)
    txt(p, 22, 28, ["平均配速", "平均心率", "每分钟步频", "累计爬升"][i], 20, ink, "lm")
    txt(p, 427, 28, ["5′32″ / km", "148 bpm", "176 spm", "62 m"][i], 22, purple, "rm")
    if i == 1:
        d.arc((42, 55, 171, 184), 0, 360, "#ede6fc", 22)
        d.arc((42, 55, 171, 184), -90, 178, ink, 22)
        txt(p, 107, 120, "74%", 22)
        txt(p, 220, 105, "有氧区间", 22, ink, "lm")
        txt(p, 220, 144, "节奏稳定", 18, purple, "lm")
    elif i == 2:
        for j, v in enumerate([178, 176, 174]):
            box(p, 207, 80 + j * 43, 360 - 32 * j, 32, [ink, "#ece7fc", "#eeeef2"][j], 4)
            txt(p, 207, 80 + j * 43, f"第 {j + 1} 公里     {v}", 18, white if not j else ink)
    else:
        for y in [75, 122, 168]:
            d.line((26, y, 424, y), "#e4e3ed", 2)
        pts = [
            (
                28 + j * 13,
                round(120 + 22 * math.sin(j * 0.42) + 13 * math.cos(j * 1.3))
                if not i
                else 165 - round(2.9 * j + 16 * math.sin(j * 0.52)),
            )
            for j in range(31)
        ]
        d.line(pts, ink, 5)
        for x, y in pts[::5]:
            d.ellipse((x - 6, y - 6, x + 6, y + 6), fill=purple)
    return p


def five(im, t):
    for i, n in enumerate(["概况", "数据", "分段", "训练", "装备"]):
        if i == 1:
            box(im, 316, 73, 133, 39, ink, 20)
        txt(im, 165 + i * 151, 72, n, 19, white if i == 1 else ink)
    a = e(t, 0.14)
    loc = [(312, 185), (648, 185), (312, 351), (648, 351)]
    z = [
        e(t, b, 0.28) - e(t, c, 0.28)
        for b, c in [(2.3, 3.64), (3.64, 4.45), (4.45, 5.23), (5.23, 6.22)]
    ]
    for i, (x, y) in enumerate(loc):
        if not z[i]:
            paste(im, graph(i), x, y, 0.71, a)
    if max(z):
        im.paste((0, 0, 0), (0, 0, 960, 540), Image.new("L", im.size, int(150 * min(1, sum(z)))))
    for i in sorted(range(4), key=lambda j: z[j]):
        f = z[i]
        x, y = loc[i]
        if f:
            paste(im, graph(i), lerp(x, 480, f), lerp(y, 258, f), 0.71 + 0.79 * f)


def six(im, t):
    txt(im, 65, 76, "替换这段路" if t < 8.05 else "接回原路线", 45, ink, "lm")
    for i in range(9):
        x = 80 + 100 * i
        if i == 4:
            box(im, x, 398, 104, 74, purple, 8)
        box(im, x, 398, 90, 59, ("#daf5e9" if t > 7.65 else "#fbe5d8") if i == 4 else "#eeeef4", 6)
        txt(
            im,
            x,
            398,
            [
                "起点",
                "公园",
                "南街",
                "东桥",
                "绿道" if t > 7.65 else "货运路",
                "沿江",
                "北门",
                "老街",
                "终点",
            ][i],
            17,
        )
    f = e(t, 2.6, 0.5) - e(t, 7.27, 0.5)
    g = e(t, 8.05, 0.42)
    if f + g > 0:
        p = panel(568, 202, ink)
        d = ImageDraw.Draw(p)
        v = e(t, 5.36, 1.44)
        d.line((40, 97, 528, 97), "#625776", 4)
        for i, n in enumerate(["东桥", "河岸绿道", "沿江"]):
            k = e(v, 0.22 * i + 0.06, 0.32)
            x = 114 + i * 170
            y = 97 + (1 - k) * [18, -21, 14][i]
            box(p, x, y, 147, 64, violet if k > 0.5 else "#8f8e95", 10)
            txt(p, x, y, ("货车路段" if i == 1 and k < 0.5 else n), 23)
        if 0 < v < 1:
            box(p, 560 * v, 98, 5, 161, "#ac6bff")
        box(p, 284, 174, 497, 4, "#605b68")
        frac = e(t, 8.33, 2.2)
        box(p, 36 + 248 * frac, 174, 497 * frac, 5, violet)
        paste(im, p, 480, 398 - 184 * (g + f), 0.16 + 0.49 * f + 0.84 * g, g + f)
    if t > 10.35:
        box(im, 800, 77, 177, 51, ink, 26)
        ImageDraw.Draw(im).line([(742, 77), (750, 85), (763, 67)], violet, 4)
        txt(im, 816, 76, "已接回", 24, violet)


def seven(im, t):
    a = e(t, 3.05, 0.42)
    im.paste(gray(255 * a), (0, 0, 960, 540))
    fg = gray(250 - 233 * a)
    txt(im, 63, 60, "租房需求", 25, violet if a < 0.5 else purple, "lm")
    lines = ["我想租个近点的房子。", "每天通勤，离公司近，还是离地铁近？"]
    count = int(e(t, 0.12, 2.68) * sum(map(len, lines)))
    for i, line in enumerate(lines):
        x = 63
        for j, c in enumerate(line):
            if count > 0:
                hit = (i == 0 and 4 <= j <= 5) or (i == 1 and (5 <= j <= 8 or 12 <= j <= 15))
                txt(im, x, 163 + 58 * i, c, 37, purple if t >= 4.2 and hit else fg, "lm")
            count -= 1
            x += 37
    if a:
        txt(im, 480, 302, "↓", 44, gray(255 - 235 * a))
    for i, n in enumerate(["步行到公司", "出门就上地铁"]):
        f = e(t, 3.64 + 0.12 * i)
        x = 268 + 424 * i
        if f:
            box(im, x, 388, 405, 72, gray(239 - 222 * f), 16)
            txt(im, x, 387, n, 30, white)


@lru_cache(None)
def night(i):
    rng = random.Random(53 + i)
    p = panel(360, 360)
    d = ImageDraw.Draw(p)
    top = [(16, 27, 60), (51, 28, 65), (11, 22, 49), (19, 47, 59)][i]
    bottom = [(63, 119, 164), (197, 95, 81), (103, 93, 143), (29, 120, 117)][i]
    for y in range(360):
        d.line(
            (0, y, 360, y),
            tuple(round(lerp(a, b, y / 360)) for a, b in zip(top, bottom, strict=True)),
        )
    for j in range(100):
        x, y = rng.randrange(360), rng.randrange(185)
        d.point((x, y), "#fff1df")
    d.ellipse((57, 40, 90, 73), fill="#ffedc8")
    for x in range(-12, 370, 38):
        y = rng.randrange(130, 233)
        d.rectangle((x, y, x + 38, 360), fill=rng.choice(["#20213c", "#11192f", "#292642"]))
        for yy in range(y + 10, 356, 17):
            for xx in range(x + 6, x + 35, 11):
                if rng.random() < 0.45:
                    d.rectangle(
                        (xx, yy, xx + 4, yy + 8), fill=rng.choice(["#ffce88", "#a8c6d7", "#eb995d"])
                    )
    if i == 2:
        d.line([(326, 360), (326, 49), (259, 49), (259, 72)], "#111022", 10)
        d.polygon(
            [(232, 68), (286, 68), (305, 113), (212, 113)], fill="#ffc264", outline=ink, width=4
        )
        d.ellipse((239, 105, 279, 131), "#fff4b6")
        for j in range(6):
            d.line((236 + 9 * j, 74, 220 + 15 * j, 108), "#8d542f", 3)
    mask = panel(360, 360, white, 18).getchannel("A")
    p.putalpha(mask)
    return p


def eight(im, t):
    starts = [0.07, 2.04, 4.03, 8.16, 8.98]
    z = [e(t, a) - e(t, b) for a, b in itertools.pairwise(starts)]
    for i in sorted(range(4), key=lambda j: z[j]):
        p = night(i)
        f = z[i]
        x = 227 + i * 169
        if i == 2:
            a = e(t, 5.1) - e(t, 8.04)
            if a:
                p = p.copy()
                mask = Image.new("L", p.size, int(158 * a))
                ImageDraw.Draw(mask).ellipse((195, 29, 328, 162), 0)
                shade = Image.new("RGBA", p.size, ink)
                shade.putalpha(mask)
                p = Image.alpha_composite(p, shade)
                ImageDraw.Draw(p).ellipse((195, 29, 328, 162), outline="#ffe6b1", width=3)
        paste(im, p, x, 229, 0.425 + 0.51 * f, 0.48 + 0.52 * f)
        if f > 0.5:
            txt(im, x, 430, ["江边暮色", "落日余晖", "灯罩纹路", "城市天际线"][i], 24)


def draw(i, t):
    im = Image.new("RGB", (960, 540), "#f4f6f8" if i == 8 else white)
    {1: one, 4: four, 5: five, 6: six, 7: seven, 8: eight}[i](im, t)
    s = [s for a, s in cuts[i] if a <= t][-1]
    box(im, 480, 496, font(24).getlength(s) + 40, 48, ink, 12)
    txt(im, 480, 495, s, 24, white)
    return im


def render(r):
    i = r["id"]
    n = round(r["duration"] * 24)
    assert "".join(s for a, s in cuts[i]) == r["script"]
    with subprocess.Popen(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            "960x540",
            "-r",
            "24",
            "-i",
            "pipe:0",
            "-an",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "libx264",
            "-threads",
            "3",
            "-preset",
            "veryfast",
            "-crf",
            "16",
            "-movflags",
            "+faststart",
            str(out / f"{i}.mp4"),
        ],
        stdin=subprocess.PIPE,
    ) as proc:
        for j in range(n):
            proc.stdin.write(draw(i, j / 24).tobytes())
        proc.stdin.close()
        assert proc.wait() == 0
    print(i, n, flush=True)


if __name__ == "__main__":
    import concurrent.futures

    out.mkdir(exist_ok=False)
    rows = [
        r for r in json.loads((src / "trial.json").read_text(encoding="utf8")) if r["id"] in cuts
    ]
    with concurrent.futures.ProcessPoolExecutor(3) as pool:
        list(pool.map(render, rows))

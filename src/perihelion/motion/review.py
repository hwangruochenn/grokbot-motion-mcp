"""Portable local comparison page. No requests or remote scripts."""

import json
from base64 import b64encode
from html import escape
from pathlib import Path


def shot_html(shot, refs):
    lines = [f"<li><b>{escape(shot.picture)}</b><br>{escape(shot.reason)}"]
    for s in shot.sources:
        r = refs[s.ref]
        lines.append(f"<p>{escape(s.ref)} · {escape(r['title'])}<br>取舍　{escape(s.keep)}</p>")
        for i in s.indices:
            a = r["actions"][i]
            lines.append(f"<p>#{i}　{escape(a['action'])}</p>")
    if not shot.sources:
        lines.append("<br>无原动作引用")
    return "".join(lines) + "</li>"


def review(root, groups):
    blocks = []
    for name, items in groups:
        cards = []
        for title, filename, board, plan in items:
            url = "data:video/mp4;base64," + b64encode(Path(filename).read_bytes()).decode()
            ctx = json.loads((Path(filename).parent / "context.json").read_text(encoding="utf8"))
            rows = "".join(shot_html(s, ctx["refs"]) for s in board.shots)
            rows += "".join(f"<li>{escape(note)}</li>" for note in ctx["notes"])
            ticks = "".join(
                f'<button data-t="{a.start_ms / 1000}">{a.start_ms / 1000:g}s · {escape(a.op)}</button>'
                for a in plan.actions
            )
            cards.append(
                f'<article data-choice="{Path(filename).stem}"><h3>{escape(title)}</h3><video preload="metadata" controls playsinline src="{url}"></video><div>{ticks}</div><details><summary>分镜与原动作编号</summary><ol>{rows}</ol></details><button class="pick">选这一版</button></article>'
            )
        blocks.append(
            f'<section><h2>{escape(name)}</h2><button class="play">同步播放</button> <button class="pause">暂停</button><main>{"".join(cards)}</main></section>'
        )
    page = (
        """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Perihelion · 动效对照</title><style>
body{background:#f3f5f4;color:#192d34;font:16px/1.6 system-ui;margin:4vw}header{color:#156458;font-weight:700;letter-spacing:2px}
section{border-top:1px solid #baccc9;padding:24px 0}h2{display:inline;margin-right:24px}main{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px;margin-top:18px}
article{background:white;padding:16px;border-radius:12px}video{width:100%;background:#122539;aspect-ratio:16/9}
button{background:#e2efea;border:0;border-radius:6px;padding:8px 12px;margin:4px 4px 4px 0;color:#194f43;cursor:pointer}
.play,.pick{background:#126451;color:white}h3{margin:0 0 10px}details{margin:12px 0;font-size:14px}summary{cursor:pointer}.chosen{outline:3px solid #248675}
@media(max-width:900px){main{grid-template-columns:1fr}}</style>
<header>PERIHELION　 /　 M5</header><h1>同一段口播，三种动效</h1>
<p>MODELABEL　·　点击动作时间可定位，选择结果可以下载到本地。</p>"""
        + "".join(blocks)
        + """
<button id="save">下载选择记录</button><script>
const picks={};
document.querySelectorAll('section').forEach(s=>{
 const vs=[...s.querySelectorAll('video')];
 s.querySelector('.play').onclick=()=>{document.querySelectorAll('video').forEach(v=>v.pause());vs.forEach((v,i)=>{v.muted=i>0;v.currentTime=0;v.play()})};
 s.querySelector('.pause').onclick=()=>vs.forEach(v=>v.pause());
 s.querySelectorAll('article').forEach((a,i)=>{
 a.querySelectorAll('[data-t]').forEach(b=>b.onclick=()=>vs.forEach(v=>{v.pause();v.currentTime=+b.dataset.t}));
 a.querySelector('.pick').onclick=()=>{s.querySelectorAll('article').forEach(x=>x.classList.remove('chosen'));a.classList.add('chosen');picks[s.querySelector('h2').textContent]=Number(a.dataset.choice)};
 });
});
document.querySelector('#save').onclick=()=>{const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(picks,null,2)],{type:'application/json'}));a.download='m5-picks.json';a.click()};
</script></html>"""
    )
    (root / "index.html").write_text(
        page.replace("MODELABEL", escape(root.joinpath("mode.txt").read_text(encoding="utf8")), 1),
        encoding="utf8",
    )

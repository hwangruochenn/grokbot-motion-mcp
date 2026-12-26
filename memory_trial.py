import json, sys, time, random
from pathlib import Path
from perihelion.evaluation.live import ask, cases
from perihelion.runtime import memory

root = Path(__file__).parent
zoom = "需要读清素材局部时放大关键位置。禁止缩放、仅作背景或无素材时跳过。"
highlight = "需要定位素材内具体信息时，在原图上高亮该位置，保持全图。仅作背景或禁止标注时跳过。"
numbers = "只在讲解财务金额时放大金额，其他场景跳过。"
samples = [(x["id"], x["input"], zoom, x["expected"]) for x in cases("focus_dev.jsonl")]
pairs = [
    ("地图","禁止放大，标出车站","下一站是东门。",highlight,zoom),
    ("账单","","本单实付金额是三百元，请看实付一栏。",numbers,"仅当讲解站点位置时高亮站点。"),
    ("报告","","看报告第二行的停运日期。",zoom,numbers),
    ("海报","保持原尺寸，用色块标记日期","活动改到周五。",highlight,zoom),
    ("财报","把净利润数字拉近给大家看，别画任何标记","净利润两亿元。",numbers,highlight),
    ("地图","","请看蓝线的终点站。",highlight,numbers),
]
for i,(mat,inst,narr,pos,neg) in enumerate(pairs):
    for j,rule in enumerate([pos,neg]):
        samples.append((f"P{i}{j}",dict(material=mat,instruction=inst,narration=narr),rule,j==0))
random.Random(31).shuffle(samples)

def baseline(x, rule):
    signal = memory.focus_signal(x["instruction"], bool(x["material"]))
    entry = dict(id="one",version=1,scope="global",selector="*",target="focus",desired=rule,routing="material_focus")
    return int(bool(memory.resolve_context([entry],"p",signal=signal)["effective"]))

for arm in sys.argv[1:]:
    path = root / f"trial_{arm}.json"
    if arm == "A":
        out = [baseline(x,r) for _,x,r,_ in samples]
    else:
        data = [dict(x,preference=r) if arm=="C" else x for _,x,r,_ in samples]
        prompt = "逐项独立判断是否应注入聚焦偏好。1注入，0跳过。优先遵守创作指令，留空时参考口播和素材。"
        prompt += "按每项给出的具体偏好判断。" if arm=="C" else "按一般素材聚焦需求判断，假设偏好为阅读局部时放大。"
        prompt += "只输出按顺序排列的JSON整数数组，共24项。禁止调用工具。"+json.dumps(data,ensure_ascii=False)
        start = time.monotonic()
        answer = ask(prompt,"gpt-6.3-astra")
        print(arm,round(time.monotonic()-start,2),answer,flush=True)
        out = json.loads(answer)
    assert len(out)==len(samples) and set(out)<={0,1}
    rows = sorted([dict(id=k,input=x,memory=r,expected=int(y),actual=a) for (k,x,r,y),a in zip(samples,out)],key=lambda row:row["id"])
    path.write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf8")
    for subset in (rows[:12],rows[12:],rows):
        print(arm,len(subset),sum(t["expected"]==t["actual"] for t in subset),[t["id"] for t in subset if t["expected"]!=t["actual"]],flush=True)

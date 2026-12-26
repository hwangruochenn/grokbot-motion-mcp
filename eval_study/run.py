"""Run from the repository root. Read only the two historical log prefixes."""
import json
import subprocess
from pathlib import Path
from collections import defaultdict, Counter
from itertools import groupby
from PIL import Image
from perihelion.runtime import analytics, experiments

out = Path(__file__).resolve().parent
records, edits, media = [], [], {}
groups = defaultdict(list)
for project, prefix, cutoff in [('A','ab962',134), ('B','f3bae',69)]:
    root, = Path('data/studio_v4').resolve().glob('*/'+prefix+'*/runtime.sqlite3')
    root = root.parent
    sent = {}
    with analytics.snapshot(root) as (db,scope):
        for seq, raw in db.execute('SELECT seq,body FROM v4_log WHERE scope=? AND seq<=? ORDER BY seq',(scope,cutoff)):
            e = json.loads(raw)
            k,p = e['type'],e['payload']
            aid = p.get('attempt_id')
            if k == 'edit':
                edits.append([project,seq,p['group_id']])
            if k == 'dispatched':
                group = project+'/'+p['group_id']
                sent[aid] = group,seq
                groups[group].append(aid)
            if k != 'production_result':
                continue
            group,start = sent.pop(aid)
            row = dict(group=group,dispatch=start,result=seq,attempt=aid[:4],status=p['status'],
                       reason=p.get('reason'),sha=p.get('preview_artifact_id'),first=groups[group][0]==aid)
            records.append(row)
            if p['status']=='completed':
                path = experiments.video_path(root,dict(attempt=aid,sha=row['sha']))
                assert aid[:4] not in media
                media[aid[:4]] = path
                probe = subprocess.check_output(['ffprobe','-v','error','-select_streams','v:0',
                    '-show_entries','stream=width,height,duration','-of','json',str(path)])
                stream, = json.loads(probe)['streams']
                assert float(stream['duration'])>0
                row['stream'] = stream
    assert not sent

def frame(a,t):
    path = out/f'{a}_{t}.png'
    subprocess.run(['ffmpeg','-loglevel','error','-ss',str(t),'-i',str(media[a]),
                    '-frames:v','1','-vf','scale=640:360','-y',str(path)],check=True)
    return Image.open(path).convert('RGB')

def measure(im,y,v2=False):
    # Longest continuous colored run or dark outline along the calibrated scanline.
    def inside(x):
        r,g,b = im.getpixel((x,y))
        if y==132:
            return r<85 and 85<g<150 and b<140
        if y==176:
            if v2: return 145<r<202 and 155<g<207 and 145<b<201 and g>=r
            return 145<r<185 and 155<g<195 and 145<b<190
        return g<170
    spans = [list(xs) for ok,xs in groupby(range(20,455),inside) if ok]
    run = max(spans,key=len,default=[])
    if len(run)>=20:
        return [run[0],run[-1]+1]

checks=[]
for a in ['3c8b','e316']:
    for t in [7,15,17,19]:
        im=frame(a,t)
        if t==7:
            continue
        for y,n in [(132,43000),(176,30000),(210,5300)]:
            original=measure(im,y)
            span=measure(im,y,True)
            end=159+293*n/50000
            errors=[round(span[0]-159,2),round(span[1]-end,2)] if span else None
            checks.append(dict(attempt=a,second=t,value=n,v1_span=original,span=span,errors=errors,
                verdict=('pass' if max(map(abs,errors))<=4 else 'fail') if errors else 'unknown'))
for a in ['6bf3','0976','b707','06b9','e703']:
    frame(a,1)
summary=dict(groups=len(groups),edits=len(edits),verified=len(media),
    first=dict(Counter(r['status'] for r in records if r['first'])),
    blocked=dict(Counter(r['reason'] for r in records if r['status']=='blocked')),
    chart=dict(Counter(c['attempt']+' '+c['verdict'] for c in checks)))
print(summary)
print(checks[:3],checks[9:12])
(out/'evidence.json').write_text(json.dumps(dict(summary=summary,attempts=records,
    edit_events=edits,chart=checks),indent=2),encoding='utf8')

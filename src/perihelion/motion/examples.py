"""Hand-authored controls. No generated example is passed off as live retrieval."""
import sqlite3
from contextlib import closing

from perihelion.config import Settings
from perihelion.projects.alignment import Subtitle
from perihelion.schemas import ChoreographyCard
from perihelion.studio_media import resolve_card_media

from .schemas import Board, Borrow, Context, Creative, Move, Phase, Reference, Shot

CARDS={
    "R1":"FredTalk:a66de489:step_directory",
    "R2":"柱子哥TzFilm:17ff1e49:seven_summary",
    "R3":"FredTalk:a342b855:talk-06",
    "R4":"柱子哥TzFilm:b6f50ac5:manual_rule",
}
DEMOS={"memory":"三模块 · 先讲记忆","overview":"三模块 · 总览收尾","tools":"三模块 · 先讲工具调用",
       "checklist":"操作清单 · 放大第二行","merge":"四个工具 · 一个 Agent"}


def reference(cfg:Settings,uid:str,version:str|None=None)->Reference:
    with closing(sqlite3.connect(cfg.db_path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT content_hash,card_json FROM cards WHERE card_uid=?",(uid,)).fetchone()
    if not row or (version and version!=row[0]):
        raise ValueError(f"原卡缺失或已换版，请重新准备候选 · {uid}")
    card=ChoreographyCard.model_validate_json(row[1])
    if card.card_uid!=uid:
        raise ValueError("原卡标识不一致")
    return Reference(uid=uid,content_hash=row[0],title=card.title,materials=card.materials,
                     preview=resolve_card_media(cfg.studio_media_root,card).preview_url,
                     actions=[a.model_dump(mode="json") for a in card.actions])


def demo(cfg:Settings,key:str)->Context:
    phases=[]
    def phase(start,end,text,quote,goal,focus=None,overview=False):
        n=len(phases)+1
        phases.append(Phase(id=f"S{n}.B1",line=Subtitle(id=f"s{n}",text=text,
            start_ms=12000+start,end_ms=12000+end),quote=quote,goal=goal,
            at_ms=12000+start+(1400 if n==1 and key in ("memory","overview","tools") else 0),
            focus=focus,overview=overview))
    if key=="checklist":
        entities={"doc":"操作清单","row2":"第二行"}
        phase(0,2000,"先看完整的操作清单。","先看","展示完整清单")
        phase(2000,4500,"这里第二行最容易填错，","这里","标记第二行")
        phase(4500,6200,"我们放大看一眼，","我们","推近细节")
        phase(6200,8000,"再回到清单。","再回到","恢复总览",overview=True)
        refs=["R3","R4"]
    elif key=="merge":
        entities=dict(zip(["e1","e2","e3","e4","agent"],["笔记","日历","邮件","浏览器","Agent"],strict=True))
        phase(0,4400,"以前我分别打开笔记、日历、邮件和浏览器。","以前","依次展示四个工具")
        phase(4400,6200,"但现在，这四件事，","但现在","四项总览与停顿",overview=True)
        phase(6200,8000,"一个 Agent 就能搞定。","一个 Agent","引入新的整合主体")
        refs=["R1","R2"]
    else:
        entities={"e1":"规划","e2":"记忆","e3":"工具调用"}
        phase(0,5300,"一个 Agent 有三个模块，规划、记忆和工具调用。","规划","介绍同级模块",overview=True)
        if key=="overview":
            phase(5300,8000,"这一期先介绍到这里。","这一期","保留总览",overview=True)
        else:
            target="e2" if key=="memory" else "e3"
            phase(5300,8000,"下面先讲"+entities[target]+"。",entities[target],"进入"+entities[target],target)
            phases[-1].at_ms=18200
        refs=["R1","R2"]
    return Context(key=key,title=DEMOS[key],project_id="demo",source_revision=0,intent_run_id=0,
        start_ms=12000,end_ms=20000,base_kind="background",phases=phases,entities=entities,
        refs={r:reference(cfg,CARDS[r]) for r in refs},
        notes=["固定候选 · 人工示例时间，未绑定实际录音。"])


def boards(ctx:Context)->list[Board]:
    def src(ref,*indices,keep):
        if ref not in ctx.refs:
            return []
        return [Borrow(ref=ref,indices=list(indices),keep=keep)]
    def shot(pic,why,refs=None):
        return Shot(phase="",picture=pic,reason=why,sources=refs or [])
    def board(title,*shots):
        for s,p in zip(shots,ctx.phases,strict=True):
            s.phase=p.id
        return Board(title=title,shots=list(shots))
    if ctx.project_id!="demo":
        raise ValueError("实际项目请点击在线生成。离线分镜只适用于五组固定样例")
    if ctx.key=="checklist":
        first=shot("居中保留完整清单","先交代第二行的位置",src("R3",0,keep="完整文本窗"))
        zoom=shot("整窗围绕第二行推近","行与清单一起移动",src("R3",2,keep="同窗推近"))
        back=shot("退回全景，保留第二行淡色标记","舍弃原卡转向第三行的动作",src("R3",3,keep="缩回，不转移焦点"))
        return [
            board("原窗推近",first,shot("第二行加紫底","不预设第一行已读",src("R3",2,keep="局部标色")),zoom,back),
            board("黄框随行",first,shot("给第二行描黄色边框","保持其余文字可见",src("R4",2,keep="单行黄框")),
                  shot("黄框随清单一起推近","共用父层以免错位",zoom.sources),back),
            board("抽出一行",shot("清单在左侧留白","给批注留位置"),shot("从第二行拉出引线","指向易错字段"),
                  shot("在右侧放大摘录副本","保留原窗对照"),shot("副本沿引线收回","消除重复内容"))]
    slide=src("R1",0,1,keep="同级依次展开，替换原数量")
    strip=src("R2",0,keep="借横排总览构图，改为文字卡进场")
    if ctx.key=="merge":
        rest=shot("停在四项总览","给转折留停顿")
        return [
            board("四窗归一",shot("四个窗口依次出现","对应四次打开",src("R2",0,keep="窗口并列")),rest,
                  shot("窗口变成图标，汇入新增 Agent","去掉例外标记",src("R2",4,5,keep="图标汇向共同目的地"))),
            board("目录接汇聚",shot("四项文字卡依次滑入，轻微回弹","只需工具名称",slide),rest,
                  shot("四张文字卡收拢到新的 Agent 卡","保持四对一关系",src("R2",5,keep="汇聚路径"))),
            board("一笔串联",shot("在轨道上点亮四个工具节点","建立分散感"),shot("轨道合为一线","转折时暂停"),
                  shot("线条勾出 Agent 字样","新增主体承接四项"))]
    target=ctx.phases[-1].focus
    name=ctx.entities.get(target,"")
    last=shot(f"放大{name}，其余两项变暗" if target else "停在等大总览",
        "取后一句的实体，删除原卡资料提示和章节切换" if target else "收尾不引入焦点",
        src("R1",3,keep="只借单项突出") if target else [])
    return [
        board("依次展开",shot("三张卡向右依次滑入，落位后轻微回弹","七项改三项，回弹是新增装饰",slide),last),
        board("横排接特写",shot("横向紧凑总览，从右向左快速入场","借横排布局，省略回弹",strip),
              shot(f"轻推{name}，另外两张保持亮度" if target else "保持三项并留出阅读时间",
                   "留住参照对象",last.sources)),
        board("轨道聚光",shot("三张标签沿弧线依次点亮","用空间关系展示同级模块"),
              shot(f"光环停在{name}，其余标签留在轨道" if target else "光环退场，三项同亮","保持轨道连续"))]


def materialize(ctx:Context,picks:list[int],shots:list[Shot])->Creative:
    moves=[]
    for i,(p,pick,s) in enumerate(zip(ctx.phases,picks,shots,strict=True)):
        def add(op,targets,*,p=p,s=s,**kw):
            moves.append(Move(action_id=f"a{len(moves)+1}",phase=p.id,op=op,targets=targets,
                              detail=s.picture,sources=s.sources,**kw))
        if ctx.key=="checklist":
            add("custom",["doc"] if i==0 else ["doc","row2"],needs=["高清清单与第二行位置"])
        elif ctx.key=="merge" and i==1 and pick!=2:
            continue
        elif pick==2 or (ctx.key=="merge" and (i>0 or pick==0)):
            needs=["四个窗口"] if i==0 and pick==0 else []
            if ctx.key=="merge" and i==2 and pick==0:
                needs=["四个图标和汇聚目的地"]
            add("custom",list(ctx.entities) if i else [t for t in ctx.entities if t!="agent"],needs=needs)
        elif i==0:
            targets=[t for t in ctx.entities if t!="agent"]
            bounce=pick==0 or ctx.key=="merge"
            add("stagger_slide",targets,duration_ms=1200 if bounce else 820,
                stagger_ms=200 if bounce else 100,direction="right" if bounce else "left")
            if bounce:
                moves.append(Move(action_id="a2",phase=p.id,op="bounce",targets=targets,after="a1",
                                  duration_ms=300,detail="新增轻微回弹，不归因给原卡"))
        elif p.focus:
            add("focus",[p.focus],others="dim" if pick==0 else "keep",scale=1.25 if pick==0 else 1.12)
    return Creative(moves=moves,explanation=" · ".join(s.reason for s in shots))

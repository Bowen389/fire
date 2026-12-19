"""Six separate after-close selectors. No access to later bars, holdings or brokerage."""
from __future__ import annotations

import numpy as np
import pandas as pd

from quotes import collect_turns

SPECS = {
    "rl": ("RL-Dragon+", "−3% 至 +7%", "只核对最高排名一只，不递补", "每日最多 1 只"),
    "g3": ("G3 单独运行", "正常交易且开盘不封涨跌停", "优先 A 池，同池按前 20 日均额降序，A 不降 B", "最多在持 1 只，已有仓位须跳过"),
    "v3": ("V3-Next", "−2% 至 −0.5%，不含上界", "VWAP 乖离升序，保留前 20 名", "每日最多 2 只"),
    "core": ("Core-Rebound", "−5% 至 +6%", "前 20 日均额降序", "每日最多 2 只"),
    "fb": ("FB-Next", "C2 −3% 至 +3%，C1 −5% 至 −2%", "C2 优先，同档开盘缺口升序", "按空余仓位，最多 6 仓"),
    "b2": ("23-B2", "−5% 至 −1%", "按 B2 分数降序，同分按原市场代码", "每日最多 2 只"),
}
# low and high in basis points, plus the high-exclusive flag
BANDS = {"rl":(-300,700,False), "v3":(-200,-50,True), "core":(-500,600,False),
         "C1":(-500,-200,False), "C2":(-300,300,False), "b2":(-500,-100,False)}


def price_band(model, close, tier=None):
    cents = int(round(float(close)*100))
    down = (cents*90+50)//100
    up = (cents*110+50)//100
    if model == "g3":
        return down+1, up-1
    low, high, exclusive = BANDS[tier if model=="fb" else model]
    return (max(down+1, (cents*(10000+low)+9999)//10000),
            min(up-1, (cents*(10000+high)-int(exclusive))//10000))


def candidate(model, code, name, close, note, **fields):
    low, high = price_band(model, close, fields.get("tier"))
    return dict(code=code, name=name, close=round(float(close),2), note=note,
                low=low/100, high=high/100, **fields)


def group(key, gate, reason, rows, missing=(), source="独立日线"):
    name, gap, rank, limit = SPECS[key]
    if not gate and rows:
        raise ValueError(f"{name} gate contradicts candidates")
    status = "待核验" if missing else ("门控关闭" if not gate else ("有候选" if rows else "无候选"))
    return dict(name=name, status=status, enabled=bool(gate), reason=reason, gap=gap,
                rank=rank, limit=limit, source=source, candidates=rows, missing=list(missing))


def frames(panel):
    idx = panel[panel.key.isin(["sh000300","sh000852"])].pivot(index="date",columns="key",values="close").round(2)
    p = panel[~panel.key.isin(["sh000300","sh000852"])].copy()
    if p.duplicated(["key","date"]).any() or idx.isna().any().any():
        raise ValueError("日期或指数数据不完整")
    p["st"] = p.name.str.upper().str.contains("ST|退|^[NC]", na=True)
    cols = "open close high low amount pc volume st".split()
    wide = p.pivot(index="date",columns="key",values=cols)
    seq = {k:wide[k].astype(float) for k in cols}
    seq["idx"] = idx
    seq["names"] = p.set_index(["date","key"]).name
    return seq


def scan(f, day, get_turns=collect_turns):
    """Matrices are aligned to exchange sessions, with suspensions left missing."""
    idx = f["idx"].loc[:day]
    if len(idx)<81 or idx.index[-1]!=day:
        raise ValueError("当前交易日缺失，或历史少于 81 个交易日")
    dates = idx.index[-92:]
    keys = f["close"].columns.to_numpy()
    o,c,h,l,a,pc,vol,flag = [f[k].loc[dates].to_numpy() for k in "open close high low amount pc volume st".split()]
    names = f["names"].loc[day].to_dict()
    valid = np.isfinite(c) & (vol>0) & (o>0) & (pc>0)
    clean = valid & (flag==0)
    ok = clean[-1]
    up = np.floor(pc*110+.50000001)/100
    down = np.floor(pc*90+.50000001)/100
    zt = (np.abs(c-up)<.005) & valid
    broken = (np.abs(h-up)<.005) & ~zt & valid
    last = c[-1]
    def name(j):
        return names[keys[j]]
    def code(j):
        return keys[j][2:]
    def add(model, j, note, **kw):
        return candidate(model,code(j),name(j),last[j],note,**kw)
    def mean(x, minimum):
        n = np.isfinite(x).sum(axis=0)
        return np.nansum(x, axis=0)/np.where(n>=minimum,n,np.nan)
    def sel(mask):
        return np.flatnonzero(mask).tolist()
    def index_state(key):
        return float(idx[key].iloc[-1]), float(idx[key].tail(20).mean())
    hs, hma = index_state("sh000300")
    zz, zma = index_state("sh000852")
    out = {}
    avg = mean(a[-21:-1],20)
    # G3 always uses the raw reversal pool, with A/B choice frozen before the open.
    cnt = zt[-7:-2].sum(axis=0)
    pts = (cnt==1).astype(int) + (avg>=2.5e8) + (o[-1]>=pc[-1])
    engulf = last*c[-2] > np.maximum(o[-2],c[-2])*pc[-1]
    g3 = sel(ok & (last>=3) & (valid[-85:].sum(axis=0)>=60) & valid[-21:].all(axis=0)
             & clean[-7:].all(axis=0) & (avg>=3e7) & zt[-1] & ((c[-2]<o[-2])|broken[-2])
             & (cnt>=1) & engulf & (pts>=2))
    chosen = max((pts[j] for j in g3), default=0)
    level = "A" if chosen==3 else "B"
    picks = sorted([j for j in g3 if pts[j]==chosen],key=lambda j:(-avg[j],code(j)))
    out["g3"] = group("g3", True, "独立筛选，跳过 BF 分配和指数开关",
        [add("g3",j,f"{level} 池 · {pts[j]} 分 · 前 20 日均额 {avg[j]/1e8:.2f} 亿",tier=level) for j in picks])

    # The three V1125 selectors use the last valid bars (as opposed to filling a halt).
    # Keep 71 exchange sessions and calculate ratios in the same point-in-time scale.
    window = valid[-71:]
    length = window.sum(axis=0)
    order = np.argsort(window.astype(np.int8),axis=0,kind="stable")
    def bars(x):
        return np.take_along_axis(x[-71:],order,axis=0)
    vb = bars(c)
    ref = bars(pc)
    lim = bars(zt)
    adj = np.nancumprod(vb/ref,axis=0)
    vavg = mean(bars(a)[-21:-1],20)
    pos = adj[-2]/np.median(adj[-61:-1],axis=0)
    amp = (h[-1]-l[-1])/pc[-1]
    dev = last/(np.where(a[-1]>0, a[-1], np.nan)/vol[-1])-1
    v3 = sel(ok & (hs>=hma) & (length>=61) & (last>=3) & (vavg>=1e8)
             & (adj[-1]+1e-12>=adj[-61:-1].max(axis=0)) & (amp<.06))
    v3.sort(key=lambda j:(dev[j],code(j)))
    out["v3"] = group("v3",hs>=hma,f"沪深300 {hs:.2f}，MA20 为 {hma:.2f}",
        [add("v3",j,f"VWAP 乖离 {dev[j]:+.2%} · 振幅 {amp[j]:.2%} · 均额 {vavg[j]/1e8:.2f} 亿") for j in v3[:20]])
    core = sel(ok & zt[-1] & ~lim[-2] & (h[-1]>l[-1]) & (length>=60) & (last>=3)
               & (lim[-11:-2].sum(axis=0)==1) & (vb[-2]<bars(o)[-2]) & ~bars(broken)[-2]
               & (o[-1]>=pc[-1]) & (vavg>=5e8))
    # Published FB-Next included continuation boards. Preserve the tested list and
    # expose the previous limit flag instead of silently substituting strict mode.
    fb = sel(ok & (zz<zma) & zt[-1] & (h[-1]>l[-1]) & (o[-1]<up[-1]-.005)
             & (length>=61) & (a[-1]>=1e8) & (dev>=.015) & (pos<1))

    # RL-Dragon+ uses the market's highest consecutive board over three sessions.
    seal = zt & (c/pc-1>=.094)
    fall = (np.abs(c-down)<.005) & (c/pc-1<=-.094)
    streak = np.zeros_like(c, dtype=int)
    for j in range(1,len(c)+1):
        streak[j-1] = (streak[j-2]+1)*seal[j-1]
    eligible = clean & (np.cumsum(valid,axis=0)>=60)
    highs = np.where(eligible,streak,0).max(axis=1)
    height = int(highs[-1])
    high3 = int(highs[-3:].max())
    dropped = int((fall[-1]&eligible[-1]).sum())
    yesterday = (streak[-2]>=2) & eligible[-1]
    rate = float(seal[-1,yesterday].mean()) if yesterday.any() else None
    gate = height>=high3 and dropped<20 and (rate is None or rate<.5)
    info = f"最高 {height} 板，近 3 日最高 {high3} 板，跌停 {dropped} 家，连板晋级率 " + (f"{rate:.1%}" if rate is not None else "无样本")
    rl = sel(ok & gate & (last>=3) & (avg>=3e7) & valid[-81:].all(axis=0) &
             (streak[-1]>=3) & (streak[-1]==height) & (l[-1]<up[-1]-.005))

    turns = get_turns({keys[j]:float(last[j]) for j in set(core+fb+rl)}, day)
    def turn(j):
        return turns.get(keys[j],(None,None))[0]
    def turn5(j):
        return turns.get(keys[j],(None,None))[1]
    def missing(js, five=False):
        return [code(j) for j in js if turn(j) is None or (five and turn5(j) is None)]
    leaders = [j for j in rl if turn(j) is not None and turn(j)<25 and turn5(j) is not None]
    leaders.sort(key=lambda j:(turn5(j),code(j)))
    out["rl"] = group("rl",gate,info,
        [add("rl",j,f"{height} 连板 · 换手 {turn(j):.2f}% · 5 日均换手 {turn5(j):.2f}%") for j in leaders[:1]],missing(rl,True))
    core.sort(key=lambda j:(-vavg[j],code(j)))
    out["core"] = group("core",True,"前 20 日均额至少 5 亿，换手低于 20%",
        [add("core",j,f"均额 {vavg[j]/1e8:.2f} 亿 · 换手 {turn(j):.2f}%") for j in core
         if turn(j) is not None and turn(j)<20],missing(core))
    fb.sort(key=lambda j:(pos[j],code(j)))
    fbr = []
    for j in fb:
        if turn(j) is None or turn(j)>10:
            continue
        tier = "C2" if pos[j]<.7 else "C1"
        prior = bool(lim[-2,j])
        note = f"{tier} · {'连板' if prior else '首板'} · 位置 {pos[j]:.3f} · 换手 {turn(j):.2f}% · 乖离 {dev[j]:+.2%}"
        fbr.append(add("fb",j,note,tier=tier,prev_limit=prior))
    out["fb"] = group("fb",zz<zma,f"中证1000 {zz:.2f}，MA20 为 {zma:.2f}",fbr,missing(fb))

    # 23-B2 is based on raw closes and a 9.8% threshold from the original scanner.
    rise = (c[-2:]/c[-3:-1]-1>=.098) & (c[-2:]>=h[-2:]-.005) & clean[-2:]
    vr = vol[-1]/mean(vol[-21:-1],15)
    ma = mean(c[-60:],45)
    lo = np.nanmin(np.where(valid[-61:-1],l[-61:-1],np.inf),axis=0)
    hi = np.nanmax(np.where(valid[-61:-1],h[-61:-1],-np.inf),axis=0)
    position = (c[-2]-lo)/np.where((hi>lo)&(valid[-61:-1].sum(axis=0)>=50),hi-lo,np.nan)
    lo20 = np.min(np.where(valid[-21:-1],l[-21:-1],np.inf),axis=0)
    hi20 = np.max(np.where(valid[-21:-1],h[-21:-1],-np.inf),axis=0)
    span20 = np.divide(hi20,lo20,out=np.full_like(lo20,np.nan),where=np.isfinite(lo20) & (lo20>0))
    box = (span20-1<=.25) & (np.abs(c[-2]/c[-21]-1)<=.10)
    bias = last/ma-1
    sma = np.select([bias<0,bias<.05,bias<.15],[100,75,40],default=10)
    score = (3500 + 20*sma + 15*np.where(vr<2,100,80) + 800 + 10*np.where(box,100,40))/90
    b2 = sel(ok & rise[-1] & ~rise[-2] & (last>=3) & (mean(a[-21:-1],15)>=3e7)
             & (last>=h[-2]-.005) & (c[-2]<h[-2]-.005) & (vr>=1.2) & (vr<3)
             & (a[-1]>=3e8) & (a[-1]<1e9) & (position<.20))
    b2.sort(key=lambda j:(-score[j],keys[j]))
    out["b2"] = group("b2",True,"首板 N1，60 日位置低于 20%，量比 1.2 至 3",
        [add("b2",j,f"{score[j]:.1f} 分 · 60 日位置 {position[j]:.1%} · 量比 {vr[j]:.2f} · 成交 {a[-1,j]/1e8:.2f} 亿") for j in b2])
    return {k:out[k] for k in SPECS}

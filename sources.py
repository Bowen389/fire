"""Dated upstream files are input only. No execution of remote source code."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from models import candidate, group
from quotes import get

ROOT = "https://raw.githubusercontent.com/Bowen389"
ROUTES = {"g3":"top", "rl":"daily-master-quant", "b2":"daily-master-quant",
          "fb":"V1125", "v3":"V1125", "core":"V1125"}


def locations(day):
    return {
        "top": f"reports/{day}.json",
        "V1125": f"state/{day}.json",
        "daily-master-quant": f"reports/master_report_{day.replace('-','')}.md",
    }


def fetch(day):
    def one(item):
        repo, path = item
        try:
            raw = get(f"{ROOT}/{repo}/main/{path}",attempts=2,timeout=12)
            if len(raw)>8_000_000:
                raise ValueError("异常文件")
            return repo, raw.decode("utf-8-sig")
        except Exception as e:
            print(f"{repo} 当天文件暂不可用。{type(e).__name__}")
            return repo, ""
    with ThreadPoolExecutor(3) as ex:
        return dict(ex.map(one,locations(day).items()))


def clean(txt):
    return re.sub(r"[\x00-\x1f|<>`]", " ", str(txt))[:150].strip()


def parse(model, text, day, latest, prior):
    """Validate the original signal date, status, mainboard code and TDX closing price."""
    repo = ROUTES[model]
    items = []
    def add(code, close, note, **fields):
        if not re.fullmatch(r"\d{6}",code) or code not in latest:
            raise ValueError("候选停牌、非主板或无当日日线")
        bar = latest[code]
        if re.search(r"ST|退|^[NC]",bar.name,re.I):
            return
        if abs(bar.close-float(close))>.005:
            raise ValueError("候选收盘价与日线不符")
        items.append(candidate(model,code,clean(bar.name),bar.close,clean(note),**fields))
    gate = True
    if repo == "daily-master-quant":
        if day not in text.splitlines()[0]:
            raise ValueError("日期不符")
        if model=="b2":
            block = text.split("=== 5. [主板高频主力] 23-B2 ",1)[1].split("=== 6.",1)[0]
            if day not in block.splitlines()[0]:
                raise ValueError("23-B2 日期不符")
            found = re.findall(r"★ (?:sh|sz)\.(\d{6}) [^|]*\| 23-B2分=\s*([\d.]+) \| 收=\s*([\d.]+) (.*)", block)
            if len(found)!=block.count("23-B2分=") or (not found and "无达标 23-B2" not in block):
                raise ValueError("未识别完整 B2 表格")
            for code, score, close, extra in found:
                add(code,close,score+" 分 · "+extra)
            reason = "首板 N1，60 日位置低于 20%，量比 1.2 至 3"
        else:
            seg = text.split("## 4. 模块四",1)[1]
            if "信号日: "+day.replace("-","") not in seg:
                raise ValueError("连板模块日期不符")
            block = seg.split("【引擎1 · 连板接力 RL-Dragon+",1)[1].split("【引擎2",1)[0]
            found = re.search(r"#1 (\d{6})\.(?:SH|SZ) [^|]+\| (\d+连板) \| 收盘 ([\d.]+) \| ([^|]+) \| ([^|]+)",block)
            if not found and "今日无满足条件" not in block:
                raise ValueError("无法核验最高板")
            if found:
                code, n, close, amt, turn = found.groups()
                add(code,close,f"{n} · {amt} · {turn}")
            gate_line = next(s for s in seg.splitlines() if "连板接力情绪绿灯" in s)
            if "GREEN" not in gate_line and "RED" not in gate_line:
                raise ValueError("情绪门控未知")
            gate = "GREEN" in gate_line
            info = next(s for s in seg.splitlines() if "最高连板:" in s)
            count = re.search(r"跌停家数:\s*(\d+)",seg)[1]
            points = re.search(r"最高连板:\s*(\d+)板.*?3日最高:(\d+)板.*?晋级率:\s*([\d.]+%)",info)
            reason = f"最高 {points[1]} 板，近 3 日最高 {points[2]} 板，跌停 {count} 家，连板晋级率 {points[3]}"
    else:
        doc = json.loads(text)
        if doc.get("date")!=day:
            raise ValueError("日期不符")
        node = doc["strategies"][dict(g3="bf",v3="v3_next",core="core_rebound",fb="fb_next")[model]]
        if node.get("error") or node.get("provisional"):
            return group(model, True,"原预案标记未核验，保留为空并等待补扫",[],["上游待核验"],repo)
        if model=="g3":
            reason = "独立筛选，跳过 BF 分配和指数开关"
            rows = node["candidates"]
            tier = "A" if any(z["category"]=="A" for z in rows) else "B"
            for z in sorted(rows,key=lambda x:(-float(x["S"]),x["code"])):
                if z["category"]==tier:
                    add(z["code"],z["close"],f"{tier} 池 · {z['score']} 分 · 前 20 日均额 {z['S']/1e8:.2f} 亿",tier=tier)
        else:
            if model=="core":
                reason = "前 20 日均额至少 5 亿，换手低于 20%"
            else:
                gate = "通过" in node["gate"]
                if not gate and "拦截" not in node["gate"]:
                    raise ValueError("指数门控未知")
                reason = clean(node["gate"].split("：")[0])
            for z in node["candidates"][:20] if model=="v3" else node["candidates"]:
                code = z["code"]
                extra = {}
                note = z["note"]
                if model=="fb":
                    prev = prior.get(code)
                    flag = None if prev is None else int(round(prev.close*100))==(int(round(prev.pc*100))*110+50)//100
                    label = "前日停牌或缺数" if flag is None else ("连板" if flag else "首板")
                    extra = dict(tier=z["tier"],prev_limit=flag)
                    note = label+" · "+note
                add(code,z["close"],note,**extra)
    if len(items)!=len({x["code"] for x in items}):
        raise ValueError("候选重复")
    return group(model,gate,reason,items,source=repo)


def by_code(frame):
    return {r.key[2:]:r for r in frame.itertuples() if r.key not in ("sh000300","sh000852")}


def read_archive(day, docs, latest, prior):
    plans = {}
    for key, repo in ROUTES.items():
        if docs.get(repo):
            try:
                plans[key] = parse(key,docs[repo],day,latest,prior)
            except Exception as e:
                print(f"{repo}/{key} 未通过核对，独立补算。{type(e).__name__}")
    return plans

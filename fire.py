#!/usr/bin/env python3
"""Produce six next-session watchlists. Never place orders or assume account state."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

import models
import quotes
import sources

OUT = quotes.ROOT / "reports"


def make_report(day, next_day, selections):
    groups = {k:selections[k] for k in models.SPECS}
    failed = [v["name"] for v in groups.values() if v["missing"]]
    names = {}
    for v in groups.values():
        if v["missing"]:
            continue
        for z in v["candidates"]:
            names.setdefault(z["code"], {"name":z["name"],"strategies":[]})["strategies"].append(v["name"])
    return dict(schema=1, date=day, next_session=next_day, complete=not failed,
                pending=failed, distinct=len(names), overlaps={k:z for k,z in names.items() if len(z["strategies"])>1},
                strategies=groups)


def render(plan):
    date = plan["date"]
    target = plan["next_session"] or "下一交易日，交易所日期待确认"
    active = sum(bool(g["candidates"]) and not g["missing"] for g in plan["strategies"].values())
    links = [f"[{repo}](https://github.com/Bowen389/{repo}/blob/main/{path})"
             for repo,path in sources.locations(date).items()
             if any(g["source"]==repo for g in plan["strategies"].values())]
    md = [f"# FIRE 六策略盘后预选 · {date}", "", f"供 **{target}** 核对开盘。已确认 {active} 个策略有候选，共 {plan['distinct']} 只不同股票，{len(plan['overlaps'])} 只同时入选多个策略。",""]
    if plan["pending"]:
        md.extend(["> **部分待核验**　"+"、".join(plan["pending"])+" 缺数据，暂不计入已确认名单。",""])
    md += ["| 策略 | 状态 | 候选数 | 次日开盘条件 | 排序及上限 |",
           "|---|---|---:|---|---|"]
    for g in plan["strategies"].values():
        n = "待核" if g["missing"] else str(len(g["candidates"]))
        md.append(f"| {g['name']} | {g['status']} | {n} | {g['gap']} | {g['rank']}。{g['limit']} |")
    if plan["overlaps"]:
        md.extend(["","## 多策略重合",""])
        for c,x in plan["overlaps"].items():
            md.append(f"- `{c}` {x['name']}　{'、'.join(x['strategies'])}")
        md.extend(["","各策略按自己的开盘条件判断，重合不自动叠加仓位。"])
    md.extend(["","## 次日核对清单","",
               "价格按当日收盘及 0.01 元价位推算，表中两端均包含。除权除息时须以次日真实参考前收重算。停牌、风险警示和开盘封涨跌停跳过。G3 区间仅表示未封板的价格范围。",""])
    for key,g in plan["strategies"].items():
        if not g["candidates"] or g["missing"]:
            continue
        md.extend([f"### {g['name']}","",f"{g['reason']}。{g['rank']}。{g['limit']}。","",
                   "| 顺序 | 代码 | 名称 | 收盘 | 开盘参考区间（元） | 筛选依据 |",
                   "|---:|---|---|---:|---:|---|"])
        for i,z in enumerate(g["candidates"],1):
            md.append(f"| {i} | `{z['code']}` | {z['name']} | {z['close']:.2f} | {z['low']:.2f}–{z['high']:.2f} | {z['note']} |")
        md.append("")
    if not active:
        md += ["已核验的策略没有入选股票。" if not plan["pending"] else "本次暂无可以确认的入选股票。",""]
    md += ["## 门控与数据核对","","| 策略 | 核验说明 | 采用来源 |","|---|---|---|"]
    for g in plan["strategies"].values():
        note = g["reason"]
        if g["missing"]:
            note += " · 待核验 "+"、".join(g["missing"])
        md.append(f"| {g['name']} | {note} | {g['source']} |")
    md += ["",f"[当日结构化数据]({date}.json)　"+"　".join(links),"",
           "FIRE 只做研究预选，未读取实时持仓，不自动下单。FB-Next 保留原日报可含连板的版本，并标注前一交易日是否涨停。",""]
    return "\n".join(md)


def read(path):
    try:
        return json.loads(path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def intact(path, day):
    r = read(path)
    return (r.get("date")==day and r.get("complete") is True
            and set(r.get("strategies",{}))==set(models.SPECS)
            and path.with_suffix(".md").exists()
            and path.with_suffix(".md").read_text(encoding="utf8")==render(r))


def save(report, out):
    day = report["date"]
    existing = read(out/f"{day}.json")
    if existing.get("date")==day:
        if existing.get("complete") and not report["complete"]:
            print("保留已核验的完整报告，本次复查有缺失。")
            return False
        if not report["complete"] and existing.get("strategies"):
            # A retry should not erase the modules already confirmed on this date.
            for k,g in existing["strategies"].items():
                if k in report["strategies"] and not g.get("missing") and report["strategies"][k]["missing"]:
                    report["strategies"][k] = g
            report = make_report(day, report["next_session"] or existing.get("next_session"),report["strategies"])
    text = render(report)
    data = json.dumps(report,ensure_ascii=False,indent=2,allow_nan=False)+"\n"
    latest = read(out/"latest.json").get("date","")
    for name in ([day,"latest"] if latest<=day else [day]):
        quotes.write(out/f"{name}.md",text)
        quotes.write(out/f"{name}.json",data)
    print(text)
    return report["complete"]


def assemble(day, nxt, *, independent=False, audit=False):
    docs = {} if independent else sources.fetch(day)
    sessions = quotes.session_list(day)
    today = quotes.daily(day)
    prior = quotes.daily(sessions[-2])
    plans = sources.read_archive(day,docs,sources.by_code(today),sources.by_code(prior))
    if set(plans)!=set(models.SPECS) or audit:
        print("正在独立扫描沪深主板。")
        try:
            fallback = models.scan(models.frames(quotes.history(sessions)),day)
        except Exception as exc:
            if audit or independent:
                raise
            print(f"历史补算不可用。{type(exc).__name__}")
            fallback = {}
        for k in models.SPECS:
            if k in plans:
                if audit and k in fallback:
                    signature = lambda group: [(x["code"],x["low"],x["high"]) for x in group["candidates"]]
                    print(k, "名单与价格吻合" if signature(plans[k])==signature(fallback[k]) else "发现差异，优先采用已核验的原日报")
                continue
            plans[k] = fallback.get(k) or models.group(k,True,"原日报与独立行情暂不可用",[],["行情不足"])
    return make_report(day,nxt,plans)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--date",help="信号日 YYYY-MM-DD")
    p.add_argument("--out",type=Path,default=OUT)
    p.add_argument("--force",action="store_true",help="重新核验已完成的同日结果")
    p.add_argument("--independent",action="store_true",help="仅以行情重算")
    p.add_argument("--audit",action="store_true",help="核对原日报与独立计算")
    p.add_argument("--bootstrap",action="store_true",help="部署时检查最近收盘的交易日")
    args=p.parse_args()
    cutoff = quotes.anchor(dt.datetime.now(quotes.CN))
    day = dt.date.fromisoformat(args.date or cutoff).isoformat()
    if day>cutoff:
        p.error("只处理截至北京时间 16 点已收盘的日期")
    if args.bootstrap and not args.date:
        for _ in range(18):
            if quotes.calendar(day)[0] is not False:
                break
            day = (dt.date.fromisoformat(day)-dt.timedelta(days=1)).isoformat()
    if not (args.force or args.audit or args.independent) and intact(args.out/f"{day}.json",day):
        latest=read(args.out/"latest.json").get("date","")
        if latest<day or (latest==day and (not intact(args.out/"latest.json",day)
                             or read(args.out/"latest.json")!=read(args.out/f"{day}.json"))):
            save(read(args.out/f"{day}.json"),args.out)
        print(f"{day} 六个策略已完成，不重复扫描。")
        return 0
    active, nxt = quotes.calendar(day)
    if active is False:
        print(day,"休市，不生成伪日报。")
        return 0
    result=assemble(day,nxt,independent=args.independent,audit=args.audit)
    complete=save(result,args.out)
    return 0 if complete else 2


if __name__=="__main__":
    sys.exit(main())

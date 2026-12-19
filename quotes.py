"""Read only public, dated prices. A missing quote never means a zero return."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests

CN = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parent
CACHE = Path(os.getenv("FIRE_CACHE", ROOT / ".cache"))
KLINE = "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get"
SZSE = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
MAIN = ("600", "601", "603", "605", "000", "001", "002", "003")
_local = threading.local()


def get(url, params=None, *, attempts=3, timeout=16):
    if not hasattr(_local, "client"):
        _local.client = requests.Session()
        _local.client.headers["User-Agent"] = "Mozilla/5.0"
    for count in range(attempts):
        try:
            r = _local.client.get(url, params=params, timeout=(6, timeout))
            r.raise_for_status()
            return r.content
        except requests.RequestException as e:
            if count == attempts - 1 or (e.response is not None and e.response.status_code == 404):
                raise
            time.sleep(1 + count * 2)


def write(path, content):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(content if isinstance(content, bytes) else content.encode("utf8"))
    tmp.replace(path)


def month(day):
    key = day[:7]
    records = json.loads(get(SZSE, {"month": key}, attempts=2, timeout=8))["data"]
    return {r["jyrq"]: str(r["jybz"]) == "1" for r in records if r["jyrq"].startswith(key)}


def calendar(day):
    """Return open/closed/unknown and the next reliably confirmed session."""
    date = dt.date.fromisoformat(day)
    if date.weekday() > 4:
        return False, None
    try:
        cal = month(day)
    except Exception:
        cal = {}
    valid = cal.get(day)
    for i in range(1, 20):
        key = (date + dt.timedelta(days=i)).isoformat()
        if key[8:] == "01":
            try:
                cal.update(month(key))
            except Exception:
                break
        if key not in cal:
            break
        if cal[key]:
            return valid, key
    return valid, None


def anchor(now):
    # A delayed run before the close can only repair the prior session.
    ref = now.astimezone(CN)
    return (ref.date() - dt.timedelta(days=int(ref.hour < 16))).isoformat()


def session_list(day):
    start = (dt.date.fromisoformat(day) - dt.timedelta(days=240)).isoformat()
    try:
        raw = get(KLINE, {"param": f"sh000001,day,{start},{day},150,"})
        recs = json.loads(raw)["data"]["sh000001"]["day"]
        result = sorted({row[0] for row in recs if row[0] <= day and float(row[2]) > 0})
        if result and result[-1] == day and len(result) >= 92:
            return result[-92:]
    except Exception as e:
        print(f"指数交易日接口缺失，改用交易所日历。{type(e).__name__}")
    ds = []
    d = dt.date.fromisoformat(day)
    for _ in range(8):
        flags = month(d.isoformat())
        if not flags:
            raise RuntimeError("缺交易所日历")
        ds.extend(key for key, active in flags.items() if active and key <= day)
        if len(ds) >= 92:
            break
        d = d.replace(day=1) - dt.timedelta(days=1)
    if len(set(ds)) < 92 or max(ds, default="") != day:
        raise RuntimeError("无法核实最近 92 个交易日")
    return sorted(set(ds))[-92:]


def parse_daily(raw, day):
    # TDX .cod contains an ordinal pointer into a parallel 512 byte record file.
    fields = ["pc", "open", "high", "low", "close", "volume", "amount"]
    cod_dt = np.dtype(dict(names=["code", "seq", "name"], formats=["S6","<u2","S32"],
                           offsets=[0, 32, 40], itemsize=150))
    md_dt = np.dtype(dict(names=fields, formats=["<f8"] * 5 + ["<u8","<f8"],
                          offsets=[4,12,20,28,36,56,72], itemsize=512))
    pieces = []
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        for exchange in ("sh","sz"):
            stem = exchange + day.replace("-","")[2:]
            if any(z.getinfo(stem + ext).file_size > 80_000_000 for ext in (".cod",".md1")):
                raise ValueError("行情包体积异常")
            records = np.frombuffer(z.read(stem+".cod"), dtype=cod_dt)
            quotes = np.frombuffer(z.read(stem+".md1"), dtype=md_dt)
            if len(records) != len(quotes):
                raise ValueError("行情索引长度不符")
            codes = pd.Series(records["code"].astype(str))
            take = codes.str.startswith(MAIN[:4] if exchange == "sh" else MAIN[4:])
            if exchange == "sh":
                take |= codes.isin(["000300","000852"])
            cr = records[take.to_numpy()]
            part = pd.DataFrame(quotes[cr["seq"]]).round(4)
            part["key"] = exchange + codes[take].reset_index(drop=True)
            part["name"] = ["".join(x.split(b"\0")[0].decode("gbk","replace").split()) for x in cr["name"]]
            pieces.append(part)
    frame = pd.concat(pieces, ignore_index=True)
    idx = frame.key.isin(["sh000300","sh000852"])
    valid = (frame.pc > 0) & (frame.open > 0) & (frame.volume > 0) & (frame.close > 0)
    frame = frame[valid | idx].copy()
    if (len(frame)<2600 or frame.key.duplicated().any() or idx.sum()!=2 or
        not np.isfinite(frame[fields]).all().all() or (frame.close<=0).any()):
        raise ValueError(f"{day} 行情不完整")
    frame["date"] = day
    return frame


def daily(day):
    stamp = day.replace("-","")
    dest = CACHE/"zip"/(stamp+".zip")
    if dest.exists():
        try:
            return parse_daily(dest.read_bytes(), day)
        except Exception:
            dest.unlink(missing_ok=True)
    url = f"https://www.tdx.com.cn/products/data/data/g4day/{stamp}.zip"
    raw = get(url, timeout=40)
    frame = parse_daily(raw, day)
    write(dest, raw)
    return frame


def history(days):
    with ThreadPoolExecutor(max_workers=5) as ex:
        return pd.concat(ex.map(daily, days), ignore_index=True)


def turnover(key, day, close):
    start = (dt.date.fromisoformat(day)-dt.timedelta(days=21)).isoformat()
    raw = get(KLINE, {"param":f"{key},day,{start},{day},14,"}, timeout=10)
    bars = json.loads(raw)["data"][key]["day"]
    series = {b[0]:(float(b[2]), float(b[7])) for b in bars if len(b)>=8 and b[7] and b[0]<=day}
    if day not in series or abs(series[day][0]-close)>.005:
        raise ValueError(f"{key} 收盘核对失败")
    values = [series[d][1] for d in sorted(series)[-5:]]
    if not values or min(values)<0 or not np.isfinite(values).all():
        raise ValueError("换手率格式不符")
    return values[-1], float(np.mean(values)) if len(values)==5 else None


def collect_turns(quotes, day):
    def fetch(pair):
        key, close = pair
        try:
            return key, turnover(key, day, close)
        except Exception as e:
            print(f"{key} 换手率缺失，单独标记。{type(e).__name__}")
            return key, (None,None)
    with ThreadPoolExecutor(max_workers=6) as ex:
        return dict(ex.map(fetch, sorted(quotes.items())))

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
import json
import tempfile
import unittest
from unittest.mock import patch

import fire
import models
import quotes
import sources


def sample(day):
    selections = {k:models.group(k,True,"测试",[]) for k in models.SPECS}
    return fire.make_report(day,None,selections)


class TestFire(unittest.TestCase):
    def test_integer_tick_bands(self):
        self.assertEqual(models.price_band("v3", 10), (980,994))
        self.assertEqual(models.price_band("v3", 10.01), (981,995))
        self.assertEqual(models.price_band("core", 10), (950,1060))
        self.assertEqual(models.price_band("rl", 10), (970,1070))
        self.assertEqual(models.price_band("b2",5.70),(542,564))
        self.assertEqual(models.price_band("b2",7.24),(688,716))
        self.assertEqual(models.price_band("g3",5.57),(502,612))
        self.assertEqual(models.price_band("g3",11.94),(1076,1312))
        self.assertEqual(models.price_band("fb",10,"C1"),(950,980))
        self.assertEqual(models.price_band("fb",10,"C2"),(970,1030))

    def test_schedule_follows_china_time(self):
        f=lambda h:dt.datetime(2026,12,19,h,tzinfo=quotes.CN)
        self.assertEqual(quotes.anchor(f(8)), "2026-12-18")
        self.assertEqual(quotes.anchor(f(18)), "2026-12-19")
        self.assertEqual(quotes.calendar("2026-12-19"),(False,None))
        cal={"2026-12-18":True,"2026-12-19":False,"2026-12-20":False,"2026-12-21":True}
        with patch.object(quotes,"month",return_value=cal):
            self.assertEqual(quotes.calendar("2026-12-18"),(True,"2026-12-21"))

    def test_errors_are_not_empty_lists(self):
        doc=json.dumps({"date":"2026-12-18","strategies":{"bf":{"error":"待确认"}}})
        r=sources.parse("g3",doc,"2026-12-18",{}, {})
        self.assertEqual(r["status"],"待核验")
        self.assertTrue(r["missing"])
        with self.assertRaises(ValueError):
            sources.parse("g3",doc,"2026-12-17",{}, {})

    def test_standalone_g3_selects_A_before_B(self):
        stocks={"600030":SimpleNamespace(name="甲",close=8.0),
                "600040":SimpleNamespace(name="乙",close=9.0)}
        rows=[dict(code=c,category=grade,S=amt,score=3,close=stocks[c].close,bf_static_ok=False)
              for c,grade,amt in [("600030","B",2e9),("600040","A",1e8)]]
        doc=json.dumps(dict(date="2026-12-18",strategies={"bf":dict(candidates=rows,meta={"market_gate_pass":False})}))
        g=sources.parse("g3",doc,"2026-12-18",stocks,{})
        self.assertEqual([z["code"] for z in g["candidates"]],["600040"])

    def test_st_and_wrong_day(self):
        doc={"date":"2026-12-18","strategies":{"bf":{"candidates":[
            dict(category="A",S=3e8,score=3,close=8,code="600030")]}}}
        quotes0={"600030":SimpleNamespace(name="*ST甲",close=8.0)}
        self.assertFalse(sources.parse("g3",json.dumps(doc),"2026-12-18",quotes0,{})["candidates"])
        quotes0["600030"]=SimpleNamespace(name="甲",close=7.0)
        with self.assertRaises(ValueError):
            sources.parse("g3",json.dumps(doc),"2026-12-18",quotes0,{})

    def test_fb_retains_continuation_and_rounds_correctly(self):
        node={"gate":"通过","candidates":[dict(tier="C1",code="002409",close=88.15,note="test")]}
        doc=json.dumps(dict(date="2026-11-30",strategies={"fb_next":node}))
        current={"002409":SimpleNamespace(name="雅克科技",close=88.15)}
        prev={"002409":SimpleNamespace(pc=72.85,close=80.14)}
        f=sources.parse("fb",doc,"2026-11-30",current,prev)
        self.assertTrue(f["candidates"][0]["prev_limit"])

    def test_count_overlaps_and_pending(self):
        g=sample("2026-12-18")["strategies"]
        for key in ("b2","g3","core"):
            row=models.candidate(key,"600030","甲",5.70,"")
            g[key]=models.group(key,True,"test",[row],["600001"] if key=="core" else [])
        p=fire.make_report("2026-12-18",None,g)
        self.assertFalse(p["complete"])
        self.assertEqual(p["distinct"],1)
        self.assertEqual(len(p["overlaps"]["600030"]["strategies"]),2)

    def test_no_rollback_or_loss_on_retry(self):
        with tempfile.TemporaryDirectory() as t, patch("builtins.print"):
            out=Path(t)
            r=sample("2026-12-18")
            self.assertTrue(fire.save(r,out))
            self.assertTrue(fire.intact(out/"2026-12-18.json",r["date"]))
            self.assertFalse(fire.save(dict(r,complete=False),out))
            self.assertTrue(fire.save(sample("2026-12-15"),out))
            self.assertEqual(fire.read(out/"latest.json")["date"],r["date"])
            (out/"2026-12-18.md").unlink()
            self.assertFalse(fire.intact(out/"2026-12-18.json",r["date"]))

    def test_no_stale_all_clear(self):
        with self.assertRaises(ValueError):
            sources.parse("b2","# 报告 2026-12-15\n", "2026-12-18",{}, {})
        with self.assertRaises(ValueError):
            models.group("rl",False,"关闭",[{}])


if __name__=="__main__":
    unittest.main()

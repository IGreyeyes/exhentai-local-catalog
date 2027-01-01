"""Hot rankings and trend arithmetic use synthetic counts, dates and titles only."""
from contextlib import closing
import sqlite3
import unittest

import daily_rank
from daily_rank import DAY,HOUR
import insights
import sync_channels
import test_dual_catalog as catalog

NOW = daily_rank.cutoff(catalog.NOW)


class Rankings(unittest.TestCase):
    setUp = catalog.DualTests.setUp
    update = catalog.DualTests.update
    bind = catalog.DualTests.bind

    def board(self, board, site="nh", at=NOW, **filters):
        return insights.ranking(self.cross,dict(board=[board],site=[site],
            **{k:[str(v)] for k,v in filters.items()}),at)

    def readings(self):
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("DELETE FROM favorite_history")
            for nid,counts,age in [(71,(900,950,1000,1100,1300,1900),95),
                                   (72,(800,900,1000,1600,2000,2100),5),
                                   (73,(0,0,0,0,0,42),2)]:
                db.execute("UPDATE nh_details SET favorites=?, checked_at=?, uploaded=? WHERE id=?",
                           (counts[-1],NOW,NOW-age*DAY,nid))
                db.executemany("INSERT OR REPLACE INTO favorite_history VALUES(?,?,?)",
                              [(nid,NOW-h*HOUR,c) for h,c in zip((168,48,24,12,6,0),counts)])
        with self.catalog.favorites.connection() as db:
            db.execute("DELETE FROM favorite_history")
            db.execute("UPDATE favorites SET checked_at=?-9999999",(NOW,))
            db.execute("UPDATE favorites SET favorite_count=170,checked_at=? WHERE gid=1",(NOW,))
            db.execute("INSERT INTO favorite_history VALUES(1,?,100)",(NOW-DAY,))

    def test_live_surge_threshold_rate_and_both(self):
        self.readings()
        data = self.board("live")
        self.assertEqual(data["participants"],3)
        self.assertEqual([(i["nid"],i["rank"]["score"]) for i in data["items"]],[(71,600),(72,100),(73,42)])
        self.assertEqual(data["items"][0]["rank"]["movement"],1)
        self.assertEqual(data["items"][1]["rank"]["movement"],-1)
        self.assertTrue(data["items"][2]["rank"]["debut"])
        self.assertEqual(data["items"][0]["rank"]["metrics"]["week"],1000)
        self.assertEqual(data["items"][0]["rank"]["metrics"]["rate"],90)
        self.assertIsNone(data["items"][2]["rank"]["metrics"]["rate"])
        data = self.board("surge")
        self.assertEqual([i["nid"] for i in data["items"]],[71,73])
        self.assertAlmostEqual(data["items"][0]["rank"]["score"],400/6)
        self.assertEqual([i["nid"] for i in self.board("rate",days=1)["items"]],[72,71])
        self.assertFalse(self.board("rate",days=1,minimum=1001)["items"])
        self.assertEqual([i["nid"] for i in self.board("revival",days=1)["items"]],[71])
        pairs = self.board("both_growth",days=1)["items"]
        self.assertEqual([(r["gid"],r["rank"]["ex_gain"],r["rank"]["nh_gain"]) for r in pairs],[(1,70,900)])
        self.assertTrue(self.board("live",at=NOW+4*HOUR)["accumulating"])

    def test_potential_never_substitutes_current_count_for_missed_window(self):
        self.readings()
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET uploaded=? WHERE id=73",(NOW-2*DAY,))
            db.executemany("INSERT INTO favorite_history VALUES(73,?,?)",
                           [(NOW-42*HOUR,12),(NOW-40*HOUR,80)])
        self.assertEqual([(i["nid"],i["rank"]["score"]) for i in self.board("potential",hours=6)["items"]],[(73,12)])
        self.assertEqual([(i["nid"],i["rank"]["score"]) for i in self.board("potential",hours=72)["items"]],[(72,900)])
        self.assertRaises(ValueError,self.board,"potential",hours=13)

    def test_daily_cutoff_endpoints_refresh_and_previous_rank(self):
        self.readings()
        prior = self.board("daily",date=daily_rank.date(NOW-DAY))
        self.assertEqual(prior["items"][0]["nid"],72)
        day = self.board("daily",at=NOW+16*HOUR)
        self.assertEqual(day["date"],daily_rank.date(NOW))
        self.assertEqual(day["participants"],3)
        self.assertEqual([x["rank"]["score"] for x in day["items"]],[1100,900,42])
        self.assertTrue(day["items"][2]["rank"]["debut"])
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("UPDATE nh_details SET favorites=9000,checked_at=? WHERE id=71",(NOW+60,))
        again = self.board("daily",at=NOW+22*HOUR,refresh=1)
        self.assertEqual(again["items"][1]["nh_favorites"],1900)
        self.assertEqual(again["items"][1]["native"]["favorites"],1900)
        self.assertEqual(again["items"][1]["native"]["checked_at"],NOW)
        self.assertEqual(again["items"][1]["rank"]["metrics"]["latest"],NOW)
        self.assertEqual(self.board("daily",language="chinese")["items"][0]["rank"]["position"],2)
        self.assertRaises(ValueError,self.board,"daily",date=daily_rank.date(NOW+DAY))
        self.assertRaises(ValueError,self.board,"daily",date="2026-02-31")

    def test_filters_pagination_and_blacklist(self):
        self.readings()
        a = self.board("popular",limit=1,top=2,page=2)
        self.assertEqual((a["total"],a["pages"],a["items"][0]["rank"]["position"]),(2,2,2))
        self.assertEqual(self.board("live",author="Blue",language="japanese")["items"][0]["nid"],72)
        self.assertEqual(self.board("live",tag="tag:landscape")["items"][0]["nid"],72)
        self.assertEqual(self.board("popular",category="Manga",site="ex")["participants"],3)
        self.assertEqual(self.board("live",min_pages=30,max_pages=37)["participants"],1)
        self.assertEqual(self.board("live",within=7)["participants"],2)
        self.assertRaises(ValueError,self.board,"popular",min_pages=60,max_pages=40)
        self.catalog.favorites.set_tag_blacklist(["artist:blue"])
        self.assertFalse(self.board("live")["items"])
        self.assertEqual(self.board("live",use_blacklist=0)["participants"],3)

    def test_real_trend_statistics_multiple_editions_and_gaps(self):
        self.readings()
        self.board("daily")
        with closing(sqlite3.connect(self.index.path)) as db,db:
            db.execute("INSERT INTO favorite_history VALUES(71,?,111)",(NOW-94*DAY,))
            db.execute("INSERT INTO favorite_history VALUES(71,?,250)",(NOW-88*DAY,))
            db.execute("INSERT INTO favorite_history VALUES(71,?,600)",(NOW-65*DAY,))
        state = insights.trend(self.cross,dict(nid=["71"],compare=["ex:2","nh:72"],days=["30"]),NOW)
        self.assertEqual(len(state["comparisons"]),2)
        stats = state["metrics"]["nh"]
        self.assertEqual([stats["first"][i]["count"] for i in (1,7,30)],[111,250,600])
        self.assertEqual(stats["thresholds"][1000]["seconds"],94*DAY)
        self.assertEqual(state["ranks"]["nh"],[dict(at=NOW-DAY,count=2),dict(at=NOW,count=2)])
        self.assertEqual(stats["speeds"][6]["speed"],100)
        # The Beijing day before yesterday closes at 04:00, yesterday at 22:00.
        # A 42-hour gap is not a daily change. Today so far is the 22:00 -> 04:00 gain.
        self.assertEqual([(p["start"],p["count"]) for p in stats["daily"]],[(NOW-6*HOUR,600)])
        self.assertRaises(ValueError,insights.trend,self.cross,dict(nid=["71"],compare=["ex:1"]),NOW)
        self.assertRaises(ValueError,insights.trend,self.cross,dict(nid=["71"],compare=["nh:71"]*5),NOW)

    def test_signed_input_and_immutable_snapshot(self):
        self.readings()
        with self.cross.connection() as db:
            row = daily_rank.build(db,"nh",NOW)
            self.assertTrue(sync_channels._valid("nh_daily",row))
            for invalid in ([NOW+1,0], [NOW,0,1,1,NOW,[[71,NOW,10,NOW,0]]],
                            [NOW,0,3,3,NOW,row[5][::-1]], [NOW,0,3,3,NOW,[row[5][0]]*3]):
                self.assertFalse(sync_channels._valid("nh_daily",invalid))
        with self.catalog.favorites.connection() as db:
            daily_rank.save(db,"nh",row,"subscription")
            daily_rank.save(db,"nh",[NOW,0,0,0,None,[]])
        self.assertEqual(self.board("daily",at=NOW+2*DAY)["date"],daily_rank.date(NOW))
        self.assertEqual(self.board("daily",refresh=1)["settlement"]["origin"],"subscription")
        self.assertIn("nh",insights.reading_quality(self.cross,NOW,"nh"))
        self.assertNotIn("ex",insights.reading_quality(self.cross,NOW,"nh"))
        self.assertNotIn("nh",insights.reading_quality(self.cross,NOW,"ex"))

    def test_manual_backfill_is_local_and_keeps_signed_days(self):
        self.readings()
        before = self.query_n()
        day = daily_rank.backfill(self.cross,dict(site="nh",offset=1),NOW)
        self.assertEqual(day["positive"],2)
        self.assertEqual(day["date"],daily_rank.date(NOW-DAY))
        with self.catalog.favorites.connection() as db:
            db.execute("UPDATE rank_days SET origin='subscription'")
        result=daily_rank.backfill(self.cross,dict(site="nh",offset=1),NOW)
        self.assertFalse(result["saved"])
        self.assertEqual(before,self.query_n())
        for invalid in (dict(site="all",offset=0),dict(site="nh",offset=-1),dict(site="nh",offset=True)):
            self.assertRaises(ValueError,daily_rank.backfill,self.cross,invalid,NOW)

    def query_n(self):
        with closing(sqlite3.connect(self.index.path)) as db:
            return db.execute("SELECT id,stamp,amount FROM favorite_history ORDER BY id,stamp").fetchall()

    def test_personal_hot_preference_feedback_and_no_fake_heat(self):
        import dual_search
        import recommendations
        def get(mode):
            with self.cross.search_reader(self.index.discovery_gate,True) as db:
                return recommendations.recommend(self.cross,db,dict(mode=[mode]),NOW)
        def act(action,**values):
            return recommendations.feedback(self.cross,dict(action=action,**values))
        self.assertEqual(get("hot")["total"],0)
        self.readings()
        with self.catalog.favorites.connection() as db:
            db.execute("DELETE FROM record_status")
        self.board("daily")
        self.assertEqual(get("daily")["total"],3)
        self.assertEqual(get("surge")["total"],2)
        act("tags",tags=["tag:landscape"])
        hot = get("hot")
        self.assertEqual(hot["items"][0]["nid"],72)
        self.assertIn("手动偏好",hot["items"][0]["reasons"][1])
        self.assertTrue(all(i["heat"]["gain"]>0 for i in hot["items"]))
        act("hide",work=-72)
        self.assertNotIn(72,[i["nid"] for i in get("hot")["items"]])
        act("undo",work=-72)
        dual_search.mark(self.cross,[-73],"ignored",search=True)
        self.catalog.favorites.set_tag_blacklist(["tag:landscape"])
        self.assertEqual([i["nid"] for i in get("hot")["items"]],[71])
        self.assertRaises(ValueError,act,"tags",tags=["tag:landscape"])
        self.catalog.favorites.set_tag_blacklist([])
        act("settings",settings=dict(skip_watched=True,skip_saved=True,personalized=False))
        self.assertFalse(get("hot")["personalized"])
        self.assertTrue(all("手动偏好" not in str(i["reasons"]) for i in get("hot")["items"]))
        act("reset")
        self.assertEqual(get("hot")["preferred"],[])
        self.assertRaises(ValueError,get,"unknown")

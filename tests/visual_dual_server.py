"""Local-only UI fixture using invented titles, observations and placeholder covers."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import threading
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app import Catalog, Server
from test_desktop import make_library
from test_nh_collector import source
import nh_api
import nh_catalog
import daily_rank

TITLES = ["白昼航线", "在落雪之前", "琥珀观测站", "风穿过的岛", "小镇来信",
          "北纬三十度", "潮声纪事", "第七次日出", "远行手册", "夜航日记", "海边的小屋", "夏天的信号"]


def library(root):
    data = root/"data"
    now = int(time.time())
    path = make_library(root)
    path.with_name("catalog_info.json").unlink(missing_ok=True)
    languages = ["chinese", "japanese", "english"]
    with closing(sqlite3.connect(path)) as e, e, closing(sqlite3.connect(data/"nh-catalog.sqlite3")) as n, n:
        e.executescript("""DELETE FROM gallery; DELETE FROM tag; DELETE FROM gid_tid;
            ALTER TABLE gallery ADD COLUMN thumb TEXT;""")
        e.executemany("INSERT INTO tag VALUES(?,?)", enumerate(["language:"+l for l in languages]+["artist:studio"],1))
        nh_catalog.prepare_tables(n)
        nh_catalog.title_indexes(n)
        for i in range(1,97):
            title = TITLES[(i-1)%len(TITLES)]+" · 第 "+str((i-1)//len(TITLES)+1)+" 卷"
            if i==1:
                title += "  海岸图书馆特别篇  漫长夏日的最后一班列车"
            pages = i+23
            lang = languages[i%3]
            if i <= 78:
                e.execute("INSERT INTO gallery VALUES(?,?,?,?,?,?,?,?,0,0,0,?)",
                          (i,"abcdef0123",title,"Edition "+str(i),"Manga",now-i*24000,pages,
                           str(round(4.1+(i%9)/10,1)),f"https://ehgt.org/test/{i}.jpg"))
                e.executemany("INSERT INTO gid_tid VALUES(?,?)",[(i,i%3+1),(i,4)])
            if i>58 and i<=78:
                continue
            for nid in [1000+i]+([2000+i] if i in (3,12,15) else []):
                tags = {"artist":["studio"],"language":[lang],"category":["manga"],"tag":["landscape"]}
                n.execute("INSERT INTO works VALUES(?,?,?,?,?,?,?,?)",
                          (nid,nh_catalog.normalize(title),f"edition {i}",pages,lang,"studio","",""))
                n.execute("INSERT INTO nh_details VALUES(?,?,?,?,?,NULL,NULL,?,'active')",
                          (nid,title,"Edition "+str(i),json.dumps(tags),now-i*23000,now))
                if nid != 1096:
                    n.execute("INSERT INTO nh_covers VALUES(?,?)",
                              (nid,f"https://t1.nhentai.net/galleries/{i}/thumb.jpg"))
                if i%9:
                    for d in (35,30,21,14,7,5,3,2,1,0):
                        n.execute("UPDATE nh_details SET favorites=?,checked_at=? WHERE id=?",
                                  (0 if i==2 else 7000-i*43-d*38+(d%2)*61,now-d*86400,nid))
        n.execute("INSERT INTO info SELECT '',count(*),'' FROM works")
    (data/"tag-translations.json").write_text(json.dumps({"data":[
        {"namespace":"language","data":{k:{"name":name} for k,name in zip(languages,("中文","日语","英语"))}},
        {"namespace":"other","data":{"landscape":{"name":"风景"}}}
    ]}),encoding="utf-8")
    catalog=Catalog(path)
    with catalog.favorites.connection() as db:
        db.execute("DELETE FROM favorite_history")
        for i in range(1,79):
            if i%7:
                for d in (35,30,21,14,7,5,3,2,1,0):
                    db.execute("INSERT OR REPLACE INTO favorites VALUES(?,?,?,'exhentai.org','','')",
                               (i, 5000-i*39-d*55+(d%3)*92, now-d*86400))
                db.execute("INSERT INTO rating_counts VALUES(?,?,?,'exhentai.org')",(i,200+i,now))
    return catalog


def sample_heat(catalog):
    """Deterministic three-hour intervals for the optional hot-board walkthrough."""
    end = int(time.time())-120
    with closing(sqlite3.connect(catalog.path.parent/"nh-catalog.sqlite3")) as db,db:
        db.execute("DELETE FROM favorite_history")
        for nid, in db.execute("SELECT id FROM works").fetchall():
            days = 100 if nid%5==0 else 12 if nid==1001 else nid%7+1
            base = 1000+nid%43*60
            readings=[]
            for k in range(min(days,14)*8,-1,-1):
                if nid==1001 and 15<=k<=37:
                    continue
                gain = (days*8-k)*(nid%9+1)+max(0,4-k)**2*(nid%17+1)
                readings.append((nid,end-k*10800,base+gain))
            db.executemany("INSERT INTO favorite_history VALUES(?,?,?)",readings)
            if nid==1001:
                db.executemany("INSERT INTO favorite_history VALUES(?,?,?)",
                    [(nid,end-h*3600,1700 if h==2841 else 500+(3000-h)//4) for h in range(3000,720,-3)])
            db.execute("UPDATE nh_details SET uploaded=?,favorites=?,checked_at=? WHERE id=?",
                       (end-(130 if nid==1001 else days)*86400,readings[-1][2],end,nid))
    with catalog.favorites.connection() as db:
        db.execute("DELETE FROM favorite_history")
        for gid in range(1,79):
            rows=[(gid,end-k*10800,800+(120-k)*(gid%11+2)+max(0,4-k)**2*gid) for k in range(112,-1,-1)]
            db.executemany("INSERT INTO favorite_history VALUES(?,?,?)",rows)
            db.execute("INSERT OR REPLACE INTO favorites VALUES(?,?,?,'exhentai.org','','')",
                       (gid,rows[-1][2],end))


if __name__=="__main__":
    os.environ["EXCATALOG_NO_BACKGROUND_SYNC"]="1"
    with tempfile.TemporaryDirectory(prefix="excatalog-ui-") as temp:
        root=Path(temp)
        catalog=library(root)
        heat = "--heat" in sys.argv
        if heat:
            sample_heat(catalog)
        def cover(url):
            i=int(url.split("/")[-2] if "thumb" in url else url.split("/")[-1].split(".")[0])
            # A cover may be requested by both catalogs concurrently.
            path=root/f"fixture-{i}-{threading.get_ident()}.svg"
            color=("#29635c","#875053","#2e4767","#675783","#ba7252","#52655c")[i%6]
            path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 280">'
                f'<rect width="200" height="280" fill="{color}"/><circle cx="{i%5*30+35}" cy="{i%3*25+44}" r="35" fill="#f4deb7"/>'
                f'<path d="M0 185L{i%4*35+28} 100L200 215V280H0" fill="#151921" opacity=".24"/>'
                '<path d="M0 230L145 149L200 227V280H0" fill="#1b2435" opacity=".4"/>'
                f'<text fill="white" x="20" y="246" font-size="21">{TITLES[(i-1)%12]}</text>'
                f'<text fill="#ffffff" opacity=".75" x="20" y="265" font-size="10">测试样本 · {i:03d}</text></svg>',encoding="utf-8")
            return path,"image/svg+xml"
        def fixture(path,key,network):
            if path=="galleries/1096":
                return dict(id=1096,thumbnail={"path":"/galleries/96/thumb.jpg"})
            return source(path,key,network)

        with Server(("127.0.0.1",0),catalog) as server, patch.object(nh_api,"fetch",fixture):
            for cache in (server.cover_cache,server.nh_covers):
                cache.get=cover
                cache.info=lambda url:dict(status="ok")
            server.cross.start()
            server.cross.thread.join()
            assert server.cross.state["ready"],server.cross.state
            if heat:
                for site in ("nh","ex"):
                    for i in range(7):
                        daily_rank.ensure(server.cross,site,daily_rank.cutoff(time.time())-i*86400)
            threading.Thread(target=server.serve_forever,daemon=True).start()
            print("http://127.0.0.1:"+str(server.server_port),flush=True)
            sys.stdin.readline()
            server.shutdown()

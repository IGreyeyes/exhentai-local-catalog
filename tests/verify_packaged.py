"""Run the shipped exe with Python removed from PATH and isolated test data."""

from contextlib import closing
from compression import zstd
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
from test_desktop import make_library
from client_version import APP_VERSION
from favorites import FavoriteStore
from nacl.signing import SigningKey
from sync_publisher import Publisher, DEFAULTS


def verify(program_directory=None):
    exe = (Path(program_directory) if program_directory else PROJECT / "dist" / "ExCatalog") / "ExCatalog.exe"
    environment = os.environ.copy()
    environment["EXCATALOG_NO_BACKGROUND_SYNC"] = "1"
    windows = environment.get("SYSTEMROOT", environment.get("SystemRoot", r"C:\Windows"))
    environment["PATH"] = str(Path(windows) / "System32")
    environment.pop("PYTHONHOME", None)
    environment.pop("PYTHONPATH", None)
    report_path = PROJECT / "logs" / "desktop-exe-check.json"
    report_path.parent.mkdir(parents=True,exist_ok=True)
    first_run_report = report_path.with_name("desktop-first-run-check.json")
    result = subprocess.run([str(exe), "--verify-first-run", str(first_run_report)], env=environment, creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
    first_run = json.loads(first_run_report.read_text(encoding="utf-8"))
    if result.returncode or not first_run.get("passed") or not first_run.get("frozen"):
        raise AssertionError(first_run)
    with tempfile.TemporaryDirectory(prefix="excatalog-desktop-check-",dir=PROJECT / "logs") as directory:
        for expected_search in ("thumbnails","compact"):
            # Background WebView2 throttles timers across the full multi-page run.
            # Individual navigation and JavaScript checks retain their own deadlines.
            result = subprocess.run([str(exe), "--verify-desktop", str(report_path), directory], env=environment, creationflags=subprocess.CREATE_NO_WINDOW, timeout=75)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            expected = "thumbnails"
            if result.returncode or not report.get("passed") or not report.get("frozen") or report.get("initial_rendered_view") != expected or report.get("initial_search_rendered_view") != expected_search:
                raise AssertionError(report)
        report["desktop_restart"] = "separate private WebView2 processes restore independent search compact and record thumbnail views from the database"
    opener = build_opener(ProxyHandler({}))
    with tempfile.TemporaryDirectory(prefix="packaged-service-", dir=PROJECT / "logs") as directory:
        root = Path(directory).resolve()
        if not root.is_relative_to((PROJECT / "logs").resolve()):
            raise AssertionError("Unexpected temporary directory")
        database = make_library(root)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE gallery SET posted=? WHERE gid=1", (int(time.time())-2*86400,))
        before = hashlib.sha256(database.read_bytes()).digest()
        process = subprocess.Popen([str(exe), "--data-root", str(root), "--serve", "--port", "0"], env=environment, creationflags=subprocess.CREATE_NO_WINDOW)
        runtime = None
        base = None
        def get(path):
            with opener.open(base + path, timeout=10) as response:
                return json.load(response)
        def post(path, payload, token):
            request = Request(base + path, data=json.dumps(payload).encode(), headers={"Content-Type":"application/json", "X-Catalog-Token":token}, method="POST")
            with opener.open(request, timeout=30) as response:
                return json.load(response)
        def wait_task(task):
            deadline=time.monotonic()+40
            while time.monotonic()<deadline:
                state=get('/api/maintenance')
                finished=next((item for item in state.get('recent_tasks',[]) if item['id']==task['requested_id']),None)
                if finished:
                    if finished['phase']!='completed':raise AssertionError(finished['message'])
                    return state
                time.sleep(0.1)
            raise TimeoutError('Packaged maintenance did not complete')
        def archive_with_new_record(gid):
            incoming=root/f'incoming-{gid}.sqlite3'
            shutil.copy2(database,incoming)
            with closing(sqlite3.connect(incoming)) as db:
                db.execute("INSERT INTO gallery VALUES (?,'abcdef0123','Packaged update test','','Non-H',?,10,'4.0',0,0,0)",(gid,gid))
                db.execute('INSERT INTO gid_tid VALUES(?,1)',(gid,))
                db.commit()
            (root/'e-hentai.db.zstd').write_bytes(zstd.compress(incoming.read_bytes()))
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                markers = list((root / "logs").glob("server-*.json"))
                if markers:
                    try:
                        runtime = json.loads(markers[0].read_text(encoding="utf-8"))
                        break
                    except json.JSONDecodeError:
                        pass
                if process.poll() is not None:
                    raise RuntimeError("Packaged service failed to start")
                time.sleep(0.1)
            if runtime is None:
                raise TimeoutError("Packaged service did not start")
            base = f"http://127.0.0.1:{runtime['port']}"
            token = get("/api/status")["action_token"]
            if get("/api/collector/diagnostics") != {"events": [], "more": False, "warning": ""}:
                raise AssertionError("A fresh isolated library should have an empty journal")
            performance = get("/api/collector/performance?hours=6")
            if performance["chart"] or performance["guard"]["enabled"] or len(performance["windows"]) != 3:
                raise AssertionError("Unexpected initial performance history or protection policy")
            policy = {"enabled": True, "threshold_ms": 1800}
            post("/api/collector/performance", policy, token)
            if get("/api/collector")["performance"]["guard"] != policy:
                raise AssertionError("Packaged collection monitor did not apply its guard policy")
            post("/api/collector/performance", performance["guard"], token)
            for name in ("collector-performance.css", "collector-performance.js"):
                with opener.open(base + "/" + name, timeout=10) as response:
                    if b"collector-performance" not in response.read():
                        raise AssertionError("Missing collection monitor assets")
            with opener.open(base + "/", timeout=10) as response:
                page = response.read()
                if b'id="collector-diagnostics"' not in page or b'id="collector-performance"' not in page:
                    raise AssertionError("Missing collector diagnostics UI")
            network = get("/api/network")
            if network["enabled"] or network["has_password"] or network["fallback"] != "system":
                raise AssertionError("Packaged proxy must start with system defaults and no credentials")
            settings = {key: network[key] for key in ("enabled", "fallback", "host", "port", "username", "domains")}
            settings.update(fallback="direct", password="test-packaged-proxy-password", username="test-packaged-proxy-user")
            saved_network = post("/api/network/settings", settings, token)
            if "password" in saved_network or not saved_network["has_password"] or saved_network["fallback"] != "direct":
                raise AssertionError("Packaged proxy persistence or password redaction failed")
            encrypted = (root / "data" / "network-settings.ehproxy").read_bytes()
            if b"test-packaged-proxy-password" in encrypted or b"test-packaged-proxy-user" in encrypted:
                raise AssertionError("Packaged proxy preferences were not encrypted")
            for asset in ("network-settings.js", "network-settings.css", "cover-retry.js", "tag-suggestions.js",
                          "tags.js", "tags.css", "nh-collector", "nh-collector.css", "nh-collector.js", "smart-collection.js",
                          "matches", "ranking", "trends", "trends.js", "insights.js", "dual.css", "insights.css",
                          "review.js", "review-dialog.js", "review.css", "discovery.js", "library-tools.js",
                          "discovery.css", "creator", "recommendations", "alerts", "following", "folders", "statistics"):
                with opener.open(base + "/" + asset, timeout=10) as response:
                    if response.status != 200 or not response.read():
                        raise AssertionError(f"Packaged asset missing: {asset}")
            if get("/api/cross/review")["ready"] or get("/api/cross/history")["total"] or get("/api/cross/batch")["busy"]:
                raise AssertionError("An isolated first run cannot have personal decisions or an active review")
            report["review"] = "review assets, idle status and empty private history"
            private = "/api/discovery/"
            if get(private+"recommendations")["total"] or get(private+"statistics")["states"] != {"watched":1}:
                raise AssertionError("The clean fixture's one watched work must be excluded by default")
            key = post(private+"folders",dict(action="create",name="Sample folder"),token)["id"]
            post(private+"folders",dict(action="add",folders=[key],works=[1]),token)
            if get(f"/api/search?site=ex&folder={key}")["total"]!=1:
                raise AssertionError("E-only folder scope failed")
            archive = post(private+"export",{},token)
            post(private+"folders",dict(action="delete",id=key),token)
            if post(private+"folders",dict(action="import",archive=archive),token)["inserted"]!=1:
                raise AssertionError("Private folder roundtrip failed")
            preset = post("/api/search/library",dict(action="save",name="English",query="tag=language:english"),token)
            ref = preset["saved"][0]["id"]
            post(private+"alerts",dict(action="watch",ref=ref,enabled=True),token)
            timeout = time.monotonic()+8
            while not get(private+"rules")["rules"][0]["checked"]:
                if time.monotonic() > timeout:
                    raise AssertionError("Initial discovery baseline did not finish")
                time.sleep(.05)
            if get(private+"alerts")["unread"]:
                raise AssertionError("Baseline sent historical alerts")
            post("/api/search/library",dict(action="remove",id=ref),token)
            report["discovery"] = "E-only folder search and export/import, reading summary and saved filter baseline"
            nh = get("/api/nh/collector")
            if nh["plan"]["tiered"] or nh["plan"]["quick"]!=7 or nh["plan"]["daily"]!=45 or nh["plan"]["weekly"]!=90:
                raise AssertionError("Layered collection must be opt-in with the documented windows")
            for board in ("live","surge","potential","daily","revival","rate"):
                hot = get("/api/ranking?site=ex&board="+board)
                if hot["board"]!=board or "participants" not in hot:
                    raise AssertionError("Packaged ranking was unavailable")
            if "ex" not in get("/api/trend?gid=1")["metrics"]:
                raise AssertionError("Packaged trend statistics missing")
            if get(private+"recommendations?mode=hot")["total"]:
                raise AssertionError("A single reading cannot establish positive growth")
            if post("/api/ranking/backfill",dict(site="ex",offset=1),token)["positive"]:
                raise AssertionError("An empty day cannot have positive growth")
            report["hot_rankings"]="opt-in layered plan, E-only charts, verified empty rankings and local backfill"
            if nh["job"] or nh["scheduled"] or nh["busy"] or nh["has_key"]:
                raise AssertionError("N tasks must not start on a new client")
            post("/api/nh/collector", {"action":"configure", "interval":7, "batch":60}, token)
            if get("/api/nh/collector")["interval"] != 7:
                raise AssertionError("N collection settings were not applied")
            post("/api/nh/collector", {"action":"windows", "daily":4, "weekly":18}, token)
            windows = get("/api/nh/collector")
            if windows["windows"] != {"week":4,"month":18} or windows["scheduled"] or windows["busy"]:
                raise AssertionError("Custom N windows must be saved without starting collection")
            report["nh_collector"] = "packaged assets, idle status and collector settings"
            suggestions = {"show_prefix": False, "hidden_namespaces": ["language"]}
            post("/api/preferences", {"tag_suggestions": suggestions}, token)
            if get("/api/preferences")["tag_suggestions"] != suggestions:
                raise AssertionError("Packaged tag suggestion settings were not saved")
            if get("/api/tags?q=eng&hide_namespace=language")["items"] or get("/api/tags?q=eng")["items"] != ["language:english"]:
                raise AssertionError("Packaged tag suggestion category filter failed")
            directory_tags = get("/api/tags/browse?sort=az&initial=E")
            if [(entry["tag"], entry["count"]) for entry in directory_tags["items"]] != [("language:english", 1)]:
                raise AssertionError("Packaged tag directory must include hidden suggestions and counts")
            if post("/api/covers/retry", {}, token) != {"cleared": 0, "waiting": 0}:
                raise AssertionError("Packaged cover retry API failed")
            for page in ("/", "/records", "/maintenance"):
                with opener.open(base + page, timeout=10) as response:
                    page_body = response.read()
                    if b'id="cover-retry"' not in page_body:
                        raise AssertionError("Packaged cover retry button missing")
                    if page == "/maintenance" and (b'value="cover"' not in page_body or b'id="network-cover-url"' not in page_body):
                        raise AssertionError("Packaged cover connection test is missing")
                    if page == "/maintenance" and any(marker not in page_body for marker in (
                        b'id="catalog-run"',b'id="catalog-local-run"',b'id="catalog-cancel"',b'id="catalog-download"',
                        b'id="nh-archive"',b'id="nh-apply"',b'id="nh-sync-link"',
                        b'id="favorites-operation"',b'id="favorites-phase"',b'id="favorites-progress"')):
                        raise AssertionError("Packaged download guide or merge feedback is missing")
            report["cover_retry"] = "retry API, script and all three page controls included"
            cloud = get("/api/cloud-sync")
            if not cloud["official"] or cloud["admin"] or not cloud["check"] or cloud["automatic"] or "upload_enabled" in cloud:
                raise AssertionError("Fresh client must check only and never offer uploads")
            with opener.open(base+"/cloud-sync.js",timeout=10) as response:
                if response.status != 200 or b"cloud-sync/" not in response.read():
                    raise AssertionError("Packaged cloud sync UI script is missing")
            with opener.open(base+"/maintenance",timeout=10) as response:
                maintenance=response.read()
                if b'id="sync-bar"' not in maintenance:
                    raise AssertionError("Packaged sync progress display is missing")
                if maintenance.index(b'id="cloud-sync-section"')>maintenance.index(b'id="backup-section"'):
                    raise AssertionError("Subscription section must appear above backups")
            with opener.open(base+"/contact",timeout=10) as response:
                contact=response.read()
                if b'id="contact-qq-qr"' not in contact or b'1127148424' not in contact:
                    raise AssertionError("Packaged contact page is missing")
            with opener.open(base+"/changelog",timeout=10) as response:
                history_page=response.read()
                if b'id="history-list"' not in history_page or b'/release-notes.js' not in history_page:
                    raise AssertionError("Packaged complete release history page is missing")
            history=get('/api/release-history')
            if history['current_version'] != APP_VERSION:
                raise AssertionError('Packaged client version does not match this release')
            if get('/api/collector')['auto_pause_enabled'] or get('/api/collector')['schedule'] is not None:
                raise AssertionError('Packaged collector must start with scheduled breaks disabled')
            if nh.get("sample_timer") or get("/api/collector")["next_sample"]:
                raise AssertionError("Daily samples must not be armed by startup")
            if get("/api/nh/diagnostics")["events"]:
                raise AssertionError("The clean N library should have no diagnostic events")
            if not post("/api/maintenance/rating-check",{},token)["present"]:
                raise AssertionError("The initial catalog should have its rating index")
            quality = get("/api/reading-quality")["ex"]
            if quality["known"]!=1 or quality["missing"] or get("/api/search/count?ex_updated=missing")["total"]:
                raise AssertionError("Packaged quality and missing-read filter disagree")
            post("/api/collector/settings",dict(host="e-hentai.org",collection_mode="smart",
                                                smart=dict(target="missing")),token)
            smart = post("/api/collector/preview",{},token)
            if smart["pending"] or smart["skipped"]!=1 or get("/api/collector")["busy"]:
                raise AssertionError("Smart preview must skip valid readings without any source requests")
            report["smart_collection"] = "off by default, local preview, diagnostics, quality, rating index and missing filter passed"
            post('/api/collector/settings', {'host':'e-hentai.org','collection_mode':'recent',
                                             'recent_days':4,'skip_existing':True}, token)
            recent = post('/api/collector/preview', {}, token)
            if recent['query'].get('recent_days') != ['4'] or (recent['pending'],recent['refresh_count']) != (1,1):
                raise AssertionError("Packaged recent preview must include fresh cached works")
            report['recent_windows'] = 'N daily and weekly windows saved, E/EX cached work in manual refresh preview'
            configured=post('/api/collector/settings',{'host':'e-hentai.org','collection_mode':'rating_full','rating_priority':False,'skip_existing':True},token)
            if configured['collection_mode']!='rating_full' or not configured['rating_priority']:
                raise AssertionError('Packaged full-library rating mode is unavailable')
            preview=post('/api/collector/preview',{},token)
            if preview['query'].get('scope')!=['library'] or (preview['total'],preview['pending'],preview['skipped'])!=(1,0,1):
                raise AssertionError('Packaged library preview must work without a search and honor cached data')
            completed=post('/api/collector/start',{'preview_id':preview['preview_id']},token)
            if completed['job']['state']!='completed' or completed['job']['cached']!=1:
                raise AssertionError('Packaged cached-only library plan should complete without source requests')
            report['rating_library']='empty-query full-library preview, fixed rating order and cached-only confirmation passed'
            if not any(item['version']=='1.1.10' for item in history['entries']) or not any(item['version']==history['current_version'] for item in history['entries']):
                raise AssertionError("Packaged offline history is incomplete")
            with opener.open(base+"/qq-group-qr.png",timeout=10) as response:
                if response.headers.get_content_type()!='image/png' or response.read()!=(PROJECT/'static'/'qq-group-qr.png').read_bytes():
                    raise AssertionError("Packaged QQ QR image differs from the supplied asset")
            if get("/api/search?tag=language%3Aenglish")["total"] != 1:
                raise AssertionError("Packaged search failed")
            page_request = Request(base+"/api/search?site=ex",headers={"X-Search-View":"page"})
            with opener.open(page_request,timeout=10) as response:
                first = json.load(response)
            stats = get("/api/search/coverage?site=ex")
            if not (first["items"] and first["total"]==stats["total"]==1 and
                    first.get("coverage_pending") and stats["favorite_coverage"]["known"]==1):
                raise AssertionError("Packaged page and coverage queries disagree")
            or_result = get("/api/search?tag=language%3Aenglish&tag_mode=or")
            if or_result['total'] != 1 or or_result['tag_mode'] != 'or':
                raise AssertionError('Packaged OR search failed')
            interval_settings = post('/api/collector/settings', {'host':'e-hentai.org','interval':0.75}, token)
            if interval_settings['interval'] != 0.75 or get('/api/collector')['interval'] != 0.75:
                raise AssertionError('Packaged custom collection interval failed')
            scheduled = post('/api/collector/settings', {'host':'e-hentai.org','auto_pause_enabled':True,'auto_pause_work_minutes':12.5,'auto_pause_rest_minutes':0.1}, token)
            if (scheduled['auto_pause_enabled'],scheduled['auto_pause_work_minutes'],scheduled['auto_pause_rest_minutes']) != (True,12.5,0.1) or scheduled['schedule'] is not None:
                raise AssertionError('Packaged scheduled break settings failed or started collecting without confirmation')
            for asset, marker in (('collector.js', b'renderSchedule'), ('', b'id="collector-auto-pause-feedback"'), ('', b'id="collector-schedule-status"')):
                with opener.open(base+'/'+asset,timeout=10) as response:
                    if marker not in response.read():
                        raise AssertionError('Packaged scheduled break controls or feedback are missing')
            report['auto_pause'] = 'disabled default, custom work/rest settings, no implicit collection and countdown/feedback assets passed'
            if scheduled['auto_resume_rate_limit'] or scheduled['rate_limit_recovery'] is not None:
                raise AssertionError('Packaged rate-limit recovery must start disabled')
            recovery = post('/api/collector/settings', {'host':'e-hentai.org','auto_resume_rate_limit':True}, token)
            if not recovery['auto_resume_rate_limit'] or recovery['rate_limit_recovery'] is not None or recovery['busy']:
                raise AssertionError('Packaged rate-limit setting failed or implicitly started collection')
            for asset, marker in (('collector.js', b'renderRateLimitRecovery'), ('', b'id="collector-auto-resume-rate-limit"'), ('', b'id="collector-rate-limit-status"')):
                with opener.open(base+'/'+asset, timeout=10) as response:
                    if marker not in response.read():
                        raise AssertionError('Packaged rate-limit controls or feedback are missing')
            report['rate_limit_recovery'] = 'disabled default, opt-in setting, no implicit collection and recovery feedback assets passed'
            monitor = get('/api/server-status')
            settings = monitor['settings']
            if any(settings[key] for key in ('notify', 'recover_ex', 'recover_nh')):
                raise AssertionError('A new profile must not activate retries or notifications')
            if not monitor['resources']['disk'] or monitor['publication']['available']:
                raise AssertionError('Local status did not load or exposed an unexpected publisher')
            post('/api/server-status', {'settings':dict(settings, recover_nh=True, attempts=1, minutes=2)}, token)
            if not get('/api/server-status')['settings']['recover_nh'] or get('/api/nh/collector')['busy']:
                raise AssertionError('Saving recovery preferences must not start collection')
            post('/api/server-status', {'settings':settings}, token)
            for asset, marker in (('server-status', b'id="policy-fields"'), ('server-status.js', b'drawTask'),
                                  ('server-status.css', b'm-panel'), ('nh-collector', b'id="retry-tags"'),
                                  ('nh-collector.js', b'/api/nh/repair-dates')):
                with opener.open(base+'/'+asset,timeout=10) as response:
                    if marker not in response.read():
                        raise AssertionError('Missing monitor or queue controls in packaged client')
            report['server_status']='local metrics, opt-in, offline defaults and date/tag controls passed'
            for asset, marker in (('collector.js', b'renderVerificationElapsed'), ('', b'id="collector-verification-elapsed"')):
                with opener.open(base+'/'+asset, timeout=10) as response:
                    if marker not in response.read():
                        raise AssertionError('Packaged source verification feedback is missing')
            report['source_verification_feedback'] = 'elapsed time and timeout feedback assets included'
            for asset, marker in (('app.js', b'catalog-search-session-v1'), ('collector.js', b'matchesSavedTask'), ('', b'id="collector-custom-interval"')):
                with opener.open(base+'/'+asset, timeout=10) as response:
                    if marker not in response.read():
                        raise AssertionError('Packaged search recovery or custom interval asset missing')
            report['search_workflow'] = 'OR search, custom interval and search/task recovery assets included'
            task = post("/api/maintenance/backup", {"include_catalog":False}, token)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                state = get("/api/maintenance")
                finished = next((item for item in state.get("recent_tasks", []) if item["id"] == task["requested_id"]), None)
                if finished:
                    if finished["phase"] != "completed":
                        raise AssertionError(finished["message"])
                    break
                time.sleep(0.1)
            else:
                raise TimeoutError("Packaged backup did not complete")
            backups = list((root / "backups").glob("*/manifest.json"))
            backup = backups[0].parent
            if not (backup / "ExCatalog.exe").is_file() or not (backup / "_internal" / "python314.dll").is_file():
                raise AssertionError("Backup is missing the packaged runtime")
            if hashlib.sha256(database.read_bytes()).digest()!=before:
                raise AssertionError('Packaged search or backup modified the catalog')
            for gid,create_backup in ((2,False),(3,True)):
                archive_with_new_record(gid)
                settings=post('/api/maintenance/catalog-settings',{'catalog_backup':create_backup},token)
                if not settings['online_catalog'] or settings['settings']['catalog_backup']!=create_backup:
                    raise AssertionError("Packaged catalog controls are not enabled")
                state=wait_task(post('/api/maintenance/catalog-local',{},token))
                if state['catalog_info']['gallery_count']!=gid or get('/api/search?tag=language%3Aenglish')['total']!=gid:
                    raise AssertionError('Packaged catalog update did not become active')
                if state['backup_summary']['total']!=(2 if create_backup else 1):
                    raise AssertionError('Packaged backup inventory is wrong')
                saved=state['result']['backup']
                if bool(saved)!=create_backup:raise AssertionError('Packaged backup choice was not respected')
                if saved:
                    with closing(sqlite3.connect(Path(saved['path'])/'data/catalog.sqlite3')) as db:
                        if db.execute('SELECT COUNT(*) FROM gallery').fetchone()[0]!=2:
                            raise AssertionError('Protection backup does not contain the previous catalog')
                state=wait_task(post('/api/maintenance/catalog-local',{},token))
                last=next(task for task in reversed(state['catalog_tasks']) if task['kind']=='catalog-local' and task['result'].get('new'))
                if not state['result']['same_archive'] or last['result']['backup']!=saved:
                    raise AssertionError('Recheck lost the packaged application result')
            snapshot = post('/api/maintenance/favorites-export', {}, token)
            if snapshot['version']!=3 or snapshot['failures']!=[]:
                raise AssertionError('Packaged snapshot must include a portable failure list')
            snapshot['records'].append({'gid':999, 'favorite_count':456, 'checked_at':1712345678, 'source':'e-hentai.org', 'collector_id':'', 'collector_name':''})
            snapshot['failures'].append({'gid':998,'token':'abcdef0123','source':'e-hentai.org','failed_at':1712345679,'attempts':3,'reason':'network'})
            request = Request(base+'/api/maintenance/favorites-prepare', data=json.dumps(snapshot).encode(), headers={'Content-Type':'application/octet-stream', 'X-Catalog-Token':token}, method='POST')
            with opener.open(request, timeout=10) as response:
                task = json.load(response)
            state = wait_task(task)
            state = wait_task(post('/api/maintenance/favorites-import', {'prepared_id':state['prepared_favorites']['id']}, token))
            imported = state['result']
            if not imported['message'].startswith('合并成功：'):
                raise AssertionError('Packaged merge does not report actual success')
            if imported['summary']['added'] != 1 or imported['summary']['failures']['added']!=1 or imported['backup']['include_catalog']:
                raise AssertionError('Packaged favorites import did not create a light protection backup')
            failed=get('/api/records?collection=failed')['items']
            if len(failed)!=1 or failed[0]['gid']!=998 or failed[0]['source_url']!='https://e-hentai.org/g/998/abcdef0123/':
                raise AssertionError('Packaged failure import did not preserve the missing-work source link')
            exported=post('/api/maintenance/favorites-export',{},token)
            if exported['failures']!=snapshot['failures']:
                raise AssertionError('Packaged failure export did not retain original timestamps and attempts')
            with closing(sqlite3.connect(Path(imported['backup']['path'])/'data/favorites.sqlite3')) as db:
                if db.execute('SELECT COUNT(*) FROM favorites WHERE gid=999').fetchone()[0] != 0 or db.execute('SELECT favorite_count FROM favorites WHERE gid=1').fetchone()[0] != 123:
                    raise AssertionError('Import backup must contain the original favorites before merging')
            source = FavoriteStore(root/"fixture.sqlite3")
            source.save(997, 555, "e-hentai.org", 33)
            publisher = Publisher(root/"publication", lambda:source, SigningKey.generate())
            try:
                publisher.start("publish")
                publisher.worker.join(10)
                publisher.configure(dict(DEFAULTS, enabled=True))
                endpoint = f"http://127.0.0.1:{publisher.downloads.http.server_port}#"+publisher.status()["public_key"]
                post("/api/cloud-sync/settings",dict(endpoint=endpoint,check=True,automatic=False,failures=True),token)
                post("/api/cloud-sync/now",{},token)
                deadline = time.monotonic()+20
                while time.monotonic() < deadline:
                    state=get("/api/cloud-sync")
                    if not state["running"]:
                        break
                    time.sleep(.1)
                if state["phase"]!="done" or state["local"]["added"]!=1:
                    raise AssertionError(state["message"])
                report["subscription"]="signed mock publication downloaded, verified and merged by packaged executable"
            finally:
                publisher.close()
            stop = Request(base + "/api/shutdown", data=b"", headers={"X-Local-Token":runtime["token"]}, method="POST")
            with opener.open(stop, timeout=10) as response:
                json.load(response)
            if process.wait(timeout=10) != 0:
                raise AssertionError("Packaged service did not exit cleanly")
            with closing(sqlite3.connect(database)) as db:
                if db.execute('SELECT COUNT(*) FROM gallery').fetchone()[0]!=3:
                    raise AssertionError('Packaged catalog update was not saved')
            with closing(sqlite3.connect(root / "data" / "favorites.sqlite3")) as db:
                if db.execute("SELECT favorite_count,rating_count FROM favorites JOIN rating_counts USING(gid) WHERE gid=997").fetchone() != (555,33):
                    raise AssertionError("Verified subscription was not persisted")
                if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("SELECT favorite_count FROM favorites WHERE gid=1").fetchone()[0] != 123 or db.execute("SELECT state FROM record_status WHERE gid=1").fetchone()[0] != "watched":
                    raise AssertionError("Personal records changed")
                if db.execute('SELECT favorite_count,checked_at FROM favorites WHERE gid=999').fetchone() != (456,1712345678):
                    raise AssertionError('Packaged favorites import did not persist the new count and original timestamp')
                if db.execute('SELECT failed_at,attempts,job_id FROM collection_failures WHERE gid=998').fetchone()!=(1712345679,3,0):
                    raise AssertionError('Packaged imported failure did not persist independently from task queues')
            report['failure_transfer']='v3 success/failure import with protection backup, missing-work link, stable re-export and original failure timestamp passed'
            report["packaged_service"] = "version, search, runtime backup, direct and full-backup catalog updates, inventory, recheck results, favorites import with protection backup, graceful shutdown and record preservation passed"
            report["python_on_path"] = False
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            if process.poll() is None:
                # This is only our process with a disposable fixture, never a user's service.
                process.terminate()
                process.wait(timeout=10)
            if sys.exception() is not None:
                for name in ('desktop-output.log','desktop.log'):
                    diagnostic=root/'logs'/name
                    if diagnostic.is_file():
                        shutil.copy2(diagnostic,PROJECT/'logs'/('packaged-check-failure-'+name))
    print("Packaged WebView2 and service checks passed with Python removed from PATH.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program-directory", type=Path)
    verify(parser.parse_args().program_directory)

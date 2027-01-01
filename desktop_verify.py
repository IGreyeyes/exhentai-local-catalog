"""Exercise the actual packaged WebView2 against an isolated miniature library."""

from contextlib import closing, nullcontext, redirect_stdout
from pathlib import Path
import base64
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import faulthandler
import traceback


def verify_first_run(report_path):
    """Check the real startup window, missing-file retry, and archive preparation."""
    import webview
    from compression import zstd
    from unittest.mock import patch
    from desktop import open_desktop
    from first_run import CATALOG_DOWNLOAD_URL
    report_path = report_path.resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {"passed": False, "frozen": bool(getattr(sys, "frozen", False)), "checks": []}
    original_create, original_start = webview.create_window, webview.start
    windows = []
    opened = []
    def create(*args, **kwargs):
        kwargs["hidden"] = True
        window = original_create(*args, **kwargs)
        windows.append((window, kwargs["js_api"]))
        return window

    with tempfile.TemporaryDirectory(prefix="excatalog-first-run-") as directory:
        root = Path(directory)
        release_network = threading.Event()

        def verify_stalled_update(window, api):
            from client_version import APP_VERSION, PACKAGE_NAME, REPOSITORY

            def wait_ui(condition):
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    if window.evaluate_js(condition):
                        return
                    time.sleep(0.05)
                raise AssertionError("Update UI did not reach " + condition)

            stalled = threading.Event()
            def stall(request, *, report_route):
                report_route("系统代理")
                stalled.set()
                release_network.wait(20)
                return io.BytesIO(b"")

            updater = api._updates
            wait_ui("!!document.querySelector('#client-check-update:enabled')")
            updater._open = stall
            window.evaluate_js("document.querySelector('#client-check-update').click()")
            assert stalled.wait(3)
            wait_ui("document.querySelector('#client-notes-read').textContent==='取消检查'")
            wait_ui("document.querySelector('#client-update-transfer').textContent==='系统代理'")
            window.evaluate_js("document.querySelector('#client-notes-read').click()")
            wait_ui("document.querySelector('#client-update-title').textContent==='已取消检查'")
            wait_ui("document.querySelector('#client-update-transfer').hidden")
            assert updater.status()["phase"] == "cancelled" and not updater.lock.locked()
            report["checks"].append("cancelled a stalled release check in WebView2 before the connection returned")

            if not report["frozen"]:
                return
            future = ".".join([*APP_VERSION.split(".")[:2], str(int(APP_VERSION.split(".")[2]) + 1)])
            asset = {"name": PACKAGE_NAME, "size": 1, "digest": "sha256:" + "0"*64,
                     "browser_download_url": f"https://github.com/{REPOSITORY}/releases/download/v{future}/{PACKAGE_NAME}"}
            updater._open = lambda *a, **kw: io.BytesIO(json.dumps({"tag_name": "v"+future, "assets": [asset]}).encode())
            window.evaluate_js("document.querySelector('#client-retry-check').click()")
            wait_ui("!document.querySelector('#client-install-update').hidden")
            stalled.clear()
            updater._open = stall
            window.evaluate_js("document.querySelector('#client-install-update').click()")
            assert stalled.wait(3)
            wait_ui("document.querySelector('#client-notes-read').textContent==='取消更新'")
            wait_ui("document.querySelector('#client-update-transfer').textContent.includes('系统代理 · 已下载')")
            report["checks"].append("update dialog shows the active route and download size and clears stale status on cancel")
            assert updater.state["phase"] == "downloading"
            report["closing_with_stalled_download"] = True

        def start_with_check(start, **kwargs):
            def check():
                window, api = windows[0]
                try:
                    start()
                    if not window.events.loaded.wait(20):
                        raise TimeoutError("Missing catalog page did not load")
                    state = window.evaluate_js("({title:document.querySelector('h1').textContent,waiting:!document.querySelector('progress').hidden,path:document.querySelector('.directory').textContent,buttons:document.querySelectorAll('.actions button').length})")
                    assert state == {"title": "未找到数据库", "waiting": False, "path": str(root.resolve()), "buttons": 3}, state
                    assert api._session.server is None
                    report["checks"].append("missing database immediately shows instructions, actual directory, and three actions without loading indefinitely")
                    assert api.open_catalog_download().get("opened")
                    assert api.open_catalog_directory().get("opened")
                    assert opened == [CATALOG_DOWNLOAD_URL, root]
                    reloaded = threading.Event()
                    window.events.loaded += reloaded.set
                    assert api.retry_startup().get("starting")
                    if not reloaded.wait(20):
                        raise TimeoutError("Missing-file retry did not finish")
                    assert window.evaluate_js("document.querySelector('h1').textContent") == "未找到数据库"
                    report["checks"].append("download and directory actions use fixed targets; retry with no file returns to instructions")
                    source = root / "test-source.sqlite3"
                    with closing(sqlite3.connect(source)) as db:
                        db.executescript("""
                            CREATE TABLE gallery(gid INTEGER PRIMARY KEY,token TEXT,title TEXT,title_jpn TEXT,category TEXT,posted INTEGER,filecount INTEGER,rating TEXT,removed INTEGER DEFAULT 0,replaced INTEGER DEFAULT 0,expunged INTEGER DEFAULT 0);
                            CREATE TABLE tag(id INTEGER PRIMARY KEY,name TEXT UNIQUE);
                            CREATE TABLE gid_tid(gid INTEGER,tid INTEGER);
                            INSERT INTO gallery VALUES(1,'abcdef0123','First run test','','Non-H',1,10,'4.0',0,0,0);
                            INSERT INTO tag VALUES(1,'language:english');
                            INSERT INTO gid_tid VALUES(1,1);
                        """)
                    (root / "e-hentai.db.zstd").write_bytes(zstd.compress(source.read_bytes()))
                    (root / "data").mkdir(exist_ok=True)
                    (root / "data" / "tag-translations.json").write_text('{"data":[]}', encoding="utf-8")
                    api._updates.acknowledge()
                    reloaded.clear()
                    assert api.retry_startup().get("starting")
                    if not reloaded.wait(25):
                        raise TimeoutError("Startup did not continue after adding database")
                    assert window.evaluate_js("!!document.querySelector('#search-form')")
                    assert (root / "data" / "catalog.sqlite3").is_file()
                    assert api._session.server is not None
                    assert "error" in api.retry_startup(), "Main page must not restart the service"
                    report["checks"].append("adding a valid archive and retrying extracts and indexes it, then opens the search page without restarting the application")
                    verify_stalled_update(window, api)
                    report["passed"] = True
                except Exception:
                    report["error"] = traceback.format_exc()
                finally:
                    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                    window.destroy()
            return original_start(check, **kwargs)
        with patch("webview.create_window", side_effect=create), patch("webview.start", side_effect=start_with_check), \
             patch("desktop.webbrowser.open", side_effect=lambda target: opened.append(target) or True), \
             patch("desktop.os.startfile", side_effect=lambda target: opened.append(target)), \
             patch("desktop.ClientUpdater.start_startup_check", return_value={"phase": "failed", "message": "Isolated check"}):
            try:
                open_desktop(root)
                if report.get("closing_with_stalled_download"):
                    updater = windows[0][1]._updates
                    if not updater.lock.acquire(timeout=3):
                        raise AssertionError("Download blocked native window close")
                    updater.lock.release()
                    if updater.status()["phase"] != "cancelled" or updater.workspace is not None:
                        raise AssertionError("Download was not discarded during close")
                    report["checks"].append("closed the native window during a stalled download and removed the temporary files")
            except Exception:
                report["passed"] = False
                report["error"] = traceback.format_exc()
            finally:
                release_network.set()
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["passed"] else 1


def verify_desktop(report_path, fixture_root=None):
    import webview
    from desktop import DesktopApi
    from desktop_service import DesktopSession
    from initialize_catalog import initialize
    from client_version import APP_VERSION
    from unittest.mock import patch
    from urllib.parse import parse_qs, urlsplit
    report_path = report_path.resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = {"passed": False, "frozen": bool(getattr(sys, "frozen", False)), "python": sys.version.split()[0], "checks": []}
    trace_file = report_path.with_suffix(".stack.txt").open("w", encoding="utf-8")
    faulthandler.dump_traceback_later(25, file=trace_file)
    def stage(value):
        report["stage"] = value
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if fixture_root is not None and not fixture_root.resolve().name.startswith("excatalog-desktop-check-"):
        raise ValueError("隔离验证只接受专用临时测试资料目录。")
    fixture = nullcontext(str(fixture_root.resolve())) if fixture_root else tempfile.TemporaryDirectory(prefix="excatalog-desktop-check-")
    with fixture as directory:
        root = Path(directory)
        data = root / "data"
        data.mkdir(parents=True, exist_ok=True)
        import tkinter
        picker = tkinter.Tk()
        picker.withdraw()
        picker.destroy()
        report["checks"].append("bundled Tk file-dialog runtime initializes")
        database = data / "catalog.sqlite3"
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS gallery(gid INTEGER PRIMARY KEY,token TEXT,title TEXT,title_jpn TEXT,category TEXT,posted INTEGER,filecount INTEGER,rating TEXT,removed INTEGER DEFAULT 0,replaced INTEGER DEFAULT 0,expunged INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS tag(id INTEGER PRIMARY KEY,name TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS gid_tid(gid INTEGER,tid INTEGER,PRIMARY KEY(gid,tid));
                INSERT OR IGNORE INTO gallery VALUES(1,'abcdef0123','Desktop verification','','Non-H',1,10,'4.0',0,0,0);
                INSERT OR IGNORE INTO tag VALUES(1,'language:english');
                INSERT OR IGNORE INTO gid_tid VALUES(1,1);
            """)
        with redirect_stdout(io.StringIO()):
            initialize(database)
        (data / "tag-translations.json").write_text(json.dumps({"data":[{"namespace":"language","data":{"english":{"name":"英语"}}}]}), encoding="utf-8")
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        import nh_catalog
        with closing(sqlite3.connect(data / "nh-catalog.sqlite3")) as native, native:
            nh_catalog.prepare_tables(native)
            nh_catalog.title_indexes(native)
            native.execute("INSERT OR IGNORE INTO works VALUES(21,'desktop verification','',10,'english','','','')")
            native.execute("DELETE FROM info")
            native.execute("INSERT INTO info VALUES('',1,'')")
            stamp = int(time.time())
            for offset, count in ((86400,12),(0,19)):
                native.execute("""INSERT OR REPLACE INTO nh_details
                    VALUES(21,'Desktop verification','','{}',?, ?, ?, ?, 'active')""",
                    (stamp-172800, count, stamp-offset, stamp-offset))
        session = DesktopSession(root)
        url = session.start(lambda message: None)
        session.server.catalog.favorites.save(1, 123, "exhentai.org", 30)
        nh_catalog.bind(session.server.catalog,dict(gid=1,id=21))
        cross = session.server.cross
        cross.tick()
        if cross.thread:
            cross.thread.join(10)
        cross.override_changed()
        if not cross.state["ready"] or cross.state["manual"] != 1:
            raise AssertionError("Packaged cross-catalog index unavailable")
        api = DesktopApi(session)
        startup_requests=[]
        def mock_release(request,**kwargs):
            startup_requests.append(request.full_url)
            return io.BytesIO(json.dumps({"tag_name":APP_VERSION,"body":"隔离验证：当前版本已是最新版。"}).encode())
        api._updates._open=mock_release
        notes_pending = api._updates.info()["show_notes"]
        expected_view = session.server.catalog.favorites.get_record_view() or "thumbnails"
        report["initial_saved_view"] = expected_view
        expected_search_view = session.server.catalog.favorites.get_search_view() or "thumbnails"
        window = webview.create_window("桌面版隔离验证", url=url, js_api=api, width=1360, height=900, hidden=True)
        api._window = window

        def promise(script):
            event = threading.Event()
            value = []
            def done(result):
                value.append(result)
                event.set()
            window.evaluate_js(script, callback=done)
            if not event.wait(20):
                raise TimeoutError("WebView2 JavaScript verification timed out")
            return value[0]

        def check_minimum_rating(page):
            # Both pages contain the same single 4.00 fixture. Check a rating-only
            # query above the boundary, at the boundary, and after clearing it.
            for minimum, expected in (("4.01", 0), ("4", 1), ("", 1)):
                result = promise("""new Promise(resolve=>{
                    const field=document.querySelector('.rating-filter input');
                    const list=document.querySelector('#results, #records-list');
                    field.value=%s;
                    field.dispatchEvent(new Event('input',{bubbles:true}));
                    field.form.requestSubmit();
                    let tries=0;
                    const timer=setInterval(()=>{
                        if(list.getAttribute('aria-busy')==='false'||++tries>100){
                            clearInterval(timer);
                            resolve({count:list.querySelectorAll('.saved-card').length,
                                rating:new URLSearchParams(location.search).get('min_rating')||'',
                                busy:list.getAttribute('aria-busy')});
                        }
                    },50);
                })""" % json.dumps(minimum))
                if result != {"count":expected, "rating":minimum, "busy":"false"}:
                    raise AssertionError((minimum, result))
            report["checks"].append("minimum rating, inclusive boundary and clearing in " + page)

        def capture_page(destination):
            from System import Action, Func, Object, String
            from System.Threading.Tasks import Task
            form = window.gui.BrowserView.instances[window.uid]
            task = form.Invoke(Func[Object](lambda: form.browser.webview.CoreWebView2.CallDevToolsProtocolMethodAsync("Page.captureScreenshot", '{"format":"png","captureBeyondViewport":false}')))
            captured = threading.Event()
            captures = []
            def completed_capture(completed):
                captures.append(str(completed.Result))
                captured.set()
            task.ContinueWith(Action[Task[String]](completed_capture))
            if not captured.wait(10):
                raise TimeoutError("WebView2 screenshot timed out")
            destination.write_bytes(base64.b64decode(json.loads(captures[0])["data"]))

        def check():
            try:
                stage("waiting for WebView2 page")
                if not window.events.loaded.wait(30):
                    raise TimeoutError("WebView2 did not load")
                report["renderer"] = window.gui.renderer
                if report["renderer"] != "edgechromium":
                    raise AssertionError("Embedded renderer is not WebView2")
                for page, selector in (("/", "#search-form"), ("/tags", "#tag-list"), ("/records", "#records-list"),
                                       ("/nh-collector", "#task-title"), ("/server-status", "#policy-form"),
                                       ("/matches", "#match-kind"),
                                       ("/ranking?board=combined", "#rank-list"), ("/trends?nid=21", "#chart"),
                                       ("/contact", "#contact-qq-qr"),
                                       ("/maintenance", "#favorites-export")):
                    stage("loading " + page)
                    if page != "/":
                        window.events.loaded.clear()
                        window.load_url(url + page)
                        if not window.events.loaded.wait(30):
                            raise TimeoutError("Page did not load: " + page)
                    state = window.evaluate_js("({title:document.title, content:!!document.querySelector(" + json.dumps(selector) + "), bridge:typeof window.pywebview?.api?.save_attachment, platform:typeof window.catalogSaveAttachment})")
                    if not state["content"] or state["bridge"] != "function" or state["platform"] != "function":
                        raise AssertionError(state)
                    report["checks"].append({"page": page, **state})
                    if page in ("/matches","/ranking?board=combined","/trends?nid=21"):
                        target = {"/matches":"#index-metrics strong", "/ranking?board=combined":".rank-score",
                                  "/trends?nid=21":"#chart .plot.nh"}[page]
                        promise("new Promise((resolve,reject)=>{let tries=0;const t=setInterval(()=>{if(document.querySelector("+
                                json.dumps(target)+")){clearInterval(t);resolve(true)}else if(++tries>150){clearInterval(t);reject(new Error('Missing dual view'))}},50)})")
                        if window.evaluate_js("document.documentElement.scrollWidth>innerWidth+1"):
                            raise AssertionError("Unexpected dual view overflow")
                        report["checks"].append("Dual catalog UI loaded " + page)
                    if page == "/nh-collector":
                        collector = promise("""new Promise((resolve,reject)=>{
                            let tries=0;
                            const timer=setInterval(()=>{
                                const kind=document.querySelector('#kind');
                                if(!kind.disabled){
                                    clearInterval(timer);
                                    resolve({selected:document.querySelector('.nav-nh-collector').getAttribute('aria-current'),
                                        scheduled:document.querySelector('#schedule').getAttribute('aria-pressed'),
                                        mode:kind.value,overflow:document.documentElement.scrollWidth>innerWidth+1});
                                }else if(++tries>100){clearInterval(timer);reject(new Error('N collector did not load'));}
                            },50);
                        })""")
                        if collector != {"selected":"page", "scheduled":"false", "mode":"incremental", "overflow":False}:
                            raise AssertionError(collector)
                        report["checks"].append("N collector disabled by default in packaged WebView2")
                    if page == "/server-status":
                        monitor = promise("""new Promise((resolve,reject)=>{
                            let tries=0;
                            const timer=setInterval(()=>{
                                if(document.querySelector('#nh-task .m-state')){
                                    clearInterval(timer);
                                    resolve({selected:document.querySelector('a[href="/server-status"]').getAttribute('aria-current'),
                                        enabled:document.querySelector('#recover-ex').checked || document.querySelector('#recover-nh').checked,
                                        disk:!!document.querySelector('#disk-usage progress'),
                                        overflow:document.documentElement.scrollWidth>innerWidth+1});
                                }else if(++tries>100){clearInterval(timer);reject(new Error('Server status did not load'));}
                            },50);
                        })""")
                        if monitor != {"selected":"page", "enabled":False, "disk":True, "overflow":False}:
                            raise AssertionError(monitor)
                        report["checks"].append("Server status and disabled recovery defaults in packaged WebView2")
                    if page == "/tags":
                        promise("""new Promise((resolve,reject)=>{
                            let tries=0;
                            const timer=setInterval(()=>{
                                const entry=document.querySelector('.tag-entry');
                                if(entry){clearInterval(timer);entry.click();resolve(true);}
                                else if(++tries>100){clearInterval(timer);reject(new Error('Tag directory did not load'));}
                            },50);
                        })""")
                        chosen = window.evaluate_js("""({
                            tag:document.querySelector('#tag-selected button')?.value,
                            disabled:document.querySelector('#tag-apply').disabled,
                            overflow:document.documentElement.scrollWidth>innerWidth+1
                        })""")
                        if chosen != {"tag":"language:english", "disabled":False, "overflow":False}:
                            raise AssertionError(chosen)
                        report["checks"].append("tag directory and selection in packaged WebView2")
                    if page == "/contact":
                        contact = promise("new Promise(resolve=>{const image=document.querySelector('#contact-qq-qr'),link=document.querySelector('#contact-github');let tries=0;const timer=setInterval(()=>{if(image.complete||++tries>100){clearInterval(timer);resolve({width:image.naturalWidth,height:image.naturalHeight,url:link.href,target:link.target,selected:document.querySelector('.nav-contact').getAttribute('aria-current'),overflow:document.documentElement.scrollWidth>innerWidth+1});}},50);})")
                        if (contact["width"] != 840 or contact["height"] != 840
                                or contact["url"] != "https://github.com/IGreyeyes/exhentai-local-catalog"
                                or contact["target"] != "_blank" or contact["selected"] != "page" or contact["overflow"]):
                            raise AssertionError(contact)
                        report["checks"].append("contact page, local QQ QR image, GitHub destination and selected navigation render in packaged WebView2")
                    client = promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('#client-check-update')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Update UI did not initialize'));}},50);})")
                    if not client:
                        raise AssertionError("Client update controls missing")
                    if page == "/" and notes_pending:
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('#client-update-dialog[open]')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Update notes did not open'));}},50);})")
                        styled = window.evaluate_js("(()=>{const dialog=document.querySelector('#client-update-dialog'),notes=dialog.querySelector('.client-release-notes');return {width:dialog.getBoundingClientRect().width,font:getComputedStyle(notes).fontSize,items:notes.querySelectorAll('li').length,highlights:notes.querySelectorAll('strong').length,display:getComputedStyle(dialog).display};})()")
                        if not 620 <= styled["width"] <= 680 or styled["font"] != "14px" or styled["items"] < 1 or styled["display"] != "flex":
                            raise AssertionError(styled)
                        report["checks"].append({"styled_update_dialog":styled})
                        asset = promise("fetch('/client-updates.css').then(r=>({status:r.status,type:r.headers.get('Content-Type')}))")
                        if asset["status"] != 200 or not asset["type"].startswith("text/css"):
                            raise AssertionError(asset)
                        result = promise("window.pywebview.api.client_info()")
                        if not result.get("show_notes"):
                            raise AssertionError("New version notes were not pending")
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{const button=document.querySelector('#client-notes-read');if(button&&!button.disabled){clearInterval(timer);button.click();resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Read-notes button stayed disabled'));}},50);})")
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(!document.querySelector('#client-update-dialog[open]')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Notes did not close'));}},50);})")
                        if promise("window.pywebview.api.client_info()").get("upload_guide_url"):
                            raise AssertionError("Completed upload guide was repeated")
                    else:
                        result = promise("window.pywebview.api.client_info()")
                        if result.get("show_notes"):
                            raise AssertionError("Read notes were shown again after navigation")
                    if page == "/maintenance":
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('#subscribe-view:not([hidden]) #sync-bar')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Sync controls missing'));}},50);})")
                        if window.evaluate_js("!!document.querySelector('#cloud-sync-upload') || !document.querySelector('#publish-view').hidden"):
                            raise AssertionError("Public client must not offer upload or administration")
                        report["checks"].append("subscription progress and read-only controls in actual WebView2")
                    if page == "/":
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(!document.querySelector('#search-view').disabled){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Search view did not initialize'));}},50);})")
                        actual_view = window.evaluate_js("document.querySelector('#search-view').value")
                        if actual_view != expected_search_view:
                            raise AssertionError({"expected_search":expected_search_view,"actual":actual_view})
                        report["initial_search_rendered_view"] = actual_view
                        navigation = window.evaluate_js("""(()=>{
                            const visible=selector=>!!document.querySelector(selector)?.getClientRects().length;
                            document.querySelector('#ex-size').click();
                            const entered=location.hash==='#collector-panel' && visible('#collector-panel .collector-body')
                                && visible('.nav-collector[aria-current="page"]') && !visible('#open-filter');
                            document.querySelector('.sidebar .nav-item[href="/"]').click();
                            return {entered,returned:!location.hash && visible('#open-filter') && visible('#ex-size')};
                        })()""")
                        if navigation != {"entered":True, "returned":True}:
                            raise AssertionError(navigation)
                        check_minimum_rating(page)
                        # Reopen the previous query and edit the dialog in the same
                        # turn, before the restored search can deliver its results.
                        filters = promise("""(async()=>{
                            const el=id=>document.getElementById(id);
                            const pending=restoreURL(true);
                            el('open-filter').click();
                            el('title-input').value='New draft';
                            await pending;
                            const editing=el('filter-dialog').open && el('title-input').value==='New draft'
                                && ['title-input','cancel-filter','apply-filter'].every(id=>el(id).checkVisibility());
                            el('close-filter').click();
                            const cancelled=!el('filter-dialog').open && !el('title-input').value;
                            el('reset-filters').click();
                            return {editing,cancelled};
                        })()""")
                        if filters != {"editing":True, "cancelled":True}:
                            raise AssertionError(filters)
                        report["checks"].append("E/EX overview navigation, live filters during search restoration and draft cancellation in WebView2")
                        window.evaluate_js("document.querySelector('#sort').value='newest';document.querySelector('#tag-input').value='language:english';document.querySelector('#search-form').requestSubmit()")
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('#results .saved-card')&&document.querySelector('#results').getAttribute('aria-busy')==='false'){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Search results did not load'));}},50);})")
                        for mode in ("minimal", "thumbnails", "extended", "compact"):
                            check_view = window.evaluate_js("(()=>{const select=document.querySelector('#search-view');select.value=" + json.dumps(mode) + ";select.dispatchEvent(new Event('change'));return {cards:document.querySelectorAll('#results .saved-card').length,ratio:(document.querySelector('#results .saved-ratio')?.textContent??document.querySelector('.book-metrics .trending-up')?.parentElement.getAttribute('aria-label')),overflow:document.documentElement.scrollWidth>innerWidth+1};})()")
                            if check_view["cards"] != 1 or check_view["ratio"] != "收藏/评分 4.1（良好）" or check_view["overflow"]:
                                raise AssertionError(check_view)
                            promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(!document.querySelector('#search-view').disabled){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Search view did not save'));}},50);})")
                        preference = promise("fetch('/api/preferences').then(r=>r.json())")
                        if preference["search_view"] != "compact" or (preference["records_view"] or "thumbnails") != expected_view:
                            raise AssertionError(preference)
                        report["checks"].append("all four search views render in actual packaged WebView2; search preference saves independently")
                        window.evaluate_js("document.querySelector('input[name=site][value=nh]').click()")
                        promise("""new Promise((resolve,reject)=>{let tries=0;const t=setInterval(()=>{
                            if(location.search.includes('site=nh') && document.querySelector('.native-value')?.textContent.includes('19')){
                                clearInterval(t);resolve(true);
                            }else if(++tries>150){clearInterval(t);reject(new Error('N search failed'))}
                        },50)})""")
                        report["checks"].append("Native search and both counts in actual packaged WebView2")
                    if page == "/records":
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('.saved-card')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Records did not load'));}},50);})")
                        actual_view = window.evaluate_js("document.querySelector('#record-view').value")
                        if actual_view != expected_view:
                            raise AssertionError({"expected":expected_view,"actual":actual_view})
                        report["initial_rendered_view"] = actual_view
                        check_minimum_rating(page)
                        default_rating = window.evaluate_js("(document.querySelector('#records-list .saved-ratio')?.textContent??document.querySelector('.book-metrics .trending-up')?.parentElement.getAttribute('aria-label'))")
                        if default_rating != "收藏/评分 4.1（良好）":
                            raise AssertionError(default_rating)
                        window.evaluate_js("document.querySelector('#record-sort').value='favorites_per_rating';document.querySelector('#records-form').requestSubmit()")
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(document.querySelector('#records-list .saved-ratio, #records-list .book-metrics .trending-up')){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('Record ratios did not load'));}},50);})")
                        for mode in ("minimal", "compact", "extended", "thumbnails"):
                            check_view = window.evaluate_js("(()=>{const select=document.querySelector('#record-view');select.value=" + json.dumps(mode) + ";select.dispatchEvent(new Event('change'));return {cards:document.querySelectorAll('.saved-card').length,ratio:(document.querySelector('.saved-ratio')?.textContent??document.querySelector('.book-metrics .trending-up')?.parentElement.getAttribute('aria-label')),overflow:document.documentElement.scrollWidth>innerWidth+1};})()")
                            if check_view["cards"] != 1 or check_view["ratio"] != "收藏/评分 4.1（良好）" or check_view["overflow"]:
                                raise AssertionError(check_view)
                        report["checks"].append("all four record views render in actual packaged WebView2")
                        guide = window.evaluate_js("(()=>{const guide=document.querySelector('#rating-system-guide');guide.open=true;return {rows:guide.querySelectorAll('tbody tr').length,minimum:guide.textContent.includes('至少 20 人评分'),example:guide.textContent.includes('2.7（一般）')};})()")
                        if guide != {"rows":5,"minimum":True,"example":True}:
                            raise AssertionError(guide)
                        report["checks"].append("alternative ratings render with other sorts and ratio sort in both pages; all four views and expandable standards work in packaged WebView2")
                        promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{if(!document.querySelector('#record-view').disabled){clearInterval(timer);resolve(true);}else if(++tries>100){clearInterval(timer);reject(new Error('View preference did not save'));}},50);})")
                        preference = promise("fetch('/api/preferences').then(r=>r.json())")
                        if preference["records_view"] != "thumbnails":
                            raise AssertionError(preference)
                        report["checks"].append("thumbnail preference committed to local database before exit")
                stage("search API")
                startup=promise("window.pywebview.api.startup_client_update_status()")
                if startup["phase"] != "completed" or len(startup_requests) != 1 or startup["release"]["available"]:
                    raise AssertionError({"state":startup,"requests":len(startup_requests)})
                report["checks"].append("one automatic release check per process; page navigation does not repeat it")
                stage("rate-limited release check")
                from urllib.error import HTTPError
                from client_version import REPOSITORY, PACKAGE_NAME
                future='.'.join([*APP_VERSION.split('.')[:2],str(int(APP_VERSION.split('.')[2])+1)])
                release_base='https://github.com/'+REPOSITORY
                fake_digest=hashlib.sha256(b'verified-client').hexdigest()
                public_requests=[]
                class PublicResponse(io.BytesIO):
                    def __init__(self,raw,url,headers=None):
                        super().__init__(raw)
                        self.url=url;self.headers=headers or {};self.status=200
                    def geturl(self):return self.url
                def mock_public_release(request,**kwargs):
                    address=request.full_url
                    public_requests.append(address)
                    if address.startswith('https://api.github.com/'):
                        raise HTTPError(address,403,'rate limit exceeded',{'X-RateLimit-Remaining':'0'},None)
                    if address.endswith('/releases/latest'):
                        body=f'<span class="Label">Latest</span><div data-test-selector="body-content"><h2>v{future} · 本次更新</h2><p>模拟发布说明。</p></div><include-fragment src="{release_base}/releases/expanded_assets/v{future}"></include-fragment>'
                        return PublicResponse(body.encode(),release_base+'/releases/tag/v'+future)
                    if '/expanded_assets/' in address:
                        body=f'<li><a href="/{REPOSITORY}/releases/download/v{future}/{PACKAGE_NAME}">client</a><clipboard-copy value="sha256:{fake_digest}"></clipboard-copy></li>'
                        return PublicResponse(body.encode(),address)
                    if request.get_method()=='HEAD':return PublicResponse(b'',address,{'Content-Length':'15','Content-Type':'application/octet-stream'})
                    raise AssertionError('Unexpected simulated release request')
                updater=api._updates
                old_release,old_limit=updater.release,updater._api_limited_until
                try:
                    with patch.object(updater, '_open', side_effect=mock_public_release):
                        for _ in range(2):
                            public=updater.check()
                            if not public['available'] or public['latest_version']!=future or public['sha256']!=fake_digest or public['size']!=15:
                                raise AssertionError('Packaged public release fallback failed')
                    if sum(address.startswith('https://api.github.com/') for address in public_requests)!=1:
                        raise AssertionError('Packaged updater repeated a rate-limited API request')
                finally:
                    updater.release,updater._api_limited_until=old_release,old_limit
                report["checks"].append("packaged updater recovers from API 403 through formal public releases, checks GitHub digest and byte size, and skips the limited API on retry")
                result = promise("fetch('/api/search?tag=language%3Aenglish').then(r=>r.json()).then(d=>({total:d.total}))")
                if result["total"] != 1:
                    raise AssertionError(result)
                report["checks"].append("search returns fixture record")
                stage("native export bridge")
                destination = root / "export.json"
                real_dialog = window.create_file_dialog
                window.create_file_dialog = lambda *args, **kwargs: (str(destination),)
                try:
                    result = promise("window.pywebview.api.save_attachment('/api/maintenance/favorites-export')")
                    sharing = promise("document.querySelector('#favorites-export').onclick().then(()=>({open:document.querySelector('#favorites-share-guide').open,visible:!document.querySelector('#favorites-share-generated').hidden,title:document.querySelector('#favorites-share-title').value,body:document.querySelector('#favorites-share-body').value,steps:document.querySelectorAll('.favorites-share-steps>li').length,overflow:document.documentElement.scrollWidth>innerWidth+1}))")
                finally:
                    window.create_file_dialog = real_dialog
                if result.get("error") or result.get("record_count") != 1 or not destination.is_file():
                    raise AssertionError(result)
                if result.get("share_info", {}).get("client_version") != APP_VERSION or not sharing["open"] or not sharing["visible"] or sharing["steps"] != 8 or sharing["overflow"] or "1 条" not in sharing["title"] or "v" + APP_VERSION not in sharing["body"]:
                    raise AssertionError({"share_info": result.get("share_info"), "ui": sharing})
                report["checks"].append("native bridge exports favorites to chosen file")
                report["checks"].append("share guide expands and generates title/body in actual packaged WebView2")
                stage("complete offline release history")
                history_loaded=threading.Event()
                def history_navigation():history_loaded.set()
                window.events.loaded+=history_navigation
                window.load_url(url+'/changelog')
                if not history_loaded.wait(20):raise TimeoutError("Release history page did not load")
                window.events.loaded-=history_navigation
                history_ui=promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{const rows=document.querySelectorAll('#history-list button');if(rows.length>10){clearInterval(timer);resolve({count:rows.length,current:document.querySelector('#history-list button[aria-pressed=true]').dataset.version,heading:document.querySelector('#history-title').textContent,overflow:document.documentElement.scrollWidth>innerWidth+1});}else if(++tries>200){clearInterval(timer);reject(new Error('Offline release history did not render'));}},50);})")
                if history_ui['current']!=APP_VERSION or history_ui['overflow']:raise AssertionError(history_ui)
                report['checks'].append('actual packaged WebView2 renders offline full release history and selects current version')
                history_loaded.clear();window.events.loaded+=history_navigation
                window.load_url(url+'/maintenance')
                if not history_loaded.wait(20):raise TimeoutError("Could not return from release history")
                window.events.loaded-=history_navigation
                promise("new Promise((resolve,reject)=>{let tries=0;const timer=setInterval(()=>{const button=document.querySelector('#cloud-sync-save');if(button&&!button.disabled){clearInterval(timer);resolve(true);}else if(++tries>200){clearInterval(timer);reject(new Error('Maintenance did not reload'));}},50);})")
                if not session.server.cloud_sync.status()["check"]:
                    raise AssertionError("Subscription checks must default on for a configured service")
                # Capture only this application-owned test page, never the user's desktop.
                stage("screenshot")
                capture_page(report_path.with_suffix(".png"))
                report["checks"].append("WebView2 rendered screenshot")
                session.close()
                if before != hashlib.sha256(database.read_bytes()).hexdigest():
                    raise AssertionError("Catalog changed during desktop checks")
                report["checks"].append("safe shutdown leaves catalog bytes unchanged")
                report["passed"] = True
            except Exception:
                report["error"] = traceback.format_exc()
            finally:
                session.close(wait_for_maintenance=True)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                window.destroy()

        try:
            webview.start(check, gui="edgechromium", private_mode=True)
        except Exception:
            report["error"] = traceback.format_exc()
            report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            session.close(wait_for_maintenance=True)
    faulthandler.cancel_dump_traceback_later()
    trace_file.close()
    return 0 if report["passed"] else 1

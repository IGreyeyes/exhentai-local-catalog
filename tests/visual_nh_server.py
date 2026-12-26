"""Isolated program and generated data for visual_nh_links.cjs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_nh_catalog import example, mock_source, Server, nh
from test_nh_collector import source, page, row
import nh_api


def main():
    with tempfile.TemporaryDirectory(prefix="nh-links-") as tmp:
        root = Path(tmp)
        os.environ["EH_CATALOG_DATA_ROOT"] = tmp
        os.environ["EXCATALOG_NO_BACKGROUND_SYNC"] = "1"
        catalog = example(root)
        if len(sys.argv) > 1:
            index = nh.NHIndex(root/"data",None)
            index._fetch = mock_source
            index.start()
            index.thread.join()
            assert index.status()["total"] == 3
            child = subprocess.Popen([sys.argv[1],"--data-root",tmp,"--serve","--port","0"],
                                     creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            try:
                for _ in range(200):
                    time.sleep(0.1)
                    files = list((root/"logs").glob("server-*.json"))
                    if files:
                        state = json.loads(files[0].read_text("utf8"))
                        break
                else:
                    raise TimeoutError("Local fixture failed to launch")
                url = "http://127.0.0.1:"+str(state["port"])
                print(url,flush=True)
                sys.stdin.readline()
                with urlopen(Request(url+"/api/shutdown",data=b"",headers={"X-Local-Token":state["token"]}),timeout=10):
                    pass
                assert child.wait(timeout=12)==0
            finally:
                if child.poll() is None:
                    child.terminate()
                    child.wait()
            return

        def fetch(url,limit):
            time.sleep(0.45)
            return mock_source(url,limit)

        def api(path, key, network):
            time.sleep(0.35)
            if key == "test-denied":
                raise nh_api.SourceError("模拟源站拒绝访问，请检查 API Key。")
            if path.startswith("galleries?"):
                if "page=1&" in path:
                    return page(row(83, 353, english_title="Harbor 05 | 归航"),
                                row(82, 0, english_title="Harbor 04 | 灯塔"),
                                row(81, 1208, english_title="Harbor 03 | 夜航"), pages=2)
                return page(row(73, 52, english_title="Harbor 02", japanese_title="港口 02", num_pages=36),
                            row(71, 826, english_title="Harbor 01", japanese_title="港口 01"), pages=2)
            return source(path, key, network)

        with Server(("127.0.0.1",0),catalog) as server:
            server.nh_index._fetch = fetch
            nh_api.fetch = api
            threading.Thread(target=server.serve_forever,daemon=True).start()
            print("http://127.0.0.1:"+str(server.server_port),flush=True)
            sys.stdin.readline()
            server.shutdown()


if __name__ == "__main__":
    main()

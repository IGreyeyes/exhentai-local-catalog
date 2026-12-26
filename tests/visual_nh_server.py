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

        with Server(("127.0.0.1",0),catalog) as server:
            server.nh_index._fetch = fetch
            threading.Thread(target=server.serve_forever,daemon=True).start()
            print("http://127.0.0.1:"+str(server.server_port),flush=True)
            sys.stdin.readline()
            server.shutdown()


if __name__ == "__main__":
    main()

from pathlib import Path
from importlib.metadata import distribution
import sys
from PyInstaller.utils.hooks import collect_data_files

project = Path(SPECPATH)
static_names = """
    app.js changelog.css changelog.html changelog.js client-updates.css cloud-sync.js collector.js
    collector-performance.css collector-performance.js
    contact.css contact.html cover-placeholder.svg cover-retry.js favicon.svg gallery-cards.js
    icons.svg index.html maintenance.css maintenance.html maintenance.js network-settings.css network-settings.js
    dual.css insights.css insights.html insights.js trends.js review.js review-dialog.js review.css
    discovery.css discovery.html discovery.js library-tools.js
    nh-collector.css nh-collector.html nh-collector.js nh-links.js platform.js qq-group-qr.png smart-collection.js
    server-status.css server-status.html server-status.js
    readme/quick-start.png readme/search-guide.png records.css records.html records.js release-history.json
    release-notes.js service.js shelf.css shelf.js style.css tag-exclusions.js tag-suggestions.js
    tags.css tags.html tags.js workspace.css workspace.js
""".split()
static_data = [(str(project / "static" / name), (Path("static") / name).parent.as_posix()) for name in static_names]
desktop_data = collect_data_files("webview", includes=["lib/**/*", "js/**/*"])
license_data = []
for package in ("pywebview", "pythonnet", "clr_loader", "cffi", "bottle", "proxy_tools", "typing_extensions", "pycparser", "pyinstaller", "PyNaCl"):
    metadata = distribution(package)
    for entry in metadata.files or []:
        if "license" in str(entry).lower() or str(entry).lower().endswith("copying.txt"):
            path = Path(metadata.locate_file(entry))
            if path.is_file():
                license_data.append((str(path), "licenses/" + package))
python_license = Path(sys.base_prefix) / "LICENSE.txt"
if python_license.is_file():
    license_data.append((str(python_license), "licenses/python"))
a = Analysis(
    [str(project / "desktop.py")],
    pathex=[str(project)],
    binaries=[],
    datas=[*static_data, *desktop_data, *license_data],
    hiddenimports=["webview.platforms.winforms", "webview.platforms.edgechromium", "clr", "clr_loader", "pythonnet", "compression.zstd", "tkinter.filedialog"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["pytest", "PyQt5", "PyQt6", "PySide2", "PySide6", "webview.platforms.gtk", "webview.platforms.cocoa", "webview.platforms.qt"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="ExCatalog", icon=str(project / "ExCatalog.ico"),
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False, console=False)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="ExCatalog")

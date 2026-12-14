# PyInstaller spec for the friendly desktop app (one-folder, windowed).
# Build from the repository root:
#   .\.venv\Scripts\python.exe -m PyInstaller scripts\desktop.spec --noconfirm
# Result: dist\DataStudio\DataStudio.exe

a = Analysis(
    ["desktop_entry.py"],
    pathex=[".."],
    binaries=[],
    datas=[],
    hiddenimports=[
        "PySide6.QtSvg",
        "matplotlib.backends.backend_qtagg",
        "duckdb",
        "pyarrow",
        "openpyxl",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebChannel",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtMultimedia",
        "PySide6.QtNetwork",
        "PySide6.QtPdf",
        "PySide6.QtTest",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DataStudio",
    debug=False,
    strip=False,
    upx=False,
    console=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="DataStudio",
)

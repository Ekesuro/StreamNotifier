"""Build StreamNotifier.exe with PyInstaller.

    pip install -r requirements.txt pyinstaller
    python build.py

Output: dist/StreamNotifier.exe (single file, no Python needed on the target PC).
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

# Export the app icon so it can be embedded in the .exe
from PIL import Image, ImageDraw  # noqa: E402


def make_icon(size):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    s = size
    d.rounded_rectangle((s * 0.03, s * 0.1, s * 0.97, s * 0.84), radius=s * 0.19, fill=(124, 77, 255))
    d.polygon([(s * 0.38, s * 0.26), (s * 0.38, s * 0.62), (s * 0.68, s * 0.44)], fill="white")
    return img


os.makedirs("assets", exist_ok=True)
make_icon(256).save("assets/icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (256, 256)])

# PyInstaller's work files go to %TEMP%: inside a OneDrive folder, syncing locks them ("Access is denied")
import tempfile  # noqa: E402

work = os.path.join(tempfile.gettempdir(), "StreamNotifier-build")
os.makedirs(work, exist_ok=True)

# Version shown in the exe's Properties -> Details tab
from version import VERSION  # noqa: E402

nums = tuple(int(n) for n in VERSION.split(".")) + (0,)
version_file = os.path.join(work, "version_info.txt")
with open(version_file, "w", encoding="utf-8") as f:
    f.write(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Ekesuro'),
      StringStruct('FileDescription', 'Stream Notifier'),
      StringStruct('FileVersion', '{VERSION}'),
      StringStruct('InternalName', 'StreamNotifier'),
      StringStruct('OriginalFilename', 'StreamNotifier.exe'),
      StringStruct('ProductName', 'Stream Notifier'),
      StringStruct('ProductVersion', '{VERSION}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""")

subprocess.run([
    sys.executable, "-m", "PyInstaller",
    "--noconfirm", "--clean",
    "--workpath", work, "--specpath", work,
    "--onefile", "--windowed",
    "--name", "StreamNotifier",
    "--icon", os.path.join(HERE, "assets", "icon.ico"),
    "--version-file", version_file,
    "--add-data", f"{os.path.join(HERE, 'ui')}{os.pathsep}ui",
    "--collect-all", "webview",
    "stream_notifier.py",
], check=True)

print(f"\nBuilt {VERSION}:", os.path.join(HERE, "dist", "StreamNotifier.exe"))

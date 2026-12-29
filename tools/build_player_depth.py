"""Build the player depth DLL for source runs and PyInstaller (MSVC x64)."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "offline" / "player_native"


def build(*, build_root: Path | None = None) -> Path:
    digest = hashlib.sha256()
    if build_root is None and os.name == "nt":
        # Source checkouts can be shared by a sandbox and a normal Windows
        # account. A DLL created by one may be visible but unreadable to the other.
        digest.update(os.fsencode(os.getlogin()))
        digest.update(b"\0")
    for path in sorted([*SOURCE.glob("*.cpp"), *SOURCE.glob("*.h")]):
        digest.update(path.read_bytes())
    directory = (build_root or ROOT / "build") / "player_depth" / digest.hexdigest()[:16]
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "player_depth.dll"
    if target.exists():
        return target
    with tempfile.TemporaryDirectory(dir=directory) as work:
        compiler = shutil.which("cl")
        setup = ""
        if not compiler or not os.environ.get("INCLUDE"):
            vswhere = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
            vs = subprocess.check_output([vswhere, "-latest", "-products", "*", "-requires",
                                          "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                                          "-property", "installationPath"], text=True).strip()
            if not vs:
                raise RuntimeError("Building player_depth.dll requires Visual Studio C++ x64 Build Tools")
            setup = f'call "{vs}\\VC\\Auxiliary\\Build\\vcvars64.bat" >nul && '
        command = setup + f'cl /nologo /LD /MT /O2 /EHsc /std:c++17 "{SOURCE / "bridge.cpp"}" "{SOURCE / "depth_stabilizer.cpp"}" /Fe:player_depth.dll'
        subprocess.run(command, shell=True, cwd=work, check=True)
        try:
            os.rename(Path(work) / target.name, target)
        except FileExistsError:
            pass  # Another worker built the same source revision.
    return target


if __name__ == "__main__":
    print(build())

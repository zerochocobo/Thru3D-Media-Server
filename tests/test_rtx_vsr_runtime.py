from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import build_exe
from utils.rtx_vsr import runtime_candidates


def test_development_runtime_is_owned_by_models_tree():
    root = Path(__file__).resolve().parents[1]
    runtime = root / "models" / "rtx_vsr" / "runtime"
    assert (runtime / "nvngx_vsr.dll").exists()
    assert (runtime / "pt_rtx_vsr_bridge.dll").exists()
    assert (runtime / "NVIDIA_RTX_Video_SDK_License.pdf").exists()
    assert all("reference" not in str(path).lower() for path in runtime_candidates())


def test_both_pyinstaller_commands_copy_owned_runtime_tree():
    # Specs are generated in the selected build tree and need not exist in a checkout.
    runtime = build_exe.ROOT / "models/rtx_vsr/runtime"
    for build in (build_exe.build_ui, build_exe.build_server):
        with patch("tools.build_player_depth.build", return_value="player_depth.dll"), patch.object(build_exe, "run") as run:
            build(["pyinstaller"], {})
        cmd = run.call_args.args[0]
        data = [cmd[i+1] for i, arg in enumerate(cmd) if arg == "--add-data"]
        assert f"{runtime};models/rtx_vsr/runtime" in data
        assert Path(cmd[cmd.index("--specpath")+1]) == build_exe.BUILD_DIR / "spec"

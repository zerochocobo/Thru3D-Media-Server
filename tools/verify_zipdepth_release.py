"""Exercise a writable Windows test installation, including engine reuse and real decode.

Run from the project with ffmpeg and ffprobe on PATH and the GPU-specific
TensorRT libraries installed in the test copy. Never run in the shipping
directory: the program under test writes hardware-specific runtime caches.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
MODELS = ("thru3d", "thru3d_512", "zipdepth", "zipdepth_512", "zipdepth_1024")


def engines(directory: Path) -> dict[str, tuple[int, int]]:
    result = {}
    for file in directory.glob("*.engine"):
        info = file.stat()
        if file.is_file() and info.st_size:
            result[file.name] = (info.st_size, info.st_mtime_ns)
    return result


def verify(package: Path, models: list[str], work: Path) -> None:
    exe = package / "pt_core.exe"
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not exe.is_file() or not ffmpeg or not ffprobe:
        raise RuntimeError("pt_core.exe, ffmpeg and ffprobe are required")
    src = work / "chart.mp4"
    subprocess.run([
        ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=1",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", src,
    ], check=True)

    # Do not let a developer GPU toolkit or Python environment hide a missing DLL.
    win = Path(os.environ["SYSTEMROOT"])
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CUDA_", "PT_", "PYTHON", "CUPY_", "VIRTUAL_ENV"))}
    paths = dict.fromkeys([win / "System32", win, win / "System32/Wbem",
                           Path(ffmpeg).parent, Path(ffprobe).parent])
    env.update(PATH=os.pathsep.join(map(str, paths)), PT_2DVR_TIMING="1",
               PT_REQUEST_HISTORY_DIR=str(work / "history"))

    def run(tag: str, args: list[str], required: str) -> str:
        start = time.perf_counter()
        path = work / f"{tag}.log"
        print(f"Starting {tag}", flush=True)
        with path.open("wb") as log:
            job = subprocess.run([exe, "two_dvr", *args], cwd=package, env=env,
                                 stdout=log, stderr=subprocess.STDOUT)
        text = path.read_bytes().replace(b"\0", b"").decode("utf-8", "replace")
        print(f"{tag} exit={job.returncode} seconds={time.perf_counter() - start:.3f}", flush=True)
        if job.returncode or required not in text:
            raise RuntimeError(f"{tag} did not report {required!r}. See {path}")
        return text

    for model in models:
        folder = package / "runtime_cache/da3_trt" / model
        build = ["build-trt", "--model", model]
        ready = "ready on TensorrtExecutionProvider"
        run(model + "-build", build, ready)
        snapshot = engines(folder)
        if not snapshot:
            raise RuntimeError(f"No engine for {model}")
        run(model + "-reuse", build, ready)
        if engines(folder) != snapshot:
            raise RuntimeError(f"Reload rewrote an engine for {model}")
        out = work / model
        out.mkdir()
        command = [
            "single", str(src), "--out-dir", str(out), "--model", model,
            "--projection", "flat3d", "--provider", "trt", "--pipeline", "pynv",
            "--max-side", "0", "--hole-fill", "stretch", "--skip-existing",
        ]
        run(model + "-export", command, "depth=TensorrtExecutionProvider pipeline=pynv")
        movie, = out.glob("*.mp4")
        probe = subprocess.check_output([
            ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0",
            "-show_entries", "stream=width,height,nb_read_frames", "-of", "json", movie,
        ])
        stream, = json.loads(probe)["streams"]
        if (stream["width"], stream["height"], int(stream["nb_read_frames"])) != (3840, 1080, 30):
            raise RuntimeError(f"Unexpected {model} video: {stream}")
        mtime = movie.stat().st_mtime_ns
        skipped = run(model + "-skip", command, "skip existing:")
        if "[2dvr-timing] session " in skipped or movie.stat().st_mtime_ns != mtime:
            raise RuntimeError(f"Reopened a model or rewrote a matching export for {model}")
        if engines(folder) != snapshot:
            raise RuntimeError(f"Export rewrote an engine for {model}")
        print(f"PASS {model} {stream}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("package", type=Path, help="Test copy containing pt_core.exe")
    parser.add_argument("--model", action="append", choices=MODELS)
    args = parser.parse_args()
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="zipdepth-release-", dir=build))
    print(work, flush=True)
    verify(args.package.resolve(), list(dict.fromkeys(args.model or MODELS)), work)

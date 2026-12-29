from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
APP_NAME = "Thru3D_Media_Server"
SERVER_NAME = "pt_core"
DEFAULT_BUILD_DIR = ROOT / "build" / "package"
BUILD_DIR = DEFAULT_BUILD_DIR
DIST_DIR = BUILD_DIR / "dist" / APP_NAME
ICON = ROOT / "resources" / "app.ico"
VENV = ROOT / ".venv"
SITE_PACKAGES = VENV / "Lib" / "site-packages"
DEFAULT_COMPARE_DIR = ROOT / f"{APP_NAME}_compare"

# Microsoft CUDA 12 feed, onnxruntime_gpu-1.28.0-cp312-cp312-win_amd64.
# The CUDA 13 PyPI wheel has exactly the same distribution name and version.
# Check the actual provider binaries against the wheel RECORD after freezing.
ORT_PROVIDER_HASHES = {
    "onnxruntime_providers_cuda.dll": "e59117bc2d6d417780abf7ec6d517ba3e8f11fb30fac40dae284ff2a35338319",
    "onnxruntime_providers_tensorrt.dll": "f628b5417c087169ffb33fb1207017a8e1c9baa7024fdcb48a4416bc69593e78",
}


class BuildError(RuntimeError):
    pass


def info(message: str) -> None:
    print(message, flush=True)


def fail(message: str) -> None:
    raise BuildError(message)


def on_rm_error(func, path, exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        raise


def remove_path(path: Path) -> None:
    if not path.exists():
        return
    if path.is_dir():
        shutil.rmtree(path, onerror=on_rm_error)
    else:
        try:
            path.chmod(stat.S_IWRITE)
        except OSError:
            pass
        path.unlink()
    if path.exists():
        fail(f"Failed to remove {path}. Stop running packaged processes and try again.")


def copy_file(src: Path, dst: Path) -> None:
    src = src.resolve()
    dst = dst.resolve()
    if src == dst:
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            src_stat = src.stat()
            dst_stat = dst.stat()
            if src_stat.st_size == dst_stat.st_size and int(src_stat.st_mtime) == int(dst_stat.st_mtime):
                return
        except OSError:
            pass
    if dst.exists():
        try:
            dst.chmod(stat.S_IWRITE)
        except OSError:
            pass
    try:
        shutil.copy2(src, dst)
    except PermissionError as e:
        fail(f"Failed to copy locked file:\n  src: {src}\n  dst: {dst}\nClose any running packaged process and retry.\n{e}")


def copy_tree(src: Path, dst: Path, *, ignore=None) -> None:
    if not src.exists():
        fail(f"Required directory not found: {src}")
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if ignore and ignore(item, rel):
            continue
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            copy_file(item, target)


def find_first_exe(name: str) -> Path | None:
    found = shutil.which(name)
    return Path(found).resolve() if found else None


def build_env() -> dict[str, str]:
    env = os.environ.copy()
    uv = find_first_exe("uv")
    python = Path(sys.executable).resolve()

    system_root = Path(env.get("SystemRoot", r"C:\Windows"))
    path_parts = [
        system_root / "System32",
        system_root,
        system_root / "System32" / "Wbem",
        VENV / "Scripts",
    ]
    if uv:
        path_parts.append(uv.parent)
    path_parts.append(python.parent)
    for package_dir in ("PySide6", "shiboken6"):
        p = SITE_PACKAGES / package_dir
        if p.exists():
            path_parts.append(p)

    env["PATH"] = os.pathsep.join(str(p) for p in path_parts if p)
    env["PYINSTALLER_CONFIG_DIR"] = str(BUILD_DIR / "pyinstaller-cache")
    hook_paths = [ROOT / "packaging", ROOT / "packaging" / "hooks"]
    old_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([str(p) for p in hook_paths] + ([old_pythonpath] if old_pythonpath else []))
    return env


def run(cmd: list[str], *, env: dict[str, str]) -> None:
    info(" ".join(f'"{c}"' if " " in c else c for c in cmd))
    completed = subprocess.run(cmd, cwd=ROOT, env=env)
    if completed.returncode:
        fail(f"Command failed with exit code {completed.returncode}: {' '.join(cmd)}")


def python_has_pyinstaller(python: Path, env: dict[str, str]) -> bool:
    completed = subprocess.run(
        [str(python), "-c", "import PyInstaller"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return completed.returncode == 0


def pyinstaller_cmd(env: dict[str, str]) -> list[str]:
    python = Path(sys.executable).resolve()
    if python_has_pyinstaller(python, env):
        return [str(python), "-m", "PyInstaller"]

    uv = find_first_exe("uv")
    if uv:
        completed = subprocess.run(
            [str(uv), "run", "python", "-c", "import PyInstaller"],
            cwd=ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if completed.returncode == 0:
            return [str(uv), "run", "pyinstaller"]

    fail(
        "PyInstaller is not installed in the active environment.\n"
        "Install it first, for example:\n"
        "  pip install pyinstaller\n"
        "or:\n"
        "  uv add --dev pyinstaller\n"
        "or:\n"
        "  uv pip install pyinstaller"
    )


def configure_build_dir(directory: Path) -> None:
    global BUILD_DIR, DIST_DIR
    target = (ROOT / directory).resolve()
    if (ROOT / "build") not in target.parents:
        fail(f"Choose a package subdirectory under {ROOT / 'build'}")
    BUILD_DIR = target
    DIST_DIR = target / "dist" / APP_NAME


def clean() -> None:
    targets = [
        path
        for name in (APP_NAME, SERVER_NAME)
        for path in (BUILD_DIR / "dist" / name, BUILD_DIR / "work" / name, BUILD_DIR / "spec" / f"{name}.spec")
    ]
    for path in targets:
        if path.resolve() != path:
            fail(f"Refusing to clean a redirected package path: {path}")
    for path in targets:
        remove_path(path)


def pyinstaller_paths() -> list[str]:
    return [
        "--distpath", str(BUILD_DIR / "dist"),
        "--workpath", str(BUILD_DIR / "work"),
        "--specpath", str(BUILD_DIR / "spec"),
        "--paths", str(ROOT),
        "--additional-hooks-dir", str(ROOT / "packaging/hooks"),
        "--runtime-hook", str(ROOT / "packaging/runtime_hook_cuda_dlls.py"),
        # PyInstaller resolves data sources from the generated spec directory.
        "--add-data", f"{ROOT / 'resources'};resources",
        "--add-data", f"{ROOT / 'models/rtx_vsr/runtime'};models/rtx_vsr/runtime",
    ]


def build_ui(pyi: list[str], env: dict[str, str]) -> None:
    run(
        [
            *pyi,
            "--name", APP_NAME,
            "--noconsole",
            "--onedir",
            "--icon", str(ICON),
            *pyinstaller_paths(),
            "--add-data", f"{ROOT / 'ui/app_metadata.json'};ui",
            "--add-data", f"{ROOT / 'ui/translations'};ui/translations",
            "--add-data", f"{ROOT / 'ui/styles'};ui/styles",
            "--collect-binaries", "PySide6",
            "--collect-binaries", "shiboken6",
            "--collect-data", "PySide6",
            "--hidden-import", "PySide6.QtCore",
            "--hidden-import", "PySide6.QtGui",
            "--hidden-import", "PySide6.QtWidgets",
            "--hidden-import", "shiboken6",
            "ui\\app.py",
        ],
        env=env,
    )


def build_server(pyi: list[str], env: dict[str, str]) -> None:
    from tools.build_player_depth import build as build_depth
    run(
        [
            *pyi,
            "--name", SERVER_NAME,
            "--console",
            "--onedir",
            "--icon", str(ICON),
            *pyinstaller_paths(),
            "--hidden-import", "offline.convert",
            "--hidden-import", "offline.two_dvr",
            # Source-run DLLs can be owned by another Windows account or in use.
            "--add-binary", f"{build_depth(build_root=BUILD_DIR / 'work')};.",
            "--add-data", f"{ROOT / 'offline/player_shaders'};offline/player_shaders",
            "--add-data", f"{ROOT / 'offline/player_native/LICENSE'};offline/player_native",
            "--collect-all", "glcontext",
            "--hidden-import", "tools.offline_passthrough",
            "--hidden-import", "tools.offline_alpha_passthrough",
            "--hidden-import", "tools.warmup_offline_trt",
            "--hidden-import", "tools.generate_yoloworld_person_txt_feats",
            "--collect-submodules", "offline",
            "--collect-submodules", "pipeline",
            "--collect-submodules", "http_app",
            "--collect-submodules", "dlna",
            "--collect-submodules", "utils",
            "--hidden-import", "cupy_backends.cuda._softlink",
            "--collect-all", "onnxruntime",
            "--collect-data", "osam",
            "--collect-all", "cupy",
            "--collect-all", "cupy_backends",
            "--collect-submodules", "cupy_backends",
            "--collect-all", "PyNvVideoCodec",
            "main.py",
        ],
        env=env,
    )


def merge_server_into_app() -> None:
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    server = DIST_DIR.parent / SERVER_NAME
    copy_file(server / f"{SERVER_NAME}.exe", DIST_DIR / f"{SERVER_NAME}.exe")
    copy_tree(server / "_internal", DIST_DIR / "_internal")


def require_glob(pattern: str, message: str) -> list[Path]:
    matches = list(ROOT.glob(pattern))
    if not matches:
        fail(message)
    return matches


def copy_pynv_video_codec() -> None:
    src = SITE_PACKAGES / "PyNvVideoCodec"
    if not src.exists():
        fail("PyNvVideoCodec package not found under .venv\\Lib\\site-packages.")

    def ignore(item: Path, rel: Path) -> bool:
        return item.name == "__pycache__" or item.suffix.lower() == ".pyc"

    copy_tree(src, DIST_DIR / "_internal" / "PyNvVideoCodec", ignore=ignore)
    if not list((DIST_DIR / "_internal" / "PyNvVideoCodec").glob("PyNvVideoCodec_*.pyd")):
        fail(f"Missing PyNvVideoCodec driver extension: {DIST_DIR}\\_internal\\PyNvVideoCodec\\PyNvVideoCodec_*.pyd")


def remove_stale_icu() -> None:
    for name in ("icuuc.dll", "icudt58.dll", "icuin.dll", "icuin58.dll", "icuuc58.dll", "icudata.dll"):
        p = DIST_DIR / "_internal" / name
        if p.exists():
            p.unlink()


def verify_no_duplicate_critical_dlls() -> None:
    names = (
        "Qt6Core.dll",
        "Qt6Gui.dll",
        "Qt6Widgets.dll",
        "pyside6.abi3.dll",
        "shiboken6.abi3.dll",
        "python312.dll",
        "python3.dll",
    )
    internal = DIST_DIR / "_internal"
    for name in names:
        matches = list(internal.rglob(name))
        if len(matches) > 1:
            fail(f"Duplicated DLL detected: {name} has {len(matches)} copies under _internal")


def copy_offline_runtime() -> None:
    # A fresh install needs the same offline dependencies as a baseline upgrade.
    base = ROOT / ".base" / APP_NAME
    tools = Path(os.environ.get("PT_FFMPEG_BIN") or base)
    for name in ("ffprobe", "ffmpeg"):
        src = tools / f"{name}.exe"
        target = DIST_DIR / src.name
        require_file(src)
        copy_file(src, target)
        try:
            result = subprocess.run([str(target), "-version"], cwd=DIST_DIR,
                                    capture_output=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            fail(f"Cannot launch {target}: {exc}")
        if result.returncode or not result.stdout.startswith(f"{name} version".encode()):
            fail(f"Invalid packaged {name}: {target} (rc={result.returncode})")

    # Matting weights are separate installs. Do not collect local model caches.
    for name in (
        "get_rvm_model_readme.txt", "get_matanyone2_model_readme.txt",
        "sam3_onnx/download_sam3-onnx-models.txt", "yolo26m/get_yolo26m_model_readme.txt",
        "efficientsam/get_efficientsam_model_readme.txt",
    ):
        src = ROOT / "models" / name
        require_file(src)
        copy_file(src, DIST_DIR / "models" / name)


def prepare_resources_and_models() -> None:
    from utils.realtime_matte import SELF_TRAINED

    # Only versioned first-party graphs are deployed. Never copy user-installed
    # RVM, TensorRT engines, or other local model caches.
    files = []
    for filename, _ in SELF_TRAINED.values():
        graph = ROOT / "models" / filename
        manifest = graph.with_suffix(".json")
        require_file(graph)
        require_file(manifest)
        with graph.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != json.loads(manifest.read_bytes())["sha256"]:
                fail(f"Unexpected Thru3D model: {filename}")
        files.extend((graph, manifest))
    from utils.player_models import graph_path, manifest_path

    for key in ("thru3d", "thru3d_512"):
        for path in (graph_path(ROOT, key), manifest_path(ROOT, key)):
            require_file(path)
            files.append(path)
    remove_path(DIST_DIR / "resources")
    remove_path(DIST_DIR / "models")
    copy_tree(ROOT / "models" / "ZipDepth", DIST_DIR / "models" / "ZipDepth")
    for path in files:
        copy_file(path, DIST_DIR / "models" / path.name)
    copy_offline_runtime()


def require_file(path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        fail(f"Missing or empty package file: {path}")


def verify_player_depth_runtime() -> None:
    from utils.player_models import VIDEO_MODELS, graph_path, manifest_path

    internal = DIST_DIR / "_internal"
    require_file(internal / "player_depth.dll")
    require_file(internal / "offline/player_native/LICENSE")
    shaders = internal / "offline/player_shaders"
    for name in ("stretch.cu", "window.frag", "lift.frag", "down.frag", "across.frag", "reach.frag", "frame.frag"):
        require_file(shaders / name)
    require_file(DIST_DIR / "models/ZipDepth/LICENSE.txt")
    for key, (width, height, _) in VIDEO_MODELS.items():
        graph = graph_path(DIST_DIR, key)
        manifest = manifest_path(DIST_DIR, key)
        require_file(graph)
        require_file(manifest)
        try:
            metadata = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            fail(f"Invalid model manifest {manifest}: {exc}")
        if not isinstance(metadata, dict) or (metadata.get("width"), metadata.get("height")) != (width, height):
            fail(f"Invalid model size in {manifest}")
        with graph.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != metadata.get("frozen_onnx_sha256"):
                fail(f"Depth model checksum mismatch: {graph}")


def search_roots_for_runtime_dlls() -> list[Path]:
    roots: list[Path] = []
    # Path("") is the working tree. Never import old DLLs from dist/ or a
    # previous build when optional environment variables are unset.
    configured = [os.getenv("PT_CUDNN_BIN"), os.getenv("PT_CUDNN_PATH"),
                  SITE_PACKAGES, os.getenv("CUDA_PATH"), os.getenv("CUDA_HOME")]
    for raw in configured:
        if not raw:
            continue
        path = Path(raw).resolve()
        if path.is_dir() and path not in roots and not path.is_relative_to(DIST_DIR.resolve()):
            roots.append(path)
    return roots


def copy_named_runtime_dlls(
    names: tuple[str, ...],
    *,
    required: tuple[str, ...] = (),
    copy_to_bin: bool = True,
) -> dict[str, list[Path]]:
    copied: dict[str, list[Path]] = {name.lower(): [] for name in names}
    roots = search_roots_for_runtime_dlls()
    for root in roots:
        for pattern in names:
            for src in root.rglob(pattern):
                if not src.is_file():
                    continue
                target_dirs = [DIST_DIR / "_internal"]
                if copy_to_bin:
                    target_dirs.append(DIST_DIR / "bin")
                for target_dir in target_dirs:
                    copy_file(src, target_dir / src.name)
                copied.setdefault(pattern.lower(), []).append(src)

    for pattern in required:
        found = list((DIST_DIR / "_internal").glob(pattern)) + list((DIST_DIR / "bin").glob(pattern))
        if not found:
            roots_text = "\n  ".join(str(r) for r in roots) or "(none)"
            fail(
                f"Missing required runtime DLL {pattern}. Searched:\n  {roots_text}\n"
                "If cuDNN is installed separately, set one of:\n"
                "  set PT_CUDNN_BIN=C:\\Program Files\\NVIDIA\\CUDNN\\v9.0\\bin\n"
                "  set PT_CUDNN_PATH=C:\\Program Files\\NVIDIA\\CUDNN\\v9.0"
            )
    return copied


# pip CUDA wheels (nvidia-*-cu12) that make the package self-contained and
# Blackwell sm_120-native, independent of any system CUDA toolkit. Each wheel
# drops its DLLs under site-packages/nvidia/<component>/bin.
PIP_CUDA_NVIDIA_ROOT = SITE_PACKAGES / "nvidia"
PIP_CUDA_RUNTIME_INCLUDE = PIP_CUDA_NVIDIA_ROOT / "cuda_runtime" / "include"


def copy_cuda_headers() -> None:
    """Bundle the CUDA headers CuPy's NVRTC JIT needs (cuda_fp16.h, etc.).

    Prefer the pip nvidia-cuda-runtime-cu12 headers (match the bundled pip NVRTC
    and ship without a system CUDA toolkit); fall back to system CUDA_PATH.
    """
    include = PIP_CUDA_RUNTIME_INCLUDE
    if not include.exists():
        cuda_path = Path(os.environ.get("CUDA_PATH", ""))
        include = cuda_path / "include"
    if include.exists():
        remove_path(DIST_DIR / "include")
        copy_tree(
            include,
            DIST_DIR / "include",
            ignore=lambda item, rel: item.suffix.lower() in {".lib", ".pdb"} or item.name == "__pycache__",
        )


def copy_pip_cuda_runtime_dlls() -> None:
    """Bundle the pip CUDA runtime DLLs (cublas/cudart/cufft/nvrtc/...) so the
    frozen app uses sm_120-native 12.x libraries instead of the build machine's
    system CUDA. Copied last so these overwrite any same-named DLLs PyInstaller
    pulled from a system toolkit (e.g. cublasLt64_12.dll)."""
    if not PIP_CUDA_NVIDIA_ROOT.exists():
        fail(
            "pip CUDA wheels not found under .venv\\Lib\\site-packages\\nvidia.\n"
            "Run: uv sync  (expects cupy-cuda12x[ctk] + nvidia-cudnn-cu12)"
        )
    target = DIST_DIR / "_internal"
    bundled: list[str] = []
    for bin_dir in sorted(PIP_CUDA_NVIDIA_ROOT.glob("*/bin")):
        for dll in bin_dir.glob("*.dll"):
            copy_file(dll, target / dll.name)
            bundled.append(dll.name)
    if not bundled:
        fail(f"No DLLs found under {PIP_CUDA_NVIDIA_ROOT}\\*\\bin")
    for required in ("cudart64_12.dll", "cublasLt64_12.dll", "nvrtc64_120_0.dll"):
        if not (target / required).exists():
            fail(f"pip CUDA runtime missing {required} under {target}")
    info(f"Bundled {len(bundled)} pip CUDA runtime DLLs from {PIP_CUDA_NVIDIA_ROOT}")


def copy_cuda_auxiliary_dlls() -> None:
    copy_cuda_headers()
    # cuTENSOR is optional (only if the build machine has it); nvrtc-builtins is
    # also provided by the pip NVRTC wheel and picked up via the nvidia search root.
    copy_named_runtime_dlls(
        (
            "cuTENSOR.dll",
            "cuTENSORMg.dll",
            "nvrtc-builtins*.dll",
        )
    )


def copy_ort_cuda_ep_dependencies() -> None:
    for stale in (DIST_DIR / "bin").glob("cudnn*.dll"):
        stale.unlink()

    copied = copy_named_runtime_dlls(
        (
            "cudnn*.dll",
        ),
        required=("cudnn64_9.dll",),
        copy_to_bin=False,
    )
    for name, sources in copied.items():
        if sources:
            info(f"Bundled {name}:")
            for src in sources:
                info(f"  {src}")


def copy_ort_tensorrt_ep_dependencies() -> None:
    trt_libs = SITE_PACKAGES / "tensorrt_libs"
    if not trt_libs.exists():
        fail(
            "TensorRT wheel libraries not found under .venv\\Lib\\site-packages\\tensorrt_libs.\n"
            "Run: uv sync"
        )
    target_dir = DIST_DIR / "_internal" / "tensorrt_libs"
    excluded = {"nvinfer_10.dll"}
    for pattern in ("nvinfer_10.dll", "nvinfer_builder_*.dll"):
        for stale in target_dir.glob(pattern):
            stale.unlink()
    copy_tree(
        trt_libs,
        target_dir,
        ignore=lambda item, rel: (
            item.name == "__pycache__"
            or item.suffix.lower() in {".pyc", ".lib", ".pdb"}
            or item.name.lower() in excluded
            or item.name.lower().startswith("nvinfer_builder_")
        ),
    )
    for pattern in ("nvinfer_10.dll", "nvinfer_builder_*.dll"):
        for stale in target_dir.glob(pattern):
            stale.unlink()
    for pattern in ("nvinfer_plugin*_10.dll", "nvonnxparser*_10.dll"):
        matches = list(target_dir.glob(pattern))
        if not matches:
            fail(f"Missing TensorRT runtime DLL matching {pattern} under _internal\\tensorrt_libs.")


def copy_clip_tokenizer_cache() -> None:
    src = ROOT / "runtime_cache" / "clip_text_onnx" / "bpe_simple_vocab_16e6.txt.gz"
    if not src.exists():
        info(f"Optional CLIP BPE tokenizer cache not found: {src}")
        return
    copy_file(src, DIST_DIR / "_internal" / "runtime_cache" / "clip_text_onnx" / src.name)


def verify_base_runtime() -> None:
    (DIST_DIR / "bin").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "bin" / ".keep").write_bytes(b"")

    if not list((DIST_DIR / "_internal" / "cupy" / "_core").glob("_carray*.pyd")):
        fail(f"Missing CuPy extension: {DIST_DIR}\\_internal\\cupy\\_core\\_carray*.pyd")

    if not (DIST_DIR / "_internal" / "onnxruntime" / "capi" / "onnxruntime_providers_cuda.dll").exists():
        fail("Missing onnxruntime_providers_cuda.dll.")
    if not (DIST_DIR / "_internal" / "onnxruntime" / "capi" / "onnxruntime_providers_shared.dll").exists():
        fail("Missing onnxruntime_providers_shared.dll.")


def verify_rtx_vsr_runtime() -> None:
    runtime = DIST_DIR / "_internal" / "models" / "rtx_vsr" / "runtime"
    required = (
        "pt_rtx_vsr_bridge.dll",
        "nvngx_vsr.dll",
        # NGX TrueHDR feature runtime, used by offline SuperRes HDR10 output.
        "nvngx_truehdr.dll",
        "NVIDIA_RTX_Video_SDK_License.pdf",
        "VERSION.txt",
    )
    for name in required:
        if not (runtime / name).exists():
            fail(f"Missing RTX VSR runtime asset: {runtime / name}")
    if not list(runtime.glob("cudart64_*.dll")):
        fail(f"Missing CUDA runtime DLL for RTX VSR bridge under {runtime}")



def _has_authenticode_signature(path: Path) -> bool:
    """Whether a PE file still carries the signature blob its header points to.

    Stripping a signature leaves the certificate-table entry in place while the
    bytes it names fall outside the file, so the size check matters as much as
    the presence of the directory entry.
    """
    try:
        with path.open("rb") as handle:
            head = handle.read(0x400)
            pe = int.from_bytes(head[0x3C:0x40], "little")
            handle.seek(pe + 4 + 16)
            optional_size = int.from_bytes(handle.read(2), "little")
            handle.seek(pe + 24)
            optional = handle.read(optional_size)
            magic = int.from_bytes(optional[:2], "little")
            # Certificate table is data directory entry 4, and it stores a file
            # offset rather than an RVA.
            base = (112 if magic == 0x20B else 96) + 4 * 8
            offset = int.from_bytes(optional[base:base + 4], "little")
            size = int.from_bytes(optional[base + 4:base + 8], "little")
        return bool(offset and size and offset + size <= path.stat().st_size)
    except (OSError, IndexError, ValueError):
        return False


def verify_clip_tokenizer_runtime() -> None:
    osam_bpe = DIST_DIR / "_internal" / "osam" / "_models" / "yoloworld" / "clip" / "bpe_simple_vocab_16e6.txt.gz"
    fallback_bpe = DIST_DIR / "_internal" / "runtime_cache" / "clip_text_onnx" / "bpe_simple_vocab_16e6.txt.gz"
    if not osam_bpe.exists() and not fallback_bpe.exists():
        fail(
            "Missing CLIP BPE tokenizer data for SAM3 prompt tokenization. "
            f"Expected {osam_bpe} or {fallback_bpe}."
        )


def verify_cuda_auxiliary_runtime() -> None:
    if not list((DIST_DIR / "_internal").glob("nvrtc-builtins*.dll")) and not list((DIST_DIR / "bin").glob("nvrtc-builtins*.dll")):
        fail("Missing nvrtc-builtins*.dll. Install the matching CUDA Toolkit or make sure CUDA_PATH points to it.")

    if not (DIST_DIR / "include" / "cuda_fp16.h").exists():
        fail(f"Missing CUDA headers under {DIST_DIR}\\include. Install the matching CUDA Toolkit or make sure CUDA_PATH points to it.")


def verify_ort_providers() -> None:
    for name, expected in ORT_PROVIDER_HASHES.items():
        path = DIST_DIR / "_internal" / "onnxruntime" / "capi" / name
        require_file(path)
        with path.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != expected:
                fail(f"Unexpected {name}. Use uv sync with the pinned Microsoft CUDA 12 wheel for SM120.")


def verify_ort_cuda_ep_runtime() -> None:
    for name in ("cudnn64_9.dll", "cublas64_12.dll", "cublasLt64_12.dll", "cufft64_11.dll",
                 "cudart64_12.dll", "nvrtc64_120_0.dll"):
        require_file(DIST_DIR / "_internal" / name)


def verify_ort_tensorrt_ep_runtime() -> None:
    capi = DIST_DIR / "_internal" / "onnxruntime" / "capi"
    if not (capi / "onnxruntime_providers_tensorrt.dll").exists():
        fail("Missing onnxruntime_providers_tensorrt.dll.")
    trt_dir = DIST_DIR / "_internal" / "tensorrt_libs"
    required = (
        "nvinfer_plugin_10.dll",
        "nvonnxparser_10.dll",
    )
    for name in required:
        if not (trt_dir / name).exists():
            fail(f"Missing TensorRT DLL: {trt_dir / name}")


def run_frozen_probe(env: dict[str, str]) -> None:
    cmd = [
        str(DIST_DIR / f"{SERVER_NAME}.exe"),
        "-m", "cuda.pathfinder._dynamic_libs.dynamic_lib_subprocess", "canary", "cudart",
    ]
    info(subprocess.list2cmdline(cmd))
    result = subprocess.run(cmd, cwd=DIST_DIR, env=env, stdout=subprocess.PIPE)
    if result.returncode:
        fail(f"Frozen CUDA probe exited with code {result.returncode}")
    # cuda.pathfinder returns 0 for "not-found" too. Its final nonempty
    # stdout line is the JSON response, after any loader diagnostics.
    lines = result.stdout.rstrip().splitlines()
    try:
        payload = json.loads(lines[-1]) if lines else None
    except ValueError as exc:
        fail(f"Invalid frozen CUDA probe response: {exc}")
    if not isinstance(payload, dict) or payload.get("status") != "ok":
        fail(f"Frozen CUDA probe did not find cudart: {payload!r}")
    loaded = payload.get("abs_path")
    expected = (DIST_DIR / "_internal" / "cudart64_12.dll").resolve()
    require_file(expected)
    if not isinstance(loaded, str) or not Path(loaded).is_absolute() or Path(loaded).resolve() != expected:
        fail(f"Frozen CUDA probe loaded {loaded!r}, expected {expected}")
    info(f"Frozen CUDA probe loaded {expected}")


def snapshot_tree(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for item in root.rglob("*"):
        if not item.is_file():
            continue
        rel = item.relative_to(root).as_posix()
        stat_result = item.stat()
        out[rel] = (int(stat_result.st_size), int(stat_result.st_mtime))
    return out


def format_bytes(value: int) -> str:
    units = ("B", "KB", "MB", "GB")
    size = float(value)
    for unit in units:
        if abs(size) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{value} B"


def compare_dist(compare_dir: Path, new_dir: Path | None = None) -> Path:
    new_dir = new_dir or DIST_DIR
    if not compare_dir.exists():
        fail(f"Compare directory not found: {compare_dir}")
    if not new_dir.exists():
        fail(f"New distribution directory not found: {new_dir}")

    old = snapshot_tree(compare_dir)
    new = snapshot_tree(new_dir)
    old_keys = set(old)
    new_keys = set(new)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    changed = sorted(k for k in old_keys & new_keys if old[k][0] != new[k][0])
    same = len(old_keys & new_keys) - len(changed)

    old_size = sum(size for size, _ in old.values())
    new_size = sum(size for size, _ in new.values())
    report_lines = [
        f"compare_old: {compare_dir}",
        f"compare_new: {new_dir}",
        f"old_files:   {len(old)}",
        f"new_files:   {len(new)}",
        f"same_files:  {same}",
        f"added:       {len(added)}",
        f"removed:     {len(removed)}",
        f"size_changed:{len(changed)}",
        f"old_size:    {format_bytes(old_size)}",
        f"new_size:    {format_bytes(new_size)}",
        f"delta_size:  {format_bytes(new_size - old_size)}",
        "",
    ]

    def append_section(title: str, rows: list[str], formatter) -> None:
        report_lines.append(title)
        if not rows:
            report_lines.append("  (none)")
        else:
            for row in rows:
                report_lines.append(formatter(row))
        report_lines.append("")

    append_section(
        "ADDED",
        added,
        lambda rel: f"  + {rel} ({format_bytes(new[rel][0])})",
    )
    append_section(
        "REMOVED",
        removed,
        lambda rel: f"  - {rel} ({format_bytes(old[rel][0])})",
    )
    append_section(
        "SIZE_CHANGED",
        changed,
        lambda rel: (
            f"  * {rel} "
            f"{format_bytes(old[rel][0])} -> {format_bytes(new[rel][0])} "
            f"({format_bytes(new[rel][0] - old[rel][0])})"
        ),
    )

    output_dir = BUILD_DIR / "reports"
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / f"build_compare_{time.strftime('%Y%m%d_%H%M%S')}.txt"
    report_path.write_text("\n".join(report_lines), encoding="utf-8")

    info("")
    info("Build package comparison:")
    for line in report_lines[:11]:
        info(line)
    info(f"full_report: {report_path}")
    return report_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the PyInstaller onedir release package.")
    parser.add_argument("--build-dir", type=Path, default=DEFAULT_BUILD_DIR,
                        help="Package directory under build/ (default: build/package).")
    parser.add_argument("--update-package", action="store_true",
                        help="Also create the incremental package next to the full package.")
    parser.add_argument(
        "--compare",
        nargs="?",
        const=str(DEFAULT_COMPARE_DIR),
        default="",
        help="Compare the new dist package with an old package directory after build.",
    )
    parser.add_argument(
        "--compare-only",
        nargs="?",
        const=str(DEFAULT_COMPARE_DIR),
        default="",
        help="Only compare an old package directory with the current dist package; do not build.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        configure_build_dir(args.build_dir)
    except BuildError as exc:
        print(exc, file=sys.stderr)
        return 1
    if args.compare_only:
        try:
            compare_dist(Path(args.compare_only).resolve())
        except BuildError as e:
            print(f"\nCompare failed.\n{e}", file=sys.stderr)
            return 1
        return 0

    env = build_env()
    try:
        pyi = pyinstaller_cmd(env)
        info(f"Using: {' '.join(pyi)}")
        clean()
        build_ui(pyi, env)
        build_server(pyi, env)
        merge_server_into_app()
        verify_base_runtime()
        copy_pynv_video_codec()
        remove_stale_icu()
        verify_no_duplicate_critical_dlls()
        prepare_resources_and_models()
        verify_player_depth_runtime()
        verify_rtx_vsr_runtime()
        copy_clip_tokenizer_cache()
        copy_cuda_auxiliary_dlls()
        copy_ort_cuda_ep_dependencies()
        copy_ort_tensorrt_ep_dependencies()
        # Last CUDA step: overlay the pip sm_120-native runtime DLLs so they win
        # over any system-toolkit DLLs PyInstaller/auto-collect pulled in.
        copy_pip_cuda_runtime_dlls()
        verify_base_runtime()
        verify_clip_tokenizer_runtime()
        verify_cuda_auxiliary_runtime()
        verify_ort_cuda_ep_runtime()
        verify_ort_tensorrt_ep_runtime()
        verify_ort_providers()
        run_frozen_probe(env)
        if args.compare:
            compare_dist(Path(args.compare).resolve())
        if args.update_package:
            run([sys.executable, str(ROOT / "make_update_package.py"), "--source", str(DIST_DIR),
                 "--output", str(DIST_DIR.parent / "update")], env=env)
    except BuildError as e:
        print(f"\nBuild failed.\n{e}", file=sys.stderr)
        return 1

    print("\nBuild complete:")
    print(f"  {DIST_DIR / (APP_NAME + '.exe')}")
    print(f"  {DIST_DIR / (SERVER_NAME + '.exe')}")
    print(f'\nThis is an onedir build. Distribute the whole "{DIST_DIR}" folder, not only the exe.')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

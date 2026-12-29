from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import stat
import tempfile
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parent
APP_NAME = "Thru3D_Media_Server"
DEFAULT_SOURCE = ROOT / "build" / "package" / "dist" / APP_NAME
DEFAULT_BASELINE = ROOT / ".base" / APP_NAME
DEFAULT_OUTPUT = DEFAULT_SOURCE.parent / "update"


class UpdatePackageError(RuntimeError):
    pass


def fail(message: str) -> None:
    raise UpdatePackageError(message)


def info(message: str) -> None:
    print(message, flush=True)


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


def copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        try:
            dst.chmod(stat.S_IWRITE)
        except OSError:
            pass
    shutil.copy2(src, dst)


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


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot_tree(root: Path) -> dict[str, tuple[int, Path]]:
    files: dict[str, tuple[int, Path]] = {}
    for item in root.rglob("*"):
        if "__pycache__" in item.relative_to(root).parts:
            continue
        if not item.is_file():
            continue
        rel = item.relative_to(root).as_posix()
        files[rel] = (item.stat().st_size, item)
    return files


def is_changed(src: Path, base: Path, src_size: int, base_size: int) -> bool:
    if src_size != base_size:
        return True
    return file_sha256(src) != file_sha256(base)


def validate_paths(source: Path, baseline: Path, output: Path) -> tuple[Path, Path, Path]:
    source = source.resolve()
    baseline = baseline.resolve()
    absolute_output = Path(os.path.abspath(output))
    output = output.resolve()

    if absolute_output != output:
        fail(f"Refusing a redirected update directory: {absolute_output}")
    if not source.exists():
        fail(f"Source package directory not found: {source}")
    if not source.is_dir():
        fail(f"Source package path is not a directory: {source}")
    if not baseline.exists():
        fail(f"Baseline package directory not found: {baseline}")
    if not baseline.is_dir():
        fail(f"Baseline package path is not a directory: {baseline}")
    for left, right in ((output, source), (output, baseline), (source, baseline)):
        if left.is_relative_to(right) or right.is_relative_to(left):
            fail(f"Package directories must not overlap: {left} and {right}")

    return source, baseline, output


def _check_existing_output(output: Path, *, clean: bool) -> None:
    if not output.exists():
        return
    if not output.is_dir():
        fail(f"Update output is not a directory: {output}")
    if not any(output.iterdir()):
        return
    files = set()
    for path in output.rglob("*"):
        if path.is_symlink() or path.is_junction():
            fail(f"Refusing redirected update contents: {path}")
        if path.is_file():
            files.add(path.relative_to(output).as_posix())
    if not clean:
        return
    # Only replace a previous update at this location. Preserve directories
    # containing unrelated files, including additions after the last build.
    manifest = output / "update_manifest.txt"
    if not manifest.is_file():
        fail(f"Refusing to clean unrecognized output directory: {output}")
    try:
        lines = manifest.read_text(encoding="utf-8").splitlines()
        entries = lines[lines.index("ADDED") + 1:lines.index("REMOVED_NOT_INCLUDED")]
    except (OSError, ValueError) as exc:
        fail(f"Cannot verify the previous update manifest {manifest}: {exc}")
    managed = {line[2:].rsplit(" (", 1)[0] for line in entries if line.startswith("  ") and line.endswith(")")}
    if f"output:     {output}" not in lines or files - managed - {manifest.name}:
        fail(f"Refusing to clean unrelated files in {output}")


def make_update_package(source: Path, baseline: Path, output: Path, *, clean: bool, dry_run: bool) -> Path:
    source, baseline, output = validate_paths(source, baseline, output)
    if dry_run:
        return _write_package(source, baseline, output, destination=None)
    _check_existing_output(output, clean=clean)
    if not clean:
        return _write_package(source, baseline, output, destination=output)

    # Stage before replacing the last successful update. A copy failure or
    # a locked file must not leave a partial release in the output directory.
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".update-", dir=output.parent) as work:
        staged = Path(work) / "new"
        _write_package(source, baseline, output, destination=staged)
        previous = output.with_name(f".{output.name}-previous-{uuid.uuid4().hex}")
        if output.exists():
            _check_existing_output(output, clean=True)
            output.rename(previous)
        try:
            staged.rename(output)
        except OSError:
            if previous.exists():
                previous.rename(output)
            raise
        remove_path(previous)
    return output / "update_manifest.txt"


def _write_package(source: Path, baseline: Path, output: Path, *, destination: Path | None) -> Path:
    dry_run = destination is None
    if destination is not None:
        destination.mkdir(parents=True, exist_ok=True)

    source_files = snapshot_tree(source)
    baseline_files = snapshot_tree(baseline)

    added: list[str] = []
    changed: list[str] = []
    removed = sorted(set(baseline_files) - set(source_files))

    for rel in sorted(source_files):
        src_size, src_path = source_files[rel]
        base_entry = baseline_files.get(rel)
        if base_entry is None:
            added.append(rel)
            if destination is not None:
                copy_file(src_path, destination / rel)
                info(f"copied added: {rel}")
            continue
        base_size, base_path = base_entry
        if is_changed(src_path, base_path, src_size, base_size):
            changed.append(rel)
            if destination is not None:
                copy_file(src_path, destination / rel)
                info(f"copied changed: {rel}")

    copied = added + changed
    copied_size = sum(source_files[rel][0] for rel in copied)
    source_size = sum(size for size, _ in source_files.values())
    baseline_size = sum(size for size, _ in baseline_files.values())

    lines = [
        f"created_at: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"baseline:   {baseline}",
        f"source:     {source}",
        f"output:     {output}",
        f"dry_run:    {dry_run}",
        "",
        f"baseline_files: {len(baseline_files)}",
        f"source_files:   {len(source_files)}",
        f"added:          {len(added)}",
        f"changed:        {len(changed)}",
        f"removed:        {len(removed)}",
        f"copied_files:   {len(copied)}",
        f"baseline_size:  {format_bytes(baseline_size)}",
        f"source_size:    {format_bytes(source_size)}",
        f"update_size:    {format_bytes(copied_size)}",
        "",
        "Install note:",
        "  Extract this update package over the matching full installation directory.",
        "  Removed files are listed below but are not deleted automatically by this package.",
        "",
    ]

    def append_section(title: str, rows: list[str]) -> None:
        lines.append(title)
        if not rows:
            lines.append("  (none)")
        else:
            for rel in rows:
                suffix = ""
                if rel in source_files:
                    suffix = f" ({format_bytes(source_files[rel][0])})"
                lines.append(f"  {rel}{suffix}")
        lines.append("")

    append_section("ADDED", added)
    append_section("CHANGED", changed)
    append_section("REMOVED_NOT_INCLUDED", removed)

    if destination is None:
        manifest_path = ROOT / "build" / "reports" / f"update_manifest_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        manifest_path = destination / "update_manifest.txt"
    manifest_path.write_text("\n".join(lines), encoding="utf-8")

    info("")
    info("Update package:")
    for line in lines[:15]:
        info(line)
    info(f"manifest: {manifest_path if dry_run else output / manifest_path.name}")
    return manifest_path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create an incremental update package by comparing a full dist package with a baseline package."
    )
    parser.add_argument(
        "baseline",
        nargs="?",
        default=str(DEFAULT_BASELINE),
        help=f"Baseline full package directory. Default: {DEFAULT_BASELINE}",
    )
    parser.add_argument(
        "--source",
        default=str(DEFAULT_SOURCE),
        help=f"New full package directory. Default: {DEFAULT_SOURCE}",
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help=f"Directory to write changed files into. Default: {DEFAULT_OUTPUT}",
    )
    parser.add_argument("--no-clean", action="store_true", help="Do not delete the output directory before copying.")
    parser.add_argument("--dry-run", action="store_true", help="Only compare and write a manifest; do not copy files.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        make_update_package(
            Path(args.source),
            Path(args.baseline),
            Path(args.output),
            clean=not args.no_clean,
            dry_run=args.dry_run,
        )
    except (UpdatePackageError, OSError) as e:
        info("")
        info(f"Update package failed: {e}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

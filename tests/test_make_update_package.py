from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import make_update_package as update


class UpdatePackageTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = update.ROOT / "build"
        scratch.mkdir(exist_ok=True)
        work = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.source = self.root / "new"
        self.baseline = self.root / "base"
        self.output = self.root / "update"
        for folder in (self.source, self.baseline):
            (folder / "models").mkdir(parents=True)
            (folder / "models/keep.onnx").write_bytes(b"model")
        (self.source / "pt_core.exe").write_bytes(b"new")
        (self.baseline / "pt_core.exe").write_bytes(b"old")
        (self.source / "added.bin").write_bytes(b"added")
        (self.baseline / "obsolete.bin").write_bytes(b"obsolete")

    def make(self, output=None, *, clean=True, dry_run=False):
        return update.make_update_package(self.source, self.baseline, output or self.output,
                                          clean=clean, dry_run=dry_run)

    def test_rejects_all_overlaps_before_clean(self) -> None:
        for output in (self.source, self.baseline, self.root, self.source / "models", self.baseline / "models"):
            with self.subTest(output=output), self.assertRaises(update.UpdatePackageError):
                self.make(output)
        with self.assertRaises(update.UpdatePackageError):
            update.validate_paths(self.source, self.source / "models", self.output)
        for folder in (self.source, self.baseline):
            self.assertEqual((folder / "models/keep.onnx").read_bytes(), b"model")

    def test_rejects_resolved_link_target_without_touching_it(self) -> None:
        external = self.root / "unrelated"
        external.mkdir()
        original = Path.resolve
        with (
            patch.object(Path, "resolve", lambda p: external if p == self.output else original(p)),
            self.assertRaises(update.UpdatePackageError),
        ):
            self.make()
        self.assertTrue(external.is_dir())
        self.assertFalse(self.output.exists())

    def test_unknown_output_and_new_unmanaged_content_are_preserved(self) -> None:
        self.output.mkdir()
        personal = self.output / "keep.txt"
        personal.write_bytes(b"unrelated")
        with self.assertRaises(update.UpdatePackageError):
            self.make()
        self.make(clean=False)
        with self.assertRaises(update.UpdatePackageError):
            self.make()
        self.assertEqual(personal.read_bytes(), b"unrelated")

    def test_rebuild_only_replaces_own_package_and_keeps_removed_files_out(self) -> None:
        manifest = self.make()
        self.assertEqual(manifest, self.output / "update_manifest.txt")
        self.assertIn("obsolete.bin", manifest.read_text(encoding="utf-8"))
        self.assertFalse((self.output / "obsolete.bin").exists())
        self.assertFalse((self.output / "models/keep.onnx").exists())
        self.assertEqual((self.output / "pt_core.exe").read_bytes(), b"new")
        self.assertEqual((self.output / "added.bin").read_bytes(), b"added")
        (self.source / "added.bin").unlink()
        self.make()
        self.assertFalse((self.output / "added.bin").exists())
        self.assertEqual((self.baseline / "pt_core.exe").read_bytes(), b"old")

    def test_failed_copy_or_publish_does_not_lose_last_update(self) -> None:
        manifest = self.make()
        original = manifest.read_bytes()
        (self.source / "pt_core.exe").write_bytes(b"replacement")
        rename = Path.rename

        def fail_publish(path, target):
            if path.name == "new" and target == self.output:
                raise PermissionError("locked")
            return rename(path, target)

        for fault in (patch.object(update, "copy_file", side_effect=OSError("full")),
                      patch.object(Path, "rename", fail_publish)):
            with fault, self.assertRaises(OSError):
                self.make()
            self.assertEqual((self.output / "pt_core.exe").read_bytes(), b"new")
            self.assertEqual(manifest.read_bytes(), original)

    def test_dry_run_only_writes_a_report(self) -> None:
        with patch.object(update, "ROOT", self.root):
            manifest = self.make(dry_run=True)
        self.assertEqual(manifest.parent, self.root / "build/reports")
        self.assertTrue(manifest.is_file())
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()

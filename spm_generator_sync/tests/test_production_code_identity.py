import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_DIR))

import connected_run  # noqa: E402


class ProductionCodeIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        module_path = self.root / "spm_generator_sync" / "connected_run.py"
        patch = mock.patch.object(connected_run, "__file__", str(module_path))
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, relative, data=b"x = 1\n"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_prunes_worktrees_and_generated_directories_before_descent(self):
        expected = ["gui.PYW", "library/cache/plugin.py", "untracked/job.py"]
        for relative in expected:
            self.write(relative)
        self.write("library/notes.txt")
        excluded = [
            "__pycache__", "sk_batch/cache", "work", "library/tests",
            "reports", ".claude/worktrees", "external/checkout",
        ]
        for directory in excluded:
            self.write(f"{directory}/deeper/irrelevant.py")
        self.write("external/checkout/.git", b"gitdir: elsewhere\n")

        visited = set()
        scandir = os.scandir

        def observe(path):
            visited.add(Path(path))
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=observe):
            identity = connected_run.production_code_identity()
        self.assertTrue(identity["stable"], identity["errors"])
        self.assertEqual(identity["source_count"], len(expected))
        for directory in excluded:
            self.assertNotIn(self.root / directory, visited)
        # Receipts on an already-clean installation use this exact record shape
        # and case-insensitive path order.
        manifest = [{
            "path": relative,
            "exists": True,
            "size": 6,
            "sha256": hashlib.sha256(b"x = 1\n").hexdigest(),
            "symlink": False,
            "reparse_point": False,
            "symlink_target": None,
        } for relative in expected]
        self.assertEqual(identity["manifest_sha256"], connected_run._digest(manifest))

    def test_git_ignored_source_and_tracked_exception(self):
        try:
            subprocess.run(["git", "init", "-q", self.root], check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"Git unavailable: {exc}")
        self.write(".gitignore", b"*.local.py\n/ignored-dir/\n")
        self.write("kept.local.py")
        subprocess.run(
            ["git", "-C", self.root, "-c", "core.autocrlf=false",
             "add", "-f", "kept.local.py"], check=True,
        )
        self.write("another.local.py")
        self.write("ignored-dir/ignore.pyw")
        first = connected_run.production_code_identity()
        self.assertTrue(first["stable"], first["errors"])
        self.assertEqual(first["source_count"], 1)
        self.write("another.local.py", b"unrelated")
        self.assertEqual(first, connected_run.production_code_identity())
        self.write("kept.local.py", b"updated")
        self.assertNotEqual(
            first["manifest_sha256"],
            connected_run.production_code_identity()["manifest_sha256"],
        )

    def test_real_source_content_membership_and_timestamp(self):
        path = self.write("worker.py")
        first = connected_run.production_code_identity()
        original = path.stat()
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns + 2_000_000_000))
        touched = connected_run.production_code_identity()
        self.assertEqual(first["manifest_sha256"], touched["manifest_sha256"])
        self.write("worker.py", b"x = 2\n")
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        edited = connected_run.production_code_identity()
        self.assertNotEqual(first["manifest_sha256"], edited["manifest_sha256"])
        added = self.write("new_worker.pyw")
        expanded = connected_run.production_code_identity()
        self.assertEqual(expanded["source_count"], 2)
        self.assertNotEqual(edited["manifest_sha256"], expanded["manifest_sha256"])
        added.unlink()
        self.assertEqual(edited, connected_run.production_code_identity())

    def test_new_source_appearing_during_hash_marks_capture_unstable(self):
        self.write("first.py")
        read = connected_run.file_content_identity

        def add_source(path):
            self.write("second.pyw")
            return read(path)

        with mock.patch.object(connected_run, "file_content_identity", side_effect=add_source):
            capture = connected_run.production_code_identity()
        self.assertFalse(capture["stable"])
        self.assertNotEqual(capture["inventory_before_sha256"], capture["inventory_after_sha256"])

    def test_missing_content_between_equal_inventory_snapshots_is_unstable(self):
        self.write("worker.py")
        missing = {"exists": False}
        with mock.patch.object(connected_run, "file_content_identity", return_value=missing):
            capture = connected_run.production_code_identity()
        self.assertFalse(capture["stable"])
        self.assertTrue(capture["errors"])

    def test_same_size_edit_between_content_reads_is_unstable_with_restored_mtime(self):
        source = self.write("worker.py")
        timestamps = source.stat()
        open_path = Path.open

        def open_and_change_on_rewind(path, *args, **kwargs):
            stream = open_path(path, *args, **kwargs)
            if path == source and args == ("rb",):
                rewind = stream.seek

                def change_then_seek(offset):
                    with open_path(source, "wb") as writer:
                        writer.write(b"x = 2\n")
                    os.utime(source, ns=(timestamps.st_atime_ns, timestamps.st_mtime_ns))
                    return rewind(offset)

                stream.seek = change_then_seek
            return stream

        with mock.patch.object(Path, "open", new=open_and_change_on_rewind):
            capture = connected_run.production_code_identity()
        self.assertFalse(capture["stable"])
        self.assertEqual(capture["inventory_before_sha256"], capture["inventory_after_sha256"])
        self.assertIn("ContentChangedDuringHash", [e["error_type"] for e in capture["errors"]])

    def test_unreadable_directory_and_empty_installation_are_unstable(self):
        self.assertFalse(connected_run.production_code_identity()["stable"])
        self.write("gui.pyw")
        hidden = self.write("library/other.py").parent
        scandir = os.scandir

        def reject(path):
            if Path(path) == hidden:
                raise PermissionError(f"cannot enumerate {path}")
            return scandir(path)

        with mock.patch.object(os, "scandir", side_effect=reject):
            capture = connected_run.production_code_identity()
        self.assertFalse(capture["stable"])
        self.assertTrue(capture["errors"])


if __name__ == "__main__":
    unittest.main()

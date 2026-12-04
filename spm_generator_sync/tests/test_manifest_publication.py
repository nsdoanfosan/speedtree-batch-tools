"""Atomic relationship publication and deterministic external-writer boundaries."""

import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


TOOL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL))
import spm_generator_sync as sync

if not hasattr(sync, "save_manifest"):
    from spm_generator_sync import spm_generator_sync as sync

publication = sync.manifest_publication


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


class ManifestPublicationTests(unittest.TestCase):
    def test_successful_external_pid_edit_at_final_optimistic_check(self):
        writer = """
import os, sys
from pathlib import Path
path = Path(sys.argv[1])
if sys.argv[2] == "unlink":
    path.unlink()
elif sys.argv[2] == "replace":
    new = path.with_suffix(".external")
    new.write_bytes(b'{"writer":"external"}')
    os.replace(new, path)
else:
    path.write_bytes(b'{"writer":"external"}')
"""
        for mode in ("replace", "inplace", "unlink"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                path = sync.save_manifest(folder, {"version": 1})
                expected = digest(path.read_bytes())
                check = sync._assert_version

                def other_pid(target, sha, stage):
                    check(target, sha, stage)
                    subprocess.run([sys.executable, "-B", "-c", writer, str(path), mode],
                                   check=True, timeout=10)

                with mock.patch.object(sync, "_assert_version", side_effect=other_pid):
                    with self.assertRaises(sync.SyncConflictError) as caught:
                        sync.save_manifest(folder, {"version": 2}, expected_fingerprint=expected)
                actual = None if mode == "unlink" else digest(b'{"writer":"external"}')
                self.assertEqual(caught.exception.conflicts, ({
                    "path": str(path), "stage": "publish",
                    "expected_sha256": expected, "observed_sha256": actual,
                },))
                self.assertEqual(path.exists(), mode != "unlink")
                if path.exists():
                    self.assertEqual(path.read_bytes(), b'{"writer":"external"}')
                self.assertFalse(publication.has_pending(path))

    def test_interrupted_real_publication_recovers_before_next_load_and_can_retry(self):
        # Killing the child discards its in-flight NTFS write. On POSIX kill
        # after a real exchange displaced an actual competing JSON version.
        child = """
import os, sys, time
from pathlib import Path
import spm_generator_sync as sync
p, ready = map(Path, sys.argv[1:3])
sha = sys.argv[3]
api = sync.manifest_publication
if os.name == 'nt':
    write = api._write_transaction_stream
    def stop(stream, payload):
        write(stream, payload)
        ready.touch()
        time.sleep(60)
    api._write_transaction_stream = stop
else:
    swap = api._exchange
    def stop(live, candidate):
        incoming = live.with_suffix('.external')
        incoming.write_bytes(b'{"writer":"external"}')
        os.replace(incoming, live)
        swap(live, candidate)
        ready.touch()
        time.sleep(60)
    api._exchange = stop
sync.save_manifest(p.parent, {'version': 2}, expected_fingerprint=sha)
"""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            before = live.read_bytes()
            ready = folder / "ready"
            proc = subprocess.Popen([sys.executable, "-B", "-c", child, str(live), str(ready), digest(before)],
                                    cwd=TOOL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline and proc.poll() is None:
                    time.sleep(0.01)
                if not ready.exists():
                    self.fail(f"publisher did not reach its commit boundary (exit {proc.poll()})")
                if os.name == "nt":
                    self.assertEqual(live.read_bytes(), before)
            finally:
                proc.kill()
                proc.communicate(timeout=10)
            previous = before if os.name == "nt" else b'{"writer":"external"}'
            loaded, fingerprint = sync.load_manifest_snapshot(folder)
            self.assertEqual(fingerprint, digest(previous))
            self.assertEqual(live.read_bytes(), previous)
            self.assertFalse(publication.has_pending(live))
            sync.save_manifest(folder, {"version": 3}, expected_fingerprint=fingerprint)
            self.assertEqual(sync.load_manifest(folder)["version"], 3)

    def test_open_reader_finishes_the_old_generation_after_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"first": "old", "second": "old"})
            before = live.read_bytes()
            with publication.open_committed(live) as reader:
                split = before.index(b'"second"')
                head = reader.read(split)
                sync.save_manifest(folder, {"first": "new", "second": "new"}, expected_fingerprint=digest(before))
                self.assertEqual(head + reader.read(), before)
            self.assertEqual(sync.load_manifest(folder)["first"], "new")

    @unittest.skipUnless(os.name == "nt", "Windows security and alternate streams")
    def test_published_json_keeps_its_explicit_acl_hidden_bit_and_alternate_stream(self):
        import ctypes
        from ctypes import wintypes
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            before = digest(live.read_bytes())
            user = subprocess.check_output(["whoami"], text=True).strip()
            subprocess.run(["icacls", str(live), "/inheritance:r", "/grant:r", f"{user}:F", "*S-1-5-18:R"],
                           check=True, capture_output=True)
            initial_acl = subprocess.check_output(["icacls", str(live)])
            stream = Path(str(live) + ":publication_test")
            stream.write_bytes(b"preserved")
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
            kernel.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
            attributes = kernel.GetFileAttributesW(str(live))
            self.assertTrue(kernel.SetFileAttributesW(str(live), attributes | 2))
            try:
                sync.save_manifest(folder, {"version": 2}, expected_fingerprint=before)
                self.assertTrue(kernel.GetFileAttributesW(str(live)) & 2)
                self.assertEqual(subprocess.check_output(["icacls", str(live)]), initial_acl)
                self.assertEqual(stream.read_bytes(), b"preserved")
            finally:
                kernel.SetFileAttributesW(str(live), attributes)

    @unittest.skipIf(os.name == "nt", "POSIX recovery directory")
    def test_recovery_does_not_remove_a_foreign_directory_or_follow_a_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            outside = folder / "external"
            outside.mkdir()
            valuable = outside / "candidate"
            valuable.write_bytes(b"external file")
            recovery = publication._pending_dir(live)
            recovery.symlink_to(outside, target_is_directory=True)
            data, current = sync.load_manifest_snapshot(folder)
            self.assertEqual(data["version"], 1)
            with self.assertRaises(FileExistsError):
                sync.save_manifest(folder, {"version": 2}, expected_fingerprint=current)
            self.assertEqual(valuable.read_bytes(), b"external file")
            recovery.unlink()
            recovery.mkdir()
            collision = recovery / "candidate"
            collision.write_bytes(b"unrelated data")
            data, current = sync.load_manifest_snapshot(folder)
            self.assertEqual(data["version"], 1)
            with self.assertRaises(FileExistsError):
                sync.save_manifest(folder, {"version": 2}, expected_fingerprint=current)
            self.assertEqual(collision.read_bytes(), b"unrelated data")

    @unittest.skipIf(os.name == "nt", "POSIX exchange compensation boundary")
    def test_later_external_deletion_survives_compensation(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            before = digest(live.read_bytes())
            exchange = publication._exchange
            attempts = []

            def delete_during_restore(target, candidate):
                if not attempts:
                    replacement = folder / "from_editor"
                    replacement.write_bytes(b'{"editor":1}')
                    os.replace(replacement, target)
                else:
                    target.unlink()
                attempts.append(target)
                exchange(target, candidate)

            with mock.patch.object(publication, "_exchange", side_effect=delete_during_restore):
                with self.assertRaises(sync.SyncConflictError) as caught:
                    sync.save_manifest(folder, {"version": 2}, expected_fingerprint=before)
            self.assertFalse(live.exists())
            self.assertFalse(publication.has_pending(live))
            self.assertEqual(len(attempts), 2)
            self.assertEqual(caught.exception.conflicts[0]["observed_sha256"], digest(b'{"editor":1}'))

    @unittest.skipIf(os.name == "nt", "POSIX exchange compensation boundary")
    def test_second_external_save_at_first_compensation_is_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            old = digest(live.read_bytes())
            api = publication._exchange
            writes = [b'{"editor":1}', b'{"editor":2}']

            def exchange(target, candidate):
                if writes:
                    incoming = folder / "editor"
                    incoming.write_bytes(writes.pop(0))
                    os.replace(incoming, target)
                api(target, candidate)

            with mock.patch.object(publication, "_exchange", side_effect=exchange):
                with self.assertRaises(sync.SyncConflictError) as caught:
                    sync.save_manifest(folder, {"version": 2}, expected_fingerprint=old)
            self.assertEqual(live.read_bytes(), b'{"editor":2}')
            self.assertEqual(caught.exception.conflicts[0]["observed_sha256"], digest(b'{"editor":1}'))
            self.assertFalse(publication.has_pending(live))

    def test_preflight_conflict_even_if_external_json_removed_the_requested_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = sync.save_manifest(folder, {"groups": [{"master": "master.spm"}]})
            sealed = digest(path.read_bytes())
            path.write_bytes(b'{"groups":[]}')
            with self.assertRaises(sync.SyncConflictError) as caught:
                sync.apply_group_transaction(folder, "master.spm", verify_speedtree=False,
                                             expected_manifest_fingerprint=sealed)
            self.assertEqual(caught.exception.conflicts[0]["stage"], "preflight")
            self.assertEqual(caught.exception.conflicts[0]["observed_sha256"], digest(path.read_bytes()))

    @unittest.skipUnless(os.name == "nt", "Windows mandatory transaction reservation")
    def test_actual_closed_guard_handle_still_excludes_an_independent_writer_before_commit(self):
        external = """
import os, sys
from pathlib import Path
live, source = map(Path, sys.argv[1:])
for op in (lambda: live.write_bytes(b'{"other":1}'), lambda: os.replace(source, live), live.unlink):
    try:
        op()
    except OSError:
        continue
    raise AssertionError("external publication succeeded while TxF reserved the live file")
"""
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            before = digest(live.read_bytes())
            incoming = folder / "external"
            incoming.write_bytes(b'{"other":2}')
            write = publication._write_transaction_stream

            def after_original_handle_closed(stream, payload):
                write(stream, payload)
                subprocess.run([sys.executable, "-B", "-c", external, str(live), str(incoming)],
                               check=True, capture_output=True, timeout=10)
                self.assertEqual(digest(live.read_bytes()), before)

            with mock.patch.object(publication, "_write_transaction_stream", side_effect=after_original_handle_closed):
                sync.save_manifest(folder, {"version": 2}, expected_fingerprint=before)
            self.assertEqual(sync.load_manifest(folder)["version"], 2)
            self.assertEqual(incoming.read_bytes(), b'{"other":2}')

    @unittest.skipUnless(os.name == "nt", "Windows transaction isolation")
    def test_writer_busy_with_same_bytes_is_not_a_proven_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            live = sync.save_manifest(folder, {"version": 1})
            before = live.read_bytes()
            with live.open("r+b"):
                with self.assertRaises(OSError):
                    sync.save_manifest(folder, {"version": 2}, expected_fingerprint=digest(before))
            self.assertEqual(live.read_bytes(), before)
            sync.save_manifest(folder, {"version": 2}, expected_fingerprint=digest(before))
            self.assertEqual(sync.load_manifest(folder)["version"], 2)

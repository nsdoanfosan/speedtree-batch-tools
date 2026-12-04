import gc
import gzip
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
import xml.etree.ElementTree as ET
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

from test_connected_retry_history import GUI
from test_spm_generator_sync import make_master, make_target, property_xml, write_spm


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def branch_property(path, name):
    root = ET.fromstring(gzip.decompress(path.read_bytes()))
    return root.findtext(
        "./Generators/Generator[GUID='target-leaf-branch']/Properties/"
        f"Property[Name='{name}']/Value"
    )


class ConnectedExternalEditTkTests(unittest.TestCase):
    def tearDown(self):
        # Collect Tk variable cycles on the main thread before other workers run.
        gc.collect()

    def wait_for(self, root, condition):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for the Sync GUI worker")

    def wait_for_idle(self, app):
        self.wait_for(app.root, lambda: app.active_job is None and not app.pending_jobs)

    @contextmanager
    def open_app(self):
        root = tk.Tk()
        root.withdraw()
        app = GUI.App(root)
        try:
            self.wait_for(root, lambda: bool(app.board) and app.active_job is None)
            yield app
        finally:
            app.shutdown_shared_queue()
            self.wait_for(root, lambda: app._shutdown_complete)
            root.destroy()

    def read_receipt(self, app):
        jobs = [job for job in app.shared_queue_runtime.queue.snapshot()["jobs"]
                if (job.get("result") or {}).get("run_id")]
        job = max(jobs, key=lambda entry: entry["sequence"])
        anchor = job["result"]["report"]
        data = Path(anchor["path"]).read_bytes()
        self.assertEqual(sha256(data), anchor["sha256"])
        return job, json.loads(data)

    def test_external_edit_survives_backup_conflict_and_only_its_group_resumes(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as patches:
            private = Path(temp)
            board = private / "board"
            folder = board / "trees"
            folder.mkdir(parents=True)
            scratch = private / "temp"
            scratch.mkdir()
            patches.enter_context(mock.patch.dict(os.environ, {
                "LOCALAPPDATA": str(private / "local"), "XDG_STATE_HOME": str(private / "state"),
                "TMP": str(scratch), "TEMP": str(scratch),
            }))
            patches.enter_context(mock.patch.object(tempfile, "tempdir", str(scratch)))
            patches.enter_context(mock.patch.multiple(
                GUI, CONFIG_PATH=private / "config.json", CACHE_PATH=private / "cache.json",
                REPORT_DIR=private / "reports",
            ))
            GUI.CONFIG_PATH.write_text(json.dumps({
                "tree_root": str(board), "sk_only": False, "verify_speedtree": False,
            }), encoding="utf-8")
            patches.enter_context(mock.patch.object(GUI.messagebox, "askyesno", return_value=True))
            patches.enter_context(mock.patch.object(GUI.messagebox, "showinfo"))
            errors = patches.enter_context(mock.patch.object(GUI.messagebox, "showerror"))

            masters = [folder / f"{name}_01.spm" for name in "abc"]
            targets = [folder / f"{name}_02.spm" for name in "abc"]
            other_a = folder / "a_03.spm"
            mapping = {"Leaf 2": "Leaf", "BranchBig": "Branch",
                       "BranchSmall": None, "End 2": "End"}
            engine = GUI.engine
            manifest = engine.default_manifest()
            for master, target in zip(masters, targets):
                write_spm(master, make_master())
                engine.set_master(manifest, master.name)
                children = [target, other_a] if master == masters[0] else [target]
                for child in children:
                    write_spm(child, make_target())
                    engine.assign_follower(manifest, master.name, child.name, mapping, confirmed=True)
            engine.save_manifest(folder, manifest)
            masters_before = [master.read_bytes() for master in masters]
            target_before = targets[0].read_bytes()
            other_a_before = other_a.read_bytes()
            peers_before = [target.read_bytes() for target in targets[1:]]
            unmanaged = "Random Seeds:Generation"
            external_xml = make_target().replace(property_xml(unmanaged, "888"),
                                                 property_xml(unmanaged, "987654"))
            editor_save = private / "editor-save.spm"
            write_spm(editor_save, external_xml)
            external_saves = []
            attempts = []
            apply_group = engine.apply_group_transaction

            def interleave_editor_save(folder, master, *args, **kwargs):
                attempts.append(master)
                if master == masters[0].name and not external_saves:
                    progress = kwargs["progress_callback"]

                    def save_while_backing_up(stage, percent):
                        progress(stage, percent)
                        if "원본 백업" in stage and other_a.name in stage and not external_saves:
                            subprocess.run(
                                [sys.executable, "-I", "-S", "-c",
                                 "import os, sys; os.replace(sys.argv[1], sys.argv[2])",
                                 str(editor_save), str(targets[0])],
                                cwd=private, check=True, timeout=15,
                            )
                            external_saves.append(targets[0].read_bytes())

                    kwargs["progress_callback"] = save_while_backing_up
                return apply_group(folder, master, *args, **kwargs)

            patches.enter_context(mock.patch.object(
                engine, "apply_group_transaction", side_effect=interleave_editor_save
            ))
            with self.open_app() as app:
                app.apply_connected_board()
                self.wait_for_idle(app)
                first_job, first = self.read_receipt(app)
                self.assertEqual(len(external_saves), 1)
                self.assertNotEqual(target_before, external_saves[0])
                self.assertEqual(sha256(targets[0].read_bytes()), sha256(external_saves[0]),
                                 "rollback overwrote the external editor's SPM")
                self.assertEqual(branch_property(targets[0], "Generation:First"), "0.95")
                self.assertEqual(other_a.read_bytes(), other_a_before)
                self.assertEqual(attempts, [master.name for master in masters])
                self.assertEqual((first_job["status"], first["status"]), ("failed", "partial"))
                self.assertEqual([row["outcome"] for row in first["unit_results"]],
                                 ["failed", "succeeded", "succeeded"])
                failure, = first["failures"]
                self.assertEqual(failure["reason_token"], "sync_external_change")
                conflict, = failure["conflicts"]
                self.assertEqual(Path(conflict["path"]), targets[0])
                self.assertEqual(conflict["stage"], "backup")
                self.assertEqual(conflict["expected_sha256"], sha256(target_before))
                self.assertEqual(conflict["observed_sha256"], sha256(external_saves[0]))
                self.assertNotIn("unchanged_dependency_digest", failure)
                self.assertTrue(failure["preserved_dependency_digest"])
                self.assertEqual(set(failure["independent_successor_ids"]),
                                 {row["unit_id"] for row in first["unit_results"][1:]})
                self.assertNotIn("retry_invalidated", first)
                peers_after = [target.read_bytes() for target in targets[1:]]
                peer_mtimes = [target.stat().st_mtime_ns for target in targets[1:]]
                partial_manifest = engine.load_manifest(folder)
                for before, after in zip(peers_before, peers_after):
                    self.assertNotEqual(sha256(before), sha256(after))

            with self.open_app() as app:
                source, _ = app._latest_connected_retry_report(board)
                self.assertEqual(source["run_id"], first["run_id"])
                app.retry_failed_connected_units()
                self.wait_for_idle(app)
                job, resumed = self.read_receipt(app)
                self.assertNotEqual(first_job["last_lease"]["owner_id"], job["last_lease"]["owner_id"])
                self.assertEqual((job["status"], resumed["status"]), ("completed", "ok"))
                self.assertEqual(resumed["retry_of"]["report"], first_job["result"]["report"])
                self.assertEqual([row["outcome"] for row in resumed["unit_results"]],
                                 ["succeeded"] * 3)
                self.assertEqual(attempts, [master.name for master in masters] + [masters[0].name])
                self.assertEqual([entry["master"] for entry in resumed["generator_sync"]], [masters[0].name])
                self.assertEqual([target.read_bytes() for target in targets[1:]], peers_after)
                self.assertEqual([target.stat().st_mtime_ns for target in targets[1:]], peer_mtimes)
                final_manifest = engine.load_manifest(folder)
                for master in masters[1:]:
                    self.assertEqual(engine.find_group(final_manifest, master.name),
                                     engine.find_group(partial_manifest, master.name))
                self.assertEqual([master.read_bytes() for master in masters], masters_before)
                self.assertEqual(branch_property(targets[0], unmanaged), "987654")
                self.assertEqual(branch_property(targets[0], "Generation:First"), "0.25")
                self.assertNotEqual(other_a.read_bytes(), other_a_before)
                master_doc = engine.SPMDocument.from_path(masters[0])
                for follower in engine.find_group(final_manifest, masters[0].name)["followers"]:
                    target_doc = engine.SPMDocument.from_path(folder / follower["file"])
                    self.assertEqual(follower["last_target_hash"],
                                     engine.target_sync_signature(master_doc, target_doc, follower["base_map"]))
                self.assertEqual(resumed["failures"], [])
                self.assertIsNone(app._latest_connected_retry_report(board))
                self.assertNotIn("retry_invalidated", resumed)
                errors.assert_not_called()

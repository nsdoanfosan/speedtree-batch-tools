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


def branch_property(path, name, guid="target-leaf-branch"):
    root = ET.fromstring(gzip.decompress(path.read_bytes()))
    return root.findtext(
        f"./Generators/Generator[GUID='{guid}']/Properties/"
        f"Property[Name='{name}']/Value"
    )


class ConnectedExternalEditTkTests(unittest.TestCase):
    def setUp(self):
        # Finish isolated patches, then finalize Tk variable cycles on this thread.
        self.addCleanup(gc.collect)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.private = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.board = self.private / "board"
        self.folder = self.board / "trees"
        self.folder.mkdir(parents=True)
        scratch = self.private / "temp"
        scratch.mkdir()
        self.stack.enter_context(mock.patch.dict(os.environ, {
            "LOCALAPPDATA": str(self.private / "local"), "XDG_STATE_HOME": str(self.private / "state"),
            "TMP": str(scratch), "TEMP": str(scratch),
        }))
        self.stack.enter_context(mock.patch.object(tempfile, "tempdir", str(scratch)))
        self.stack.enter_context(mock.patch.multiple(
            GUI, CONFIG_PATH=self.private / "config.json", CACHE_PATH=self.private / "cache.json",
            REPORT_DIR=self.private / "reports",
        ))
        GUI.CONFIG_PATH.write_text(json.dumps({
            "tree_root": str(self.board), "sk_only": False, "verify_speedtree": False,
        }), encoding="utf-8")
        self.stack.enter_context(mock.patch.object(GUI.messagebox, "askyesno", return_value=True))
        self.stack.enter_context(mock.patch.object(GUI.messagebox, "showinfo"))
        self.errors = self.stack.enter_context(mock.patch.object(GUI.messagebox, "showerror"))

        self.masters = [self.folder / f"{name}_01.spm" for name in "abc"]
        self.targets = [self.folder / f"{name}_02.spm" for name in "abc"]
        self.other_a = self.folder / "a_03.spm"
        mapping = {"Leaf 2": "Leaf", "BranchBig": "Branch", "BranchSmall": None, "End 2": "End"}
        engine = GUI.engine
        manifest = engine.default_manifest()
        for master, target in zip(self.masters, self.targets):
            write_spm(master, make_master())
            engine.set_master(manifest, master.name)
            children = [target, self.other_a] if master == self.masters[0] else [target]
            for child in children:
                write_spm(child, make_target())
                engine.assign_follower(manifest, master.name, child.name, mapping, confirmed=True)
        self.manifest_path = engine.save_manifest(self.folder, manifest)
        self.before = {path: path.read_bytes()
                       for path in [*self.masters, *self.targets, self.other_a, self.manifest_path]}
        self.external_bytes = None
        self.attempts = []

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

    def replace_from_external_process(self, path, payload):
        staged = self.private / "editor-save.tmp"
        staged.write_bytes(payload)
        subprocess.run(
            [sys.executable, "-I", "-S", "-c", "import os, sys; os.replace(sys.argv[1], sys.argv[2])",
             str(staged), str(path)], cwd=self.private, check=True, timeout=15,
        )
        self.external_bytes = path.read_bytes()
        self.assertEqual(self.external_bytes, payload)

    def track_groups(self, *, save_during_backup=None):
        apply_group = GUI.engine.apply_group_transaction

        def tracked(folder, master, *args, **kwargs):
            self.attempts.append(master)
            if save_during_backup is not None and self.attempts == [self.masters[0].name]:
                progress = kwargs["progress_callback"]

                def interleave(stage, percent):
                    progress(stage, percent)
                    if self.external_bytes is None and "원본 백업" in stage and self.other_a.name in stage:
                        save_during_backup()

                kwargs["progress_callback"] = interleave
            return apply_group(folder, master, *args, **kwargs)

        self.stack.enter_context(mock.patch.object(GUI.engine, "apply_group_transaction", side_effect=tracked))

    def publish_external_manifest(self, *, change_b_mapping=False):
        independent = self.folder / "external_author.spm"
        write_spm(independent, make_target())
        updated = GUI.engine.load_manifest(self.folder)
        updated["author_note"] = "saved by external editor"
        updated["independent"] = [independent.name]
        if change_b_mapping:
            group = GUI.engine.find_group(updated, self.masters[1].name)
            group["followers"][0]["base_map"].update({"BranchBig": None, "BranchSmall": "Branch"})
        payload = json.dumps(updated, ensure_ascii=False).encode("utf-8")
        self.track_groups()
        check = GUI.engine._assert_version

        def after_last_check(path, expected, stage):
            check(path, expected, stage)
            if (path == self.manifest_path and stage == "publish"
                    and self.external_bytes is None and self.attempts == [self.masters[0].name]):
                self.assertEqual(expected, sha256(self.before[path]))
                self.assertEqual(branch_property(self.targets[0], "Generation:First"), "0.25")
                self.assertNotEqual(self.other_a.read_bytes(), self.before[self.other_a])
                self.replace_from_external_process(path, payload)

        self.stack.enter_context(mock.patch.object(GUI.engine, "_assert_version", side_effect=after_last_check))
        return updated

    def first_run(self):
        with self.open_app() as app:
            app.apply_connected_board()
            self.wait_for_idle(app)
            first_job, first = self.read_receipt(app)
        self.assertIsNotNone(self.external_bytes, "the independent editor did not publish at the injected boundary")
        return first_job, first

    def assert_conflict(self, first, path, stage, released):
        failure, = first["failures"]
        self.assertEqual(failure["reason_token"], "sync_external_change")
        conflict, = failure["conflicts"]
        self.assertEqual(Path(conflict["path"]), path)
        self.assertEqual(conflict["stage"], stage)
        self.assertEqual(conflict["expected_sha256"], sha256(self.before[path]))
        self.assertEqual(conflict["observed_sha256"], sha256(self.external_bytes))
        self.assertNotEqual(conflict["expected_sha256"], conflict["observed_sha256"])
        self.assertNotIn("unchanged_dependency_digest", failure)
        self.assertTrue(failure["preserved_dependency_digest"])
        self.assertEqual(set(failure["independent_successor_ids"]),
                         {first["unit_results"][index]["unit_id"] for index in released})
        if path == self.manifest_path:
            rebases = failure["external_manifest_rebases"]
            self.assertEqual(set(rebases), set(failure["independent_successor_ids"]))
            original = json.loads(self.before[path])
            for index in released:
                unit = first["unit_results"][index]
                row = rebases[unit["unit_id"]]
                self.assertEqual(Path(row["manifest_path"]), path)
                self.assertEqual(row["expected_sha256"], conflict["expected_sha256"])
                self.assertEqual(row["observed_sha256"], conflict["observed_sha256"])
                self.assertEqual(row["previous_digest"], unit["planned_dependency_identity"]["digest"])
                self.assertNotEqual(row["previous_digest"], row["digest"])
                group = GUI.engine.find_group(original, self.masters[index].name)
                follower, = group["followers"]
                inputs = {"version": original["version"], "master": group["master"],
                          "base_categories": group["base_categories"],
                          "followers": [{k: follower[k] for k in ("file", "base_map", "base_map_confirmed")}]}
                projection = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                self.assertEqual(row["group_sha256"], sha256(projection.encode("utf-8")))
        self.assertNotIn("retry_invalidated", first)

    def reopen_and_resume(self, first_job, first):
        with self.open_app() as app:
            source, _ = app._latest_connected_retry_report(self.board)
            self.assertEqual(source["run_id"], first["run_id"])
            app.retry_failed_connected_units()
            self.wait_for_idle(app)
            job, resumed = self.read_receipt(app)
            self.assertIsNone(app._latest_connected_retry_report(self.board))
        self.assertNotEqual(first_job["last_lease"]["owner_id"], job["last_lease"]["owner_id"])
        self.assertEqual((job["status"], resumed["status"]), ("completed", "ok"))
        self.assertEqual(resumed["retry_of"]["report"], first_job["result"]["report"])
        self.assertEqual([row["outcome"] for row in resumed["unit_results"]], ["succeeded"] * 3)
        self.assertEqual(resumed["failures"], [])
        self.assertNotIn("retry_invalidated", resumed)
        self.errors.assert_not_called()
        return resumed

    def assert_authenticated_resume_of_a(self, first_job, first):
        self.assertEqual(self.attempts, [master.name for master in self.masters])
        self.assertEqual((first_job["status"], first["status"]), ("failed", "partial"))
        self.assertEqual([row["outcome"] for row in first["unit_results"]], ["failed", "succeeded", "succeeded"])
        self.assertEqual(self.other_a.read_bytes(), self.before[self.other_a])
        self.assertEqual(branch_property(self.targets[0], "Generation:First"), "0.95")
        peers = self.targets[1:]
        saved = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in peers}
        partial_manifest = GUI.engine.load_manifest(self.folder)
        for path in peers:
            self.assertNotEqual(sha256(saved[path][0]), sha256(self.before[path]))

        resumed = self.reopen_and_resume(first_job, first)
        self.assertEqual(self.attempts, [master.name for master in self.masters] + [self.masters[0].name])
        self.assertEqual([entry["master"] for entry in resumed["generator_sync"]], [self.masters[0].name])
        final_manifest = GUI.engine.load_manifest(self.folder)
        for master, path in zip(self.masters[1:], peers):
            self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), saved[path])
            self.assertEqual(GUI.engine.find_group(final_manifest, master.name),
                             GUI.engine.find_group(partial_manifest, master.name))
        for master in self.masters:
            self.assertEqual(master.read_bytes(), self.before[master])
        self.assertEqual(branch_property(self.targets[0], "Generation:First"), "0.25")
        self.assertNotEqual(self.other_a.read_bytes(), self.before[self.other_a])
        master_doc = GUI.engine.SPMDocument.from_path(self.masters[0])
        for follower in GUI.engine.find_group(final_manifest, self.masters[0].name)["followers"]:
            target_doc = GUI.engine.SPMDocument.from_path(self.folder / follower["file"])
            self.assertEqual(follower["last_target_hash"],
                             GUI.engine.target_sync_signature(master_doc, target_doc, follower["base_map"]))
        return final_manifest

    def test_external_edit_survives_backup_conflict_and_only_its_group_resumes(self):
        unmanaged = "Random Seeds:Generation"
        external_xml = make_target().replace(property_xml(unmanaged, "888"), property_xml(unmanaged, "987654"))
        self.track_groups(save_during_backup=lambda: self.replace_from_external_process(
            self.targets[0], gzip.compress(external_xml.encode("utf-8"), mtime=0)
        ))
        first_job, first = self.first_run()
        self.assertEqual(sha256(self.targets[0].read_bytes()), sha256(self.external_bytes),
                         "rollback overwrote the external editor's SPM")
        self.assert_conflict(first, self.targets[0], "backup", [1, 2])
        self.assert_authenticated_resume_of_a(first_job, first)
        self.assertEqual(branch_property(self.targets[0], unmanaged), "987654")

    def test_external_manifest_replaced_after_final_check_survives_and_only_failed_group_resumes(self):
        updated = self.publish_external_manifest()
        first_job, first = self.first_run()
        partial = GUI.engine.load_manifest(self.folder)
        self.assertEqual(partial.get("author_note"), updated["author_note"],
                         "Sync overwrote the external editor's published manifest")
        self.assertEqual(partial["independent"], updated["independent"])
        self.assertEqual(self.targets[0].read_bytes(), self.before[self.targets[0]])
        self.assert_conflict(first, self.manifest_path, "publish", [1, 2])
        b, c = [group["result"]["manifest_publication"] for group in first["generator_sync"]]
        self.assertEqual(b["before_sha256"], sha256(self.external_bytes))
        self.assertEqual(c["before_sha256"], b["after_sha256"])
        self.assertEqual(c["after_sha256"], sha256(self.manifest_path.read_bytes()))
        final = self.assert_authenticated_resume_of_a(first_job, first)
        self.assertEqual(final["author_note"], updated["author_note"])
        self.assertEqual(final["independent"], updated["independent"])
        self.assertEqual(branch_property(self.targets[0], "Random Seeds:Generation"), "888")

    def test_external_manifest_mapping_change_holds_only_the_affected_sibling(self):
        updated = self.publish_external_manifest(change_b_mapping=True)
        job, first = self.first_run()
        partial = GUI.engine.load_manifest(self.folder)
        self.assertEqual(partial.get("author_note"), updated["author_note"])
        self.assertEqual(partial["independent"], updated["independent"])
        self.assertEqual(GUI.engine.find_group(partial, self.masters[1].name),
                         GUI.engine.find_group(updated, self.masters[1].name))
        self.assertEqual((job["status"], first["status"]), ("failed", "partial"))
        self.assertEqual([row["outcome"] for row in first["unit_results"]], ["failed", "pending", "succeeded"])
        self.assertEqual(self.attempts, [self.masters[0].name, self.masters[2].name])
        self.assertEqual(self.targets[0].read_bytes(), self.before[self.targets[0]])
        self.assertEqual(self.other_a.read_bytes(), self.before[self.other_a])
        self.assertEqual(self.targets[1].read_bytes(), self.before[self.targets[1]])
        self.assertEqual(branch_property(self.targets[2], "Generation:First"), "0.25")
        self.assert_conflict(first, self.manifest_path, "publish", [2])
        publication = first["generator_sync"][0]["result"]["manifest_publication"]
        self.assertEqual(publication["before_sha256"], sha256(self.external_bytes))
        self.assertEqual(publication["after_sha256"], sha256(self.manifest_path.read_bytes()))
        c = self.targets[2]
        saved_c = (c.read_bytes(), c.stat().st_mtime_ns)
        resumed = self.reopen_and_resume(job, first)
        self.assertEqual([entry["master"] for entry in resumed["generator_sync"]],
                         [self.masters[0].name, self.masters[1].name])
        self.assertEqual(self.attempts,
                         [self.masters[i].name for i in (0, 2, 0, 1)])
        self.assertEqual((c.read_bytes(), c.stat().st_mtime_ns), saved_c)
        final = GUI.engine.load_manifest(self.folder)
        self.assertEqual(GUI.engine.find_group(final, self.masters[2].name),
                         GUI.engine.find_group(partial, self.masters[2].name))
        b_follower, = GUI.engine.find_group(final, self.masters[1].name)["followers"]
        self.assertIsNone(b_follower["base_map"]["BranchBig"])
        self.assertEqual(b_follower["base_map"]["BranchSmall"], "Branch")
        self.assertEqual(branch_property(self.targets[1], "Generation:Last", "target-branch-child"), "0.1")
        self.assertEqual(branch_property(self.targets[1], "Generation:Last", "target-branch-child-2"), "0.7")
        self.assertEqual(branch_property(self.targets[0], "Generation:First"), "0.25")
        self.assertEqual(final["author_note"], updated["author_note"])
        self.assertEqual(final["independent"], updated["independent"])

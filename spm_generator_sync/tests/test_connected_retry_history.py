import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock


TOOL_DIR = Path(__file__).resolve().parents[1]
LOADER = importlib.machinery.SourceFileLoader(
    "spm_sync_retry_history_gui", str(TOOL_DIR / "spm_generator_sync_gui.pyw")
)
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
GUI = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(GUI)


class ConnectedRetryHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.board = self.root / "board"
        self.jobs = []
        self.app = GUI.App.__new__(GUI.App)
        self.app.root = None
        self.app.root_var = mock.Mock()
        self.app.root_var.get.return_value = str(self.board)
        self.app.shared_queue_runtime = mock.Mock()
        self.app.shared_queue_runtime.queue.snapshot.side_effect = (
            lambda: {"jobs": list(self.jobs)}
        )

    def record(self, status, *, board=None, retry_of=None, outcome=None):
        sequence = len(self.jobs) + 1
        job_id = f"job-{sequence}"
        report = self.root / f"{job_id}.json"
        succeeded = status == "ok"
        payload = {
            "schema_version": GUI.CONNECTED_REPORT_SCHEMA_VERSION,
            "run_id": f"run-{sequence}",
            "root": str(board or self.board),
            "status": status,
            "queue_identity": {
                "mode": "shared", "owner_id": "gui-window",
                "sequence": sequence, "job_id": job_id,
            },
            "unit_results": [{
                "unit_id": "cluster_refresh:one", "stage": "cluster_refresh",
                "outcome": outcome or ("succeeded" if succeeded else "failed"),
            }],
        }
        if retry_of:
            payload["retry_of"] = retry_of
        report.write_text(json.dumps(payload), encoding="utf-8")
        identity = GUI.report_file_identity(report)
        job = {
            "id": job_id, "sequence": sequence, "terminal_at": float(sequence),
            "last_lease": {"owner_id": "gui-window"},
            "status": "completed" if succeeded else "failed",
            "result": GUI.shared_queue_result(
                dict(payload, report_identity=identity), sequence
            ),
        }
        self.jobs.append(job)
        return job

    def test_full_run_stops_after_save_if_the_worker_loses_its_lease(self):
        from test_spm_generator_sync import make_master, make_target, write_spm

        groups, targets = [], []
        for name in ("a", "b"):
            folder = self.board / name
            folder.mkdir(parents=True)
            write_spm(folder / "master.spm", make_master())
            write_spm(folder / "target.spm", make_target())
            manifest = GUI.engine.set_master(GUI.engine.default_manifest(), "master.spm")
            GUI.engine.assign_follower(manifest, "master.spm", "target.spm", {
                "Leaf 2": "Leaf", "BranchBig": "Branch", "BranchSmall": None, "End 2": "End",
            })
            GUI.engine.save_manifest(folder, manifest)
            groups.append({"folder": folder, "master": "master.spm", "names": ["target.spm"]})
            targets.append(folder / "target.spm")
        app = self.app
        app.config = {"sk_only": False}
        app.verify_var = mock.Mock()
        app.verify_var.get.return_value = False
        app.connected_board_scope = mock.Mock(return_value={"groups": groups, "cluster_rows": [], "skipped": []})
        app._start_job = mock.Mock()
        owner = {"current": True}
        before = [path.read_bytes() for path in targets]
        def progress(_stage, _percent):
            pass
        progress.ownership_is_current = lambda: owner["current"]
        original = GUI.engine.apply_group_transaction
        def write_and_lose_lease(*args, **kwargs):
            result = original(*args, **kwargs)
            owner["current"] = False
            return result
        with mock.patch.object(GUI.messagebox, "askyesno", return_value=True), mock.patch.object(
            GUI.engine, "apply_group_transaction", side_effect=write_and_lose_lease
        ) as transaction, mock.patch.object(GUI, "REPORT_DIR", self.root / "reports"):
            app.apply_connected_board()
            result = app._start_job.call_args.args[1](progress)
        self.assertEqual(transaction.call_count, 1)
        self.assertNotEqual(targets[0].read_bytes(), before[0])
        self.assertEqual(targets[1].read_bytes(), before[1])
        self.assertEqual(result["status"], "stale")
        self.assertEqual([row["outcome"] for row in result["unit_results"]], ["failed", "pending"])
        self.assertFalse(GUI.can_resume_report(result))

    def test_completed_retry_retires_its_source_before_another_click_or_worker(self):
        self.record("failed")
        _, original = self.app._latest_connected_retry_report()
        self.record("ok", retry_of=original)

        with mock.patch.object(GUI.messagebox, "askyesno", return_value=False) as ask, \
                mock.patch.object(GUI.messagebox, "showinfo") as info:
            self.app.retry_failed_connected_units()
        ask.assert_not_called()
        info.assert_called_once()
        with self.assertRaises(GUI.RetryPlanInvalid):
            self.app._load_connected_retry_anchor(original)

    def test_newer_other_board_does_not_hide_this_boards_failed_units(self):
        self.record("failed")
        self.record("failed", board=self.root / "other")
        with mock.patch.object(GUI.messagebox, "askyesno", return_value=False) as ask:
            self.app.retry_failed_connected_units()
        self.assertIn("job-1.json", ask.call_args.args[1])

    def test_sealed_incomplete_report_offers_untouched_units_only(self):
        self.record("incomplete", outcome="pending")
        payload, _ = self.app._latest_connected_retry_report(self.board)
        self.assertEqual(payload["status"], "incomplete")
        self.record("incomplete", outcome="running")
        self.assertIsNone(self.app._latest_connected_retry_report(self.board))

    def test_retry_attempts_both_independent_failures_and_keeps_both_outcomes(self):
        app = self.app
        app.config = {}
        app.verify_var = mock.Mock()
        app.verify_var.get.return_value = False
        board = []
        for folder_name in ("first", "later"):
            folder = self.board / folder_name
            folder.mkdir(parents=True)
            board.append({
                "folder": str(folder), "manifest": {"groups": [{
                    "master": "master.spm", "followers": [{"file": "child.spm"}],
                }]},
            })
        scope = app._connected_scope_from_board(board)
        units = GUI.connected_unit_records(scope["groups"], [])
        settings = GUI.connected_settings(app.config, False, self.board)
        identities = GUI.scope_dependency_identities(units, settings)
        entries = GUI.new_unit_results(units, identities)
        failures = [{"unit_id": unit["unit_id"], "reason": "original failure"}
                    for unit in units]
        for unit, failure in zip(units, failures):
            GUI.update_unit_result(entries, unit["unit_id"], outcome="failed", failure=failure)
        GUI.apply_final_identities(entries, identities)
        source = {
            "schema_version": 2, "status": "partial", "root": str(self.board),
            "unit_results": entries, "failures": failures,
        }
        anchor = {"board_root": str(self.board), "report": {"path": "source.json"}}
        app._latest_connected_retry_report = mock.Mock(return_value=(source, anchor))
        app._start_job = mock.Mock()
        app._execute_connected_runtime_unit = mock.Mock(return_value={
            "ok": False, "reason": "still unavailable", "classification": {},
            "attempts": [], "retry_exhausted": False,
        })
        with mock.patch.object(GUI.messagebox, "askyesno", return_value=True), \
                mock.patch.object(GUI.engine, "scan_tree_folders", return_value=board), \
                mock.patch.object(GUI, "REPORT_DIR", self.root / "reports"):
            app.retry_failed_connected_units()
            run = app._start_job.call_args.args[1]
            result = run(lambda stage, percent: None)

        self.assertEqual(app._execute_connected_runtime_unit.call_count, 2)
        saved, _ = GUI.load_exact_report(result["report_path"], result["report_identity"])
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["summary"]["generator"]["failed"], 2)
        self.assertEqual([row["reason"] for row in saved["failures"]], ["still unavailable"] * 2)
        self.assertEqual(
            [entry["unit_id"] for entry in GUI.selected_failed_units(saved)],
            [unit["unit_id"] for unit in units],
        )

    def test_disjoint_spm_is_written_and_same_folder_resumes_in_order(self):
        self.check_group_retry("first_01.spm")

    def test_successful_sibling_and_failed_group_share_only_the_manifest(self):
        self.check_group_retry("second_01.spm")

    def test_foreign_manifest_edit_invalidates_resume_and_fresh_connect_uses_live_groups(self):
        self.check_group_retry("second_01.spm", foreign_edit=True)

    def test_verified_first_failure_allows_independent_sibling_and_retries_only_original(self):
        self.check_group_retry("first_01.spm", verify_owner=True)

    def test_rolled_back_spm_allows_independent_sibling_without_reapplying_it(self):
        self.check_group_retry("first_01.spm", verify_owner=True, rollback=True)

    def check_group_retry(self, failure_master, foreign_edit=False, verify_owner=False, rollback=False):
        from test_spm_generator_sync import make_master, make_target, write_spm

        app = self.app
        app.config = {"sk_only": False}
        app.verify_var = mock.Mock()
        app.verify_var.get.return_value = False
        app._start_job = mock.Mock()
        groups = []
        targets = []
        for directory, names in (("A", ("first", "second")), ("B", ("other",))):
            folder = self.board / directory
            folder.mkdir(parents=True)
            manifest = GUI.engine.default_manifest()
            for name in names:
                master = name + "_01.spm"
                child = name + "_02.spm"
                write_spm(folder / master, make_master())
                write_spm(folder / child, make_target())
                GUI.engine.set_master(manifest, master)
                GUI.engine.assign_follower(manifest, master, child, {
                    "Leaf 2": "Leaf", "BranchBig": "Branch",
                    "BranchSmall": None, "End 2": "End",
                }, confirmed=True)
                groups.append({"folder": folder, "master": master, "names": [child]})
                targets.append(folder / child)
            GUI.engine.save_manifest(folder, manifest)
        scope = {"groups": groups, "cluster_rows": [], "skipped": []}
        app.connected_board_scope = mock.Mock(return_value=scope)
        original_transaction = GUI.engine.apply_group_transaction
        attempted = []
        seen_before_rollback = []

        def transaction(folder, master, *args, **kwargs):
            attempted.append(master)
            if master == failure_master and attempted.count(master) == 1:
                if rollback:
                    def post_write_verify(path):
                        seen_before_rollback.append(path.read_bytes())
                        raise RuntimeError("fixture rejects saved target")
                    return original_transaction(folder, master, *args, verify_callback=post_write_verify, **kwargs)
                raise PermissionError("fixture holds first transaction")
            result = original_transaction(folder, master, *args, **kwargs)
            if foreign_edit and master == failure_master and attempted.count(master) == 2:
                manifest = GUI.engine.load_manifest(folder)
                GUI.engine.find_group(manifest, "first_01.spm")["base_categories"]["Leaf"] = "end"
                GUI.engine.save_manifest(folder, manifest)
            return result

        def report(stage, percent):
            pass

        report.queue_identity = {"mode": "shared", "owner_id": "gui-window",
                                 "sequence": 1, "job_id": "job-1"}
        if verify_owner:
            report.ownership_is_current = lambda: True
        before = [p.read_bytes() for p in targets]
        with mock.patch.object(GUI.messagebox, "askyesno", return_value=True), \
                mock.patch.object(GUI.engine, "apply_group_transaction", side_effect=transaction), \
                mock.patch.object(GUI, "REPORT_DIR", self.root / "reports"):
            app.apply_connected_board()
            first = app._start_job.call_args.args[1](report)
            after = [p.read_bytes() for p in targets]
            if rollback:
                self.assertEqual(len(seen_before_rollback), 1)
                self.assertNotEqual(seen_before_rollback[0], before[0])
                self.assertEqual(after[0], before[0])
            manifest_path = targets[0].parent / GUI.engine.MANIFEST_NAME
            manifest_sha = GUI.hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            first_failed = failure_master == "first_01.spm"
            deferred = first_failed and not verify_owner
            sibling_index = 1 if first_failed else 0
            sibling = groups[sibling_index]["master"]
            saved_sibling = GUI.engine.find_group(GUI.engine.load_manifest(targets[0].parent), sibling)
            self.assertEqual(attempted, ["first_01.spm", "other_01.spm"] if deferred else
                             ["first_01.spm", "second_01.spm", "other_01.spm"])
            self.assertEqual(first["status"], "partial")
            expected_outcomes = ["failed", "succeeded", "succeeded"] if first_failed else ["succeeded", "failed", "succeeded"]
            if deferred:
                expected_outcomes[1] = "pending"
            self.assertEqual([e["outcome"] for e in first["unit_results"]], expected_outcomes)
            if deferred:
                self.assertEqual(first["unit_results"][1]["result"]["blocked_by_unit_ids"],
                                 [first["unit_results"][0]["unit_id"]])
                self.assertEqual(after[:2], before[:2])
            else:
                self.assertNotEqual(after[sibling_index], before[sibling_index])
                self.assertEqual(after[1 - sibling_index], before[1 - sibling_index])
                if first_failed:
                    self.assertEqual(first["failures"][0]["independent_successor_ids"],
                                     [first["unit_results"][1]["unit_id"]])
                    self.assertTrue(first["failures"][0]["unchanged_dependency_digest"])
            self.assertNotEqual(after[2], before[2])
            self.jobs.append({
                "id": "job-1", "sequence": 1, "terminal_at": 1, "status": "failed",
                "last_lease": {"owner_id": "gui-window"},
                "result": GUI.shared_queue_result(first, 1),
            })
            report.queue_identity = dict(report.queue_identity, sequence=2, job_id="job-2")
            app.retry_failed_connected_units()
            resumed = app._start_job.call_args.args[1](report)
            if foreign_edit:
                self.assertEqual(resumed["status"], "stale")
                self.assertTrue(any("protected successful unit changed" in reason
                                    for reason in resumed["retry_invalidated"]))
                self.jobs.append({
                    "id": "job-2", "sequence": 2, "terminal_at": 2, "status": "failed",
                    "last_lease": {"owner_id": "gui-window"},
                    "result": GUI.shared_queue_result(resumed, 2),
                })
                self.assertIsNone(app._latest_connected_retry_report(str(self.board)))
                report.queue_identity = dict(report.queue_identity, sequence=3, job_id="job-3")
                app.apply_connected_board()
                fresh = app._start_job.call_args.args[1](report)
                self.assertEqual(fresh["status"], "ok")
                manifest = GUI.engine.load_manifest(targets[0].parent)
                self.assertEqual(GUI.engine.find_group(manifest, "first_01.spm")["base_categories"]["Leaf"], "end")
                return
        self.assertEqual(resumed["status"], "ok", resumed.get("retry_invalidated"))
        if deferred:
            self.assertEqual(attempted[2:], ["first_01.spm", "second_01.spm"])
        else:
            self.assertEqual(attempted[3:], [failure_master])
            self.assertEqual(targets[sibling_index].read_bytes(), after[sibling_index])
            self.assertEqual(GUI.engine.find_group(GUI.engine.load_manifest(targets[0].parent), sibling),
                             saved_sibling)
            proof = resumed["generator_sync"][0]["result"]["manifest_publication"]
            self.assertEqual(proof["before_sha256"], manifest_sha)
            self.assertEqual(proof["after_sha256"], GUI.hashlib.sha256(manifest_path.read_bytes()).hexdigest())
        self.assertEqual(resumed["summary"]["generator"]["succeeded"], 3)
        self.assertTrue(all(p.read_bytes() != original for p, original in zip(targets, before)))
        self.assertEqual(targets[2].read_bytes(), after[2])
        saved, _ = GUI.load_exact_report(resumed["report_path"], resumed["report_identity"])
        self.assertEqual(saved["summary"], resumed["summary"])
        self.assertEqual(saved["generator_sync"], resumed["generator_sync"])

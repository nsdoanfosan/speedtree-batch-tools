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

    def record(self, status, *, board=None, retry_of=None):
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
                "outcome": "succeeded" if succeeded else "failed",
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

    def test_stopping_retry_preserves_unattempted_failures_for_next_retry(self):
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

        app._execute_connected_runtime_unit.assert_called_once()
        saved, _ = GUI.load_exact_report(result["report_path"], result["report_identity"])
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["summary"]["generator"]["failed"], 2)
        self.assertEqual(saved["failures"][1], failures[1])
        self.assertEqual(
            [entry["unit_id"] for entry in GUI.selected_failed_units(saved)],
            [unit["unit_id"] for unit in units],
        )

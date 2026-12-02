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

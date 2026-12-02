"""Exercise SK scan, audit and request selection through real Tk controls."""
import json
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest import mock


SK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SK_DIR))
sys.path.insert(0, str(SK_DIR.parent))
loader = SourceFileLoader("sk_gui_tk_selection", str(SK_DIR / "sk_batch_gui.pyw"))
gui = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(gui)
import sk_common


class TkScanSelectionTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.scratch = Path(temp.name)
        self.assets = self.scratch / "trees"
        self.owner = self.assets / "Owner"
        self.owner.mkdir(parents=True)
        self.first = self.owner / "SK_A.spm"
        self.second = self.owner / "SK_B.spm"
        for asset in (self.first, self.second):
            asset.write_bytes(b"scan fixture")
        config = self.scratch / "config.json"
        config.write_text(json.dumps({"root": str(self.assets)}), encoding="utf-8")
        for patch in (
            mock.patch.dict(os.environ, {"LOCALAPPDATA": temp.name, "XDG_STATE_HOME": temp.name}),
            mock.patch.multiple(sk_common, CONFIG_PATH=config, STATE_PATH=self.scratch / "state.json"),
            mock.patch.object(gui, "save_leaf_contract_cache"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.addCleanup(self.close_window)
        self.app = gui.App(self.root)
        self.wait_for_audit()

    def close_window(self):
        for timer in self.root.tk.call("after", "info"):
            self.root.after_cancel(timer)
        self.root.destroy()

    def wait_for_audit(self):
        self.wait_until(
            lambda: self.app.scan_worker is None and self.app.btn_scan.instate(["!disabled"]),
            "scan and initial live audit did not complete",
        )

    def wait_until(self, condition, message):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            self.root.update()
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)

    def test_rescan_keeps_the_explicit_execution_subset_and_clear_all(self):
        self.app.checked_rows.click(str(self.first))
        third = self.owner / "SK_C.spm"
        third.write_bytes(b"scan fixture")
        self.app.btn_scan.invoke()
        self.wait_for_audit()
        self.assertEqual(set(self.app.items), {str(self.first), str(self.second), str(third)})
        self.assertIn("생성 필요", self.app.tree.set(str(third), "blend_status"))
        with mock.patch.object(self.app, "_enqueue_batch_job") as enqueue:
            for button in (self.app.btn_check, self.app.btn_blender, self.app.btn_push):
                button.invoke()
                job = enqueue.call_args.args[0]
                self.assertEqual([row["spm"] for row in job["targets"]], [self.first])
        with mock.patch.object(self.app, "_start_failed_results_retry") as retry:
            self.app.btn_retry_checked.invoke()
            self.assertEqual(retry.call_args.args[0], [str(self.first)])
        self.app.btn_clear_all.invoke()
        self.app.btn_scan.invoke()
        self.wait_for_audit()
        self.assertFalse(any(row["checked"] for row in self.app.items.values()))
        self.app.btn_select_all.invoke()
        self.app.btn_scan.invoke()
        self.wait_for_audit()
        self.assertTrue(all(row["checked"] for row in self.app.items.values()))

    def test_checked_retry_waits_for_the_new_root_inventory(self):
        other = self.scratch / "other"
        other.mkdir()
        (other / "SK_Only.spm").write_bytes(b"scan fixture")
        self.app.root_var.set(str(other))
        release = threading.Event()
        collect = self.app._collect_scan_result

        def paused_scan(root):
            release.wait(5)
            return collect(root)

        with mock.patch.object(self.app, "_collect_scan_result", side_effect=paused_scan):
            self.app.btn_scan.invoke()
            try:
                with mock.patch.object(self.app, "_start_failed_results_retry") as retry:
                    self.app.btn_retry_checked.invoke()
                    retry.assert_not_called()
            finally:
                release.set()
                self.wait_for_audit()
        self.assertEqual(list(self.app.items), [str(other / "SK_Only.spm")])
        self.assertTrue(next(iter(self.app.items.values()))["checked"])

    def test_failed_root_change_does_not_leave_old_targets_actionable(self):
        self.app.root_var.set(str(self.scratch / "unavailable"))
        with (
            mock.patch.object(gui.messagebox, "showinfo"),
            mock.patch.object(self.app, "_enqueue_batch_job") as enqueue,
        ):
            self.app.btn_push.invoke()
            enqueue.assert_not_called()
        with mock.patch.object(self.app, "_collect_scan_result", side_effect=OSError("scan unavailable")):
            self.app.btn_scan.invoke()
            self.wait_for_audit()
        self.assertEqual(self.app.progress_var.get(), "스캔 실패")
        self.assertEqual(self.app.items, {})
        self.assertEqual(self.app.tree.get_children(), ())
        with mock.patch.object(self.app, "_start_failed_results_retry") as retry:
            self.app.btn_retry_checked.invoke()
            self.assertEqual(retry.call_args.args[0], [])

    def test_equivalent_root_keeps_selected_path_and_row_identity(self):
        self.app.checked_rows.click(str(self.first))
        self.app.root_var.set(str(self.owner / ".."))
        self.app.btn_scan.invoke()
        self.wait_for_audit()
        with mock.patch.object(self.app, "_enqueue_batch_job") as enqueue:
            self.app.btn_push.invoke()
        self.assertEqual([row["spm"] for row in enqueue.call_args.args[0]["targets"]], [self.first])
        self.assertEqual(set(self.app.items), {str(self.first), str(self.second)})

    def test_changed_root_discards_inflight_initial_status_audit(self):
        started = threading.Event()
        finish = threading.Event()
        audit = self.app._poll_live_file_status_worker

        def paused_audit(generation, snapshot):
            started.set()
            finish.wait(8)
            audit(generation, snapshot)

        with mock.patch.object(self.app, "_poll_live_file_status_worker", side_effect=paused_audit):
            self.app.btn_scan.invoke()
            self.wait_until(started.is_set, "initial status audit did not start")
            try:
                self.app.root_var.set(str(self.scratch / "changed"))
            finally:
                finish.set()
                self.wait_until(lambda: not self.app._live_poll_active, "initial audit did not finish")
        self.app._drain_ui_queue()
        self.assertIn("새 목록을 스캔", self.app.progress_var.get())
        self.assertEqual(self.app.items, {})
        self.assertTrue(self.app.btn_scan.instate(["!disabled"]))

    def test_concurrent_retry_replies_and_replaced_scan_root(self):
        plans = [threading.Event(), threading.Event()]
        incoming = iter(plans)

        def plan(iids, cfg, *, tracker, **_):
            release = next(incoming)
            release.wait(8)
            return {"jobs": [], "selected_iids": list(iids), "cfg": cfg, "tracker": tracker}

        with (
            mock.patch.object(self.app, "_build_failed_retry_plan", side_effect=plan) as planner,
            mock.patch.object(gui.messagebox, "showinfo") as dialog,
        ):
            try:
                self.app.btn_retry_checked.invoke()
                self.wait_until(lambda: planner.call_count == 1, "first planner did not start")
                self.app.btn_retry_checked.invoke()
                self.wait_until(lambda: planner.call_count == 2, "second planner did not start")
                plans[0].set()
                self.wait_until(lambda: dialog.call_count == 1, "first reply did not commit")
                self.assertTrue(self.app.root_entry.instate(["disabled"]))
                self.assertTrue(self.app.btn_scan.instate(["disabled"]))
            finally:
                for release in plans:
                    release.set()
                self.wait_until(lambda: dialog.call_count == 2, "second reply did not commit")
        self.assertTrue(self.app.root_entry.instate(["!disabled"]))

        other = self.scratch / "other"
        other.mkdir()
        (other / "SK_Other.spm").write_bytes(b"scan fixture")
        last = self.scratch / "final"
        last.mkdir()
        target = last / "SK_Final.spm"
        target.write_bytes(b"scan fixture")
        self.app.root_var.set(str(other))
        scanning = threading.Event()
        collect = self.app._collect_scan_result

        def collect_when_released(root):
            scanning.wait(8)
            return collect(root)

        with (
            mock.patch.object(self.app, "_collect_scan_result", side_effect=collect_when_released),
            mock.patch.object(gui.messagebox, "showinfo"),
        ):
            self.app.btn_scan.invoke()
            try:
                # A late no-work callback cannot release a different operation's controls.
                self.app.ui_queue.put(("retry_plan_ready", {"jobs": [], "cfg": self.app.cfg}))
                self.wait_until(self.app.ui_queue.empty, "late reply did not commit")
                self.assertTrue(self.app.root_entry.instate(["disabled"]))
                self.assertTrue(self.app.btn_push.instate(["disabled"]))
                # Even a programmatic edit outside the disabled Entry cannot publish obsolete rows.
                self.app.root_var.set(str(last))
            finally:
                scanning.set()
                self.wait_for_audit()
        self.assertEqual(self.app.items, {})
        with mock.patch.object(gui.messagebox, "showinfo"), mock.patch.object(self.app, "_enqueue_batch_job") as enqueue:
            self.app.btn_push.invoke()
            enqueue.assert_not_called()
            self.app.btn_scan.invoke()
            self.wait_for_audit()
            self.app.btn_push.invoke()
            job = enqueue.call_args.args[0]
            self.assertEqual([row["spm"] for row in job["targets"]], [target])
            self.assertEqual(Path(job["cfg"]["root"]), last)

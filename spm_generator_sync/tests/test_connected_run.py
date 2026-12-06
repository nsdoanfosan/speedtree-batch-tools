import importlib.util
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


TOOL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOL_DIR))

from connected_run import (  # noqa: E402
    RetryPlanInvalid,
    classify_failure,
    connected_unit_records,
    execute_with_bounded_publish_retry,
    legacy_or_current_summary,
    load_exact_report,
    new_unit_results,
    probe_cluster_producer_identity,
    rebase_authorized_dependency_identities,
    report_file_identity,
    scope_dependency_identities,
    selected_failed_units,
    shared_queue_result,
    status_from_unit_results,
    update_unit_result,
    validate_failed_retry_plan,
    validate_preserved_unit_identities,
    validate_queue_anchored_report,
)


FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "issue101_connected_partial_run.json"
)


def retryable_publish_error(message="Permission denied: registry.json.tmp"):
    error = PermissionError(message)
    error.connected_retry_contract = {
        "operation_phase": "atomic_json_publish",
        "committed": False,
        "rollback_succeeded": True,
        "temporary_output_isolated": True,
        "error_code": 13,
    }
    return error


class ConnectedRunContractTests(unittest.TestCase):
    def test_stage_identity_tracks_only_tools_its_transaction_uses(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            exe = root / "modeler.exe"
            exe.write_bytes(b"initial tool")
            settings = {"verify_speedtree": False, "speedtree_exe": str(exe),
                        "xml_ini": str(root / "profile.ini"), "blender_exe": str(root / "blender.exe")}
            gen, cluster = connected_unit_records(
                [{"folder": root, "master": "master.spm", "names": ["child.spm"]}],
                [{"blend": root / "cluster.blend", "on_target_spms": [root / "child.spm"]}],
            )
            unchecked = contract.dependency_identity(gen, settings)
            checked = contract.dependency_identity(gen, dict(settings, verify_speedtree=True))
            atlas = contract.dependency_identity(cluster, settings)
            self.assertNotIn(str(exe), [row["path"] for row in unchecked["inputs"]])
            self.assertIn(str(exe), [row["path"] for row in checked["inputs"]])
            exe.write_bytes(b"updated tool")
            settings["cluster_capture_resolution"] = 512
            self.assertEqual(unchecked["digest"], contract.dependency_identity(gen, settings)["digest"])
            self.assertNotEqual(checked["digest"], contract.dependency_identity(
                gen, dict(settings, verify_speedtree=True))["digest"])
            self.assertNotEqual(atlas["digest"], contract.dependency_identity(cluster, settings)["digest"])
            settings.pop("cluster_capture_resolution")
            self.assertEqual(atlas["digest"], contract.dependency_identity(
                cluster, dict(settings, verify_speedtree=True))["digest"])

    def test_connected_status_preserves_confirmed_success_and_unresolved_work(self):
        unit_results = [
            {"stage": "generator_sync", "outcome": "succeeded"},
            {"stage": "cluster_refresh", "outcome": "failed"},
            {"stage": "cluster_refresh", "outcome": "pending"},
        ]

        self.assertEqual(status_from_unit_results(unit_results), "partial")
        self.assertEqual(status_from_unit_results(unit_results[1:]), "failed")

    def test_production_shaped_fixture_preserves_partial_counts_and_nine_units(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))

        self.assertEqual(payload["status"], "partial")
        self.assertEqual(
            legacy_or_current_summary(payload),
            {
                "generator": {
                    "succeeded": 11,
                    "failed": 1,
                    "pending": 0,
                    "total": 12,
                },
                "cluster": {
                    "succeeded": 31,
                    "failed": 8,
                    "pending": 0,
                    "total": 39,
                },
                "failures": 9,
            },
        )
        failed = selected_failed_units(payload)
        self.assertEqual(len(failed), 9)
        self.assertEqual(
            {unit["unit_id"] for unit in failed},
            {"generator_sync:g12"}
            | {f"cluster_refresh:c{index}" for index in range(32, 40)},
        )

    def test_fixture_failure_classes_map_to_existing_issues_without_duplicates(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        classes = [
            classify_failure(failure["reason"])
            for failure in payload["failures"]
        ]

        self.assertEqual(
            [item["category"] for item in classes],
            [
                "asset_manifest_repair_required",
                "transient_retryable_publish_lock",
                "existing_software_issue_recurrence",
                "existing_software_issue_recurrence",
                "asset_manifest_repair_required",
                "existing_software_issue_recurrence",
                "existing_software_issue_recurrence",
                "existing_software_issue_recurrence",
                "transient_retryable_publish_lock",
            ],
        )
        mapped = [
            item["mapping"].get("issue", {}).get("number")
            for item in classes
        ]
        self.assertEqual(mapped.count(58), 3)
        self.assertEqual(mapped.count(69), 2)
        self.assertEqual(mapped.count(101), 2)
        self.assertTrue(
            all(
                item["mapping"].get("duplicate_issue_required") is False
                for item in (classes[0], classes[4])
            )
        )

    def test_json_permission_publish_retries_bounded_then_succeeds(self):
        attempts = []
        sleeps = []

        def action():
            attempts.append(len(attempts) + 1)
            if len(attempts) < 3:
                raise retryable_publish_error(
                    "Permission denied: X:/fixture/registry.json.tmp"
                )
            return {"status": "ok"}

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: True,
            sleep=sleeps.append,
        )

        self.assertTrue(outcome["ok"])
        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(sleeps, [0.2, 0.5])

    def test_every_retry_attempt_has_durable_boundary_events_and_owner_probe(self):
        actions = []
        owners = []
        events = []

        def action():
            actions.append(len(actions) + 1)
            if len(actions) == 1:
                raise retryable_publish_error()
            return {"status": "ok"}

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: owners.append(True) or True,
            sleep=lambda _delay: None,
            on_attempt_event=events.append,
        )

        self.assertTrue(outcome["ok"])
        self.assertEqual(actions, [1, 2])
        self.assertEqual(owners, [True] * 8)  # Four ownership boundaries per attempt.
        self.assertEqual(
            [event["event"] for event in events],
            ["attempt_started", "attempt_failed", "attempt_started"],
        )
        self.assertEqual(events[0]["pre_attempt_dependency_identity"]["digest"], "same")

    def test_persistent_json_permission_denial_remains_actionable(self):
        attempts = []
        outcome = execute_with_bounded_publish_retry(
            lambda: (
                attempts.append(1),
                (_ for _ in ()).throw(
                    retryable_publish_error(
                        "registry publish Permission denied: manifest.json"
                    )
                ),
            )[-1],
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: True,
            sleep=lambda _delay: None,
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(outcome["attempts"]), 3)
        self.assertTrue(outcome["retry_exhausted"])
        self.assertEqual(
            outcome["classification"]["category"],
            "transient_retryable_publish_lock",
        )

    def test_json_read_permission_without_publish_context_is_not_retried(self):
        attempts = []

        def action():
            attempts.append(1)
            raise PermissionError("Permission denied while reading input.json")

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: True,
            sleep=lambda _delay: self.fail("read denial must not retry"),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [1])
        self.assertEqual(
            outcome["classification"]["category"],
            "non_retryable_internal_contract_failure",
        )

    def test_publish_words_without_structured_contract_never_authorize_retry(self):
        attempts = []

        def action():
            attempts.append(1)
            raise PermissionError(
                "Permission denied while publishing registry.json.tmp"
            )

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: True,
            sleep=lambda _delay: self.fail("message text must not authorize retry"),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [1])
        self.assertFalse(outcome["classification"]["automatic_retry"])

    def test_lease_loss_during_backoff_prevents_the_next_attempt(self):
        attempts = []
        owner = {"current": True}

        def action():
            attempts.append(1)
            raise retryable_publish_error()

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: owner["current"],
            sleep=lambda _delay: owner.update(current=False),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [1])
        self.assertIn("ownership_lost", outcome["reason"])

    def test_lease_loss_after_an_actual_write_requires_fresh_plan_without_republishing(self):
        for raises_error in (False, True):
            with self.subTest(raises_error=raises_error), tempfile.TemporaryDirectory() as tmp:
                published = Path(tmp) / "output"
                owner = {"current": True}
                def action():
                    published.write_bytes(b"saved")
                    owner["current"] = False
                    if raises_error:
                        raise retryable_publish_error()
                    return {"status": "applied"}

                outcome = execute_with_bounded_publish_retry(
                    action, capture_identity=lambda: {"digest": "same", "stable": True},
                    ownership_is_current=lambda: owner["current"], sleep=lambda _: self.fail("unexpected retry")
                )
                self.assertEqual(published.read_bytes(), b"saved")
                self.assertFalse(outcome["ok"])
                self.assertTrue(outcome["ownership_lost"])
                self.assertTrue(outcome["publication_uncertain"])
                self.assertEqual(len(outcome["attempts"]), 1)
                self.assertEqual(outcome["classification"]["mapping"]["kind"], "fresh_plan_required")

    def test_lease_loss_during_identity_capture_blocks_mutation(self):
        attempts = []
        owner = {"current": True}

        def capture():
            owner["current"] = False
            return {"digest": "same", "stable": True}

        outcome = execute_with_bounded_publish_retry(
            lambda: attempts.append(1),
            capture_identity=capture,
            ownership_is_current=lambda: owner["current"],
            expected_identity={"digest": "same", "stable": True},
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [])
        self.assertIn("ownership_lost", outcome["reason"])

    def test_lease_loss_during_running_checkpoint_blocks_mutation(self):
        attempts = []
        owner = {"current": True}

        outcome = execute_with_bounded_publish_retry(
            lambda: attempts.append(1),
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: owner["current"],
            expected_identity={"digest": "same", "stable": True},
            on_attempt_event=lambda _event: owner.update(current=False),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [])
        self.assertIn("ownership_lost", outcome["reason"])

    def test_dependency_drift_during_backoff_blocks_next_attempt(self):
        attempts = []
        state = {"digest": "same"}

        def action():
            attempts.append(1)
            raise retryable_publish_error()

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {
                "digest": state["digest"],
                "stable": True,
            },
            ownership_is_current=lambda: True,
            sleep=lambda _delay: state.update(digest="changed"),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [1])
        self.assertIn("content_drift", outcome["reason"])

    def test_rollback_failure_is_never_retried_even_with_publish_permission_text(self):
        attempts = []

        def action():
            attempts.append(1)
            raise RuntimeError(
                "[transaction_rollback_failed] registry publish Permission "
                "denied: registry.json.tmp"
            )

        outcome = execute_with_bounded_publish_retry(
            action,
            capture_identity=lambda: {"digest": "same", "stable": True},
            ownership_is_current=lambda: True,
            sleep=lambda _delay: self.fail("rollback failure must not retry"),
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [1])
        self.assertEqual(
            outcome["classification"]["mapping"]["kind"],
            "rollback_integrity_failure",
        )

    def test_unstable_dependency_identity_blocks_before_action(self):
        attempts = []
        outcome = execute_with_bounded_publish_retry(
            lambda: attempts.append(1),
            capture_identity=lambda: {"digest": "unstable", "stable": False},
            ownership_is_current=lambda: True,
        )

        self.assertFalse(outcome["ok"])
        self.assertEqual(attempts, [])
        self.assertIn("dependency_unstable", outcome["reason"])

    def test_publish_retry_stops_if_content_changes(self):
        identities = iter((
            {"digest": "before", "stable": True},
            {"digest": "after", "stable": True},
        ))
        outcome = execute_with_bounded_publish_retry(
            lambda: (_ for _ in ()).throw(
                retryable_publish_error(
                    "Permission denied: registry.json.tmp"
                )
            ),
            capture_identity=lambda: next(identities),
            ownership_is_current=lambda: True,
            sleep=lambda _delay: self.fail("drift must stop before sleep"),
        )

        self.assertFalse(outcome["ok"])
        self.assertIn("content_drift", outcome["reason"])
        self.assertEqual(
            outcome["classification"]["category"],
            "stale_or_superseded_evidence",
        )

    def test_incomplete_evidence_blocks_attempt_and_publish_retry(self):
        verified = {"digest": "same", "stable": True}
        for incomplete in ({"digest": "same"}, {"stable": True}):
            for baseline, captures, calls in (
                (incomplete, [verified], 0),
                (None, [incomplete], 0),
                (verified, [verified, incomplete], 1),
            ):
                with self.subTest(incomplete=incomplete, baseline=baseline, calls=calls):
                    action = mock.Mock(side_effect=retryable_publish_error())
                    outcome = execute_with_bounded_publish_retry(
                        action,
                        capture_identity=mock.Mock(side_effect=captures),
                        expected_identity=baseline,
                        ownership_is_current=lambda: True,
                        sleep=lambda _: self.fail("unverified retry"),
                    )
                    self.assertFalse(outcome["ok"])
                    self.assertEqual(action.call_count, calls)

    def test_retry_plan_selects_only_failed_unit_and_any_content_drift_invalidates(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            for folder, name, content in (
                (first, "master_a.spm", b"master-a"),
                (first, "follower_a.spm", b"follower-a"),
                (first, "spm_generator_sync.json", b"{}"),
                (second, "master_b.spm", b"master-b"),
                (second, "follower_b.spm", b"follower-b"),
                (second, "spm_generator_sync.json", b"{}"),
            ):
                (folder / name).write_bytes(content)
            groups = [
                {
                    "folder": first,
                    "master": "master_a.spm",
                    "names": ["follower_a.spm"],
                },
                {
                    "folder": second,
                    "master": "master_b.spm",
                    "names": ["follower_b.spm"],
                },
            ]
            units = connected_unit_records(groups, [])
            identities = scope_dependency_identities(units, {"verify": False})
            unit_results = new_unit_results(units, identities)
            update_unit_result(
                unit_results,
                units[0]["unit_id"],
                outcome="succeeded",
            )
            update_unit_result(
                unit_results,
                units[1]["unit_id"],
                outcome="failed",
            )
            for entry in unit_results:
                entry["dependency_identity"] = identities[entry["unit_id"]]
            report = {"schema_version": 2, "unit_results": unit_results}

            plan = validate_failed_retry_plan(
                report,
                units,
                {"verify": False},
            )
            self.assertEqual(
                [unit["unit_id"] for unit in plan["units"]],
                [units[1]["unit_id"]],
            )

            (first / "master_a.spm").write_bytes(b"successful-unit-drift")
            with self.assertRaisesRegex(
                RetryPlanInvalid,
                "dependency identity changed",
            ):
                validate_failed_retry_plan(
                    report,
                    units,
                    {"verify": False},
                )

    def test_retry_plan_rejects_changed_order_even_with_same_unit_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in (
                "master_a.spm",
                "follower_a.spm",
                "master_b.spm",
                "follower_b.spm",
                "spm_generator_sync.json",
            ):
                (root / name).write_bytes(name.encode("utf-8"))
            groups = [
                {"folder": root, "master": "master_a.spm", "names": ["follower_a.spm"]},
                {"folder": root, "master": "master_b.spm", "names": ["follower_b.spm"]},
            ]
            units = connected_unit_records(groups, [])
            identities = scope_dependency_identities(units, {})
            results = new_unit_results(units, identities)
            for entry in results:
                entry["outcome"] = "failed"
                entry["dependency_identity"] = identities[entry["unit_id"]]
            report = {"schema_version": 2, "unit_results": results}

            with self.assertRaisesRegex(RetryPlanInvalid, "ordered unit plan"):
                validate_failed_retry_plan(
                    report,
                    connected_unit_records(list(reversed(groups)), []),
                    {},
                )

    def test_post_attempt_validation_protects_prior_success_from_overlap(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in (
                "master_a.spm",
                "follower_a.spm",
                "master_b.spm",
                "follower_b.spm",
                "spm_generator_sync.json",
            ):
                (root / name).write_bytes(name.encode("utf-8"))
            groups = [
                {"folder": root, "master": "master_a.spm", "names": ["follower_a.spm"]},
                {"folder": root, "master": "master_b.spm", "names": ["follower_b.spm"]},
            ]
            units = connected_unit_records(groups, [])
            identities = scope_dependency_identities(units, {})
            protected = {units[0]["unit_id"]: identities[units[0]["unit_id"]]}

            validate_preserved_unit_identities(
                units,
                [unit["unit_id"] for unit in units],
                protected,
                {},
            )
            (root / "follower_a.spm").write_bytes(b"overlap-drift")
            with self.assertRaisesRegex(RetryPlanInvalid, "protected successful unit changed"):
                validate_preserved_unit_identities(
                    units,
                    [unit["unit_id"] for unit in units],
                    protected,
                    {},
                )

    def test_cluster_manifest_or_scope_receipt_drift_invalidates_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "cluster"
            cluster.mkdir()
            blend = cluster / "source.blend"
            target = owner / "target.spm"
            manifest = owner / "speedtree_import_manifest.json"
            scope_dir = owner / ".atlas_leaf_speedtree_scopes"
            scope_dir.mkdir()
            scope_receipt = scope_dir / "scope.json"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            manifest.write_text('{"generation":1}', encoding="utf-8")
            scope_receipt.write_text('{"scope":1}', encoding="utf-8")
            row = {
                "blend": blend,
                "on_target_spms": [target],
                "registry_path": blend.with_suffix(
                    ".atlas_leaf_targets.json"
                ),
            }
            units = connected_unit_records([], [row])
            identities = scope_dependency_identities(units, {})
            unit_results = new_unit_results(units, identities)
            update_unit_result(
                unit_results,
                units[0]["unit_id"],
                outcome="failed",
            )
            unit_results[0]["dependency_identity"] = identities[
                units[0]["unit_id"]
            ]
            report = {"schema_version": 2, "unit_results": unit_results}

            validate_failed_retry_plan(report, units, {})
            scope_receipt.write_text('{"scope":2}', encoding="utf-8")
            with self.assertRaisesRegex(
                RetryPlanInvalid,
                "dependency identity changed",
            ):
                validate_failed_retry_plan(report, units, {})

    def test_cluster_fbx_transaction_artifact_drift_invalidates_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "cluster"
            meshes = owner / "meshes"
            cluster.mkdir()
            meshes.mkdir()
            blend = cluster / "source.blend"
            target = owner / "target.spm"
            fbx = meshes / "source_01.fbx"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            fbx.write_bytes(b"mesh-v1")
            row = {"blend": blend, "on_target_spms": [target]}
            units = connected_unit_records([], [row])
            identities = scope_dependency_identities(units, {})
            unit_results = new_unit_results(units, identities)
            update_unit_result(
                unit_results,
                units[0]["unit_id"],
                outcome="failed",
            )
            unit_results[0]["dependency_identity"] = identities[
                units[0]["unit_id"]
            ]
            report = {"schema_version": 2, "unit_results": unit_results}

            validate_failed_retry_plan(report, units, {})
            fbx.write_bytes(b"mesh-v2")
            with self.assertRaisesRegex(
                RetryPlanInvalid,
                "dependency identity changed",
            ):
                validate_failed_retry_plan(report, units, {})

    def test_cluster_inventory_addition_invalidates_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "cluster"
            meshes = owner / "meshes"
            cluster.mkdir()
            meshes.mkdir()
            blend = cluster / "source.blend"
            target = owner / "target.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            units = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )
            identities = scope_dependency_identities(units, {})
            results = new_unit_results(units, identities)
            results[0]["outcome"] = "failed"
            results[0]["dependency_identity"] = identities[units[0]["unit_id"]]
            report = {"schema_version": 2, "unit_results": results}

            validate_failed_retry_plan(report, units, {})
            (meshes / "new_generated.fbx").write_bytes(b"new")
            with self.assertRaisesRegex(RetryPlanInvalid, "dependency identity changed"):
                validate_failed_retry_plan(report, units, {})

    def test_inventory_addition_during_capture_marks_identity_unstable(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "Cluster"
            cluster.mkdir()
            blend = cluster / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            unit = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )[0]
            import connected_run as contract

            original = contract.file_content_identity
            injected = False

            def add_file_after_inventory(path):
                nonlocal injected
                if not injected:
                    injected = True
                    (cluster / "late_capture.tga").write_bytes(b"late")
                return original(path)

            with mock.patch.object(
                contract,
                "file_content_identity",
                side_effect=add_file_after_inventory,
            ):
                identity = contract.dependency_identity(unit, {})

            self.assertFalse(identity["stable"])
            self.assertIn(
                "InventoryChangedDuringCapture",
                {entry.get("error_type") for entry in identity["inventories"]},
            )

    def test_blender_producer_probe_seals_addon_manifest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            blender = root / "blender.exe"
            blender.write_bytes(b"fixture blender")

            def run_process(command, **_kwargs):
                report = Path(command[command.index("--report") + 1])
                report.write_text(json.dumps({
                    "schema_version": 1,
                    "kind": "connected_cluster_producer_identity",
                    "provider_available": True,
                    "stable": True,
                    "producer_manifest_sha256": "a" * 64,
                    "addons": [
                        {"module": "atlas_leaf_mesh_builder", "stable": True},
                        {"module": "speedtree_cluster_normalizer", "stable": True},
                    ],
                }), encoding="utf-8")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            identity = probe_cluster_producer_identity(
                blender,
                run_process=run_process,
            )

            self.assertTrue(identity["stable"])
            self.assertEqual(identity["producer_manifest_sha256"], "a" * 64)
            self.assertEqual(identity["blender_exe"], str(blender.absolute()))
            self.assertEqual(len(identity["report_sha256"]), 64)

    def test_addon_manifest_digest_ignores_mtime_only_changes(self):
        job_path = TOOL_DIR / "jobs" / "connected_producer_identity_job.py"
        spec = importlib.util.spec_from_file_location(
            "_connected_producer_identity_job_test",
            job_path,
        )
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(
            sys.modules,
            {"bpy": SimpleNamespace(app=SimpleNamespace(version=(5, 1, 2)))},
        ):
            spec.loader.exec_module(module)

        with tempfile.TemporaryDirectory() as temporary:
            addon = Path(temporary) / "fixture_addon"
            addon.mkdir()
            module_file = addon / "__init__.py"
            module_file.write_text("VALUE = 1\n", encoding="utf-8")
            runtime = {"module_file": str(module_file)}
            first = module.addon_identity("fixture_addon", runtime)
            stat_result = module_file.stat()
            os.utime(
                module_file,
                ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000),
            )
            second = module.addon_identity("fixture_addon", runtime)

            self.assertEqual(
                first["manifest_sha256"],
                second["manifest_sha256"],
            )
            self.assertNotEqual(
                first["inventory_before_sha256"],
                second["inventory_before_sha256"],
            )

    def test_production_inventory_diagnostics_do_not_change_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            master = owner / "master.spm"
            follower = owner / "follower.spm"
            manifest = owner / "spm_generator_sync.json"
            master.write_bytes(b"master")
            follower.write_bytes(b"follower")
            manifest.write_text("{}", encoding="utf-8")
            unit = connected_unit_records([{
                "folder": owner,
                "master": master.name,
                "names": [follower.name],
            }], [])[0]
            production = {
                "stable": True,
                "manifest_sha256": "a" * 64,
                "inventory_before_sha256": "b" * 64,
                "inventory_after_sha256": "b" * 64,
            }
            first = scope_dependency_identities(
                [unit],
                {"production_code_identity": production},
            )[unit["unit_id"]]
            changed_diagnostics = {
                **production,
                "inventory_before_sha256": "c" * 64,
                "inventory_after_sha256": "c" * 64,
            }
            second = scope_dependency_identities(
                [unit],
                {"production_code_identity": changed_diagnostics},
            )[unit["unit_id"]]

            self.assertEqual(first["digest"], second["digest"])
            changed_content = {
                **changed_diagnostics,
                "manifest_sha256": "d" * 64,
            }
            third = scope_dependency_identities(
                [unit],
                {"production_code_identity": changed_content},
            )[unit["unit_id"]]
            self.assertNotEqual(first["digest"], third["digest"])

    def test_old_code_receipt_requires_exact_manifest_for_retry(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            code = root / "spm_generator_sync" / "connected_run.py"
            code.parent.mkdir()
            code.write_bytes(b"VALUE = 1\n")
            cache = root / ".venv" / "extra.py"
            cache.parent.mkdir()
            cache.write_bytes(b"VALUE = 2\n")
            for name in ("master.spm", "follower.spm", "spm_generator_sync.json"):
                (root / name).write_bytes(b"{}")
            units = connected_unit_records([{
                "folder": root,
                "master": "master.spm",
                "names": ["follower.spm"],
            }], [])
            with mock.patch.object(contract, "__file__", str(code)):
                current = {
                    "production_code_identity": contract.production_code_identity()
                }

            # Original scanner's digests of this fixture with/without .venv.
            for count, digest in (
                (1, "68909d5fc68f31cecb66fa534baddf2886962f9b665f39845b3548f9d3f56a73"),
                (2, "a3532f8b69c9b73d359a09e4e64b683275f3c0a5c67e2048e1fcb5a54e75ed65"),
            ):
                with self.subTest(source_count=count):
                    old = {"production_code_identity": {
                        "algorithm": "sha256",
                        "root": str(root),
                        "source_count": count,
                        "manifest_sha256": digest,
                        "stable": True,
                        "errors": [],
                    }}
                    identities = scope_dependency_identities(units, old)
                    results = new_unit_results(units, identities)
                    results[0].update(
                        outcome="failed",
                        dependency_identity=identities[units[0]["unit_id"]],
                    )
                    report = {"schema_version": 2, "unit_results": results}
                    self.assertEqual(legacy_or_current_summary(report)["failures"], 1)
                    if count == 1:
                        plan = validate_failed_retry_plan(report, units, current)
                        self.assertEqual(plan["units"], units)
                    else:
                        with self.assertRaisesRegex(
                            RetryPlanInvalid, "dependency identity changed"
                        ):
                            validate_failed_retry_plan(report, units, current)

    def test_cluster_producer_probe_diagnostics_do_not_change_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            blend = owner / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            unit = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )[0]
            producer = {
                "stable": True,
                "producer_manifest_sha256": "a" * 64,
                "report_sha256": "b" * 64,
                "addons": [{
                    "module": "atlas_leaf_mesh_builder",
                    "manifest_sha256": "c" * 64,
                    "inventory_before_sha256": "d" * 64,
                    "inventory_after_sha256": "d" * 64,
                }],
                "blender_addon_runtime": {
                    "status": "ready",
                    "process_id": 101,
                },
            }
            first = scope_dependency_identities(
                [unit],
                {"cluster_producer_identity": producer},
            )[unit["unit_id"]]
            second_producer = json.loads(json.dumps(producer))
            second_producer["report_sha256"] = "e" * 64
            second_producer["addons"][0][
                "inventory_before_sha256"
            ] = "f" * 64
            second_producer["addons"][0][
                "inventory_after_sha256"
            ] = "f" * 64
            second_producer["blender_addon_runtime"]["process_id"] = 202
            second = scope_dependency_identities(
                [unit],
                {"cluster_producer_identity": second_producer},
            )[unit["unit_id"]]

            self.assertEqual(first["digest"], second["digest"])
            semantic = second["settings"]["cluster_producer_identity"]
            self.assertNotIn("report_sha256", semantic)
            self.assertNotIn(
                "process_id",
                semantic["blender_addon_runtime"],
            )
            self.assertNotIn(
                "inventory_before_sha256",
                semantic["addons"][0],
            )

            second_producer["producer_manifest_sha256"] = "9" * 64
            changed = scope_dependency_identities(
                [unit],
                {"cluster_producer_identity": second_producer},
            )[unit["unit_id"]]
            self.assertNotEqual(first["digest"], changed["digest"])

    def test_volatile_cluster_probe_refresh_allows_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            blend = owner / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            unit = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )[0]
            production = {
                "stable": True,
                "manifest_sha256": "1" * 64,
            }
            planned_producer = {
                "stable": True,
                "producer_manifest_sha256": "2" * 64,
                "report_sha256": "3" * 64,
                "blender_addon_runtime": {"process_id": 1001},
            }
            refreshed_producer = {
                **planned_producer,
                "report_sha256": "4" * 64,
                "blender_addon_runtime": {"process_id": 1002},
            }
            settings = {
                "blender_exe": str(owner / "blender.exe"),
                "production_code_identity": production,
                "cluster_producer_identity": planned_producer,
            }
            expected = scope_dependency_identities([unit], settings)[
                unit["unit_id"]
            ]
            attempts = []
            import connected_run as contract

            with mock.patch.object(
                contract,
                "production_code_identity",
                return_value=production,
            ), mock.patch.object(
                contract,
                "probe_cluster_producer_identity",
                return_value=refreshed_producer,
            ):
                outcome = execute_with_bounded_publish_retry(
                    lambda: attempts.append(1),
                    capture_identity=lambda: contract.dependency_identity(
                        unit,
                        settings,
                        refresh_execution_identity=True,
                    ),
                    ownership_is_current=lambda: True,
                    expected_identity=expected,
                )

            self.assertTrue(outcome["ok"])
            self.assertEqual(attempts, [1])

    def test_authorized_manifest_write_rebases_later_generator_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            manifest = owner / "spm_generator_sync.json"
            manifest.write_text("before", encoding="utf-8")
            for name in ("master_a.spm", "a.spm", "master_b.spm", "b.spm"):
                (owner / name).write_bytes(name.encode("utf-8"))
            units = connected_unit_records(
                [
                    {
                        "folder": owner,
                        "master": "master_a.spm",
                        "names": ["a.spm"],
                    },
                    {
                        "folder": owner,
                        "master": "master_b.spm",
                        "names": ["b.spm"],
                    },
                ],
                [],
            )
            identities = scope_dependency_identities(units, {})
            manifest.write_text("after", encoding="utf-8")

            proof = {
                "master": "master_a.spm", "followers": ["a.spm"],
                "path": str(manifest), "before_sha256": hashlib.sha256(b"before").hexdigest(),
                "after_sha256": hashlib.sha256(b"after").hexdigest(),
            }
            self.assertEqual(rebase_authorized_dependency_identities(
                units[0], units[1:], identities, {}, manifest_publication=proof | {"after_sha256": "other"}
            ), {})
            updates = rebase_authorized_dependency_identities(
                units[0],
                units[1:],
                identities,
                {},
                manifest_publication=proof,
            )

            update = updates[units[1]["unit_id"]]
            self.assertNotEqual(
                update["previous_digest"],
                update["digest"],
            )
            self.assertEqual(
                [Path(row["path"]).name for row in update["changed_resources"]],
                [manifest.name],
            )

    def test_authorized_generator_target_write_rebases_cluster_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "Cluster"
            cluster.mkdir()
            manifest = owner / "spm_generator_sync.json"
            master = owner / "master.spm"
            target = owner / "target.spm"
            blend = cluster / "SK_branch_elm_01.blend"
            manifest.write_text("{}", encoding="utf-8")
            master.write_bytes(b"master")
            target.write_bytes(b"before")
            blend.write_bytes(b"blend")
            units = connected_unit_records(
                [{
                    "folder": owner,
                    "master": master.name,
                    "names": [target.name],
                }],
                [{"blend": blend, "on_target_spms": [target]}],
            )
            identities = scope_dependency_identities(units, {})
            target.write_bytes(b"after")

            updates = rebase_authorized_dependency_identities(
                units[0],
                units[1:],
                identities,
                {},
            )

            update = updates[units[1]["unit_id"]]
            self.assertEqual(
                [Path(row["path"]).name for row in update["changed_resources"]],
                [target.name],
            )

    def test_authorized_cluster_artifact_addition_rebases_later_cluster(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "Cluster"
            cluster.mkdir()
            target = owner / "target.spm"
            first_blend = cluster / "SK_branch_elm_01.blend"
            second_blend = cluster / "SK_leaf_elm_01.blend"
            target.write_bytes(b"target")
            first_blend.write_bytes(b"first")
            second_blend.write_bytes(b"second")
            units = connected_unit_records(
                [],
                [
                    {
                        "blend": first_blend,
                        "on_target_spms": [target],
                    },
                    {
                        "blend": second_blend,
                        "on_target_spms": [target],
                    },
                ],
            )
            identities = scope_dependency_identities(units, {})
            meshes = owner / "meshes"
            meshes.mkdir()
            generated = meshes / "cluster_generated.fbx"
            generated.write_bytes(b"generated")

            updates = rebase_authorized_dependency_identities(
                units[0],
                units[1:],
                identities,
                {},
            )

            update = updates[units[1]["unit_id"]]
            resources = {
                (row["kind"], Path(row["path"]).name)
                for row in update["changed_resources"]
            }
            self.assertIn(("file", generated.name), resources)
            self.assertIn(("tree", meshes.name), resources)

    def test_authorized_rebase_rejects_unrelated_dependency_drift(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            manifest = owner / "spm_generator_sync.json"
            manifest.write_text("before", encoding="utf-8")
            for name in ("master_a.spm", "a.spm", "master_b.spm", "b.spm"):
                (owner / name).write_bytes(name.encode("utf-8"))
            units = connected_unit_records(
                [
                    {
                        "folder": owner,
                        "master": "master_a.spm",
                        "names": ["a.spm"],
                    },
                    {
                        "folder": owner,
                        "master": "master_b.spm",
                        "names": ["b.spm"],
                    },
                ],
                [],
            )
            identities = scope_dependency_identities(units, {})
            manifest.write_text("authorized", encoding="utf-8")
            (owner / "master_b.spm").write_bytes(b"unrelated drift")

            updates = rebase_authorized_dependency_identities(
                units[0],
                units[1:],
                identities,
                {},
            )

            self.assertEqual(updates, {})

    def test_blender_addon_manifest_change_invalidates_cluster_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            blend = owner / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            units = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )
            settings = {
                "cluster_producer_identity": {
                    "stable": True,
                    "producer_manifest_sha256": "a" * 64,
                },
            }
            identities = scope_dependency_identities(units, settings)
            results = new_unit_results(units, identities)
            results[0]["outcome"] = "failed"
            results[0]["dependency_identity"] = identities[units[0]["unit_id"]]
            report = {"schema_version": 2, "unit_results": results}

            changed = {
                "cluster_producer_identity": {
                    "stable": True,
                    "producer_manifest_sha256": "b" * 64,
                },
            }
            with self.assertRaisesRegex(RetryPlanInvalid, "dependency identity changed"):
                validate_failed_retry_plan(report, units, changed)

    def test_blender_addon_drift_after_plan_blocks_before_cluster_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            blend = owner / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blender = owner / "blender.exe"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            blender.write_bytes(b"blender")
            unit = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )[0]
            settings = {
                "blender_exe": str(blender),
                "cluster_producer_identity": {
                    "stable": True,
                    "producer_manifest_sha256": "a" * 64,
                },
            }
            expected = scope_dependency_identities([unit], settings)[
                unit["unit_id"]
            ]
            attempts = []
            import connected_run as contract

            with mock.patch.object(
                contract,
                "probe_cluster_producer_identity",
                return_value={
                    "stable": True,
                    "producer_manifest_sha256": "b" * 64,
                },
            ):
                outcome = execute_with_bounded_publish_retry(
                    lambda: attempts.append(1),
                    capture_identity=lambda: contract.dependency_identity(
                        unit,
                        settings,
                        refresh_execution_identity=True,
                    ),
                    ownership_is_current=lambda: True,
                    expected_identity=expected,
                )

            self.assertFalse(outcome["ok"])
            self.assertEqual(attempts, [])
            self.assertIn("content_drift", outcome["reason"])

    def test_repository_code_drift_after_plan_blocks_before_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            master = root / "master.spm"
            follower = root / "follower.spm"
            manifest = root / "spm_generator_sync.json"
            master.write_bytes(b"master")
            follower.write_bytes(b"follower")
            manifest.write_bytes(b"{}")
            unit = connected_unit_records([{
                "folder": root,
                "master": master.name,
                "names": [follower.name],
            }], [])[0]
            settings = {
                "production_code_identity": {
                    "stable": True,
                    "manifest_sha256": "a" * 64,
                },
            }
            expected = scope_dependency_identities([unit], settings)[
                unit["unit_id"]
            ]
            attempts = []
            import connected_run as contract

            with mock.patch.object(
                contract,
                "production_code_identity",
                return_value={
                    "stable": True,
                    "manifest_sha256": "b" * 64,
                },
            ):
                outcome = execute_with_bounded_publish_retry(
                    lambda: attempts.append(1),
                    capture_identity=lambda: contract.dependency_identity(
                        unit,
                        settings,
                        refresh_execution_identity=True,
                    ),
                    ownership_is_current=lambda: True,
                    expected_identity=expected,
                )

            self.assertFalse(outcome["ok"])
            self.assertEqual(attempts, [])
            self.assertIn("content_drift", outcome["reason"])

    def test_repository_drift_during_cluster_probe_blocks_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            blend = owner / "SK_branch_elm_01.blend"
            target = owner / "SK_Tree_elm_01.spm"
            blend.write_bytes(b"blend")
            target.write_bytes(b"target")
            unit = connected_unit_records(
                [],
                [{"blend": blend, "on_target_spms": [target]}],
            )[0]
            producer = {
                "stable": True,
                "producer_manifest_sha256": "c" * 64,
            }
            settings = {
                "blender_exe": str(owner / "blender.exe"),
                "production_code_identity": {
                    "stable": True,
                    "manifest_sha256": "a" * 64,
                },
                "cluster_producer_identity": producer,
            }
            expected = scope_dependency_identities([unit], settings)[
                unit["unit_id"]
            ]
            attempts = []
            import connected_run as contract

            with mock.patch.object(
                contract,
                "production_code_identity",
                side_effect=(
                    {"stable": True, "manifest_sha256": "a" * 64},
                    {"stable": True, "manifest_sha256": "b" * 64},
                ),
            ), mock.patch.object(
                contract,
                "probe_cluster_producer_identity",
                return_value=producer,
            ):
                outcome = execute_with_bounded_publish_retry(
                    lambda: attempts.append(1),
                    capture_identity=lambda: contract.dependency_identity(
                        unit,
                        settings,
                        refresh_execution_identity=True,
                    ),
                    ownership_is_current=lambda: True,
                    expected_identity=expected,
                )

            self.assertFalse(outcome["ok"])
            self.assertEqual(attempts, [])
            self.assertIn("dependency_unstable", outcome["reason"])

    def test_failed_unit_overlapping_prior_success_is_ineligible_before_mutation(self):
        with tempfile.TemporaryDirectory() as temporary:
            owner = Path(temporary)
            cluster = owner / "Cluster"
            cluster.mkdir()
            target = owner / "SK_Tree_elm_01.spm"
            first_blend = cluster / "SK_branch_elm_01.blend"
            second_blend = cluster / "SK_branch_elm_02.blend"
            target.write_bytes(b"target")
            first_blend.write_bytes(b"first")
            second_blend.write_bytes(b"second")
            units = connected_unit_records([], [
                {"blend": first_blend, "on_target_spms": [target]},
                {"blend": second_blend, "on_target_spms": [target]},
            ])
            identities = scope_dependency_identities(units, {})
            results = new_unit_results(units, identities)
            update_unit_result(results, units[0]["unit_id"], outcome="succeeded")
            update_unit_result(results, units[1]["unit_id"], outcome="failed")
            for entry in results:
                entry["dependency_identity"] = identities[entry["unit_id"]]
            report = {"schema_version": 2, "unit_results": results}

            plan = validate_failed_retry_plan(report, units, {})

            self.assertEqual(plan["units"], [])
            self.assertIn(units[1]["unit_id"], plan["ineligible_overlaps"])
            resources = {
                resource
                for edge in plan["ineligible_overlaps"][units[1]["unit_id"]]
                for resource in edge["resources"]
            }
            self.assertIn(str(target.absolute()), resources)

    def test_shared_manifest_exception_requires_unique_file_ownership(self):
        for case in ("duplicate role", "hard link"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                groups = []
                for master, follower in (("a.spm", "f.spm"), ("b.spm", "g.spm")):
                    (folder / master).write_bytes(b"master")
                    if case == "hard link" and follower == "g.spm":
                        os.link(folder / "f.spm", folder / follower)
                    else:
                        (folder / follower).write_bytes(b"follower")
                    groups.append({"master": master, "followers": [{"file": follower}]})
                (folder / "spm_generator_sync.json").write_text(json.dumps({
                    "groups": groups, "independent": ["f.spm"] if case == "duplicate role" else [],
                }))
                units = connected_unit_records([
                    {"folder": folder, "master": g["master"], "names": [g["followers"][0]["file"]]}
                    for g in groups
                ], [])
                identities = scope_dependency_identities(units, {})
                results = new_unit_results(units, identities)
                for entry, outcome in zip(results, ("succeeded", "failed")):
                    entry["outcome"] = outcome
                    entry["dependency_identity"] = identities[entry["unit_id"]]
                plan = validate_failed_retry_plan({"schema_version": 2, "unit_results": results}, units, {})
                self.assertEqual(plan["units"], [])
                self.assertIn(units[1]["unit_id"], plan["ineligible_overlaps"])

    def test_first_failure_requires_unchanged_bytes_clean_rollback_and_current_owner(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            groups = [("a.spm", "f.spm"), ("b.spm", "g.spm")]
            for group in groups:
                for name in group:
                    (folder / name).write_bytes(name.encode())
            (folder / "spm_generator_sync.json").write_text(json.dumps({
                "groups": [{"master": master, "followers": [{"file": child}]} for master, child in groups],
            }))
            units = connected_unit_records([
                {"folder": folder, "master": master, "names": [child]} for master, child in groups
            ], [])
            settings = {"production_code_identity": contract.production_code_identity(), "verify_speedtree": False}
            identities = scope_dependency_identities(units, settings)
            def remaining(owned, reason):
                return contract.independent_successors_after_unchanged_failure(
                    units[0], units[1:], identities, settings,
                    {"classification": classify_failure(reason)}, lambda: owned,
                )
            self.assertEqual(remaining(True, "fixture read failed"), [units[1]["unit_id"]])
            self.assertEqual(remaining(False, "fixture read failed"), [])
            self.assertEqual(remaining(True, "[transaction_rollback_failed]"), [])
            (folder / "f.spm").write_bytes(b"unrestored")
            self.assertEqual(remaining(True, "fixture write failed"), [])

    def test_only_recorded_external_spm_bytes_may_be_preserved_for_independent_peers(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            masters = ["a.spm", "b.spm", "c.spm"]
            children = ["fa.spm", "fb.spm", "fc.spm"]
            groups = [{"master": master, "followers": [{"file": child}]}
                      for master, child in zip(masters, children)]
            for name in [*masters, *children]:
                (folder / name).write_bytes(name.encode())
            (folder / "spm_generator_sync.json").write_text(json.dumps({"groups": groups}))
            units = connected_unit_records([
                {"folder": folder, "master": master, "names": [child]}
                for master, child in zip(masters, children)
            ], [])
            unit, *peers = units
            planned = scope_dependency_identities(units, {})
            target = folder / children[0]
            original = hashlib.sha256(target.read_bytes()).hexdigest()
            target.write_bytes(b"external edit")
            external = hashlib.sha256(target.read_bytes()).hexdigest()
            published = hashlib.sha256(b"sync wrote this version").hexdigest()

            def release(stage, expected, observed):
                attempt = {
                    "reason_token": "sync_external_change",
                    "conflicts": [{"path": str(target), "stage": stage,
                                   "expected_sha256": expected, "observed_sha256": observed}],
                }
                live = contract.dependency_identity(unit, {})
                with mock.patch.object(contract, "dependency_identity", return_value=live):
                    return contract.independent_successors_after_failure(
                        unit, peers, planned, {}, attempt, lambda: True)

            for stage, expected in (("backup", original), ("verify", published), ("rollback", published)):
                with self.subTest(stage=stage):
                    released, identity = release(stage, expected, external)
                    self.assertEqual(released, [peer["unit_id"] for peer in peers])
                    self.assertNotEqual(identity["digest"], planned[unit["unit_id"]]["digest"])
                    self.assertEqual(contract._input_at(identity, target)["sha256"], external)

            self.assertEqual(release("backup", published, external), ([], None))
            self.assertEqual(release("verify", published, original), ([], None))
            master = folder / masters[0]
            master.write_bytes(b"another unreported change")
            self.assertEqual(release("backup", original, external), ([], None))
            master.write_bytes(masters[0].encode())
            target.unlink()
            self.assertEqual(release("backup", original, None), ([], None))
            os.link(folder / children[1], target)
            linked_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            self.assertEqual(release("rollback", published, linked_hash), ([], None))

    def test_structured_conflict_survives_attempt_checkpoint_and_lease_loss(self):
        class Conflict(RuntimeError):
            reason_token = "sync_external_change"
            conflicts = ({"path": "target.spm", "stage": "backup",
                          "expected_sha256": "old", "observed_sha256": "external"},)

            def as_dict(self):
                return {"reason_token": self.reason_token, "conflicts": list(self.conflicts)}

        for lose_owner in (True, False):
            with self.subTest(lose_owner=lose_owner):
                owned = [True]
                events = []
                def action():
                    owned[0] = not lose_owner
                    raise Conflict("an external application saved the target")

                result = execute_with_bounded_publish_retry(
                    action, capture_identity=lambda: {"stable": True, "digest": "baseline"},
                    ownership_is_current=lambda: owned[0], on_attempt_event=events.append)
                self.assertFalse(result["ok"])
                self.assertFalse(result["classification"]["automatic_retry"])
                self.assertEqual(result.get("ownership_lost", False), lose_owner)
                self.assertEqual(result["conflicts"], list(Conflict.conflicts))
                self.assertEqual(result["attempts"][-1]["reason_token"], Conflict.reason_token)
                if not lose_owner:
                    self.assertEqual(events[-1]["conflicts"], list(Conflict.conflicts))

    def test_external_manifest_reconciles_only_unchanged_owned_groups(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            masters = ["A.spm", "B.spm", "C.spm"]
            children = ["fa.spm", "fb.spm", "fc.spm"]
            groups = [{"master": master, "followers": [{"file": child, "base_map": {"leaf": "old"}}]}
                      for master, child in zip(masters, children)]
            path = folder / "spm_generator_sync.json"
            original = json.dumps({"groups": groups, "version": 1}).encode()
            path.write_bytes(original)
            for filename in [*masters, *children]:
                (folder / filename).write_bytes(filename.encode())
            units = connected_unit_records([
                {"folder": folder, "master": master, "names": [child]}
                for master, child in zip(masters, children)
            ], [])
            planned = scope_dependency_identities(units, {})
            a, b, c = (unit["unit_id"] for unit in units)
            _fingerprint, source = contract.generator_manifest_snapshot(units[0], planned[a])
            self.assertEqual(source, original)

            def decide(updated):
                raw = json.dumps(updated).encode()
                path.write_bytes(raw)
                conflict = {
                    "path": str(path), "stage": "publish",
                    "expected_sha256": hashlib.sha256(original).hexdigest(),
                    "observed_sha256": hashlib.sha256(raw).hexdigest(),
                }
                result = contract.external_manifest_continuation(
                    units[0], units[1:], planned, {}, {
                        "reason_token": "sync_external_change", "conflicts": [conflict],
                        "pre_attempt_manifest": source,
                    }, lambda: True)
                self.assertEqual(path.read_bytes(), raw)
                return result

            benign = json.loads(original)
            benign.update(independent=["outside.spm"], editor_note={"keep": "exact text"})
            benign["groups"][1]["followers"][0]["artist_note"] = {"keep": [1, 2]}
            result = decide(benign)
            self.assertEqual(result["withheld"], set())
            self.assertEqual(set(result["updates"]), {b, c})
            self.assertEqual(result["protected"]["digest"], contract.dependency_identity(units[0], {})["digest"])
            for peer in units[1:]:
                update = result["updates"][peer["unit_id"]]
                self.assertEqual(update["identity"], contract.dependency_identity(peer, {}))
                self.assertEqual(update["expected_sha256"], hashlib.sha256(original).hexdigest())
                self.assertEqual(update["observed_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

            changed = json.loads(original)
            changed["groups"][1]["followers"][0]["base_map"]["leaf"] = "new"
            result = decide(changed)
            self.assertEqual(result["withheld"], {b})
            self.assertEqual(set(result["updates"]), {c})
            self.assertEqual(result["pending_predecessors"][c], [b])
            self.assertEqual(result["confirmed_replans"], {})
            changed["groups"][1]["followers"][0]["base_map_confirmed"] = True
            changed["groups"][1]["followers"][0]["last_target_hash"] = None
            result = decide(changed)
            self.assertEqual(set(result["confirmed_replans"]), {b})
            current = scope_dependency_identities(units, {})
            entries = new_unit_results(units, planned)
            for entry, outcome in zip(entries, ("failed", "pending", "succeeded")):
                entry.update(outcome=outcome, dependency_identity=current[entry["unit_id"]])
            entries[1]["manifest_replan_required"] = {"confirmed_group_sha256": result["confirmed_replans"][b]}
            retry = validate_failed_retry_plan({"schema_version": 2, "unit_results": entries}, units, {})
            self.assertEqual([r["unit_id"] for r in retry["units"]], [a, b])
            self.assertEqual(retry["confirmed_manifest_replans"], result["confirmed_replans"])

            # Giving A another group's follower makes both ownership records
            # ambiguous. It leaves C's independent files and mapping intact.
            moved = json.loads(original)
            moved["groups"][0]["followers"].append({"file": children[1]})
            result = decide(moved)
            self.assertEqual(result["withheld"], {a, b})
            self.assertEqual(set(result["updates"]), {c})
            (folder / children[0]).write_bytes(b"unrolled sync write")
            self.assertEqual(decide(benign)["updates"], {})
            (folder / children[0]).write_bytes(children[0].encode())
            (folder / children[2]).write_bytes(b"third-party edit in C")
            self.assertEqual(decide(benign)["withheld"], {c})

    def test_external_manifest_holds_both_names_of_a_symlink(self):
        import connected_run as contract

        for owner in ("a", "b"):
            with self.subTest(owner=owner), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                units = connected_unit_records([
                    {"folder": folder, "master": f"{letter}.spm", "names": [f"{letter}2.spm"]}
                    for letter in "abcd"
                ], [])
                groups = []
                for letter in "abcd":
                    master, child = f"{letter}.spm", f"{letter}2.spm"
                    (folder / master).write_bytes(master.encode())
                    if letter != owner:
                        (folder / child).write_bytes(child.encode())
                    groups.append({"master": master, "followers": [
                        {"file": child, "base_map_confirmed": True, "base_map": {"leaf": "old"}}
                    ]})
                try:
                    (folder / f"{owner}2.spm").symlink_to(folder / "c2.spm")
                except OSError as exc:
                    self.skipTest(f"filesystem symlinks unavailable: {exc}")
                path = folder / "spm_generator_sync.json"
                old = json.dumps({"groups": groups}).encode()
                path.write_bytes(old)
                identities = scope_dependency_identities(units, {})
                groups[ord(owner) - ord("a")]["followers"][0]["base_map"]["leaf"] = "new"
                new = json.dumps({"groups": groups}).encode()
                path.write_bytes(new)
                result = contract.external_manifest_continuation(
                    units[0], units[1:], identities, {}, {
                        "pre_attempt_manifest": old, "reason_token": "sync_external_change",
                        "conflicts": [{"path": str(path), "stage": "publish",
                                       "expected_sha256": hashlib.sha256(old).hexdigest(),
                                       "observed_sha256": hashlib.sha256(new).hexdigest()}],
                    }, lambda: True,
                )
                ids = {letter: unit["unit_id"] for letter, unit in zip("abcd", units)}
                self.assertEqual(result["withheld"], {ids[owner], ids["c"]})
                self.assertEqual(set(result["updates"]), {ids[k] for k in "bd" if k != owner})
                self.assertFalse(result["confirmed_replans"])
                owner_unit = units[ord(owner) - ord("a")]
                # A previously issued manifest-only waiver must not release a
                # write through a file alias identified at dispatch time.
                self.assertEqual(contract.blocking_predecessors(
                    units[2], [owner_unit], released_manifest_only=[ids[owner]]
                ), [ids[owner]])
                self.assertEqual(contract.blocking_predecessors(
                    units[3], [owner_unit], released_manifest_only=[ids[owner]]
                ), [])

    def test_overlap_indexes_unrelated_files_once_per_resource_list(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as tmp:
            owner = Path(tmp)
            def file(name):
                return {"kind": "file", "path": str(owner / name)}

            first = [file(f"left/{i}.fbx") for i in range(40)]
            second = [file(f"right/{i}.fbx") for i in range(40)]
            shared = file("shared.json")
            child = file("meshes/tree.fbx")
            tree = {"kind": "tree", "path": str(owner / "meshes")}
            first.extend((shared, child))
            second.extend((tree, shared))
            units = [
                {"unit_id": name, "resource_sets": {"write": rows, "read": rows}}
                for name, rows in (("a", first), ("b", second))
            ]
            with mock.patch.object(contract, "_path_key", wraps=contract._path_key) as path_key:
                graph = contract.unit_overlap_graph(units, physical_spms=True)
            self.assertEqual(len(graph), 1)
            self.assertCountEqual(graph[0]["resources"], [shared["path"], child["path"], tree["path"]])
            self.assertLess(path_key.call_count, 4 * (len(first) + len(second)))

    def test_cross_folder_hardlink_blocks_generator_and_cluster_writers(self):
        import connected_run as contract

        with tempfile.TemporaryDirectory() as tmp:
            source, other = Path(tmp) / "species", Path(tmp) / "other"
            source.mkdir()
            other.mkdir()
            child = source / "child.spm"
            child.write_bytes(b"linked target")
            alias = other / "alias.spm"
            os.link(child, alias)
            separate = other / "separate.spm"
            separate.write_bytes(child.read_bytes())
            held, linked, unrelated, cluster = connected_unit_records([
                {"folder": source, "master": "first.spm", "names": [child.name]},
                {"folder": other, "master": "second.spm", "names": [alias.name]},
                {"folder": other, "master": "third.spm", "names": [separate.name]},
            ], [{"blend": other / "cache" / "tree.blend", "on_target_spms": [alias]}])
            for writer in (linked, cluster):
                self.assertEqual(contract.blocking_predecessors(writer, [held]), [held["unit_id"]])
                self.assertEqual(contract.blocking_predecessors(writer, [], retained=[held]), [held["unit_id"]])
            self.assertEqual(contract.blocking_predecessors(unrelated, [held]), [])
            self.assertEqual(contract.blocking_predecessors(unrelated, [], retained=[held]), [])
            with mock.patch.object(contract, "_physical_location", side_effect=AssertionError):
                self.assertEqual(contract.blocking_predecessors(linked, []), [])
                contract.unit_overlap_graph([held, linked, unrelated, cluster])

    def test_external_manifest_hold_lasts_only_for_the_original_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            master, child = "a.spm", "b.spm"
            for filename in (master, child):
                (folder / filename).write_bytes(filename.encode())
            (folder / "spm_generator_sync.json").write_text(json.dumps({
                "groups": [{"master": master, "followers": [{"file": child}]}]}))
            units = connected_unit_records([{"folder": folder, "master": master, "names": [child]}], [])
            identities = scope_dependency_identities(units, {})
            uid = units[0]["unit_id"]
            rows = new_unit_results(units, identities)
            rows[0].update(outcome="pending", dependency_identity=identities[uid],
                           manifest_replan_required={"conflict_unit_id": uid})
            held = validate_failed_retry_plan({"schema_version": 2, "unit_results": rows}, units, {})
            self.assertEqual(held["units"], [])
            self.assertIn(uid, held["ineligible_overlaps"])
            fresh = new_unit_results(units, identities)
            self.assertNotIn("manifest_replan_required", fresh[0])

    def test_exact_report_identity_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as temporary:
            copied = Path(temporary) / "partial.json"
            copied.write_bytes(FIXTURE.read_bytes())
            identity = report_file_identity(copied)

            payload, loaded_identity = load_exact_report(copied, identity)
            self.assertEqual(payload["status"], "partial")
            self.assertEqual(loaded_identity, identity)

            copied.write_bytes(copied.read_bytes() + b"\n")
            with self.assertRaisesRegex(
                RetryPlanInvalid,
                "source report sha256 changed",
            ):
                load_exact_report(copied, identity)

    def test_partial_shared_queue_receipt_keeps_counts_and_exact_report_identity(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        payload["report_identity"] = report_file_identity(FIXTURE)

        result = shared_queue_result(payload, 41)

        self.assertEqual(result["outcome"], "partial")
        self.assertEqual(result["counts"]["generator"]["succeeded"], 11)
        self.assertEqual(result["counts"]["cluster"]["succeeded"], 31)
        self.assertEqual(result["counts"]["failures"], 9)
        self.assertEqual(result["report"]["sha256"], report_file_identity(FIXTURE)["sha256"])

    def test_selected_apply_success_keeps_engine_status_in_completed_receipt(self):
        for status in ("applied", "up_to_date"):
            with self.subTest(status=status):
                receipt = shared_queue_result({"status": status}, 7)
                self.assertEqual(receipt["run_status"], status)
                self.assertEqual(receipt["outcome"], "completed")

    def test_retry_source_requires_exact_terminal_queue_anchor(self):
        with tempfile.TemporaryDirectory() as temporary:
            report_path = Path(temporary) / "partial.json"
            payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
            payload.update({
                "schema_version": 2,
                "run_id": "run-101",
                "root": str(Path(temporary)),
                "queue_identity": {
                    "mode": "shared",
                    "job_id": "job-101",
                    "sequence": 17,
                    "owner_id": "owner-101",
                },
            })
            report_path.write_text(json.dumps(payload), encoding="utf-8")
            identity = report_file_identity(report_path)
            payload["report_identity"] = identity
            result = shared_queue_result(payload, 17)
            job = {
                "id": "job-101",
                "sequence": 17,
                "status": "failed",
                "last_lease": {"owner_id": "owner-101"},
                "result": result,
            }

            anchor = validate_queue_anchored_report(job, payload, identity)
            self.assertEqual(anchor["queue_job_id"], "job-101")
            orphan = dict(job)
            orphan["result"] = dict(result, report=dict(identity, sha256="0" * 64))
            with self.assertRaisesRegex(RetryPlanInvalid, "exact bytes"):
                validate_queue_anchored_report(orphan, payload, identity)


if __name__ == "__main__":
    unittest.main()

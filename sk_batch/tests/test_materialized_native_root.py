import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cluster_assembly_builder as builder


class MaterializedNativeRootTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "tree.speedtree_native_receipt.json"
        self.root = "AuthoredRoot"
        self.child = "Bone_173_End"
        self.receipt = {
            "kind": "speedtree_native_export_receipt",
            "status": "ready",
            "schema_version": 5,
            "identity_policy": "modeler_runtime_pose_tangent_and_fbx_serializer_records_v5",
            "coordinate_contract": {
                "native_unit_to_meter": 0.3048,
                "blender_xyz_from_native_xyz": ["x*0.3048", "y*0.3048", "z*0.3048"],
            },
            "source": {"path": str(self.path.with_suffix(".spm"))},
            "geometry_count": 1,
            "geometries": [{"ordinal": 0, "vertex_count": 1}],
            "bones": [{"id": 174, "parent_id": 0, "start_native": [0,0,0], "end_native": [0,0,1]}],
            "generated_instances": [{
                "geometry_ordinal": 0, "source_bone_id": 174, "vertex_ranges": [[0,0]],
                "node_guid": "AAAAAAAAAAAAAAAAAAAAAA==",
                "authored_position_native": [0,0,0],
                "authored_tangent_native_unit": [0,0,1],
                "authored_position_influences": [{
                    "bone_id": 174, "native_root": False,
                    "mapping_node": "start", "exported_cluster_name": self.child, "weight": 1,
                }],
            }],
        }
        self.binding = {
            "bone_influence_source": {
                "native_root_resolution": "not_required", "native_root_bone": "",
                "geometry_ordinal": 0, "native_vertex_indices": [0], "source_bone_id": 174,
                "node_guid": "AAAAAAAAAAAAAAAAAAAAAA==",
            },
            "bone_influences": [{"bone": self.child, "weight": 1}],
        }
        self.manifest = {
            "status": "ready",
            "attachment_bone_contract": {
                "policy": "native_modeler_runtime_receipt_v5_exact_pose_skeleton_index_zero",
                "receipt": {"path": str(self.path)},
            },
            "final_skeleton": builder.make_skeleton_snapshot([
                {"name": self.root, "index": 0, "parent_index": -1},
                {"name": self.child, "index": 1, "parent_index": 0, "parent_name": self.root},
            ]),
            "parts": [{"bindings": [self.binding]}],
        }
        self.pin_receipt()

    def pin_receipt(self):
        raw = json.dumps(self.receipt).encode()
        self.path.write_bytes(raw)
        self.manifest["attachment_bone_contract"]["receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()

    def validate(self):
        return builder._validate_materialized_native_roots(self.manifest)["status"]

    def test_healthy_materialized_receipt_is_checked_once_without_authoring_spm(self):
        with mock.patch.object(builder, "load_native_export_receipt", wraps=builder.load_native_export_receipt) as load:
            self.assertEqual(self.validate(), "verified_with_pinned_receipt")
            self.assertEqual(self.validate(), "verified_with_pinned_receipt")
            self.assertEqual(load.call_count, 1)

    def test_gui_push_consumer_rejects_self_consistent_wrong_historical_root(self):
        self.receipt["generated_instances"][0]["authored_position_influences"][0]["native_root"] = True
        self.pin_receipt()
        self.binding["bone_influences"][0]["bone"] = self.root
        self.binding["bone_influence_source"].update({
            "native_root_bone": self.root, "native_root_resolution": "exact_native_fbx_skeleton_index_zero",
        })
        # Isolate the real native-root check inside the shared GUI/Push entry point.
        with mock.patch("normalized_assembly_bend.validate_manifest_bend_metadata"), \
                mock.patch.object(builder, "validate_normalized_prototype_unit_contract"), \
                mock.patch.object(builder, "_validate_public_export_names"):
            with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "native_root"):
                builder.validate_manifest_artifacts(self.manifest)

    def test_replaced_source_has_limited_evidence_and_local_contradictions_still_fail(self):
        self.path.write_bytes(b"new export")
        self.assertEqual(self.validate(), "materialized_only_source_mapping_unavailable")
        self.path.unlink()
        self.assertEqual(self.validate(), "materialized_only_source_mapping_unavailable")
        self.binding["bone_influences"][0]["bone"] = self.root
        with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "materialized native root"):
            self.validate()

    def test_changed_binding_cannot_reuse_a_positive_receipt_check(self):
        self.assertEqual(self.validate(), "verified_with_pinned_receipt")
        self.binding["bone_influences"][0]["bone"] = self.root
        self.binding["bone_influence_source"].update({
            "native_root_bone": self.root, "native_root_resolution": "exact_native_fbx_skeleton_index_zero",
        })
        with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "native owner's weight"):
            self.validate()

    def test_warm_check_verifies_current_bytes_even_when_size_and_time_match(self):
        self.assertEqual(self.validate(), "verified_with_pinned_receipt")
        stat = self.path.stat()
        self.path.write_bytes(self.path.read_bytes().replace(b"Bone_173_End", b"Bone_174_End"))
        os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.validate(), "materialized_only_source_mapping_unavailable")

    def test_pinned_receipt_rejects_swapped_nonroot_weights_and_reordered_bones(self):
        other_child = "OtherChild"
        bones = self.manifest["final_skeleton"]["bones"]
        self.manifest["final_skeleton"] = builder.make_skeleton_snapshot([
            *bones, {"name": other_child, "index": 2, "parent_index": 0, "parent_name": self.root},
        ])
        self.receipt["bones"].append({**self.receipt["bones"][0], "id": 175})
        native_weights = self.receipt["generated_instances"][0]["authored_position_influences"]
        native_weights[0]["weight"] = 0.75
        native_weights.append({
            **native_weights[0], "bone_id": 175, "exported_cluster_name": other_child, "weight": 0.25,
        })
        saved = [{"bone": self.child, "weight": 0.75}, {"bone": other_child, "weight": 0.25}]
        self.binding["bone_influences"] = saved
        self.pin_receipt()
        self.assertEqual(self.validate(), "verified_with_pinned_receipt")
        for altered in (
            [{**saved[0], "weight": 0.25}, {**saved[1], "weight": 0.75}],
            list(reversed(saved)),
        ):
            self.binding["bone_influences"] = altered
            with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "native owner's weights"):
                self.validate()

    def test_only_unused_historical_runtime_source_types_can_be_absent(self):
        self.receipt["geometries"][0]["vertex_count"] = 4
        self.receipt["generated_instances"].append({
            **self.receipt["generated_instances"][0],
            "source_bone_id": 0, "native_source_object_id": 900,
            "vertex_ranges": [[2, 3]],
        })
        self.pin_receipt()
        with self.assertRaisesRegex(builder.NativeReceiptError, "unresolved runtime source object"):
            builder.load_native_export_receipt(self.path)
        self.assertEqual(self.validate(), "verified_with_pinned_receipt")
        self.binding["bone_influence_source"].update({"native_vertex_indices": [3], "source_bone_id": 0})
        with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "unresolved runtime source object"):
            self.validate()

    def test_build_cache_replays_the_loaded_receipt_and_rebuilds_a_wrong_manifest(self):
        artifact = self.path.with_suffix(".fbx")
        artifact.write_bytes(b"fixture")
        record = builder.file_fingerprint(artifact)
        signature = {"sha256": "v20-input-signature"}
        self.manifest.update({
            "kind": builder.MANIFEST_KIND, "content_decision": "build", "build_cache": signature,
            "base": {"fbx": record}, "assembly_source_blend": record, "wind_contract": {"wind_json": record},
        })
        self.manifest["parts"][0]["fbx"] = record
        manifest_path = self.path.with_name("assembly.json")
        fingerprint = self.manifest["attachment_bone_contract"]["receipt"]["sha256"]
        skeleton = self.manifest["final_skeleton"]
        receipt = builder.load_native_export_receipt(
            self.path, expected_sha256=fingerprint, skeleton_bones=skeleton["bones"],
        )

        def cached(digest=fingerprint, actual_skeleton=skeleton):
            manifest_path.write_text(json.dumps(self.manifest), encoding="utf-8")
            return builder._load_reusable_assembly_manifest(
                manifest_path, signature, record, native_receipt=receipt,
                native_receipt_sha256=digest, skeleton=actual_skeleton,
            )

        with mock.patch.object(builder, "load_native_export_receipt", side_effect=AssertionError("reread")):
            self.assertTrue(cached()["cache_reused"])
            self.assertIsNone(cached("f" * 64))
            self.assertIsNone(cached(actual_skeleton={"bones": []}))
            self.binding["bone_influences"][0]["bone"] = self.root
            self.binding["bone_influence_source"].update({
                "native_root_resolution": "exact_native_fbx_skeleton_index_zero", "native_root_bone": self.root,
            })
            self.assertIsNone(cached())

    def test_embedded_source_mapping_survives_receipt_retirement(self):
        receipt_hash = self.manifest["attachment_bone_contract"]["receipt"]["sha256"]
        evidence = {
            "version": 1, "receipt_sha256": receipt_hash,
            "skeleton_sha256": self.manifest["final_skeleton"]["sha256"],
            "mappings": [{"bone_id": 174, "native_root": False, "exported_cluster_name": self.child}],
        }
        self.manifest["attachment_bone_contract"]["native_root_evidence"] = evidence
        self.binding["bone_influence_source"]["native_id_zero_weight"] = 0.0
        self.path.unlink()
        self.assertEqual(self.validate(), "verified_with_embedded_native_mapping")
        self.binding["bone_influence_source"]["native_id_zero_weight"] = 1.0
        with self.assertRaisesRegex(builder.ClusterAssemblyBuildError, "embedded native evidence"):
            self.validate()

    def test_old_outputs_without_native_bindings_remain_usable(self):
        self.assertEqual(builder._validate_materialized_native_roots({})["status"], "not_applicable")

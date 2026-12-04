from __future__ import annotations

import base64
import hashlib
import json
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SK_BATCH = Path(__file__).resolve().parents[1]
if str(SK_BATCH) not in sys.path:
    sys.path.insert(0, str(SK_BATCH))

import cluster_assembly_builder as builder  # noqa: E402
from cluster_assembly_builder import (  # noqa: E402
    ClusterAssemblyBuildError,
    _exact_native_attachment_influences,
    make_skeleton_snapshot,
)
from speedtree_native_receipt import (  # noqa: E402
    NativeReceiptError,
    NativeReceiptFingerprintMismatch,
    _native_runtime_owner_key,
    build_exact_native_receipt_index,
    exact_generated_instance,
    load_native_export_receipt,
    native_position_to_blender_world,
    native_tangent_to_blender_world,
    validate_exported_native_bundle,
    validate_native_root_mappings,
)


def _linear_exact_generated_instance(receipt, geometry_ordinal, vertex_indices):
    """Frozen pre-index oracle used to prove exact behavioral parity."""
    vertices = sorted({int(value) for value in vertex_indices})
    if not vertices:
        raise NativeReceiptError("target component has no vertices")
    matches_by_owner = {}
    for row_index, row in enumerate(receipt.get("generated_instances") or []):
        if int(row["geometry_ordinal"]) != int(geometry_ordinal):
            continue
        matched = [
            vertex
            for vertex in vertices
            if any(
                first <= vertex <= last
                for first, last in row["vertex_ranges"]
            )
        ]
        if not matched:
            continue
        owner_key = _native_runtime_owner_key(
            row,
            row_index,
            geometry_ordinal,
        )
        owner = matches_by_owner.setdefault(owner_key, {
            "row": row,
            "matched": set(),
            "record_indices": [],
            "native_instance_ids": set(),
            "matched_rows": [],
        })
        owner["matched"].update(matched)
        owner["record_indices"].append(row_index)
        owner["matched_rows"].append(row)
        if row.get("native_instance_id") is not None:
            owner["native_instance_ids"].add(
                int(row["native_instance_id"])
            )
    matches = list(matches_by_owner.values())
    if len(matches) != 1:
        raise NativeReceiptError(
            "target component has no sole intersecting native runtime owner: "
            f"geometry={geometry_ordinal}, matches={len(matches)}"
        )
    owner = matches[0]
    matched_rows = owner["matched_rows"]
    stable_fields = (
        "geometry_ordinal",
        "parent_guid",
        "generator_guid",
        "source_rtti",
        "authored_position_native",
        "authored_tangent_native_unit",
    )
    for field in stable_fields:
        values = {
            json.dumps(row.get(field), sort_keys=True, ensure_ascii=False)
            for row in matched_rows
        }
        if len(values) > 1:
            raise NativeReceiptError(
                "one native runtime owner has inconsistent attachment "
                f"metadata: field={field}"
            )
    influence_values = {
        json.dumps(
            row.get("authored_position_influences") or [],
            sort_keys=True,
            ensure_ascii=False,
        )
        for row in matched_rows
    }
    if len(influence_values) > 1:
        raise NativeReceiptError(
            "one native runtime owner has ambiguous authored attachment "
            "influences for the queried vertices"
        )
    row = matched_rows[0]
    matched = sorted(owner["matched"])
    matched_set = set(matched)
    return {
        **row,
        "matched_native_vertex_indices": matched,
        "queried_native_vertex_count": len(vertices),
        "unowned_native_vertex_count": sum(
            vertex not in matched_set for vertex in vertices
        ),
        "native_instance_ids": sorted(owner["native_instance_ids"]),
        "native_serializer_record_indices": list(owner["record_indices"]),
        "native_serializer_record_count": len(owner["record_indices"]),
        "owner_selection_policy": (
            "sole_exact_native_runtime_owner_range_intersection_v3"
        ),
    }


def _exact_outcome(function):
    try:
        return (
            "ok",
            json.dumps(
                function(),
                sort_keys=True,
                ensure_ascii=False,
            ),
        )
    except NativeReceiptError as exc:
        return "error", str(exc)


def _influence(bone_id, cluster_name="CapturedChild", **fields):
    return {
        "bone_id": bone_id,
        "mapping_node": "start",
        "exported_cluster_name": cluster_name,
        "weight": 1.0,
        **fields,
    }


class NativeSpeedTreeReceiptTests(unittest.TestCase):
    def _write(
        self, root, *, stem="tree", child_bone_id=7, schema_version=5,
        omit_instance_fields=(), **instance_fields,
    ):
        spm = root / f"{stem}.spm"
        spm.write_bytes(b"runtime source")
        stat = spm.stat()
        guid = base64.b64encode(bytes(range(16))).decode("ascii")
        payload = {
            "schema_version": schema_version,
            "kind": "speedtree_native_export_receipt",
            "status": "ready",
            "identity_policy": (
                "modeler_runtime_pose_tangent_and_fbx_serializer_records_v5"
            ),
            "coordinate_contract": {
                "native_unit_to_meter": 0.3048,
                "native_unit_to_solver": 30.48,
                "blender_xyz_from_native_xyz": [
                    "x*0.3048",
                    "y*0.3048",
                    "z*0.3048",
                ],
            },
            "source": {
                "path": str(spm.resolve()),
                "size": stat.st_size,
                "last_write_time_100ns": (
                    stat.st_mtime_ns // 100 + 116444736000000000
                ),
            },
            "geometry_count": 1,
            "geometries": [{"ordinal": 0, "vertex_count": 8}],
            "bones": [{
                "id": child_bone_id,
                "parent_id": 0,
                "start_native": [1.0, 2.0, 3.0],
                "end_native": [4.0, 5.0, 6.0],
            }],
            "generated_instances": [{
                "geometry_ordinal": 0,
                "source_bone_id": child_bone_id,
                "node_guid": guid,
                "authored_position_native": [1.0, 2.0, 3.0],
                "authored_tangent_native_unit": [0.0, 1.0, 0.0],
                "vertex_ranges": [[2, 5]],
                "authored_position_influences": [{
                    "bone_id": child_bone_id,
                    "mapping_node": "start",
                    "exported_cluster_name": "CapturedNode",
                    "native_root": False,
                    "weight": 1.0,
                }],
            }],
        }
        if schema_version == 2:
            del payload["identity_policy"]
            payload["coordinate_contract"]["blender_xyz_from_native_xyz"] = [
                "x*0.3048", "z*0.3048", "-y*0.3048",
            ]
        elif schema_version == 3:
            payload["identity_policy"] = "modeler_parsed_runtime_and_fbx_serializer_records_v3"
        instance = payload["generated_instances"][0]
        if schema_version in (2, 3):
            del instance["authored_tangent_native_unit"]
        instance.update(instance_fields)
        for field in omit_instance_fields:
            del instance[field]
        receipt = root / f"{stem}.speedtree_native_receipt.json"
        receipt.write_text(json.dumps(payload), encoding="utf-8")
        return spm, receipt

    def _load_case(self, **fields):
        with tempfile.TemporaryDirectory() as temporary:
            spm, path = self._write(Path(temporary), **fields)
            return load_native_export_receipt(path, source_spm=spm)

    def test_cached_receipt_is_regenerated_once_from_the_same_spm_then_reused(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, path = self._write(Path(temporary))
            source = spm.read_bytes()
            healthy = path.read_bytes()
            for assembly_shape in (False, True):
                with self.subTest(assembly_shape=assembly_shape):
                    bad = json.loads(healthy)
                    bad["bones"][0]["id"] = 7.5
                    path.write_text(json.dumps(bad), encoding="utf-8")

                    def bundle(cached):
                        exports = {
                            "fbx": {"native_receipt": str(path), "cache_hit": cached},
                            "xml": {"cache_hit": cached},
                        }
                        return {"exports": exports} if assembly_shape else exports

                    def regenerate():
                        path.write_bytes(healthy)
                        return bundle(False)

                    export = mock.Mock(side_effect=regenerate)
                    result, receipt = validate_exported_native_bundle(
                        bundle(True), source_spm=spm, regenerate=export,
                    )
                    self.assertEqual(receipt["bones"][0]["id"], 7)
                    fbx = result.get("exports", result)["fbx"]
                    self.assertIn("rejected_cache_reason", fbx["native_receipt_cache_recovery"])
                    result, _ = validate_exported_native_bundle(
                        bundle(True), source_spm=spm, regenerate=export,
                    )
                    self.assertTrue(result.get("exports", result)["fbx"]["cache_hit"])
                    export.assert_called_once_with()
                    self.assertEqual(spm.read_bytes(), source)

    def test_native_regeneration_never_retries_or_accepts_a_bad_fresh_result(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, path = self._write(Path(temporary))
            payload = json.loads(path.read_bytes())
            payload["bones"][0]["parent_id"] = 99
            path.write_text(json.dumps(payload), encoding="utf-8")
            cached = {"fbx": {"native_receipt": str(path), "cache_hit": True}, "xml": {"cache_hit": True}}
            fresh = {"fbx": {"native_receipt": str(path), "cache_hit": False}, "xml": {"cache_hit": False}}
            export = mock.Mock(return_value=fresh)
            with self.assertRaisesRegex(NativeReceiptError, "parent ID is missing"):
                validate_exported_native_bundle(cached, source_spm=spm, regenerate=export)
            with self.assertRaisesRegex(NativeReceiptError, "parent ID is missing"):
                validate_exported_native_bundle(fresh, source_spm=spm, regenerate=export)
            export.assert_called_once_with()
            for regenerated in (cached, {"fbx": fresh["fbx"]}):
                with self.subTest(regenerated=regenerated), self.assertRaisesRegex(NativeReceiptError, "fresh"):
                    validate_exported_native_bundle(
                        cached, source_spm=spm, regenerate=lambda: regenerated,
                    )

    def test_invalid_serialized_types_enter_the_same_exact_recovery_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, path = self._write(Path(temporary))
            healthy = path.read_bytes()
            payload = json.loads(healthy)
            cached = {"fbx": {"native_receipt": str(path), "cache_hit": True}}

            def regenerate():
                path.write_bytes(healthy)
                return {"fbx": {"native_receipt": str(path), "cache_hit": False}}

            for bad in ([], {**payload, "coordinate_contract": ["invalid"]}, {**payload, "bones": 42}):
                with self.subTest(bad_type=type(bad).__name__):
                    path.write_text(json.dumps(bad), encoding="utf-8")
                    with self.assertRaises(NativeReceiptError):
                        load_native_export_receipt(path)
                    export = mock.Mock(side_effect=regenerate)
                    _, receipt = validate_exported_native_bundle(cached, source_spm=spm, regenerate=export)
                    self.assertEqual(receipt["bones"][0]["id"], 7)
                    export.assert_called_once()

    def test_loads_current_native_runtime_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )

        instance = exact_generated_instance(receipt, 0, [2, 3, 5])
        self.assertEqual(instance["source_bone_id"], 7)
        self.assertEqual(
            instance["authored_position_influences"][0][
                "exported_cluster_name"
            ],
            "CapturedNode",
        )
        self.assertEqual(
            instance["authored_tangent_native_unit"],
            (0.0, 1.0, 0.0),
        )

    def test_rejects_undecoded_base_ref_root_binding(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            row = payload["generated_instances"][0]
            row.update(source_bone_id=0, native_source_object_id=1582183941839,
                       source_rtti="", node_guid="")
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(NativeReceiptError, "unresolved runtime source object"):
                load_native_export_receipt(receipt_path, source_spm=spm)

    def test_preserves_decoded_native_root_binding(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            row = payload["generated_instances"][0]
            row.update(source_bone_id=0, native_source_object_id=123456,
                       source_rtti=".?AVCStartNode@@")
            row["authored_position_influences"] = [{
                "bone_id": 0, "mapping_node": "start", "exported_cluster_name": "",
                "native_root": True, "weight": 1.0,
            }]
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")
            loaded = load_native_export_receipt(receipt_path, source_spm=spm)
            self.assertEqual(loaded["generated_instances"][0]["source_bone_id"], 0)
            self.assertTrue(loaded["generated_instances"][0]["authored_position_influences"][0]["native_root"])

    def test_rejects_contradictory_or_mistyped_native_root_influences(self):
        invalid = [
            _influence(7, native_root=True), _influence(0, native_root=False),
            _influence(7, native_root=0), _influence(0, native_root=1),
            _influence(7, native_root=None), _influence(7, native_root="false"),
            _influence(False, native_root=True), _influence(0.25, native_root=True),
            _influence(0.0, native_root=True), _influence("7", native_root=False),
            _influence(99, native_root=False),
            _influence(7, "", native_root=False), _influence(0, ""),
            _influence(7), _influence(0),
        ]
        for schema in (2, 3, 5):
            for influence in invalid:
                with self.subTest(schema=schema, influence=influence):
                    with self.assertRaises(NativeReceiptError):
                        self._load_case(schema_version=schema, authored_position_influences=[influence])

    def test_guidless_instance_validates_supplied_root_designations(self):
        field = "authored_position_influences"
        loaded = self._load_case(node_guid="", omit_instance_fields=[field])
        self.assertNotIn(field, loaded["generated_instances"][0])
        for influences in ([], [_influence(7, native_root=False)]):
            with self.subTest(influences=influences):
                loaded = self._load_case(node_guid="", authored_position_influences=influences)
                self.assertEqual(loaded["generated_instances"][0][field], influences)
        with self.assertRaises(NativeReceiptError):
            self._load_case(node_guid="", authored_position_influences=[_influence(7, native_root=True)])

    def test_native_root_validation_preserves_the_supported_schema_set(self):
        with self.assertRaisesRegex(NativeReceiptError, "contract is unsupported"):
            self._load_case(schema_version=4)

    def test_read_native_root_and_named_child_weights_in_assembly(self):
        skeleton = {"bones": [
            {"index": 0, "name": "Root", "parent_index": -1},
            {"index": 1, "name": "CapturedChild", "parent_index": 0},
        ]}
        mesh = SimpleNamespace(data=SimpleNamespace(vertices=range(8), attributes={}))
        cases = [
            (0, _influence(7, native_root=False), "CapturedChild"),
            (7, _influence(0, "", native_root=True), "Root"),
            (7, _influence(0, "Root", native_root=True), "Root"),
        ]
        for source_id, influence, expected_bone in cases:
            with self.subTest(source_id=source_id, influence=influence):
                receipt = self._load_case(
                    source_bone_id=source_id, authored_position_influences=[influence],
                )
                weights, _ = _exact_native_attachment_influences(
                    mesh, {"vertices": [2]}, 2, receipt, skeleton, "test attachment",
                )
                self.assertEqual(weights, [{"bone": expected_bone, "weight": 1.0}])

    def test_attachment_weights_survive_renaming_and_native_id_renumbering(self):
        rng = random.Random(20261202)
        variants = [
            ("SK_Elm", "Root", "Branch", 7),
            ("SK_Weeping_Willow", "Armature", "Root", 1),
            ("SK_자작나무", "골격.001", "가지_끝", 901),
        ]
        for child_id in rng.sample(range(1000, 1000000), 8):
            stem, root, child = [f"n{rng.getrandbits(64):016x}" for _ in range(3)]
            variants.append((stem, root, child, child_id))

        mesh = SimpleNamespace(data=SimpleNamespace(vertices=range(8), attributes={}))
        for stem, root, child, child_id in variants:
            with self.subTest(stem=stem, root=root, child=child, child_id=child_id):
                skeleton = make_skeleton_snapshot([
                    {"index": 0, "name": root, "parent_index": -1},
                    {"index": 1, "name": child, "parent_index": 0, "parent_name": root},
                ])
                influences = [
                    _influence(0, "", native_root=True, weight=0.375),
                    _influence(child_id, child, native_root=False, weight=0.625),
                ]
                options = dict(
                    stem=stem, child_bone_id=child_id, authored_position_influences=influences,
                )
                receipt = self._load_case(**options)
                actual, source = _exact_native_attachment_influences(
                    mesh, {"vertices": [2]}, 2, receipt, skeleton, "fixture attachment",
                )
                self.assertEqual(source["native_id_zero_weight"], 0.375)
                index = {row["name"]: row["index"] for row in skeleton["bones"]}
                self.assertEqual(
                    [(index[row["bone"]], row["weight"]) for row in actual],
                    [(0, 0.375), (1, 0.625)],
                )

                for row in influences:
                    row["native_root"] = not row["native_root"]
                    with self.assertRaisesRegex(NativeReceiptError, "native_root"):
                        self._load_case(**options)
                    row["native_root"] = not row["native_root"]

                for row, conflicting_name in zip(influences, (child, root)):
                    original_name = row["exported_cluster_name"]
                    row["exported_cluster_name"] = conflicting_name
                    receipt = self._load_case(
                        stem=stem, child_bone_id=child_id,
                        authored_position_influences=[{**row, "weight": 1.0}],
                    )
                    with self.assertRaisesRegex(ClusterAssemblyBuildError, "index-zero root"):
                        _exact_native_attachment_influences(
                            mesh, {"vertices": [2]}, 2, receipt, skeleton, "fixture attachment",
                        )
                    row["exported_cluster_name"] = original_name

                influences[1]["exported_cluster_name"] = child + ".001"
                receipt = self._load_case(**options)
                with self.assertRaisesRegex(ClusterAssemblyBuildError, "absent from the exact FBX skeleton"):
                    _exact_native_attachment_influences(
                        mesh, {"vertices": [2]}, 2, receipt, skeleton, "fixture attachment",
                    )

    def test_native_bone_table_and_owner_ids_are_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            spm, path = self._write(Path(tmp))
            original = path.read_text(encoding="utf-8")
            for table, field, invalid_values in (
                ("bones", "id", (7.5, 7.0, "7", False, -1)),
                ("bones", "parent_id", (0.25, "0", False, -1, 43)),
                ("generated_instances", "source_bone_id", (7.5, "7", False, -1, 43)),
            ):
                for value in invalid_values:
                    with self.subTest(table=table, field=field, value=value):
                        payload = json.loads(original)
                        payload[table][0][field] = value
                        path.write_text(json.dumps(payload), encoding="utf-8")
                        with self.assertRaises(NativeReceiptError):
                            load_native_export_receipt(path, source_spm=spm)

    def test_native_id_and_start_cluster_binding_is_one_to_one_across_owners(self):
        with tempfile.TemporaryDirectory() as tmp:
            for second_id, second_name in ((7, "Other"), (19, "CapturedNode")):
                with self.subTest(second_id=second_id, second_name=second_name):
                    spm, path = self._write(Path(tmp))
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    payload["bones"].append({**payload["bones"][0], "id": 19})
                    second = {
                        **payload["generated_instances"][0],
                        "node_guid": base64.b64encode(bytes(range(16, 32))).decode(),
                        "vertex_ranges": [[6, 7]],
                        "authored_position_influences": [_influence(second_id, second_name, native_root=False)],
                    }
                    payload["generated_instances"].append(second)
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaisesRegex(NativeReceiptError, "FBX start cluster"):
                        load_native_export_receipt(path, source_spm=spm)

    def test_materialized_native_mappings_are_bound_to_read_receipt_and_skeleton(self):
        expected = [
            {"bone_id": 0, "native_root": True, "exported_cluster_name": ""},
            {"bone_id": 7, "native_root": False, "exported_cluster_name": "Node"},
        ]
        skeleton = [
            {"index": 0, "name": "Rig", "parent_index": -1},
            {"index": 1, "name": "Node", "parent_index": 0},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            spm, path = self._write(Path(tmp), authored_position_influences=[
                _influence(7, "Node", native_root=False, weight=0.75),
                _influence(0, "", native_root=True, weight=0.25),
            ])
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            mappings = []
            load_native_export_receipt(
                path, source_spm=spm, skeleton_bones=skeleton,
                expected_sha256=digest, root_mappings_out=mappings,
            )
            self.assertEqual(mappings, expected)
            path.write_bytes(path.read_bytes() + b"\n")
            with self.assertRaises(NativeReceiptFingerprintMismatch):
                load_native_export_receipt(path, expected_sha256=digest)
        with self.assertRaisesRegex(NativeReceiptError, "conflicts with FBX cluster"):
            validate_native_root_mappings(mappings, [{**skeleton[0], "name": "Node"}])

    def test_cached_v20_and_fresh_build_validate_the_same_native_skeleton(self):
        mesh = SimpleNamespace(type="MESH")
        matrix = [[int(i == j) for j in range(4)] for i in range(4)]
        root = SimpleNamespace(name="IndexZero", parent=None, matrix_local=matrix)
        child = SimpleNamespace(name="CapturedNode", parent=root, matrix_local=matrix)
        armature = SimpleNamespace(type="ARMATURE", data=SimpleNamespace(bones=[root, child]))
        snapshot = builder.snapshot_blender_armature(armature)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(sys.modules, {"bpy": SimpleNamespace()}):
            folder = Path(tmp)
            artifact = folder / "cached.fbx"
            artifact.write_bytes(b"cache test FBX")
            record = builder.file_fingerprint(artifact)
            for name in (child.name, root.name):
                spm, receipt_path = self._write(
                    folder, authored_position_influences=[_influence(7, name, native_root=False)],
                )
                handoff = {"spm": builder.file_fingerprint(spm)}
                signature = builder._assembly_build_input_signature(
                    handoff, record, record, builder.file_fingerprint(receipt_path),
                )
                self.assertEqual(signature["schema_version"], 20)
                manifest = {
                    "kind": builder.MANIFEST_KIND, "status": "ready", "content_decision": "build",
                    "build_cache": signature, "base": {"fbx": record}, "assembly_source_blend": record,
                    "final_skeleton": snapshot, "wind_contract": {"wind_json": record},
                    "attachment_bone_contract": {
                        "policy": "native_modeler_runtime_receipt_v5_exact_pose_skeleton_index_zero",
                        "receipt": builder.file_fingerprint(receipt_path),
                    },
                    "parts": [{"fbx": record, "bindings": [{
                        "bone_influences": [{"bone": name, "weight": 1.0}],
                        "bone_influence_source": {
                            "native_root_resolution": "not_required", "native_root_bone": "",
                            "geometry_ordinal": 0, "native_vertex_indices": [2], "source_bone_id": 7,
                            "node_guid": base64.b64encode(bytes(range(16))).decode("ascii"),
                        },
                    }]}],
                }
                (folder / "tree_cluster_assembly_bindings.json").write_text(json.dumps(manifest), encoding="utf-8")
                arguments = (handoff, armature, mesh, folder, artifact, artifact)
                with mock.patch.object(builder, "content_build_decision", return_value="build"):
                    if name == child.name:
                        actual = builder.build_blender_assembly_inputs(*arguments, target_native_receipt_path=receipt_path)
                        self.assertTrue(actual["cache_reused"])
                    else:
                        for force in (False, True):
                            with self.assertRaisesRegex(ClusterAssemblyBuildError, "conflicts with FBX cluster"):
                                builder.build_blender_assembly_inputs(
                                    *arguments, target_native_receipt_path=receipt_path, force_rebuild=force,
                                )

    def test_rejects_missing_nonzero_bone_parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["bones"][0]["parent_id"] = 99
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(NativeReceiptError, "parent ID is missing"):
                load_native_export_receipt(receipt_path, source_spm=spm)

    def test_rejects_bone_parent_cycle(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["bones"] = [
                {
                    "id": 7,
                    "parent_id": 8,
                    "start_native": [1.0, 2.0, 3.0],
                    "end_native": [4.0, 5.0, 6.0],
                },
                {
                    "id": 8,
                    "parent_id": 7,
                    "start_native": [4.0, 5.0, 6.0],
                    "end_native": [7.0, 8.0, 9.0],
                },
            ]
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(NativeReceiptError, "contains a cycle"):
                load_native_export_receipt(receipt_path, source_spm=spm)

    def test_native_position_preserves_xyz_and_only_converts_units(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )

        actual = native_position_to_blender_world(
            receipt,
            (12.700318336486816, 10.592374801635742, 31.500131607055664),
        )
        expected = (
            3.8710570289611816,
            3.228555839538574,
            9.601240113830566,
        )
        for observed, wanted in zip(actual, expected):
            self.assertAlmostEqual(observed, wanted, places=12)

    def test_native_tangent_preserves_matching_xyz_without_unit_scale(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )

        self.assertEqual(
            native_tangent_to_blender_world(receipt, (0.0, 0.6, 0.8)),
            (0.0, 0.6, 0.8),
        )

    def test_current_receipt_rejects_missing_runtime_tangent(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["generated_instances"][0].pop(
                "authored_tangent_native_unit"
            )
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")

            with self.assertRaisesRegex(NativeReceiptError, "tangent"):
                load_native_export_receipt(receipt_path, source_spm=spm)

    def test_previous_v3_receipt_remains_readable_without_runtime_tangent(self):
        receipt = self._load_case(schema_version=3)

        self.assertNotIn(
            "authored_tangent_native_unit",
            receipt["generated_instances"][0],
        )

    def test_legacy_receipt_uses_raw_native_xyz_not_declared_axis_swap(self):
        receipt = self._load_case(schema_version=2)

        self.assertEqual(
            native_position_to_blender_world(receipt, (1.0, 2.0, 3.0)),
            (0.3048, 0.6096, 0.9144000000000001),
        )
        self.assertTrue(
            receipt["coordinate_contract_interpretation"]
            ["legacy_declared_axis_map_corrected"]
        )

    def test_rejects_unrecognized_coordinate_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["coordinate_contract"][
                "blender_xyz_from_native_xyz"
            ] = ["x", "y", "z"]
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(
                NativeReceiptError,
                "coordinate contract is unsupported",
            ):
                load_native_export_receipt(receipt_path, source_spm=spm)

    def test_loads_explicit_boneless_export_with_zero_geometries(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            payload = json.loads(receipt_path.read_text(encoding="utf-8"))
            payload["id_zero_cluster_write"] = (
                "not_applicable_boneless_export"
            )
            payload["geometry_count"] = 0
            payload["geometries"] = []
            payload["bones"] = []
            payload["generated_instances"] = []
            receipt_path.write_text(json.dumps(payload), encoding="utf-8")

            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )

        self.assertEqual(receipt["geometry_count"], 0)
        self.assertEqual(
            receipt["id_zero_cluster_write"],
            "not_applicable_boneless_export",
        )

    def test_clipped_subset_requires_one_exact_intersecting_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )

        instance = exact_generated_instance(receipt, 0, [0, 2, 7])
        self.assertEqual(instance["matched_native_vertex_indices"], [2])
        self.assertEqual(instance["unowned_native_vertex_count"], 2)
        self.assertEqual(
            instance["owner_selection_policy"],
            "sole_exact_native_runtime_owner_range_intersection_v3",
        )

    def test_same_runtime_node_guid_coalesces_split_serializer_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )
        first = receipt["generated_instances"][0]
        first["vertex_ranges"] = [(2, 3)]
        first["native_instance_id"] = 2305
        receipt["generated_instances"].append({
            **first,
            "native_instance_id": 3585,
            "record_type": -371195900,
            "vertex_ranges": [(4, 5)],
        })

        instance = exact_generated_instance(receipt, 0, [2, 3, 4, 5])

        self.assertEqual(instance["matched_native_vertex_indices"], [2, 3, 4, 5])
        self.assertEqual(instance["native_instance_ids"], [2305, 3585])
        self.assertEqual(instance["native_serializer_record_indices"], [0, 1])
        self.assertEqual(instance["native_serializer_record_count"], 2)

    @staticmethod
    def _overlapping_exact_receipt():
        def row(owner, ranges, native_instance_id):
            return {
                "geometry_ordinal": 0,
                "native_instance_id": native_instance_id,
                "node_guid": owner,
                "parent_guid": f"{owner}-parent",
                "generator_guid": f"{owner}-generator",
                "source_rtti": "leaf",
                "source_bone_id": native_instance_id,
                "authored_position_native": [1.0, 2.0, 3.0],
                "authored_tangent_native_unit": [0.0, 1.0, 0.0],
                "vertex_ranges": ranges,
                "authored_position_influences": [{
                    "bone_id": 7,
                    "mapping_node": "start",
                    "exported_cluster_name": "CapturedNode",
                    "native_root": False,
                    "weight": 1.0,
                }],
            }

        return {
            "geometries": [{"ordinal": 0, "vertex_count": 40}],
            "generated_instances": [
                row("owner-a", [(0, 5), (15, 18)], 100),
                row("owner-a", [(4, 9), (30, 31)], 101),
                row("owner-b", [(8, 14)], 200),
                row("owner-b", [(18, 22)], 201),
                row("owner-c", [(25, 27)], 300),
            ],
        }

    def test_overlapping_rows_use_csr_without_losing_record_order(self):
        receipt = self._overlapping_exact_receipt()
        index = build_exact_native_receipt_index(receipt)

        self.assertEqual(index.storage_modes, {0: "csr_multiple_rows"})
        instance = exact_generated_instance(
            receipt,
            0,
            [4, 5],
            receipt_index=index,
        )

        self.assertEqual(instance["matched_native_vertex_indices"], [4, 5])
        self.assertEqual(instance["native_serializer_record_indices"], [0, 1])
        self.assertEqual(instance["native_instance_ids"], [100, 101])
        with self.assertRaisesRegex(NativeReceiptError, "sole intersecting"):
            exact_generated_instance(
                receipt,
                0,
                [8],
                receipt_index=index,
            )

    def test_same_owner_stable_metadata_conflict_remains_fail_closed(self):
        receipt = self._overlapping_exact_receipt()
        receipt["generated_instances"][1][
            "authored_tangent_native_unit"
        ] = [1.0, 0.0, 0.0]
        index = build_exact_native_receipt_index(receipt)
        expected = _exact_outcome(
            lambda: _linear_exact_generated_instance(receipt, 0, [4])
        )

        self.assertEqual(
            _exact_outcome(
                lambda: exact_generated_instance(
                    receipt,
                    0,
                    [4],
                    receipt_index=index,
                )
            ),
            expected,
        )
        self.assertEqual(
            expected,
            (
                "error",
                "one native runtime owner has inconsistent attachment "
                "metadata: field=authored_tangent_native_unit",
            ),
        )

    def test_disjoint_ranges_use_one_packed_row_id_per_native_vertex(self):
        receipt = self._overlapping_exact_receipt()
        receipt["generated_instances"] = [
            receipt["generated_instances"][0],
            receipt["generated_instances"][4],
        ]
        receipt["generated_instances"][0]["vertex_ranges"] = [(0, 18)]
        receipt["generated_instances"][1]["vertex_ranges"] = [(25, 27)]
        index = build_exact_native_receipt_index(receipt)

        self.assertEqual(index.storage_modes, {0: "dense_single_row"})
        self.assertEqual(index.persistent_storage_bytes, 40 * 4)
        self.assertEqual(index.records_at(0, 0), (0,))
        self.assertEqual(index.records_at(0, 23), ())
        self.assertEqual(index.records_at(0, 26), (1,))

    def test_index_and_memory_bounded_interval_match_frozen_linear_oracle(self):
        receipt = self._overlapping_exact_receipt()
        csr_index = build_exact_native_receipt_index(receipt)
        interval_index = build_exact_native_receipt_index(
            receipt,
            storage_budget_bytes=0,
        )
        self.assertEqual(csr_index.storage_modes, {0: "csr_multiple_rows"})
        self.assertEqual(interval_index.storage_modes, {0: "interval"})
        randomizer = random.Random(739)
        queries = [
            [randomizer.randrange(-3, 44) for _value in range(
                randomizer.randrange(0, 8)
            )]
            for _query in range(500)
        ]
        queries.extend((
            [4, 5],
            [8],
            [18],
            [23, 24],
            [27, 25, 27],
            [],
        ))

        for vertices in queries:
            expected = _exact_outcome(
                lambda vertices=vertices: _linear_exact_generated_instance(
                    receipt,
                    0,
                    vertices,
                )
            )
            self.assertEqual(
                _exact_outcome(
                    lambda vertices=vertices: exact_generated_instance(
                        receipt,
                        0,
                        vertices,
                        receipt_index=csr_index,
                    )
                ),
                expected,
            )
            self.assertEqual(
                _exact_outcome(
                    lambda vertices=vertices: exact_generated_instance(
                        receipt,
                        0,
                        vertices,
                        receipt_index=interval_index,
                    )
                ),
                expected,
            )

    def test_zero_guid_and_reused_instance_id_do_not_merge_distinct_nodes(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )
        first = receipt["generated_instances"][0]
        first.update({
            "node_guid": "AAAAAAAAAAAAAAAAAAAAAA==",
            "native_instance_id": 311040,
            "parent_guid": "parent-a",
            "generator_guid": "generator-a",
            "source_rtti": "branch",
            "vertex_ranges": [(2, 2)],
        })
        receipt["generated_instances"].append({
            **first,
            "parent_guid": "parent-b",
            "generator_guid": "generator-b",
            "authored_position_native": (9.0, 8.0, 7.0),
            "vertex_ranges": [(7, 7)],
        })

        with self.assertRaisesRegex(NativeReceiptError, "sole intersecting"):
            exact_generated_instance(receipt, 0, [2, 7])

    def test_runtime_source_object_id_separates_identical_fallback_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )
        first = receipt["generated_instances"][0]
        first.update({
            "node_guid": "AAAAAAAAAAAAAAAAAAAAAA==",
            "native_instance_id": 311040,
            "native_source_object_id": 1001,
            "vertex_ranges": [(2, 2)],
        })
        receipt["generated_instances"].append({
            **first,
            "native_source_object_id": 1002,
            "vertex_ranges": [(7, 7)],
        })

        with self.assertRaisesRegex(NativeReceiptError, "sole intersecting"):
            exact_generated_instance(receipt, 0, [2, 7])

    def test_owner_never_collapses_ambiguous_attachment_influences(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )
        first = receipt["generated_instances"][0]
        first["vertex_ranges"] = [(2, 2)]
        receipt["generated_instances"].append({
            **first,
            "source_bone_id": 8,
            "vertex_ranges": [(2, 2)],
            "authored_position_influences": [{
                "bone_id": 8,
                "mapping_node": "start",
                "exported_cluster_name": "DifferentBone",
                "native_root": False,
                "weight": 1.0,
            }],
        })

        with self.assertRaisesRegex(
            NativeReceiptError,
            "ambiguous authored attachment influences",
        ):
            exact_generated_instance(receipt, 0, [2])

    def test_clipped_subset_never_ranks_multiple_intersecting_owners(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            receipt = load_native_export_receipt(
                receipt_path,
                source_spm=spm,
            )
        receipt["generated_instances"].append({
            **receipt["generated_instances"][0],
            "node_guid": "second-node",
            "vertex_ranges": [(7, 7)],
        })

        with self.assertRaisesRegex(
            NativeReceiptError,
            "sole intersecting",
        ):
            exact_generated_instance(receipt, 0, [2, 7])

    def test_rejects_stale_source_without_reparsing_spm(self):
        with tempfile.TemporaryDirectory() as temporary:
            spm, receipt_path = self._write(Path(temporary))
            spm.write_bytes(b"changed runtime source")
            with self.assertRaisesRegex(NativeReceiptError, "stale"):
                load_native_export_receipt(receipt_path, source_spm=spm)


if __name__ == "__main__":
    unittest.main()

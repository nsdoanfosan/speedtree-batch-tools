import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "sk_batch", ROOT / "pcg_st9_texture_batch"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import cluster_fleet_push
import exact_push
import pcg_texture_common
import refresh_pcg_targets
import sk_common
import unreal_engine_paths as paths
import unreal_texture_sync


class UnrealEnginePathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "different-name.uproject"
        self.project.write_text('{"EngineAssociation": "5.9"}', encoding="utf-8-sig")
        self.install = self.root / "Epic Games" / "UE_5.9"
        self.command = self.install / "Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        self.command.parent.mkdir(parents=True)
        self.command.touch()
        for patch in (
            mock.patch.dict(os.environ, {"ProgramFiles": str(self.root)}),
            mock.patch.object(paths, "_registered_roots", return_value=[]),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def test_project_directory_and_file_use_exact_association(self):
        self.assertEqual(paths.resolve_editor_cmd(self.root), self.command)
        self.assertEqual(paths.resolve_editor_cmd(self.project), self.command)
        self.project.write_text('{"EngineAssociation":"5.7"}', encoding="utf-8")
        with self.assertRaisesRegex(FileNotFoundError, "5.7"):
            paths.resolve_editor_cmd(self.project)
        (self.root / "another.uproject").touch()
        with self.assertRaisesRegex(ValueError, "single .uproject"):
            paths.project_file(self.root)

    def test_registered_build_and_explicit_command_win(self):
        self.project.write_text('{"EngineAssociation":"{source-build}"}', encoding="utf-8")
        with mock.patch.object(paths, "_registered_roots", return_value=[self.install]) as registry:
            self.assertEqual(paths.resolve_editor_cmd(self.project), self.command)
            registry.assert_called_once_with("{source-build}")
        override = self.root / "custom.exe"
        self.assertEqual(paths.resolve_editor_cmd(self.project, override), override)

    def test_both_config_loaders_retire_only_the_missing_legacy_default(self):
        legacy = "C:/Program Files/Epic Games/UE_5.8/Engine/Binaries/Win64/UnrealEditor-Cmd.exe"
        cfg = self.root / "user.json"
        for tool in (sk_common, pcg_texture_common):
            with mock.patch.object(tool, "CONFIG_PATH", cfg):
                for value, exists, expected in (
                    (legacy, False, ""),
                    (legacy, True, legacy),
                    ("D:/custom/UnrealEditor-Cmd.exe", False, "D:/custom/UnrealEditor-Cmd.exe"),
                ):
                    raw = json.dumps({"unreal_editor_cmd": value})
                    cfg.write_text(raw, encoding="utf-8")
                    with mock.patch.object(Path, "is_file", return_value=exists):
                        self.assertEqual(tool.load_config()["unreal_editor_cmd"], expected)
                    self.assertEqual(cfg.read_text(encoding="utf-8"), raw)

    def test_remote_module_comes_from_selected_engine_despite_cached_module(self):
        remote = self.install / "Engine/Plugins/Experimental/PythonScriptPlugin/Content/Python/remote_execution.py"
        remote.parent.mkdir(parents=True)
        remote.write_text("MODE_EXEC_FILE = 'selected'", encoding="utf-8")
        stale = object()
        with mock.patch.dict(sys.modules, {"remote_execution": stale}):
            module = paths.load_remote_execution(self.project)
            self.assertEqual(module.MODE_EXEC_FILE, "selected")
            self.assertIs(sys.modules["remote_execution"], stale)
        with self.assertRaises(FileNotFoundError):
            paths.load_remote_execution(self.project, self.root / "other/Engine/Binaries/Win64/cmd.exe")

    def test_exact_push_and_fleet_use_the_selected_project_lazily(self):
        checkpoint = self.root / "checkpoint.json"
        checkpoint.write_text('{"complete":true}', encoding="utf-8")
        report = self.root / "report.json"
        report.write_text("{}", encoding="utf-8")
        for cli, args in ((exact_push, ["--spm", "fake.spm"]), (cluster_fleet_push, [])):
            options = cli.parse_args([*args, "--unreal-project", str(self.project)])
            with mock.patch.object(exact_push, "owned_run", return_value=mock.Mock(returncode=0)) as run:
                exact_push.run_headless_manifest(
                    self.root / "manifest.json", checkpoint, report,
                    unreal_project=options.unreal_project,
                    unreal_editor_cmd=options.unreal_editor_cmd,
                )
                self.assertEqual(run.call_args.args[0][:2], [str(self.command), str(self.project)])
            custom = cli.parse_args([*args, "--unreal-editor-cmd", "override.exe"])
            self.assertEqual(custom.unreal_editor_cmd, Path("override.exe"))

    def test_pcg_sync_and_refresh_route_to_matching_project(self):
        cfg = {"unreal_project": str(self.root), "unreal_editor_cmd": ""}
        script = self.root / "fake.py"
        with mock.patch.object(unreal_texture_sync, "owned_run", return_value=mock.Mock(returncode=0)) as run:
            unreal_texture_sync._run_commandlet(script, cfg)
            self.assertEqual(run.call_args.args[0][:2], [str(self.command), str(self.project)])
        cfg["unreal_editor_cmd"] = str(self.command)
        with mock.patch.object(refresh_pcg_targets, "load_remote_execution") as load:
            load.side_effect = RuntimeError("stop before networking")
            with self.assertRaisesRegex(RuntimeError, "stop before networking"):
                refresh_pcg_targets.run_remote(script, cfg)
            load.assert_called_once_with(str(self.root), str(self.command))

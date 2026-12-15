import json
import os
import runpy
import sys
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_common


class InstalledRoutingTests(unittest.TestCase):
    def test_installed_export_and_rpc_dependency_share_the_same_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            addon = root / "5.2/scripts/addons/send2ue"
            (addon / "dependencies").mkdir(parents=True)
            (addon / "dependencies/unreal.py").write_text("# native import provider", encoding="utf-8")
            self.assertEqual(sk_common.installed_send2ue_dir(scripts_root=root), addon.resolve())
            self.assertEqual(sk_common.installed_send2ue_dir(version="5.1", scripts_root=root),
                             root / "5.1/scripts/addons/send2ue")

    def test_missing_package_reports_target_version_without_falling_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / "5.1/scripts/addons/send2ue/dependencies/unreal.py"
            old.parent.mkdir(parents=True)
            old.touch()
            addon = sk_common.installed_send2ue_dir(scripts_root=root)
            self.assertEqual(addon, root / "5.2/scripts/addons/send2ue")
            with self.assertRaises(FileNotFoundError) as error:
                sk_common.require_send2ue_dependency(addon)
            self.assertIn(str(addon / "dependencies/unreal.py"), str(error.exception))
            self.assertIn("Blender 5.2", str(error.exception))

    def test_import_does_not_require_install_or_select_an_old_checkout(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"APPDATA": temporary, "ProgramFiles": temporary,
                         "SPEEDTREE_SEND2UE_ADDON_DIR": ""}
        ), patch.object(Path, "home", return_value=Path(temporary)):
            old = Path(temporary) / "Documents/GitHub/BlenderTools/src/addons/send2ue/dependencies/unreal.py"
            old.parent.mkdir(parents=True)
            old.touch()
            module = runpy.run_path(sk_common.__file__)
            expected = Path(temporary) / "Blender Foundation/Blender/5.2/scripts/addons/send2ue"
            self.assertEqual(module["DEFAULT_SEND2UE_DIR"], expected)

    def test_user_package_precedes_bundled_package_and_respects_environment(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(
            os.environ, {"APPDATA": temporary, "ProgramFiles": temporary}
        ):
            root = Path(temporary) / "Blender Foundation"
            user = root / "Blender/5.2/scripts/addons/send2ue"
            bundled = root / "Blender 5.2/5.2/scripts/addons/send2ue"
            for addon in (bundled, user):
                (addon / "dependencies").mkdir(parents=True)
                (addon / "dependencies/unreal.py").touch()
                self.assertEqual(sk_common.installed_send2ue_dir(), addon.resolve())
            custom = root / "override/send2ue"
            with patch.dict(os.environ, {"SPEEDTREE_SEND2UE_ADDON_DIR": str(custom)}):
                self.assertEqual(sk_common._default_send2ue_dir(), custom)

    def test_old_default_migrates_but_explicit_custom_package_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.json"
            config.write_text('{"send2ue_dir":"C:/Custom/send2ue"}', encoding="utf-8")
            with patch.object(sk_common, "CONFIG_PATH", config):
                self.assertEqual(sk_common.load_config()["send2ue_dir"], "C:/Custom/send2ue")
                old_path = Path.home() / "Documents/GitHub/BlenderTools/src/addons/send2ue"
                config.write_text(json.dumps({"send2ue_dir": str(old_path)}), encoding="utf-8")
                self.assertEqual(sk_common.load_config()["send2ue_dir"], str(sk_common.DEFAULT_SEND2UE_DIR))


if __name__ == "__main__":
    unittest.main()

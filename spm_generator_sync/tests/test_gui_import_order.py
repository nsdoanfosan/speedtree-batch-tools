"""Exercise the standalone and integrated GUI import sequences in fresh processes."""

import subprocess
import sys
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]


class GeneratorSyncGuiImportTests(unittest.TestCase):
    def test_sync_keeps_lazy_sk_package_consumers_importable(self):
        standalone = (
            "runpy.run_path('spm_generator_sync/spm_generator_sync_gui.pyw')"
        )
        integrated = (
            "host = runpy.run_path('speedtree_batch_tools_gui.pyw')\n"
            "load = host['load_tool_module']\n"
        )
        for entry, setup in (
            ("standalone", standalone),
            ("integrated SK first", integrated + "load(host['TOOLS'][0])\nload(host['TOOLS'][1])"),
            ("integrated Sync first", integrated + "load(host['TOOLS'][1])\nload(host['TOOLS'][0])"),
        ):
            with self.subTest(entry=entry):
                script = (
                    "import runpy\n" + setup + "\n"
                    "from spm_generator_sync.exact_target_repair import connected_settings\n"
                    "from sk_batch.spm_document import read_spm\n"
                )
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=REPO,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

"""The extraction worker as a real child process with its resource limits applied."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support.documents import make_pdf

SRC = Path(__file__).parents[2] / "src"


class WorkerProcessTests(unittest.TestCase):
    def test_extracts_in_a_limited_child_process(self) -> None:
        # Production adds -I, which needs the package on the interpreter's own path.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.bin"
            source.write_bytes(make_pdf("SYN child process"))
            subprocess.run(
                [
                    sys.executable, "-m", "police_archive.processing.worker",
                    "pdf", str(source), directory,
                ],
                check=True,
                timeout=60,
                env={"PYTHONPATH": str(SRC), "PYTHONDONTWRITEBYTECODE": "1"},
            )
            status = json.loads((Path(directory) / "status.json").read_text())
            self.assertEqual(status["outputs"], ["text.txt"])
            self.assertIn("SYN child process", (Path(directory) / "text.txt").read_text())


if __name__ == "__main__":
    unittest.main()

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class PublicSafetyScanTest(unittest.TestCase):
    def test_reports_metadata_without_echoing_sensitive_values(self) -> None:
        scanner = Path(__file__).parents[1] / "tools" / "public_safety_scan.py"

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "candidate"
            root.mkdir()
            secret = "sk-" + ("A" * 32)
            private_path = "/" + "/".join(("Users", "private-user", "notes.md"))
            (root / "sample.txt").write_text(
                f"token={secret}\nsource={private_path}\n",
                encoding="utf-8",
            )
            output = Path(temp_dir) / "findings.json"

            result = subprocess.run(
                [
                    sys.executable,
                    str(scanner),
                    "--root",
                    str(root),
                    "--output",
                    str(output),
                ],
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 1, result.stderr)
            payload = json.loads(output.read_text(encoding="utf-8"))
            rendered = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn(secret, rendered)
            self.assertNotIn(private_path, rendered)
            self.assertEqual(payload["summary"]["unresolved_findings"], 2)
            self.assertEqual(
                {item["category"] for item in payload["findings"]},
                {"absolute_path", "secret"},
            )


if __name__ == "__main__":
    unittest.main()

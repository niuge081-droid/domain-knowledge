from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


class PublicPackageTest(unittest.TestCase):
    def test_wheel_exposes_domain_knowledge_metadata_cli_and_license(self) -> None:
        project_root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            source_dir = temp_root / "source"
            wheel_dir = temp_root / "wheels"
            shutil.copytree(
                project_root,
                source_dir,
                ignore=shutil.ignore_patterns(
                    ".git",
                    ".venv",
                    "*.egg-info",
                    "__pycache__",
                    "build",
                    "dist",
                ),
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "pip",
                    "wheel",
                    "--no-deps",
                    "--verbose",
                    "--wheel-dir",
                    str(wheel_dir),
                    ".",
                ],
                cwd=source_dir,
                capture_output=True,
                text=True,
                check=False,
            )

            build_output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, build_output)
            self.assertNotIn("Package 'app.migrations' is absent", build_output)
            wheels = list(wheel_dir.glob("*.whl"))
            self.assertEqual(len(wheels), 1)
            self.assertTrue(wheels[0].name.startswith("domain_knowledge-0.1.0-"))

            with zipfile.ZipFile(wheels[0]) as archive:
                names = archive.namelist()
                metadata_name = next(name for name in names if name.endswith(".dist-info/METADATA"))
                entry_points_name = next(
                    name for name in names if name.endswith(".dist-info/entry_points.txt")
                )
                license_name = next(
                    name for name in names if name.endswith(".dist-info/licenses/LICENSE")
                )
                self.assertIn("app/demo/rag-demo.json", names)
                self.assertIn(
                    "app/migrations/013_personal_generation_diagnostics.sql",
                    names,
                )
                metadata = archive.read(metadata_name).decode("utf-8")
                entry_points = archive.read(entry_points_name).decode("utf-8")
                license_text = archive.read(license_name).decode("utf-8")

            self.assertIn("Name: domain-knowledge\n", metadata)
            self.assertIn("Version: 0.1.0\n", metadata)
            self.assertIn("License-Expression: Apache-2.0\n", metadata)
            self.assertIn("License-File: LICENSE\n", metadata)
            self.assertIn("domain-knowledge = app.public_cli:main", entry_points)
            self.assertNotIn("douyin-knowledge =", entry_points)
            self.assertIn("Apache License", license_text[:100])


if __name__ == "__main__":
    unittest.main()

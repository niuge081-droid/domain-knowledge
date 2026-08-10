import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class PublicCliTest(unittest.TestCase):
    def run_cli(
        self,
        root: Path,
        *arguments: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        home = root / "home"
        home.mkdir(exist_ok=True)
        environment = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(Path(__file__).parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_CONFIG_HOME": str(root / "xdg-config"),
            "XDG_DATA_HOME": str(root / "xdg-data"),
        }
        if extra_env:
            environment.update(extra_env)
        return subprocess.run(
            [sys.executable, "-m", "app.public_cli", *arguments],
            cwd=Path(__file__).parents[1],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_help_uses_domain_knowledge_as_the_only_public_cli_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            result = self.run_cli(Path(temp_dir), "--help")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("usage: domain-knowledge", result.stdout)
            self.assertNotIn("usage: douyin-knowledge", result.stdout)

    def test_isolated_cli_init_doctor_ingest_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "config.toml"
            data = root / "data"
            vault = root / "vault"

            initialized = self.run_cli(
                root,
                "init",
                "--config",
                str(config),
                "--data-dir",
                str(data),
                "--vault",
                str(vault),
            )
            doctor = self.run_cli(root, "doctor", "--config", str(config))
            ingested = self.run_cli(root, "ingest", "demo", "--config", str(config))
            status = self.run_cli(root, "status", "--config", str(config))

            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            self.assertEqual(doctor.returncode, 0, doctor.stderr)
            self.assertEqual(ingested.returncode, 0, ingested.stderr)
            self.assertEqual(status.returncode, 0, status.stderr)
            self.assertIn("PASS configuration", initialized.stdout)
            self.assertIn("PASS Python", doctor.stdout)
            self.assertIn("PASS provider", doctor.stdout)
            self.assertIn("PASS ingest", ingested.stdout)
            self.assertIn("wikilinks: 6/6", ingested.stdout)
            self.assertIn("completed", status.stdout)
            self.assertIn("review=demo_or_user_review_required", status.stdout)
            combined = initialized.stdout + doctor.stdout + ingested.stdout + status.stdout
            macos_home_prefix = "/" + "Users" + "/"
            self.assertNotIn(macos_home_prefix, combined)

    def test_doctor_reports_credential_presence_without_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = root / "config.toml"
            data = root / "data"
            vault = root / "vault"
            initialized = self.run_cli(
                root,
                "init",
                "--config",
                str(config),
                "--data-dir",
                str(data),
                "--vault",
                str(vault),
            )
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            config.write_text(
                config.read_text(encoding="utf-8")
                .replace('name = "fixture"', 'name = "openai"')
                .replace('model = "synthetic-v1"', 'model = "example-model"')
                .replace('credential_env = ""', 'credential_env = "PUBLIC_TEST_API_KEY"'),
                encoding="utf-8",
            )
            secret = "sk-" + ("Z" * 32)

            doctor = self.run_cli(
                root,
                "doctor",
                "--config",
                str(config),
                extra_env={"PUBLIC_TEST_API_KEY": secret},
            )

            self.assertEqual(doctor.returncode, 0, doctor.stderr)
            self.assertIn("PUBLIC_TEST_API_KEY: configured", doctor.stdout)
            self.assertNotIn(secret, doctor.stdout)
            self.assertNotIn(secret, doctor.stderr)

    def test_public_cli_import_does_not_load_legacy_runtime_modules(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            home = root / "home"
            home.mkdir()
            environment = {
                "HOME": str(home),
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(Path(__file__).parents[1]),
                "PYTHONDONTWRITEBYTECODE": "1",
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "XDG_DATA_HOME": str(root / "xdg-data"),
            }
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys; import app.public_cli; "
                        "blocked = sorted(set(sys.modules) & "
                        "{'app.cli','app.analyzer','app.db','app.pipeline'}); "
                        "print(','.join(blocked)); raise SystemExit(bool(blocked))"
                    ),
                ],
                cwd=Path(__file__).parents[1],
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

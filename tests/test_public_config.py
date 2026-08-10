import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.public_config import (
    PublicConfigError,
    default_config_path,
    default_data_dir,
    initialize_public_config,
    load_public_config,
)


class PublicConfigTest(unittest.TestCase):
    def test_defaults_use_domain_knowledge_and_ignore_legacy_public_environment(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            environment = {
                "HOME": str(root / "home"),
                "XDG_CONFIG_HOME": str(root / "xdg-config"),
                "XDG_DATA_HOME": str(root / "xdg-data"),
                "DOUYIN_KNOWLEDGE_CONFIG": str(root / "legacy-config.toml"),
                "DOUYIN_KNOWLEDGE_DATA_DIR": str(root / "legacy-data"),
            }

            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(
                    default_config_path(),
                    (root / "xdg-config" / "domain-knowledge" / "config.toml").resolve(),
                )
                self.assertEqual(
                    default_data_dir(),
                    (root / "xdg-data" / "domain-knowledge").resolve(),
                )

    def test_domain_knowledge_environment_overrides_public_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            environment = {
                "HOME": str(root / "home"),
                "DOMAIN_KNOWLEDGE_CONFIG": str(root / "chosen-config.toml"),
                "DOMAIN_KNOWLEDGE_DATA_DIR": str(root / "chosen-data"),
            }

            with patch.dict(os.environ, environment, clear=True):
                self.assertEqual(
                    default_config_path(),
                    (root / "chosen-config.toml").resolve(),
                )
                self.assertEqual(
                    default_data_dir(),
                    (root / "chosen-data").resolve(),
                )

    def test_init_uses_domain_knowledge_vault_environment_and_ignores_legacy_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            environment = {
                "HOME": str(root / "home"),
                "DOMAIN_KNOWLEDGE_VAULT_DIR": str(root / "chosen-vault"),
                "DOUYIN_KNOWLEDGE_VAULT_DIR": str(root / "legacy-vault"),
            }

            with patch.dict(os.environ, environment, clear=True):
                config = initialize_public_config(
                    config_path=root / "config.toml",
                    data_dir=root / "data",
                )

            self.assertEqual(config.vault_dir, (root / "chosen-vault").resolve())
            self.assertTrue((root / "chosen-vault" / "10-Sources").is_dir())
            self.assertFalse((root / "legacy-vault").exists())

    def test_init_creates_config_data_and_obsidian_directories(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "config" / "config.toml"
            data_dir = root / "data"
            vault_dir = root / "vault"

            initialized = initialize_public_config(
                config_path=config_path,
                data_dir=data_dir,
                vault_dir=vault_dir,
            )
            loaded = load_public_config(config_path)

            self.assertEqual(initialized, loaded)
            self.assertEqual(loaded.provider.name, "fixture")
            self.assertEqual(loaded.provider.model, "synthetic-v1")
            self.assertEqual(loaded.data_dir, data_dir.resolve())
            self.assertEqual(loaded.vault_dir, vault_dir.resolve())
            self.assertTrue((data_dir / "jobs").is_dir())
            self.assertTrue((vault_dir / "10-Sources").is_dir())
            self.assertTrue((vault_dir / "20-Canonical-Anchors").is_dir())
            self.assertNotIn(
                "YOUR_API_KEY_HERE",
                config_path.read_text(encoding="utf-8"),
            )

    def test_init_does_not_overwrite_existing_config_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.toml"
            original = "[existing]\nvalue = true\n"
            config_path.write_text(original, encoding="utf-8")

            with self.assertRaises(PublicConfigError):
                initialize_public_config(
                    config_path=config_path,
                    data_dir=Path(temp_dir) / "data",
                    vault_dir=Path(temp_dir) / "vault",
                )

            self.assertEqual(config_path.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()

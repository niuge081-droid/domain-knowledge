from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path


CONFIG_ENV = "DOMAIN_KNOWLEDGE_CONFIG"
DATA_ENV = "DOMAIN_KNOWLEDGE_DATA_DIR"
VAULT_ENV = "DOMAIN_KNOWLEDGE_VAULT_DIR"
CONFIG_SCHEMA_VERSION = 1
PROVIDER_NAMES = {"fixture", "openai"}
ENVIRONMENT_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
VAULT_DIRECTORIES = ("10-Sources", "20-Canonical-Anchors")


class PublicConfigError(RuntimeError):
    """A public configuration is absent, unsafe, or malformed."""


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    model: str
    credential_env: str


@dataclass(frozen=True)
class PublicConfig:
    path: Path
    data_dir: Path
    vault_dir: Path
    provider: ProviderConfig


def default_config_path() -> Path:
    configured = os.environ.get(CONFIG_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    ).expanduser()
    return (root / "domain-knowledge" / "config.toml").resolve()


def default_data_dir() -> Path:
    configured = os.environ.get(DATA_ENV)
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(
        os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
    ).expanduser()
    return (root / "domain-knowledge").resolve()


def _resolve_path(value: str, *, config_path: Path, field: str) -> Path:
    expanded = os.path.expandvars(value)
    if "${" in expanded:
        raise PublicConfigError(f"{field} contains an unresolved environment variable")
    path = Path(expanded).expanduser()
    if not path.is_absolute():
        path = config_path.parent / path
    resolved = path.resolve()
    if resolved == Path("/") or resolved == Path.home().resolve():
        raise PublicConfigError(f"{field} is too broad")
    return resolved


def _exact_table(payload: dict[str, object], name: str, keys: set[str]) -> dict[str, object]:
    table = payload.get(name)
    if not isinstance(table, dict) or set(table) != keys:
        raise PublicConfigError(f"[{name}] fields are missing or unsupported")
    return table


def load_public_config(path: str | Path | None = None) -> PublicConfig:
    config_path = Path(path).expanduser().resolve() if path else default_config_path()
    try:
        payload = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PublicConfigError("configuration file does not exist; run init first") from exc
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise PublicConfigError("configuration file is unreadable or invalid TOML") from exc

    if set(payload) != {"schema_version", "paths", "provider"}:
        raise PublicConfigError("configuration contains unsupported top-level fields")
    if payload.get("schema_version") != CONFIG_SCHEMA_VERSION:
        raise PublicConfigError("configuration schema_version is unsupported")

    paths = _exact_table(payload, "paths", {"data_dir", "vault_dir"})
    provider = _exact_table(
        payload,
        "provider",
        {"name", "model", "credential_env"},
    )
    name = str(provider["name"] or "").strip().lower()
    model = str(provider["model"] or "").strip()
    credential_env = str(provider["credential_env"] or "").strip()
    if name not in PROVIDER_NAMES:
        raise PublicConfigError("provider.name must be fixture or openai")
    if not model:
        raise PublicConfigError("provider.model must not be empty")
    if credential_env and not ENVIRONMENT_NAME.fullmatch(credential_env):
        raise PublicConfigError("provider.credential_env must be an uppercase environment name")
    if name == "fixture" and credential_env:
        raise PublicConfigError("fixture provider must not declare a credential")
    if name == "openai" and not credential_env:
        raise PublicConfigError("openai provider requires credential_env")

    return PublicConfig(
        path=config_path,
        data_dir=_resolve_path(
            str(paths["data_dir"]),
            config_path=config_path,
            field="paths.data_dir",
        ),
        vault_dir=_resolve_path(
            str(paths["vault_dir"]),
            config_path=config_path,
            field="paths.vault_dir",
        ),
        provider=ProviderConfig(
            name=name,
            model=model,
            credential_env=credential_env,
        ),
    )


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _render_config(*, data_dir: Path, vault_dir: Path) -> str:
    return "\n".join(
        (
            f"schema_version = {CONFIG_SCHEMA_VERSION}",
            "",
            "[paths]",
            f"data_dir = {_toml_string(str(data_dir))}",
            f"vault_dir = {_toml_string(str(vault_dir))}",
            "",
            "[provider]",
            'name = "fixture"',
            'model = "synthetic-v1"',
            'credential_env = ""',
            "",
        )
    )


def initialize_public_config(
    *,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
    vault_dir: str | Path | None = None,
    force: bool = False,
) -> PublicConfig:
    resolved_config = (
        Path(config_path).expanduser().resolve()
        if config_path
        else default_config_path()
    )
    resolved_data = (
        Path(data_dir).expanduser().resolve()
        if data_dir
        else default_data_dir()
    )
    resolved_vault = (
        Path(vault_dir).expanduser().resolve()
        if vault_dir
        else Path(os.environ.get(VAULT_ENV, resolved_data / "vault")).expanduser().resolve()
    )
    if resolved_config.exists() and not force:
        raise PublicConfigError("configuration already exists; use --force to replace it")

    resolved_config.parent.mkdir(parents=True, exist_ok=True)
    (resolved_data / "jobs").mkdir(parents=True, exist_ok=True)
    for directory in VAULT_DIRECTORIES:
        (resolved_vault / directory).mkdir(parents=True, exist_ok=True)

    temporary = resolved_config.with_name(f".{resolved_config.name}.tmp")
    temporary.write_text(
        _render_config(data_dir=resolved_data, vault_dir=resolved_vault),
        encoding="utf-8",
    )
    os.replace(temporary, resolved_config)
    return load_public_config(resolved_config)

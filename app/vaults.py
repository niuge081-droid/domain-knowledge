from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_ENV = "DOUYIN_KNOWLEDGE_CONFIG"
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "local.toml"
ALLOWED_MODES = {"default_write", "promotion_only", "read_only"}
ALLOWED_PROJECTION_POLICIES = {
    "source_note_only",
    "approved_source_only",
    "promotion_only",
    "read_only",
}
MODE_POLICIES = {
    "default_write": {"source_note_only", "approved_source_only"},
    "promotion_only": {"promotion_only"},
    "read_only": {"read_only"},
}
P0_VAULT_DIRECTORIES = (
    ".obsidian",
    "10-视频来源",
    "20-知识单元",
    "30-规范概念",
    "40-主题地图",
    "90-索引",
    "99-归档",
)
UNRESOLVED_VARIABLE = re.compile(r"\$\{[^}]+}")
VAULT_CONFIG_FINGERPRINT_SCHEMA = "douyin-knowledge-vault-config-v2"


class VaultConfigError(RuntimeError):
    """A safe, user-actionable Vault configuration error."""


def stored_projection_policy(policy: str) -> str:
    """Preserve the v0.12 SQLite contract while exposing the narrower policy."""
    if policy == "source_note_only":
        return "approved_source_only"
    return policy


def projection_policies_equivalent(first: str, second: str) -> bool:
    return stored_projection_policy(first) == stored_projection_policy(second)


@dataclass(frozen=True)
class VaultProfile:
    profile_id: str
    root: Path
    mode: str
    projection_policy: str
    allow_automatic_write: bool

    def as_target(self, config_hash: str, *, frozen_at: str) -> "VaultTarget":
        return VaultTarget(
            profile_id=self.profile_id,
            root_snapshot=self.root,
            config_hash=config_hash,
            mode=self.mode,
            projection_policy=self.projection_policy,
            frozen_at=frozen_at,
        )


@dataclass(frozen=True)
class VaultTarget:
    profile_id: str
    root_snapshot: Path
    config_hash: str
    mode: str
    projection_policy: str
    frozen_at: str

    def to_record(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["root_snapshot"] = str(self.root_snapshot)
        return payload

    @classmethod
    def from_record(cls, payload: dict[str, Any]) -> "VaultTarget":
        required = {
            "profile_id",
            "root_snapshot",
            "config_hash",
            "mode",
            "projection_policy",
            "frozen_at",
        }
        missing = sorted(required - set(payload))
        if missing:
            raise VaultConfigError(
                "任务缺少冻结的知识库目标字段：" + "、".join(missing)
            )
        return cls(
            profile_id=str(payload["profile_id"]),
            root_snapshot=Path(str(payload["root_snapshot"])).resolve(),
            config_hash=str(payload["config_hash"]),
            mode=str(payload["mode"]),
            projection_policy=str(payload["projection_policy"]),
            frozen_at=str(payload["frozen_at"]),
        )


@dataclass(frozen=True)
class VaultConfig:
    path: Path
    config_hash: str
    default_profile: str
    profiles: dict[str, VaultProfile]

    def get_profile(
        self,
        profile_id: str | None = None,
        *,
        purpose: str = "normal",
    ) -> VaultProfile:
        selected = profile_id or self.default_profile
        profile = self.profiles.get(selected)
        if profile is None:
            raise VaultConfigError(f"知识库配置不存在：{selected}")
        expected_mode = {
            "normal": "default_write",
            "promotion": "promotion_only",
            "read": "read_only",
        }.get(purpose)
        if expected_mode is None:
            raise VaultConfigError(f"未知的知识库用途：{purpose}")
        if profile.mode != expected_mode:
            raise VaultConfigError(
                f"知识库 {selected} 的模式是 {profile.mode}，"
                f"不能用于 {purpose}"
            )
        return profile


def vault_config_fingerprint(
    *,
    default_profile: str,
    profiles: dict[str, VaultProfile],
) -> str:
    """Hash normalized Vault routing semantics, not unrelated TOML settings."""
    payload = {
        "schema": VAULT_CONFIG_FINGERPRINT_SCHEMA,
        "default_profile": default_profile,
        "vaults": {
            profile_id: {
                "root": str(profile.root),
                "mode": profile.mode,
                "projection_policy": stored_projection_policy(
                    profile.projection_policy
                ),
                "allow_automatic_write": profile.allow_automatic_write,
            }
            for profile_id, profile in sorted(profiles.items())
        },
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def resolve_config_path(value: str | Path | None = None) -> Path:
    configured = value or os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG_PATH
    return Path(configured).expanduser().resolve()


def _contains_symlink(path: Path) -> bool:
    candidate = path
    while candidate != candidate.parent:
        if candidate.exists() and candidate.is_symlink():
            return True
        candidate = candidate.parent
    return False


def _expand_root(value: str, *, profile_id: str) -> Path:
    expanded = os.path.expandvars(value)
    if UNRESOLVED_VARIABLE.search(expanded):
        raise VaultConfigError(
            f"知识库 {profile_id} 的路径包含未设置的环境变量：{value}"
        )
    candidate = Path(expanded).expanduser()
    if not candidate.is_absolute():
        raise VaultConfigError(f"知识库 {profile_id} 的 root 必须是绝对路径")
    if _contains_symlink(candidate):
        raise VaultConfigError(
            f"知识库 {profile_id} 的路径包含符号链接，拒绝作为写入目标"
        )
    return candidate.resolve()


def _validate_profile_roots(profiles: dict[str, VaultProfile]) -> None:
    filesystem_root = Path("/")
    home = Path.home().resolve()
    seen: dict[Path, str] = {}
    for profile_id, profile in profiles.items():
        root = profile.root
        if root in {filesystem_root, home}:
            raise VaultConfigError(
                f"知识库 {profile_id} 的 root 过于宽泛：{root}"
            )
        other = seen.get(root)
        if other:
            raise VaultConfigError(
                f"知识库 {profile_id} 与 {other} 使用同一路径：{root}"
            )
        seen[root] = profile_id

    writable = [
        profile for profile in profiles.values() if profile.mode == "default_write"
    ]
    protected = [
        profile
        for profile in profiles.values()
        if profile.mode in {"promotion_only", "read_only"}
    ]
    for write_profile in writable:
        for protected_profile in protected:
            write_root = write_profile.root
            protected_root = protected_profile.root
            if (
                write_root == protected_root
                or write_root in protected_root.parents
                or protected_root in write_root.parents
            ):
                raise VaultConfigError(
                    f"默认写入目标 {write_profile.profile_id} 与受保护目标 "
                    f"{protected_profile.profile_id} 路径重叠"
                )


def load_vault_config(value: str | Path | None = None) -> VaultConfig:
    config_path = resolve_config_path(value)
    if not config_path.is_file():
        raise VaultConfigError(
            f"找不到知识库配置：{config_path}；"
            "系统不会回退写入个人主知识库"
        )
    raw = config_path.read_bytes()
    try:
        payload = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise VaultConfigError(f"知识库配置格式无效：{config_path}") from exc

    default_profile = str(payload.get("default_profile") or "").strip()
    raw_profiles = payload.get("vaults")
    if not default_profile or not isinstance(raw_profiles, dict):
        raise VaultConfigError("知识库配置缺少 default_profile 或 vaults")

    profiles: dict[str, VaultProfile] = {}
    for raw_id, raw_profile in raw_profiles.items():
        profile_id = str(raw_id)
        if not isinstance(raw_profile, dict):
            raise VaultConfigError(f"知识库 {profile_id} 的配置不是对象")
        root_value = str(raw_profile.get("root") or "").strip()
        mode = str(raw_profile.get("mode") or "").strip()
        policy = str(raw_profile.get("projection_policy") or "").strip()
        if not root_value:
            raise VaultConfigError(f"知识库 {profile_id} 缺少 root")
        if mode not in ALLOWED_MODES:
            raise VaultConfigError(f"知识库 {profile_id} 的 mode 无效：{mode}")
        if policy not in ALLOWED_PROJECTION_POLICIES:
            raise VaultConfigError(
                f"知识库 {profile_id} 的 projection_policy 无效：{policy}"
            )
        if policy not in MODE_POLICIES[mode]:
            raise VaultConfigError(
                f"知识库 {profile_id} 的 mode 与 projection_policy 不匹配"
            )
        allow_automatic_write = bool(
            raw_profile.get("allow_automatic_write", False)
        )
        if allow_automatic_write:
            raise VaultConfigError(
                f"知识库 {profile_id} 不得启用 allow_automatic_write"
            )
        profiles[profile_id] = VaultProfile(
            profile_id=profile_id,
            root=_expand_root(root_value, profile_id=profile_id),
            mode=mode,
            projection_policy=policy,
            allow_automatic_write=allow_automatic_write,
        )

    if default_profile not in profiles:
        raise VaultConfigError(
            f"default_profile 指向不存在的知识库：{default_profile}"
        )
    if profiles[default_profile].mode != "default_write":
        raise VaultConfigError("default_profile 必须指向 default_write 知识库")
    _validate_profile_roots(profiles)
    return VaultConfig(
        path=config_path,
        config_hash=vault_config_fingerprint(
            default_profile=default_profile,
            profiles=profiles,
        ),
        default_profile=default_profile,
        profiles=profiles,
    )


def freeze_target(
    profile: VaultProfile,
    config_hash: str,
    *,
    frozen_at: str,
) -> dict[str, Any]:
    return profile.as_target(config_hash, frozen_at=frozen_at).to_record()


def validate_frozen_target(
    target: VaultTarget,
    config: VaultConfig,
    *,
    purpose: str = "normal",
) -> VaultProfile:
    profile = validate_frozen_target_semantics(
        target,
        config,
        purpose=purpose,
    )
    if target.config_hash != config.config_hash:
        raise VaultConfigError("知识库配置已变化，冻结目标失效")
    return profile


def validate_frozen_target_semantics(
    target: VaultTarget,
    config: VaultConfig,
    *,
    purpose: str = "normal",
) -> VaultProfile:
    """Validate an old frozen target before an explicit hash rebind."""
    profile = config.get_profile(target.profile_id, purpose=purpose)
    if profile.root != target.root_snapshot:
        raise VaultConfigError("知识库路径已变化，冻结目标失效")
    if profile.mode != target.mode:
        raise VaultConfigError("知识库模式已变化，冻结目标失效")
    if not projection_policies_equivalent(
        profile.projection_policy,
        target.projection_policy,
    ):
        raise VaultConfigError("知识库投影策略已变化，冻结目标失效")
    return profile


def _assert_inside_root(root: Path, candidate: Path) -> None:
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise VaultConfigError(f"知识库目录发生符号链接逃逸：{candidate}")


def validate_vault_layout(
    profile: VaultProfile,
    *,
    require_write: bool = True,
) -> Path:
    root = profile.root.resolve()
    if not root.is_dir():
        raise VaultConfigError(f"目标 Vault 不存在：{root}")
    missing: list[str] = []
    for relative in P0_VAULT_DIRECTORIES:
        candidate = root / relative
        _assert_inside_root(root, candidate)
        if not candidate.is_dir():
            missing.append(str(candidate))
    if missing:
        raise VaultConfigError(
            "目标不是完整的 Douyin-Knowledge P0 Vault，缺少："
            + "、".join(missing)
        )
    if require_write and not os.access(root, os.W_OK):
        raise VaultConfigError(f"目标 Vault 不可写：{root}")
    return root


def initialization_plan(profile: VaultProfile) -> list[Path]:
    if profile.mode != "default_write":
        raise VaultConfigError(
            f"只允许初始化 default_write Vault，当前模式：{profile.mode}"
        )
    root = profile.root.resolve()
    if root in {Path("/"), Path.home().resolve()}:
        raise VaultConfigError(f"拒绝初始化宽泛路径：{root}")
    planned = [root / relative for relative in P0_VAULT_DIRECTORIES]
    for candidate in planned:
        _assert_inside_root(root, candidate)
    return planned


def initialize_vault(
    profile: VaultProfile,
    *,
    dry_run: bool,
) -> list[Path]:
    planned = initialization_plan(profile)
    if dry_run:
        return planned
    profile.root.mkdir(parents=True, exist_ok=True)
    for candidate in planned:
        candidate.mkdir(parents=True, exist_ok=True)
    return planned

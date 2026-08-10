from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.vaults import (
    VaultConfigError,
    initialize_vault,
    load_vault_config,
    validate_vault_layout,
)


def add_vault_parser(subparsers: argparse._SubParsersAction) -> None:
    vault_parser = subparsers.add_parser(
        "vault",
        help="校验或规划独立 Douyin-Knowledge Vault。",
    )
    vault_subparsers = vault_parser.add_subparsers(dest="vault_command", required=True)

    validate_parser = vault_subparsers.add_parser("validate", help="只读校验 Vault")
    validate_parser.add_argument("--config", type=Path)
    validate_parser.add_argument("--profile")
    validate_parser.set_defaults(handler=run_vault_command)

    init_parser = vault_subparsers.add_parser("init", help="初始化 Vault")
    init_parser.add_argument("--config", type=Path)
    init_parser.add_argument("--profile")
    init_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只显示初始化计划，不创建目录",
    )
    init_parser.set_defaults(handler=run_vault_command)


def run_vault_command(args: argparse.Namespace) -> int:
    try:
        config = load_vault_config(args.config)
        profile = config.get_profile(args.profile, purpose="normal")
        if args.vault_command == "validate":
            root = validate_vault_layout(profile)
            print(f"状态：valid")
            print(f"Profile：{profile.profile_id}")
            print(f"Vault：{root}")
            return 0
        planned = initialize_vault(profile, dry_run=bool(args.dry_run))
        print("状态：dry_run" if args.dry_run else "状态：initialized")
        print(f"Profile：{profile.profile_id}")
        for path in planned:
            print(f"- {path}")
        return 0
    except (VaultConfigError, OSError) as exc:
        print(f"状态：blocked_config", file=sys.stderr)
        print(f"原因：{exc}", file=sys.stderr)
        return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="douyin-knowledge")
    subparsers = parser.add_subparsers(dest="command", required=True)
    add_vault_parser(subparsers)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())

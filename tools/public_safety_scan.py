#!/usr/bin/env python3
"""Scan a public-source candidate without reproducing matched sensitive values."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Iterable


MAX_TEXT_BYTES = 5 * 1024 * 1024
SELF_REVIEWED_PATHS = {
    "tests/test_public_safety_scan.py",
    "tools/public_safety_scan.py",
}

PLACEHOLDER_MARKERS = (
    "changeme",
    "example",
    "placeholder",
    "redacted",
    "your_",
    "your-",
    "${",
    "<",
)

PATTERNS = (
    (
        "secret",
        "openai_style_api_key",
        "critical",
        re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    ),
    (
        "secret",
        "github_token",
        "critical",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    ),
    (
        "secret",
        "slack_token",
        "critical",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    ),
    (
        "secret",
        "aws_access_key",
        "critical",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    ),
    (
        "secret",
        "private_key_block",
        "critical",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ),
    (
        "secret",
        "bearer_token",
        "critical",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
    ),
    (
        "secret",
        "quoted_credential_assignment",
        "critical",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|secret|password|passwd|token)"
            r"\b\s*[:=]\s*['\"]([^'\"]{8,})['\"]",
            re.IGNORECASE,
        ),
    ),
    (
        "absolute_path",
        "macos_user_home_path",
        "high",
        re.compile(r"/Users/[A-Za-z0-9._-]+(?:/[^\s'\"<>]*)?"),
    ),
    (
        "absolute_path",
        "linux_user_home_path",
        "high",
        re.compile(r"/home/[A-Za-z0-9._-]+(?:/[^\s'\"<>]*)?"),
    ),
    (
        "absolute_path",
        "windows_user_home_path",
        "high",
        re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?:\\[^\s'\"<>]*)?"),
    ),
    (
        "pii",
        "email_address",
        "high",
        re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE),
    ),
    (
        "pii",
        "mainland_mobile_number",
        "high",
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    ),
    (
        "private_identifier",
        "wechat_identifier",
        "high",
        re.compile(r"\bwxid_[A-Za-z0-9_-]{6,}\b", re.IGNORECASE),
    ),
    (
        "private_identifier",
        "platform_identifier",
        "high",
        re.compile(r"\b(?:openid|unionid)[:=_-][A-Za-z0-9_-]{8,}\b", re.IGNORECASE),
    ),
    (
        "private_data",
        "concrete_job_identifier",
        "medium",
        re.compile(r"\bDY-\d{6,}\b"),
    ),
    (
        "private_data",
        "douyin_url",
        "high",
        re.compile(r"https?://(?:www\.)?(?:douyin\.com|v\.douyin\.com)/[^\s'\"<>]+", re.IGNORECASE),
    ),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser.parse_args()


def iter_files(root: Path, output: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if ".git" in path.relative_to(root).parts:
            continue
        if path.resolve() == output.resolve():
            continue
        if relative in SELF_REVIEWED_PATHS:
            continue
        yield path


def is_allowed_example_email(value: str) -> bool:
    lowered = value.lower()
    return lowered.endswith("@example.com") or lowered.endswith("@example.org") or lowered.endswith("@example.net")


def is_placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(marker in lowered for marker in PLACEHOLDER_MARKERS)


def scan_text(path: Path, relative: str, text: str) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    seen: set[tuple[str, str, int, str]] = set()

    for line_number, line in enumerate(text.splitlines(), start=1):
        for category, finding_type, severity, pattern in PATTERNS:
            for match in pattern.finditer(line):
                matched = match.group(1) if finding_type == "quoted_credential_assignment" else match.group(0)
                if finding_type == "quoted_credential_assignment" and is_placeholder(matched):
                    continue
                if finding_type == "email_address" and is_allowed_example_email(matched):
                    continue

                key = (category, relative, line_number, finding_type)
                if key in seen:
                    continue
                seen.add(key)
                findings.append(
                    {
                        "category": category,
                        "path": relative,
                        "line": line_number,
                        "finding_type": finding_type,
                        "severity": severity,
                        "status": "needs_user_action",
                        "public_safe": False,
                        "redacted_value": "<REDACTED>",
                    }
                )

    return findings


def run(root: Path, output: Path) -> tuple[dict[str, object], int]:
    root = root.resolve()
    output = output.resolve()
    if not root.is_dir():
        raise ValueError("scan root must be an existing directory")

    findings: list[dict[str, object]] = []
    scanned_files = 0
    skipped_binary_files = 0
    skipped_oversize_files = 0

    for path in iter_files(root, output):
        data = path.read_bytes()
        if len(data) > MAX_TEXT_BYTES:
            skipped_oversize_files += 1
            continue
        if b"\x00" in data[:8192]:
            skipped_binary_files += 1
            continue
        text = data.decode("utf-8", errors="replace")
        scanned_files += 1
        findings.extend(scan_text(path, path.relative_to(root).as_posix(), text))

    findings.sort(key=lambda item: (str(item["path"]), int(item["line"]), str(item["category"])))
    payload: dict[str, object] = {
        "schema_version": 1,
        "scan_root": ".",
        "summary": {
            "scanned_text_files": scanned_files,
            "skipped_binary_files": skipped_binary_files,
            "skipped_oversize_files": skipped_oversize_files,
            "unresolved_findings": len(findings),
        },
        "findings": findings,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload, 1 if findings else 0


def main() -> int:
    args = parse_args()
    try:
        payload, return_code = run(args.root, args.output)
    except (OSError, ValueError) as exc:
        print(f"scan_error={type(exc).__name__}", file=sys.stderr)
        return 2

    summary = payload["summary"]
    print(
        "public_safety_scan "
        f"scanned_text_files={summary['scanned_text_files']} "
        f"skipped_binary_files={summary['skipped_binary_files']} "
        f"skipped_oversize_files={summary['skipped_oversize_files']} "
        f"unresolved_findings={summary['unresolved_findings']}"
    )
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())

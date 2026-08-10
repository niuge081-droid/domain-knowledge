from __future__ import annotations

import importlib.util
import os
import platform
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys

from app.public_config import PublicConfig, PublicConfigError, load_public_config


@dataclass(frozen=True)
class DoctorCheck:
    status: str
    name: str
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[DoctorCheck, ...]

    @property
    def exit_code(self) -> int:
        return 2 if any(check.status == "FAIL" for check in self.checks) else 0


def _writable_directory(path: Path) -> bool:
    return path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK)


def _provider_checks(config: PublicConfig) -> list[DoctorCheck]:
    if config.provider.name == "fixture":
        return [
            DoctorCheck(
                "PASS",
                "provider",
                "fixture / synthetic-v1; no credential required",
            )
        ]

    credential_configured = bool(os.environ.get(config.provider.credential_env))
    checks = [
        DoctorCheck(
            "PASS" if credential_configured else "FAIL",
            "provider credential",
            f"{config.provider.credential_env}: "
            + ("configured" if credential_configured else "not configured"),
        )
    ]
    sdk_available = importlib.util.find_spec("openai") is not None
    checks.append(
        DoctorCheck(
            "PASS" if sdk_available else "WARNING",
            "OpenAI SDK",
            "available" if sdk_available else "install with the openai extra before online ingest",
        )
    )
    return checks


def run_doctor(config_path: str | Path | None = None) -> DoctorReport:
    checks: list[DoctorCheck] = []
    python_ok = sys.version_info >= (3, 12)
    checks.append(
        DoctorCheck(
            "PASS" if python_ok else "FAIL",
            "Python",
            platform.python_version() + (" (>=3.12)" if python_ok else " (<3.12)"),
        )
    )

    try:
        config = load_public_config(config_path)
    except PublicConfigError as exc:
        checks.append(DoctorCheck("FAIL", "configuration", str(exc)))
        return DoctorReport(tuple(checks))

    checks.append(DoctorCheck("PASS", "configuration", "loaded and schema-valid"))
    checks.append(
        DoctorCheck(
            "PASS" if _writable_directory(config.data_dir) else "FAIL",
            "data directory",
            "readable and writable" if _writable_directory(config.data_dir) else "missing or not writable",
        )
    )
    checks.append(
        DoctorCheck(
            "PASS" if _writable_directory(config.vault_dir) else "FAIL",
            "Vault",
            "readable and writable" if _writable_directory(config.vault_dir) else "missing or not writable",
        )
    )
    checks.extend(_provider_checks(config))

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    checks.append(
        DoctorCheck(
            "PASS" if ffmpeg and ffprobe else "WARNING",
            "FFmpeg",
            "ffmpeg and ffprobe available"
            if ffmpeg and ffprobe
            else "optional media adapter unavailable; fixture demo still works",
        )
    )
    asr_available = importlib.util.find_spec("mlx_whisper") is not None
    checks.append(
        DoctorCheck(
            "PASS" if asr_available else "WARNING",
            "ASR dependency",
            "mlx-whisper available"
            if asr_available
            else "optional mlx-whisper extra not installed",
        )
    )
    ocr_available = (
        platform.system() == "Darwin"
        and shutil.which("swiftc") is not None
        and (Path(__file__).resolve().parents[1] / "tools" / "vision_ocr.swift").is_file()
    )
    checks.append(
        DoctorCheck(
            "PASS" if ocr_available else "WARNING",
            "OCR dependency",
            "Apple Vision adapter available"
            if ocr_available
            else "optional Apple Vision adapter unavailable on this platform",
        )
    )
    checks.append(
        DoctorCheck(
            "PASS",
            "optional private adapters",
            "WeChat, OpenClaw, private Gateway, and Codex session are disabled",
        )
    )
    return DoctorReport(tuple(checks))

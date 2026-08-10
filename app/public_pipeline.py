from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.knowledge_anchors import AnchorError, safe_anchor_filename
from app.public_config import PublicConfig, VAULT_DIRECTORIES
from app.public_provider import ProviderError, analyze_with_provider, validate_evidence_bundle


DEMO_FIXTURE_PATH = Path(__file__).resolve().parent / "demo" / "rag-demo.json"
LOCAL_MEDIA_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
REVIEW_STATE = "demo_or_user_review_required"
WIKILINK_PATTERN = re.compile(r"\[\[([^\]|#]+)(?:#[^\]|]+)?(?:\|[^\]]+)?\]\]")
SOURCE_FINGERPRINT_PATTERN = re.compile(
    r"^source_fingerprint:\s*([A-Fa-f0-9]{64})\s*$",
    re.MULTILINE,
)
RELATED_SOURCE_SECTION_PATTERN = re.compile(
    r"^## Related Source Notes\s*\n.*?(?=^##\s|\Z)",
    re.MULTILINE | re.DOTALL,
)


class PublicPipelineError(RuntimeError):
    """A public ingest request cannot complete without crossing its boundary."""


@dataclass(frozen=True)
class WikiLinkReport:
    total_links: int
    resolved_links: int
    unresolved_links: tuple[str, ...]


@dataclass(frozen=True)
class IngestResult:
    job_id: str
    status: str
    source_note_path: Path
    anchor_paths: tuple[Path, ...]
    wikilinks: WikiLinkReport


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _read_bundle(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublicPipelineError("evidence fixture is unreadable or invalid JSON") from exc
    if not isinstance(value, dict):
        raise PublicPipelineError("evidence fixture root must be an object")
    try:
        validate_evidence_bundle(value)
    except ProviderError as exc:
        raise PublicPipelineError(str(exc)) from exc
    return value


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _yaml_scalar(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9._-]+", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _source_note(
    *,
    title: str,
    source_kind: str,
    source_file: str,
    source_fingerprint: str,
    provider: str,
    analysis: Mapping[str, Any],
    evidence: list[Mapping[str, Any]],
) -> str:
    lines = [
        "---",
        "type: source_note",
        f"source_kind: {_yaml_scalar(source_kind)}",
        f"source_file: {_yaml_scalar(source_file)}",
        f"source_fingerprint: {source_fingerprint}",
        f"provider: {_yaml_scalar(provider)}",
        "generated_by_pipeline: true",
        f"review_status: {REVIEW_STATE}",
        "---",
        "",
        f"# {title}",
        "",
        "> [!info] Public pipeline output",
        "> This note was generated from an explicit public evidence bundle. Review before reuse.",
        "",
        "## Summary",
        "",
        str(analysis["summary"]),
        "",
        "## Core Points",
        "",
    ]
    points = list(analysis["core_points"])
    lines.extend(f"- {point}" for point in points)
    if not points:
        lines.append("- No supported point was produced.")
    lines.extend(["", "## Canonical Knowledge Anchors", ""])
    lines.extend(f"- [[{anchor['name']}]]" for anchor in analysis["anchors"])
    lines.extend(["", "## Evidence", ""])
    for item in evidence:
        lines.append(f"- **{item['type']}**: {item['text']}")
    lines.append("")
    return "\n".join(lines)


def _anchor_note(
    *,
    anchor: Mapping[str, Any],
    source_link: str,
) -> str:
    aliases = list(anchor["aliases"])
    alias_lines = ["aliases: []"] if not aliases else [
        "aliases:",
        *(f"  - {_yaml_scalar(alias)}" for alias in aliases),
    ]
    return "\n".join(
        [
            "---",
            "type: canonical_anchor",
            f"canonical: {_yaml_scalar(str(anchor['name']))}",
            *alias_lines,
            "generated_by_pipeline: true",
            "---",
            "",
            f"# {anchor['name']}",
            "",
            str(anchor["definition"]),
            "",
            "## Related Source Notes",
            "",
            f"- [[{source_link}]]",
            "",
        ]
    )


def _source_fingerprint_from_note(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PublicPipelineError("existing Source Note is unreadable") from exc
    match = SOURCE_FINGERPRINT_PATTERN.search(text)
    return match.group(1).lower() if match else None


def _select_source_path(
    *,
    source_dir: Path,
    source_filename: str,
    source_fingerprint: str,
) -> Path:
    base_path = source_dir / source_filename
    if not base_path.exists():
        return base_path
    if _source_fingerprint_from_note(base_path) == source_fingerprint.lower():
        return base_path

    candidate = base_path.with_name(
        f"{base_path.stem}--{source_fingerprint[:8]}{base_path.suffix}"
    )
    if not candidate.exists():
        return candidate
    if _source_fingerprint_from_note(candidate) == source_fingerprint.lower():
        return candidate

    full_candidate = base_path.with_name(
        f"{base_path.stem}--{source_fingerprint}{base_path.suffix}"
    )
    if not full_candidate.exists():
        return full_candidate
    if _source_fingerprint_from_note(full_candidate) == source_fingerprint.lower():
        return full_candidate
    raise PublicPipelineError("Source Note filename collision could not be resolved safely")


def _merge_anchor_source(existing_text: str, source_link: str) -> str:
    section_match = RELATED_SOURCE_SECTION_PATTERN.search(existing_text)
    existing_links: set[str] = set()
    if section_match:
        existing_links.update(
            match.group(1).strip()
            for match in WIKILINK_PATTERN.finditer(section_match.group(0))
        )
    existing_links.add(source_link)
    replacement = "\n".join(
        [
            "## Related Source Notes",
            "",
            *(f"- [[{link}]]" for link in sorted(existing_links)),
            "",
        ]
    )
    if section_match:
        return (
            existing_text[: section_match.start()]
            + replacement
            + existing_text[section_match.end() :]
        )
    return existing_text.rstrip() + "\n\n" + replacement


def validate_wikilinks(vault_dir: Path) -> WikiLinkReport:
    markdown_files = sorted(vault_dir.rglob("*.md"))
    relative_targets = {
        path.relative_to(vault_dir).with_suffix("").as_posix()
        for path in markdown_files
    }
    stems = {path.stem for path in markdown_files}
    unresolved: list[str] = []
    total = 0
    for path in markdown_files:
        text = path.read_text(encoding="utf-8")
        for match in WIKILINK_PATTERN.finditer(text):
            total += 1
            target = match.group(1).strip()
            if target not in relative_targets and Path(target).name not in stems:
                unresolved.append(target)
    return WikiLinkReport(
        total_links=total,
        resolved_links=total - len(unresolved),
        unresolved_links=tuple(sorted(unresolved)),
    )


def _load_source(
    source: str,
    *,
    evidence_path: Path | None,
) -> tuple[dict[str, Any], str, str, str]:
    if source == "demo":
        bundle = _read_bundle(DEMO_FIXTURE_PATH)
        source_bytes = _canonical_json(bundle)
        return bundle, "synthetic_fixture", "built-in-demo", _sha256_bytes(source_bytes)

    if source.startswith(("http://", "https://")):
        raise PublicPipelineError(
            "URL ingest is not enabled in the offline public core; use a local file or demo"
        )
    source_path = Path(source).expanduser().resolve()
    if not source_path.is_file():
        raise PublicPipelineError("input source does not exist")
    if source_path.suffix.lower() == ".json" and evidence_path is None:
        bundle = _read_bundle(source_path)
        return (
            bundle,
            str(bundle["source"]["kind"]),
            source_path.name,
            _sha256_bytes(_canonical_json(bundle)),
        )
    if source_path.suffix.lower() not in LOCAL_MEDIA_SUFFIXES:
        raise PublicPipelineError("local input must be a supported media file or JSON fixture")
    if evidence_path is None:
        raise PublicPipelineError(
            "local media requires --evidence until an optional ASR/OCR adapter is configured"
        )
    bundle = _read_bundle(evidence_path.expanduser().resolve())
    return bundle, "local_media", source_path.name, _sha256_bytes(source_path.read_bytes())


def ingest_source(
    source: str,
    *,
    config: PublicConfig,
    evidence_path: Path | None = None,
) -> IngestResult:
    bundle, source_kind, source_file, source_fingerprint = _load_source(
        source,
        evidence_path=evidence_path,
    )
    try:
        analysis = analyze_with_provider(bundle, config.provider)
    except ProviderError as exc:
        raise PublicPipelineError(str(exc)) from exc

    title = str(bundle["source"]["title"]).strip()
    try:
        source_filename = safe_anchor_filename(title)
        anchor_filenames = [
            safe_anchor_filename(str(anchor["name"]))
            for anchor in analysis["anchors"]
        ]
    except AnchorError as exc:
        raise PublicPipelineError("source or anchor title cannot form a safe filename") from exc

    identity = _sha256_bytes(
        (
            source_fingerprint
            + _sha256_bytes(_canonical_json(bundle))
            + config.provider.name
            + config.provider.model
        ).encode("utf-8")
    )
    job_id = "JOB-" + identity[:16].upper()
    source_path = _select_source_path(
        source_dir=config.vault_dir / VAULT_DIRECTORIES[0],
        source_filename=source_filename,
        source_fingerprint=source_fingerprint,
    )
    anchor_paths = tuple(
        config.vault_dir / VAULT_DIRECTORIES[1] / filename
        for filename in anchor_filenames
    )

    _atomic_write(
        source_path,
        _source_note(
            title=title,
            source_kind=source_kind,
            source_file=source_file,
            source_fingerprint=source_fingerprint,
            provider=config.provider.name,
            analysis=analysis,
            evidence=list(bundle["evidence"]),
        ).encode("utf-8"),
    )
    source_link = source_path.stem
    for anchor, path in zip(analysis["anchors"], anchor_paths, strict=True):
        if path.exists():
            try:
                anchor_content = _merge_anchor_source(
                    path.read_text(encoding="utf-8"),
                    source_link,
                )
            except (OSError, UnicodeDecodeError) as exc:
                raise PublicPipelineError("existing Canonical Anchor is unreadable") from exc
        else:
            anchor_content = _anchor_note(anchor=anchor, source_link=source_link)
        _atomic_write(
            path,
            anchor_content.encode("utf-8"),
        )

    wikilinks = validate_wikilinks(config.vault_dir)
    if wikilinks.unresolved_links:
        raise PublicPipelineError("generated Vault contains unresolved WikiLinks")
    status = {
        "schema_version": 1,
        "job_id": job_id,
        "status": "completed",
        "source_kind": source_kind,
        "source_file": source_file,
        "source_fingerprint": source_fingerprint,
        "provider": config.provider.name,
        "model": config.provider.model,
        "review_state": REVIEW_STATE,
        "outputs": {
            "source_note": source_path.relative_to(config.vault_dir).as_posix(),
            "anchors": [
                path.relative_to(config.vault_dir).as_posix()
                for path in anchor_paths
            ],
        },
        "wikilinks": {
            "total": wikilinks.total_links,
            "resolved": wikilinks.resolved_links,
            "unresolved": list(wikilinks.unresolved_links),
        },
    }
    _atomic_write(
        config.data_dir / "jobs" / job_id / "status.json",
        (json.dumps(status, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
    )
    return IngestResult(
        job_id=job_id,
        status="completed",
        source_note_path=source_path,
        anchor_paths=anchor_paths,
        wikilinks=wikilinks,
    )

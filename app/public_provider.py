from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any

from app.knowledge_anchors import AnchorError, normalize_anchor_name, safe_anchor_filename
from app.public_config import ProviderConfig


class ProviderError(RuntimeError):
    """A configured public analysis provider cannot safely produce output."""


ANALYSIS_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "core_points", "anchors"],
    "properties": {
        "summary": {"type": "string", "minLength": 1},
        "core_points": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
        },
        "anchors": {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "aliases", "definition"],
                "properties": {
                    "name": {"type": "string", "minLength": 1},
                    "aliases": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "definition": {"type": "string", "minLength": 1},
                },
            },
        },
    },
}


def _nonempty_text(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderError(f"{field} must be a non-empty string")
    return value.strip()


def validate_evidence_bundle(bundle: Mapping[str, Any]) -> None:
    required = {"schema_version", "source", "evidence"}
    if not required.issubset(bundle):
        raise ProviderError("evidence bundle is missing required fields")
    if bundle.get("schema_version") != "public-evidence-v1":
        raise ProviderError("evidence bundle schema_version is unsupported")
    source = bundle.get("source")
    if not isinstance(source, Mapping):
        raise ProviderError("source must be an object")
    _nonempty_text(source.get("title"), field="source.title")
    _nonempty_text(source.get("kind"), field="source.kind")
    evidence = bundle.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ProviderError("evidence must contain at least one item")
    for index, item in enumerate(evidence):
        if not isinstance(item, Mapping):
            raise ProviderError(f"evidence[{index}] must be an object")
        _nonempty_text(item.get("type"), field=f"evidence[{index}].type")
        _nonempty_text(item.get("text"), field=f"evidence[{index}].text")


def validate_analysis(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {
        "summary",
        "core_points",
        "anchors",
    }:
        raise ProviderError("analysis fields do not match the public schema")
    summary = _nonempty_text(value.get("summary"), field="analysis.summary")
    raw_points = value.get("core_points")
    if not isinstance(raw_points, list):
        raise ProviderError("analysis.core_points must be an array")
    points = [
        _nonempty_text(point, field=f"analysis.core_points[{index}]")
        for index, point in enumerate(raw_points)
    ]
    raw_anchors = value.get("anchors")
    if not isinstance(raw_anchors, list) or not 1 <= len(raw_anchors) <= 20:
        raise ProviderError("analysis.anchors must contain 1 to 20 items")

    anchors: list[dict[str, Any]] = []
    normalized_names: set[str] = set()
    for index, anchor in enumerate(raw_anchors):
        if not isinstance(anchor, Mapping) or set(anchor) != {
            "name",
            "aliases",
            "definition",
        }:
            raise ProviderError(f"analysis.anchors[{index}] fields are invalid")
        name = _nonempty_text(anchor.get("name"), field=f"analysis.anchors[{index}].name")
        definition = _nonempty_text(
            anchor.get("definition"),
            field=f"analysis.anchors[{index}].definition",
        )
        raw_aliases = anchor.get("aliases")
        if not isinstance(raw_aliases, list):
            raise ProviderError(f"analysis.anchors[{index}].aliases must be an array")
        aliases = [
            _nonempty_text(alias, field=f"analysis.anchors[{index}].aliases[{alias_index}]")
            for alias_index, alias in enumerate(raw_aliases)
        ]
        normalized = normalize_anchor_name(name)
        if normalized in normalized_names:
            raise ProviderError("analysis contains duplicate canonical anchors")
        try:
            safe_anchor_filename(name)
        except AnchorError as exc:
            raise ProviderError("analysis contains an unsafe canonical anchor name") from exc
        normalized_names.add(normalized)
        anchors.append(
            {
                "name": name,
                "aliases": list(dict.fromkeys(aliases)),
                "definition": definition,
            }
        )

    return {"summary": summary, "core_points": points, "anchors": anchors}


def build_openai_request(bundle: Mapping[str, Any], *, model: str) -> dict[str, Any]:
    validate_evidence_bundle(bundle)
    public_input = {
        "source": dict(bundle["source"]),
        "evidence": list(bundle["evidence"]),
    }
    return {
        "model": model,
        "store": False,
        "instructions": (
            "Convert the supplied short-form video evidence into a concise source-note "
            "analysis and reusable canonical knowledge anchors. Use only supplied evidence."
        ),
        "input": json.dumps(public_input, ensure_ascii=False, sort_keys=True),
        "text": {
            "format": {
                "type": "json_schema",
                "name": "domain_knowledge_analysis",
                "schema": ANALYSIS_JSON_SCHEMA,
                "strict": True,
            }
        },
    }


def analyze_with_provider(
    bundle: Mapping[str, Any],
    provider: ProviderConfig,
) -> dict[str, Any]:
    validate_evidence_bundle(bundle)
    if provider.name == "fixture":
        return validate_analysis(bundle.get("analysis"))
    if provider.name != "openai":
        raise ProviderError("configured provider is unsupported")

    credential = os.environ.get(provider.credential_env)
    if not credential:
        raise ProviderError(f"{provider.credential_env} is not configured")
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ProviderError(
            "OpenAI provider dependency is not installed; install the openai extra"
        ) from exc

    request = build_openai_request(bundle, model=provider.model)
    try:
        response = OpenAI(api_key=credential).responses.create(**request)
        output_text = response.output_text
        parsed = json.loads(output_text)
    except Exception as exc:
        raise ProviderError(
            "OpenAI analysis failed; no credential or response body was printed"
        ) from exc
    return validate_analysis(parsed)

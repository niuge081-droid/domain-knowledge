import os
import unittest
from unittest.mock import patch

from app.public_config import ProviderConfig
from app.public_provider import (
    ProviderError,
    analyze_with_provider,
    build_openai_request,
)


def synthetic_bundle() -> dict[str, object]:
    return {
        "schema_version": "public-evidence-v1",
        "source": {
            "title": "Synthetic Retrieval Lesson",
            "kind": "synthetic_fixture",
        },
        "evidence": [
            {
                "type": "transcript",
                "text": "Retrieval narrows the context before generation.",
            }
        ],
        "analysis": {
            "summary": "Retrieval supplies focused evidence to generation.",
            "core_points": ["Retrieve before generating."],
            "anchors": [
                {
                    "name": "Retrieval-Augmented Generation",
                    "aliases": ["RAG"],
                    "definition": "A pattern that grounds generation in retrieved evidence.",
                }
            ],
        },
    }


class PublicProviderTest(unittest.TestCase):
    def test_fixture_provider_returns_validated_analysis(self) -> None:
        result = analyze_with_provider(
            synthetic_bundle(),
            ProviderConfig(
                name="fixture",
                model="synthetic-v1",
                credential_env="",
            ),
        )

        self.assertEqual(result["core_points"], ["Retrieve before generating."])
        self.assertEqual(
            result["anchors"][0]["name"],
            "Retrieval-Augmented Generation",
        )

    def test_openai_request_contains_schema_but_never_credentials(self) -> None:
        request = build_openai_request(synthetic_bundle(), model="example-model")
        rendered = repr(request)

        self.assertEqual(request["model"], "example-model")
        self.assertEqual(request["text"]["format"]["type"], "json_schema")
        self.assertEqual(
            request["text"]["format"]["name"],
            "domain_knowledge_analysis",
        )
        self.assertNotIn("api_key", rendered.lower())
        self.assertNotIn("authorization", rendered.lower())

    def test_missing_openai_credential_has_safe_error(self) -> None:
        provider = ProviderConfig(
            name="openai",
            model="example-model",
            credential_env="PUBLIC_TEST_API_KEY",
        )
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(
                ProviderError,
                "PUBLIC_TEST_API_KEY is not configured",
            ):
                analyze_with_provider(synthetic_bundle(), provider)


if __name__ == "__main__":
    unittest.main()

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from app.public_config import initialize_public_config
from app.public_pipeline import PublicPipelineError, ingest_source, validate_wikilinks


def tree_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class PublicPipelineTest(unittest.TestCase):
    def test_url_ingest_fails_closed_without_browser_or_cookie_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = initialize_public_config(
                config_path=root / "config.toml",
                data_dir=root / "data",
                vault_dir=root / "vault",
            )

            with self.assertRaisesRegex(PublicPipelineError, "URL ingest is not enabled"):
                ingest_source("https://example.com/synthetic-video", config=config)

    def test_demo_ingest_generates_source_anchors_and_resolved_wikilinks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = initialize_public_config(
                config_path=root / "config.toml",
                data_dir=root / "data",
                vault_dir=root / "vault",
            )

            result = ingest_source("demo", config=config)
            links = validate_wikilinks(config.vault_dir)

            self.assertEqual(result.status, "completed")
            self.assertEqual(len(result.anchor_paths), 3)
            self.assertTrue(result.source_note_path.is_file())
            self.assertEqual(links.total_links, 6)
            self.assertEqual(links.resolved_links, 6)
            self.assertEqual(links.unresolved_links, ())
            source_note = result.source_note_path.read_text(encoding="utf-8")
            self.assertIn("generated_by_pipeline: true", source_note)
            self.assertIn("[[Retrieval-Augmented Generation]]", source_note)
            status_text = (config.data_dir / "jobs" / result.job_id / "status.json").read_text(
                encoding="utf-8"
            )
            self.assertNotIn(str(root), status_text)

    def test_demo_ingest_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = initialize_public_config(
                config_path=root / "config.toml",
                data_dir=root / "data",
                vault_dir=root / "vault",
            )

            first = ingest_source("demo", config=config)
            first_hashes = tree_hashes(config.vault_dir)
            second = ingest_source("demo", config=config)

            self.assertEqual(second.job_id, first.job_id)
            self.assertEqual(tree_hashes(config.vault_dir), first_hashes)

    def test_local_media_uses_explicit_synthetic_evidence_without_storing_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = initialize_public_config(
                config_path=root / "config.toml",
                data_dir=root / "data",
                vault_dir=root / "vault",
            )
            media = root / "lesson.mp4"
            media.write_bytes(b"synthetic-local-media")
            evidence = root / "lesson.evidence.json"
            evidence.write_text(
                json.dumps(
                    {
                        "schema_version": "public-evidence-v1",
                        "source": {
                            "title": "Synthetic Local Video Lesson",
                            "kind": "synthetic_fixture",
                        },
                        "evidence": [
                            {
                                "type": "transcript",
                                "text": "Reranking improves the order of retrieved candidates.",
                            }
                        ],
                        "analysis": {
                            "summary": "Reranking improves retrieval ordering.",
                            "core_points": ["Rerank a small candidate set."],
                            "anchors": [
                                {
                                    "name": "Reranking",
                                    "aliases": [],
                                    "definition": "A second-stage ordering step for retrieved candidates."
                                }
                            ]
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )

            result = ingest_source(
                str(media),
                config=config,
                evidence_path=evidence,
            )

            source_note = result.source_note_path.read_text(encoding="utf-8")
            status_text = (config.data_dir / "jobs" / result.job_id / "status.json").read_text(
                encoding="utf-8"
            )
            self.assertIn("source_kind: local_media", source_note)
            self.assertIn("source_file: lesson.mp4", source_note)
            self.assertNotIn(str(root), source_note)
            self.assertNotIn(str(root), status_text)

    def test_same_title_sources_do_not_overwrite_and_share_anchor_backlinks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config = initialize_public_config(
                config_path=root / "config.toml",
                data_dir=root / "data",
                vault_dir=root / "vault",
            )

            fixture_paths = []
            for index, point in enumerate(
                ("Rerank after lexical retrieval.", "Rerank after vector retrieval."),
                start=1,
            ):
                path = root / f"source-{index}.json"
                path.write_text(
                    json.dumps(
                        {
                            "schema_version": "public-evidence-v1",
                            "source": {
                                "title": "Shared Synthetic Title",
                                "kind": "synthetic_fixture",
                            },
                            "evidence": [{"type": "transcript", "text": point}],
                            "analysis": {
                                "summary": point,
                                "core_points": [point],
                                "anchors": [
                                    {
                                        "name": "Reranking",
                                        "aliases": [],
                                        "definition": "A second-stage ordering step.",
                                    }
                                ],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                fixture_paths.append(path)

            first = ingest_source(str(fixture_paths[0]), config=config)
            second = ingest_source(str(fixture_paths[1]), config=config)

            self.assertNotEqual(first.source_note_path, second.source_note_path)
            self.assertTrue(first.source_note_path.is_file())
            self.assertTrue(second.source_note_path.is_file())
            anchor_text = second.anchor_paths[0].read_text(encoding="utf-8")
            self.assertIn(f"[[{first.source_note_path.stem}]]", anchor_text)
            self.assertIn(f"[[{second.source_note_path.stem}]]", anchor_text)
            links = validate_wikilinks(config.vault_dir)
            self.assertEqual(links.total_links, 4)
            self.assertEqual(links.resolved_links, 4)
            self.assertEqual(links.unresolved_links, ())


if __name__ == "__main__":
    unittest.main()

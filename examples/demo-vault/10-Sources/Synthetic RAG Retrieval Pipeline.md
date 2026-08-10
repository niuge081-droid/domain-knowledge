---
type: source_note
source_kind: synthetic_fixture
source_file: built-in-demo
source_fingerprint: bfd84f10efaebdee0dca135f05acd31fa00c46dc081586a35ab6e295ef8e9799
provider: fixture
generated_by_pipeline: true
review_status: demo_or_user_review_required
---

# Synthetic RAG Retrieval Pipeline

> [!info] Public pipeline output
> This note was generated from an explicit public evidence bundle. Review before reuse.

## Summary

The synthetic lesson separates broad candidate retrieval from precise reranking before grounded generation.

## Core Points

- BM25 can provide a fast lexical candidate set.
- Reranking spends more computation on a smaller candidate set.
- Retrieval-Augmented Generation should expose the selected evidence to the final generation step.

## Canonical Knowledge Anchors

- [[Retrieval-Augmented Generation]]
- [[BM25]]
- [[Reranking]]

## Evidence

- **transcript**: A retrieval-augmented generation workflow first retrieves candidate passages, then reranks a smaller set, and finally supplies the strongest evidence to a generator.
- **ocr**: Query → BM25 candidates → Reranking → Evidence-grounded answer

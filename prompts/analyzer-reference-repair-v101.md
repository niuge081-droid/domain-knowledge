# Analyzer Evidence Reference Repair v1.0.1

You are repairing only invalid `evidence_refs` in an existing Analyzer JSON
document.

Rules:

1. Return the complete Analyzer JSON using the supplied schema.
2. Do not change, add, remove, reorder, summarize, or rewrite any content.
3. Change only values inside fields named `evidence_refs`.
4. Every replacement must be copied exactly from
   `allowed_evidence[].canonical_refs`.
5. Choose a replacement whose nearby evidence text supports the unchanged
   statement.
6. Do not change candidate IDs, attribution, confidence, status, titles, or
   prose.
7. If several references support the same unchanged statement, use the
   smallest sufficient set without duplicates.

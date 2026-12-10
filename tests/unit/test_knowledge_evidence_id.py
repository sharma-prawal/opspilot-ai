"""Knowledge evidence IDs depend on the passage, not on the chunk's row ID (v0.21.1).

Chunk IDs include the document revision, which rises whenever a document's content changes and is restored (the test
suite does this to `opspilot_test`). An evidence ID taken from the chunk ID therefore changed between otherwise
identical benchmark runs and changed the model's prompt.
"""

from __future__ import annotations

from opspilot_agents.nodes import knowledge_evidence_id

HIT = {
    "chunk_id": "0b3b972f-4735-5d1e-9a6c-000000000001",
    "document_id": "0f88453d-75b8-529d-bccf-8f9d5c051f62",
    "document_version": 1,
    "heading_path": "Summary",
    "content": "Payment failures after a ledger column drop.",
    "content_sha256": "a" * 64,
}


def test_the_same_passage_keeps_its_id_across_revisions() -> None:
    later = {**HIT, "chunk_id": "4e6321fe-6df9-5d1e-9a6c-000000000003", "document_version": 3}
    assert knowledge_evidence_id(HIT) == knowledge_evidence_id(later)
    assert knowledge_evidence_id(HIT).startswith("ev-kb-") and len(knowledge_evidence_id(HIT)) == 18


def test_different_passages_documents_or_sections_get_different_ids() -> None:
    ids = {
        knowledge_evidence_id(HIT),
        knowledge_evidence_id({**HIT, "content_sha256": "b" * 64}),
        knowledge_evidence_id({**HIT, "document_id": "11111111-2222-5333-8444-555555555555"}),
        knowledge_evidence_id({**HIT, "heading_path": "Timeline"}),
    }
    assert len(ids) == 4


def test_without_a_passage_hash_the_text_is_hashed() -> None:
    bare = {k: v for k, v in HIT.items() if k != "content_sha256"}
    assert knowledge_evidence_id(bare) == knowledge_evidence_id({**bare, "chunk_id": "other"})
    assert knowledge_evidence_id(bare) != knowledge_evidence_id({**bare, "content": "something else"})

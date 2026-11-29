from hashlib import sha256
from datetime import datetime
from unittest.mock import patch

import chromadb
import pytest
from chromadb.api.models.Collection import Collection

from app.ai_module.document_ingestion import Page, ParsedDocument
from app.config.config import Settings
from app.services.document_workflows import PortalService


class TestEmbeddings:
    __test__ = False

    def __init__(self, size=2):
        self.size = size

    def embed_query(self, text):
        return [1.0] * self.size

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


@pytest.fixture
def index(tmp_path, monkeypatch):
    settings = Settings(storage_dir=tmp_path / "storage", output_dir=tmp_path / "output")
    portal = PortalService(settings)
    store = portal.warehouse
    sid = portal.create_session("owner")["session_id"]
    chroma = chromadb.EphemeralClient(chromadb.Settings(anonymized_telemetry=False))
    monkeypatch.setattr(portal.index, "_client", lambda: chroma)
    monkeypatch.setattr(chroma, "get_max_batch_size", lambda: 1)
    monkeypatch.setattr(portal.index, "embedder", TestEmbeddings())
    try:
        yield portal, store, sid, chroma
    finally:
        if store.path(sid).exists():
            portal.index.delete_session(sid, "owner")


def test_failed_first_ingestion_does_not_publish_and_can_rebuild_with_new_embeddings(index):
    portal, store, sid, _ = index
    doc = ParsedDocument("two_pages.txt", b"First and second pages", [Page(1, "First page"), Page(2, "Second page")])
    upsert = Collection.upsert

    def fail_second_page(collection, **kwargs):
        if kwargs["metadatas"][0]["page"] == 2:
            raise RuntimeError("Interrupted batch")
        return upsert(collection, **kwargs)

    with patch.object(Collection, "upsert", fail_second_page):
        with pytest.raises(RuntimeError, match="Interrupted batch"):
            portal.index.add(sid, "owner", [doc], dataset_key="dataset-a")
    assert store.owned(sid, "owner")["documents"] == []
    assert "dataset_key" not in store.owned(sid, "owner")
    assert not list(store.path(sid).glob("*.txt"))

    portal.index.embedder = TestEmbeddings(size=3)
    assert portal.index.add(sid, "owner", [doc], dataset_key="dataset-a")["added_chunks"] == 2
    manifest = store.owned(sid, "owner")
    assert manifest["dataset_key"] == "dataset-a"
    assert len(manifest["documents"]) == 1
    assert portal.index.has_saved_index(sid, manifest)
    assert len(portal.index.search(sid, "owner", "query")) == 2


def test_partial_update_leaves_existing_index_searchable_and_retry_safe(index):
    portal, store, sid, chroma = index
    original = ParsedDocument("old.txt", b"Existing document", [Page(1, "Existing document")])
    upload = ParsedDocument("new.txt", b"New document", [Page(1, "New page"), Page(2, "Another new page")])
    portal.ingest(sid, "owner", [original])
    manifest = store.owned(sid, "owner")
    upsert = Collection.upsert

    def fail_second_page(collection, **kwargs):
        if kwargs["metadatas"][0]["page"] == 2:
            raise RuntimeError("Interrupted update")
        return upsert(collection, **kwargs)

    with patch.object(Collection, "upsert", fail_second_page):
        with pytest.raises(RuntimeError, match="Interrupted update"):
            portal.ingest(sid, "owner", [upload])
    assert store.owned(sid, "owner") == manifest
    assert [hit["document"] for hit in portal.index.search(sid, "owner", "query")] == ["old.txt"]
    assert portal.ingest(sid, "owner", [upload])["added_chunks"] == 2
    assert portal.ingest(sid, "owner", [upload])["skipped_duplicates"] == 1

    manifest = store.owned(sid, "owner")
    assert portal.index.has_saved_index(sid, manifest)
    collection = chroma.get_collection(portal.index._collection_name(sid), embedding_function=None)
    collection.delete(where={"sha256": manifest["documents"][0]["sha256"]})
    assert not portal.index.has_saved_index(sid, manifest)


def test_dataset_load_publishes_a_reusable_index_for_the_owner(index, monkeypatch):
    portal, store, sid, _ = index
    doc = ParsedDocument("dataset.txt", b"Dataset document", [Page(1, "Dataset document")])
    snapshot = ("dataset-a", {(doc.filename, sha256(doc.content).hexdigest())})
    monkeypatch.setattr(portal.document_ingestion, "dataset_snapshot", lambda: snapshot)
    monkeypatch.setattr(portal.document_ingestion, "load_dataset", lambda: ([doc], [], 1))

    assert portal.ingest_dataset(sid, "owner")["added_documents"] == 1
    assert store.owned(sid, "owner")["dataset_key"] == "dataset-a"
    assert portal.saved_dataset_session("owner")["session_id"] == sid
    assert portal.saved_dataset_session("another-user") is None


def test_session_deletion_removes_current_and_owned_legacy_parsed_copies(index):
    portal, store, sid, _ = index
    doc = ParsedDocument("report.txt", b"Document content", [Page(1, "Document content")])
    portal.ingest(sid, "owner", [doc])
    folder = store.path(sid) / "parsed"
    parsed, = folder.glob("*.json")
    assert store.read_json(parsed)["session_id"] == sid

    timestamp = datetime.fromisoformat(store.owned(sid, "owner")["created_at"]).astimezone()
    legacy = portal.settings.output_dir / timestamp.strftime("%Y-%m-%d_%H-%M-%S_%f")
    store.write_json(legacy / "previous.json", {"session_id": sid})
    store.write_json(legacy / "unrelated.json", {"session_id": "someone else"})
    portal.index.delete_session(sid, "owner")
    assert not parsed.exists()
    assert not (legacy / "previous.json").exists()
    assert (legacy / "unrelated.json").exists()


def test_individual_document_deletion_removes_only_its_index_and_files(index):
    portal, store, sid, chroma = index
    first = ParsedDocument("first.txt", b"First document", [Page(1, "First document")])
    second = ParsedDocument("second.txt", b"Second document", [Page(1, "Second document")])
    portal.ingest(sid, "owner", [first, second])
    manifest = store.owned(sid, "owner")
    first_record = next(item for item in manifest["documents"] if item["name"] == "first.txt")
    source_path = store.path(sid) / f"{first_record['sha256']}.txt"
    parsed_path = (
        store.path(sid) / "parsed" /
        f"first_{first_record['sha256'][:16]}.json"
    )
    assert source_path.exists() and parsed_path.exists()

    portal.index.delete_document(sid, "owner", first_record["sha256"])

    remaining = store.owned(sid, "owner")["documents"]
    assert [item["name"] for item in remaining] == ["second.txt"]
    assert not source_path.exists() and not parsed_path.exists()
    collection = chroma.get_collection(portal.index._collection_name(sid), embedding_function=None)
    assert collection.get(where={"sha256": first_record["sha256"]})["ids"] == []
    assert collection.get(where={"sha256": remaining[0]["sha256"]})["ids"]


def test_retrieval_filters_weak_matches_and_reranks_candidates(index):
    portal, _, sid, _ = index
    doc = ParsedDocument("report.txt", b"Document content", [Page(1, "Document content")])
    portal.ingest(sid, "owner", [doc])
    result = {
        "ids": [["strong", "exact", "weak"]],
        "documents": [["Background material", "Renewal submission deadline", "Renewal submission deadline"]],
        "metadatas": [[{"document": "report.txt", "page": number} for number in (1, 2, 3)]],
        "distances": [[0.22, 0.26, 0.90]],
    }
    with patch.object(Collection, "query", return_value=result) as query:
        hits = portal.index.search(sid, "owner", "Renewal submission deadline", k=2)
    assert [hit["chunk_id"] for hit in hits] == ["exact", "strong"]
    assert query.call_args.kwargs["n_results"] == 6

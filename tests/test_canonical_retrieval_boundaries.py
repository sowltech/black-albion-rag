"""Regression checks for canonical retrieval and tier separation."""
from pathlib import Path
import json
import sys
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from backend.app.main import create_app
from backend.app.retriever import BlackAlbionRetriever
from backend.app.vector_ingest import build_chunks, ingest


def test_checked_in_corpus_excludes_quarantine_and_supplementary_ledgers():
    root = Path(__file__).resolve().parents[1] / "data" / "raw"
    retriever = BlackAlbionRetriever([root])
    assert len(retriever.documents) > 0
    assert {Path(doc["source_file"]).name for doc in retriever.documents} == {
        "black_albion_sites.json", "black_albion_modules.json",
        "black_albion_claims.json", "black_albion_sources.json",
    }
    hits = retriever.search("Ivory Bangle Lady York", include_tiers=["I"])
    assert all("candidate" not in hit.source_file for hit in hits)


def test_query_grounding_handles_ordinary_avebury_questions(monkeypatch):
    root = Path(__file__).resolve().parents[1] / "data" / "raw"
    monkeypatch.setenv("BLACK_ALBION_DATA_DIR", str(root))
    with TestClient(create_app()) as client:
        for question in (
            "Tell me about Avebury",
            "What do we know about Avebury?",
            "What is known about Avebury?",
            "What is the history of Avebury?",
        ):
            response = client.post("/query", json={
                "question": question, "include_tiers": ["I"], "k": 20,
            })
            assert response.status_code == 200
            result = response.json()
            assert any(
                hit["record_id"] == "site_avebury_henge" and hit["tier"] == "I"
                for hit in result["evidence"]
            ), question
            assert "tier_iii_speculative" not in json.dumps(result["evidence"])

        for question in (
            "What do we know about Rhodiumopolis?",
            "What is the history of Rhodiumopolis?",
            "What do we know about Avebury Rhodiumopolis?",
        ):
            response = client.post("/query", json={
                "question": question, "include_tiers": ["I"],
            })
            assert response.status_code == 200
            result = response.json()
            assert result["evidence"] == [], question
            assert "No grounded evidence" in result["answer"]


def _write(root, name, records):
    (root / name).write_text(json.dumps(records), encoding="utf-8")


def test_query_excludes_symbolic_fields_and_filler_only_matches(tmp_path, monkeypatch):
    _write(tmp_path, "black_albion_sites.json", [{
        "id": "site_test", "tier": "I", "name": "Archive Fort",
        "summary": "This is documentary evidence for Archive Fort.",
        "tier_iii_speculative": {"lens": "Emberchant"},
    }, {
        "id": "site_bad", "tier": "I", "name": "Hidden Leads",
        "candidate_id": "unreviewed", "summary": "Candidateword",
    }])
    _write(tmp_path, "black_albion_candidate_claims.json", [
        {"name": "Ivory Bangle Lady", "candidate_id": "unverified"},
    ])
    monkeypatch.setenv("BLACK_ALBION_DATA_DIR", str(tmp_path))
    with TestClient(create_app()) as client:
        def query(question, tiers):
            response = client.post("/query", json={"question": question, "include_tiers": tiers})
            assert response.status_code == 200
            return response.json()

        positive = query("What is the evidence for Archive Fort?", ["I"])
        assert positive["evidence_count"] == 1
        assert "Emberchant" not in json.dumps(positive)
        assert "tier_iii_speculative" not in positive["evidence"][0]["metadata"]

        for question in (
            "Ivory Bangle Lady",
            "What is the evidence for QZXNV Rhodiumopolis?",
            "Archive Rhodiumopolis",
            "Emberchant",
            "Candidateword",
        ):
            result = query(question, ["I"])
            assert result["evidence"] == []
            assert "No grounded evidence" in result["answer"]

        symbolic = query("Emberchant", ["III"])
        assert symbolic["evidence"][0]["tier"] == "III"
        assert "Speculative / mythic lens" in symbolic["answer"]
        assert "Emberchant" in symbolic["answer"]
        assert query("Archive Fort", [])["evidence"] == []


def test_vector_chunks_share_corpus_and_tier_boundaries(tmp_path):
    _write(tmp_path, "black_albion_modules.json", [{
        "module_id": "T-1", "name": "Archive Fort",
        "tier_i_evidence": {"summary": "Parchment record"},
        "tier_ii_interpretation": {"summary": "Trade corridor"},
        "tier_iii_speculative_logic": {"summary": "Emberchant"},
    }])
    _write(tmp_path, "black_albion_candidate_claims.json", [
        {"title": "Quarantine token", "tier": "I", "candidate_id": "c-1"},
    ])
    documents, meta, ids = build_chunks(tmp_path)
    assert len(documents) == len(set(ids)) == 3
    assert all("Quarantine token" not in chunk for chunk in documents)
    assert {entry["tier"]: "Emberchant" in chunk for entry, chunk in zip(meta, documents)} == {
        "I": False, "II": False, "III": True,
    }


def test_unclassified_records_are_not_in_default_evidence(tmp_path):
    _write(tmp_path, "black_albion_claims.json", [
        {"claim_id": "claim_unknown", "tier": "IV", "title": "Unknownclassification"},
        {"claim_id": "claim_missing", "title": "Missingclassification"},
        {"claim_id": "claim_archival", "tier": "ARCHIVAL_LEDGER", "title": "Knownclassification"},
    ])
    retriever = BlackAlbionRetriever([tmp_path])
    assert not retriever.search("Unknownclassification", include_tiers=["I"])
    assert not retriever.search("Missingclassification", include_tiers=["I"])
    assert retriever.search("Knownclassification", include_tiers=["I"])[0].record_id == "claim_archival"
    _, _, ids = build_chunks(tmp_path)
    assert ids == ["black_albion_claims.json:I:claim_archival"]


def test_vector_refresh_prunes_removed_evidence_and_preserves_index_on_empty_input(
    tmp_path, monkeypatch
):
    config = tmp_path / "raw"
    config.mkdir()
    events = []
    ids = {"old-indexed-entry"}

    def upsert(**payload):
        events.append("upsert")
        ids.update(payload["ids"])

    def delete(**payload):
        events.append("prune")
        ids.difference_update(payload["ids"])

    collection = SimpleNamespace(upsert=upsert, get=lambda **_: {"ids": list(ids)}, delete=delete)
    client = SimpleNamespace(get_or_create_collection=lambda **_: collection)
    monkeypatch.setitem(sys.modules, "chromadb", SimpleNamespace(PersistentClient=lambda **_: client))
    monkeypatch.setitem(
        sys.modules, "chromadb.utils",
        SimpleNamespace(embedding_functions=SimpleNamespace(DefaultEmbeddingFunction=object)),
    )

    _write(config, "black_albion_sites.json", [
        {"id": "site_current", "name": "Current Place", "tier": "I"},
    ])
    assert ingest(config, tmp_path / "vector") == 1
    assert events == ["upsert", "prune"]
    assert ids == {"black_albion_sites.json:I:site_current"}

    _write(config, "black_albion_sites.json", [])
    with pytest.raises(ValueError, match="not refreshed"):
        ingest(config, tmp_path / "vector")
    assert events == ["upsert", "prune"]
    assert ids == {"black_albion_sites.json:I:site_current"}

    (config / "black_albion_claims.json").write_text("{invalid", encoding="utf-8")
    _write(config, "black_albion_sites.json", [
        {"id": "site_different", "name": "Another Place", "tier": "I"},
    ])
    with pytest.raises(ValueError, match="Cannot read canonical ledger"):
        ingest(config, tmp_path / "vector")
    assert events == ["upsert", "prune"]
    assert ids == {"black_albion_sites.json:I:site_current"}

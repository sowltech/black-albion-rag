"""Local lexical retriever over Black Albion JSON evidence ledgers.

Local-first: no network calls, no paid APIs. Uses BM25-lite token overlap +
phrase bonus so the repo runs out-of-the-box without external dependencies.
A vector backend can be layered on top via ``vector_ingest.py`` when wanted.
"""
from __future__ import annotations

import json
import pickle
import re
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

WORD_RE = re.compile(r"[A-Za-z0-9']+")

VALID_TIERS = {"I", "II", "III"}
_CANONICAL_LEDGERS = frozenset(
    f"{prefix}{kind}.json"
    for prefix in ("black_albion_", "")
    for kind in ("sites", "claims", "modules", "sources")
)
# These words describe the question, not the historical entity being sought.
_QUERY_FILLER = frozenset("""
a about all an and are as at be been by can could describe did do does evidence
explain find for from give had has have how i important in information is it
me of on or please proof record records remained say show source sources tell
than that the their there these they this to was were what when where which
who why will with would you
""".split())
# Strip complete leading question frames, not subject words such as "history"
# from arbitrary positions. Unknown subjects still face the overlap guard.
_QUERY_FRAME_RE = re.compile(
    r"^(?:please\s+)?(?:what\s+(?:do\s+(?:we|you)\s+know|is\s+known)\s+about"
    r"|what\s+is\s+the\s+history\s+of)\s+",
    re.IGNORECASE,
)
_TIER_FIELDS = (("tier_iii_", "III"), ("tier_ii_", "II"), ("tier_i_", "I"))


def _for_tier(value: Any, tier: str) -> Any:
    """Project tier-specific fields before scoring and serialisation."""
    if isinstance(value, dict):
        return {
            key: _for_tier(item, tier)
            for key, item in value.items()
            if all(not key.lower().startswith(prefix) or owner == tier
                   for prefix, owner in _TIER_FIELDS)
        }
    if isinstance(value, list):
        return [_for_tier(item, tier) for item in value]
    return value


def _evidence_view(record: Dict[str, Any], tier: str) -> Dict[str, Any]:
    view = _for_tier(record, tier)
    # Tier I routes use neutral place and time selectors, not mixed-tier tags.
    if tier == "I" and isinstance(view.get("routing"), dict):
        view["routing"] = {
            key: view["routing"][key] for key in ("places", "periods")
            if key in view["routing"]
        }
    return view


@dataclass(frozen=True)
class RetrievedEvidence:
    """A retrieved evidence record with provenance + tier."""

    source_file: str
    record_id: Optional[str]
    title: str
    tier: str
    score: float
    excerpt: str
    metadata: Dict[str, Any] = field(default_factory=dict)


def _tokens(text: str) -> set[str]:
    return {token.lower() for token in WORD_RE.findall(text)}


def _coerce_tier(value: Any) -> Optional[str]:
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in VALID_TIERS:
            return upper
        # Allow legacy tier names from earlier ledgers.
        mapping = {
            "ARCHIVAL_LEDGER": "I",
            "ARCHIVAL_BASELINE": "I",
            "SCHOLARLY": "II",
            "INTERPRETATION": "II",
            "SPECULATIVE": "III",
            "MYTHIC": "III",
        }
        if upper in mapping:
            return mapping[upper]
    return None


def _first_present(record: Dict[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        value = record.get(key)
        if value not in (None, ""):
            return str(value)
    return ""


def _field_contains(value: Any, needle: str) -> bool:
    needle = needle.lower()
    if isinstance(value, str):
        return needle in value.lower()
    if isinstance(value, list):
        return any(_field_contains(item, needle) for item in value)
    if isinstance(value, dict):
        return any(_field_contains(item, needle) for item in value.values())
    if value is None:
        return False
    return needle in str(value).lower()


def _module_tier_text(record: Dict[str, Any], tier: str) -> str:
    if tier == "I":
        return _record_text(
            {
                "name": record.get("name"),
                "module_id": record.get("module_id"),
                "site_id": record.get("site_id"),
                "region": record.get("region"),
                "nearest_place": record.get("nearest_place"),
                "county": record.get("county"),
                "period": record.get("period"),
                "layer_0_geology": record.get("layer_0_geology"),
                "tier_i_evidence": record.get("tier_i_evidence"),
                "routing": record.get("routing"),
            }
        )
    if tier == "II":
        return _record_text(
            {
                "name": record.get("name"),
                "module_id": record.get("module_id"),
                "site_id": record.get("site_id"),
                "region": record.get("region"),
                "nearest_place": record.get("nearest_place"),
                "county": record.get("county"),
                "period": record.get("period"),
                "tier_ii_interpretation": record.get("tier_ii_interpretation"),
                "routing": record.get("routing"),
            }
        )
    return _record_text(
        {
            "name": record.get("name"),
            "module_id": record.get("module_id"),
            "site_id": record.get("site_id"),
            "region": record.get("region"),
            "nearest_place": record.get("nearest_place"),
            "county": record.get("county"),
            "period": record.get("period"),
            "tier_iii_speculative_logic": record.get("tier_iii_speculative_logic"),
            "routing": record.get("routing"),
        }
    )


def _record_text(record: Dict[str, Any]) -> str:
    """Flatten a record into a single text blob for lexical scoring."""
    pieces: List[str] = []

    def _walk(value: Any) -> None:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped:
                pieces.append(stripped)
        elif isinstance(value, list):
            for item in value:
                _walk(item)
        elif isinstance(value, dict):
            for sub in value.values():
                _walk(sub)
        elif value is not None:
            pieces.append(str(value))

    for key in (
        "title",
        "name",
        "module_id",
        "site_id",
        "claim_id",
        "claim_text",
        "summary",
        "description",
        "region",
        "nearest_place",
        "county",
        "period",
        "themes",
        "claims",
        "routing",
        "layer_0_geology",
        "tier_i_evidence",
        "tier_ii_interpretation",
        "tier_i_enclosure_evidence",
        "tier_iii_speculative",
        "tier_iii_speculative_logic",
        "source",
        "endpoint",
    ):
        if key in record:
            _walk(record[key])

    # Fall back to a full walk for unknown shapes.
    if not pieces:
        _walk(record)

    return " ".join(pieces)


class BlackAlbionRetriever:
    """Loads JSON ledgers from one or more data directories and ranks records."""

    def __init__(
        self,
        data_dirs: Sequence[Path],
        cache_path: Optional[Path] = None,
        *,
        strict_read: bool = False,
    ) -> None:
        self.data_dirs = [Path(d) for d in data_dirs]
        self.cache_path = Path(cache_path) if cache_path else None
        self._strict_read = strict_read
        self.documents: List[Dict[str, Any]] = []
        self._load_documents()
        if self.cache_path is not None:
            self._refresh_cache()

    # ----- Loading -----------------------------------------------------------

    def _load_documents(self) -> None:
        self.documents = []
        for data_dir in self.data_dirs:
            if not data_dir.exists() or not data_dir.is_dir():
                continue
            for json_path in sorted(data_dir.glob("*.json")):
                # Research intake, quarantine and supplementary ledgers are
                # deliberately not part of the canonical retrieval corpus.
                if json_path.name not in _CANONICAL_LEDGERS:
                    continue
                try:
                    payload = json.loads(json_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    if self._strict_read:
                        raise ValueError(f"Cannot read canonical ledger {json_path}") from exc
                    continue
                self._ingest_payload(json_path, payload)

    def _ingest_payload(self, source_path: Path, payload: Any) -> None:
        records: Iterable[Dict[str, Any]]
        if isinstance(payload, list):
            records = (r for r in payload if isinstance(r, dict))
        elif isinstance(payload, dict):
            # Allow {"records": [...]} or {"sites": [...]} envelopes.
            for key in ("records", "sites", "claims", "sources", "timeline", "items"):
                inner = payload.get(key)
                if isinstance(inner, list):
                    records = (r for r in inner if isinstance(r, dict))
                    break
            else:
                records = [payload]
        else:
            return

        for record in records:
            if "candidate_id" in record or "candidate_claims" in record:
                continue
            if record.get("module_id") and record.get("tier_i_evidence"):
                self._ingest_module_record(source_path, record)
                continue
            tier = _coerce_tier(
                record.get("tier") or record.get("source_tier") or record.get("evidence_tier")
            )
            # An unclassified record cannot be assumed to be archival evidence.
            if tier is None:
                continue
            evidence_view = _evidence_view(record, tier)
            text = _record_text(evidence_view)
            if not text:
                continue
            self.documents.append(
                {
                    "source_file": str(source_path),
                    "record_id": _first_present(
                        record, ("id", "claim_id", "module_id", "site_id", "source_id")
                    ),
                    "tier": tier,
                    "text": text,
                    "metadata": record,
                    "evidence_view": evidence_view,
                }
            )
            # Retain site symbolism for explicit Tier III queries only.
            if source_path.name in ("sites.json", "black_albion_sites.json") and tier != "III":
                symbolic_fields = {
                    key: value for key, value in record.items() if key.startswith("tier_iii_")
                }
                if symbolic_fields:
                    symbolic = _evidence_view({
                        key: record[key] for key in ("id", "title", "name", "region", "nearest_place")
                        if key in record
                    } | symbolic_fields | {"tier": "III"}, "III")
                    self.documents.append({
                        "source_file": str(source_path),
                        "record_id": _first_present(record, ("id", "site_id")),
                        "tier": "III",
                        "text": _record_text(symbolic),
                        "metadata": record,
                        "evidence_view": symbolic,
                    })

    def _ingest_module_record(self, source_path: Path, record: Dict[str, Any]) -> None:
        for tier in ("I", "II", "III"):
            metadata_view = _evidence_view(record, tier)
            metadata_view["retrieved_tier"] = tier
            text = _module_tier_text(metadata_view, tier)
            if not text:
                continue
            metadata = dict(record)
            metadata["retrieved_tier"] = tier
            self.documents.append(
                {
                    "source_file": str(source_path),
                    "record_id": str(record.get("module_id") or ""),
                    "tier": tier,
                    "text": text,
                    "metadata": metadata,
                    "evidence_view": metadata_view,
                }
            )

    # ----- Cache -------------------------------------------------------------

    def _signature(self) -> str:
        payload = [(d["source_file"], d["text"]) for d in self.documents]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return sha256(raw).hexdigest()

    def _refresh_cache(self) -> None:
        assert self.cache_path is not None
        signature = self._signature()
        if self.cache_path.exists():
            try:
                cached = pickle.loads(self.cache_path.read_bytes())
                if cached.get("signature") == signature:
                    return
            except (OSError, pickle.UnpicklingError, EOFError):
                pass
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_bytes(
            pickle.dumps({"signature": signature, "documents": self.documents})
        )

    def rebuild_cache(self) -> None:
        self._load_documents()
        if self.cache_path is not None:
            self._refresh_cache()

    # ----- Search ------------------------------------------------------------

    def search(
        self,
        query: str,
        k: int = 5,
        include_tiers: Optional[Sequence[str]] = None,
        filters: Optional[Dict[str, Any]] = None,
        require_grounded_match: bool = False,
    ) -> List[RetrievedEvidence]:
        query = (query or "").strip()
        if not query:
            return []

        tier_filter = {t.upper() for t in include_tiers} if include_tiers is not None else VALID_TIERS
        subject_query = _QUERY_FRAME_RE.sub("", query, count=1) if require_grounded_match else query
        query_tokens = _tokens(subject_query)
        if require_grounded_match:
            query_tokens -= _QUERY_FILLER
        if not tier_filter or not query_tokens:
            return []

        scored: List[RetrievedEvidence] = []
        query_lower = query.lower()
        subject_lower = subject_query.lower().rstrip("?.!").rstrip()
        # A multi-word prose question needs at least two meaningful matches,
        # and at least half its meaningful words, in one evidence record.
        min_overlap = 1
        if require_grounded_match and len(query_tokens) > 1:
            min_overlap = max(2, (len(query_tokens) + 1) // 2)
        for doc in self.documents:
            if doc["tier"] not in tier_filter:
                continue
            if filters and not self._matches_filters(doc, filters):
                continue
            text = doc["text"]
            overlap = len(query_tokens & _tokens(text))
            if overlap < min_overlap:
                continue
            phrase = subject_lower if require_grounded_match else query_lower
            phrase_bonus = 1.5 if phrase and phrase in text.lower() else 0.0
            score = float(overlap) + phrase_bonus
            if score <= 0:
                continue
            metadata = doc["evidence_view"]
            if query_lower in {
                str(metadata.get(key, "")).lower()
                for key in ("id", "source_id", "record_id", "module_id", "claim_id", "site_id")
            }:
                score += 2
            title = str(
                metadata.get("title")
                or metadata.get("name")
                or metadata.get("source")
                or metadata.get("id")
                or "Untitled"
            )
            scored.append(
                RetrievedEvidence(
                    source_file=doc["source_file"],
                    record_id=doc["record_id"] or None,
                    title=title,
                    tier=doc["tier"],
                    score=score,
                    excerpt=text[:320],
                    metadata=metadata,
                )
            )

        scored.sort(key=lambda item: item.score, reverse=True)
        return scored[:k]

    def _matches_filters(self, doc: Dict[str, Any], filters: Dict[str, Any]) -> bool:
        metadata = doc["evidence_view"]
        field_map = {
            "module_id": metadata.get("module_id"),
            "site_id": metadata.get("site_id") or metadata.get("id"),
            "county": metadata.get("county"),
            "nearest_place": metadata.get("nearest_place"),
            "period": metadata.get("period"),
            "tier": doc.get("tier"),
            "theme": metadata.get("themes") or (metadata.get("routing") or {}).get("themes"),
            "geology": metadata.get("layer_0_geology"),
            "hydrology": metadata.get("layer_0_geology", {}).get("hydrology_metrics")
            or metadata.get("layer_0_geology", {}).get("hydrology"),
            "route": metadata.get("routing"),
            "place": metadata.get("routing", {}).get("places")
            or metadata.get("nearest_place")
            or metadata.get("name"),
        }
        for key, expected in filters.items():
            if expected in (None, "", []):
                continue
            field_value = field_map.get(key)
            values = expected if isinstance(expected, list) else [expected]
            if not any(_field_contains(field_value, str(value)) for value in values):
                return False
        return True

    def modules(self) -> List[Dict[str, Any]]:
        seen: set[str] = set()
        modules: List[Dict[str, Any]] = []
        for doc in self.documents:
            metadata = doc["metadata"]
            module_id = metadata.get("module_id")
            if not module_id or module_id in seen:
                continue
            seen.add(str(module_id))
            modules.append(metadata)
        return sorted(modules, key=lambda item: str(item.get("module_id", "")))

    def sites(self) -> List[Dict[str, Any]]:
        seen: set[str] = set()
        sites: List[Dict[str, Any]] = []
        for doc in self.documents:
            metadata = doc["metadata"]
            if str(metadata.get("claim_id") or metadata.get("id") or "").startswith("claim_"):
                continue
            site_id = metadata.get("site_id") or metadata.get("id")
            if not site_id or str(site_id) in seen:
                continue
            seen.add(str(site_id))
            sites.append(metadata)
        return sorted(sites, key=lambda item: str(item.get("site_id") or item.get("id") or ""))

    def claims(self, module_id: Optional[str] = None, tier: Optional[str] = None) -> List[Dict[str, Any]]:
        claims: List[Dict[str, Any]] = []
        seen: set[str] = set()
        tier_filter = tier.upper() if tier else None
        for doc in self.documents:
            metadata = doc["metadata"]
            claim_id = metadata.get("claim_id") or metadata.get("id")
            if not claim_id or not str(claim_id).startswith("claim_"):
                continue
            if str(claim_id) in seen:
                continue
            if module_id and metadata.get("module_id") != module_id:
                continue
            if tier_filter and _coerce_tier(metadata.get("tier")) != tier_filter:
                continue
            seen.add(str(claim_id))
            claims.append(metadata)
        return sorted(claims, key=lambda item: str(item.get("claim_id") or item.get("id") or ""))

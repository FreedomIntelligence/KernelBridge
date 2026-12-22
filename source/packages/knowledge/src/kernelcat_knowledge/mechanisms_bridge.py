"""Bridge between kernelcat_knowledge wiki records and kernelbridge_core mechanisms."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Mapping, Sequence


def _ensure_kernelbridge_core() -> Any:
    try:
        import kernelbridge_core
        return kernelbridge_core
    except ImportError:
        # Discover sibling checkout package without hardcoding any host path.
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidate = parent / "packages" / "kernelbridge_core" / "src"
            if (candidate / "kernelbridge_core" / "__init__.py").is_file():
                if str(candidate) not in sys.path:
                    sys.path.insert(0, str(candidate))
                import kernelbridge_core
                return kernelbridge_core
        raise


def wiki_cards_to_rule_store(
    cards: Sequence[Mapping[str, Any]],
    *,
    version: int = 0,
) -> Any:
    """Convert wiki/knowledge card payloads into a fingerprint-indexed kernelbridge_core.RuleStore."""
    kb_core = _ensure_kernelbridge_core()
    entries = []
    for idx, card in enumerate(cards):
        rule_id = str(card.get("rule_id") or card.get("entry_id") or card.get("id") or f"WIKI-{idx + 1:03d}")
        key = str(card.get("key") or card.get("slug") or rule_id).lower()
        guidance = str(card.get("guidance") or card.get("statement") or card.get("summary") or card.get("title") or "")
        entries.append(
            kb_core.RuleEntry.from_dict(
                {
                    "rule_id": rule_id,
                    "key": key,
                    "guidance": guidance,
                    "platform": card.get("platform", "any"),
                    "bottleneck": card.get("bottleneck", "unknown"),
                    "kind": card.get("kind", "technique"),
                    "status": card.get("status", "candidate"),
                    "mechanism_family": card.get("mechanism_family", ""),
                    "before_fingerprint": card.get("before_fingerprint") or {},
                    "after_fingerprint": card.get("after_fingerprint") or {},
                    "scope": card.get("scope") or {},
                    "exclusions": card.get("exclusions") or [],
                    "sigma_score": float(card.get("sigma_score", 1.0)),
                    "guard": card.get("guard", ""),
                    "apis": card.get("apis") or [],
                    "diff_patterns": card.get("diff_patterns") or [],
                    "support": card.get("support") or [],
                    "contradict": card.get("contradict") or [],
                    "reward_summary": card.get("reward_summary") or {},
                }
            )
        )
    return kb_core.RuleStore(version=version, entries=entries)


def rank_wiki_cards_by_fingerprint(
    cards: Sequence[Mapping[str, Any]],
    query_fingerprint: Mapping[str, float],
    *,
    platform: str = "any",
    shape_ranges: Mapping[str, Any] | None = None,
    bottleneck: str = "unknown",
    top_k: int = 5,
    in_run_regressed_ids: Sequence[str] | None = None,
    vector_mode: str = "coverage_weighted",
) -> dict[str, Any]:
    """Rank wiki cards using KernelBridge's Eq. (10)/(11) fingerprint retrieval and exclusion filtering."""
    store = wiki_cards_to_rule_store(cards)
    res = store.retrieve(
        query_fingerprint,
        platform=platform,
        shape_ranges=shape_ranges,
        bottleneck=bottleneck,
        top_k=top_k,
        in_run_regressed_ids=in_run_regressed_ids,
        vector_mode=vector_mode,
    )
    return {
        "selected": [e.to_dict() for e in res.selected],
        "scores": res.scores,
        "skipped": res.skipped,
        "vector_mode": res.vector_mode,
    }


def curate_wiki_cards_from_records(
    cards: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    *,
    version: int = 0,
    min_support_ops: int = 2,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run code-diff verified 4-way curation (Add/Strengthen/Narrow/Retire) on wiki card payloads."""
    kb_core = _ensure_kernelbridge_core()
    store = wiki_cards_to_rule_store(cards, version=version)
    exec_records = [kb_core.ExecutionRecord.from_dict(r) for r in records]
    next_store, report = kb_core.curate_knowledge_base(store, exec_records, min_support_ops=min_support_ops)
    return next_store.to_dict(), report.to_dict()

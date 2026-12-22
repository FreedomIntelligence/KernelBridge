"""Code-diff verified offline knowledge curation (K_v -> K_{v+1}, Eq. 11 & Section 4.2)."""
from __future__ import annotations

import copy
import difflib
import math
import re
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Sequence

from kernelbridge_core.context import (
    RuleEntry,
    RuleStore,
    normalize_shape_ranges,
    scope_contains,
    scope_union,
)
from kernelbridge_core.fingerprint import average_fingerprint_vectors, normalize_tag

_STOP_TOKENS = frozenset(
    {
        "kernel", "code", "change", "update", "opt", "optimize", "fast", "use", "using",
        "with", "for", "the", "and", "from", "into", "over", "under", "data", "value",
    }
)


@dataclass(frozen=True)
class ExecutionRecord:
    """Verified hardware execution transition e in E_v pairing code edit, fingerprints, and speedup."""

    record_id: str
    op_id: str
    platform: str
    before_source: dict[str, str] | str
    after_source: dict[str, str] | str
    before_fingerprint: dict[str, float]
    after_fingerprint: dict[str, float]
    speedup_ratio: float  # > 1.0 means improvement over parent anchor; < 1.0 means regression
    passed: bool = True
    scope: dict[str, list[float]] = field(default_factory=dict)
    cited_rule_ids: tuple[str, ...] = ()
    technique_tags: tuple[str, ...] = ()
    bottleneck: str = "unknown"
    failure_kind: str = ""
    guidance_hint: str = ""
    diff_patterns: tuple[str, ...] = ()

    def normalized_sources(self) -> tuple[dict[str, str], dict[str, str]]:
        b = {"kernel.py": self.before_source} if isinstance(self.before_source, str) else dict(self.before_source)
        a = {"kernel.py": self.after_source} if isinstance(self.after_source, str) else dict(self.after_source)
        return b, a

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ExecutionRecord:
        return cls(
            record_id=str(data["record_id"]),
            op_id=str(data["op_id"]),
            platform=str(data.get("platform") or "any"),
            before_source=data.get("before_source") or {},
            after_source=data.get("after_source") or {},
            before_fingerprint=dict(data.get("before_fingerprint") or {}),
            after_fingerprint=dict(data.get("after_fingerprint") or {}),
            speedup_ratio=float(data.get("speedup_ratio", 1.0)),
            passed=bool(data.get("passed", True)),
            scope=normalize_shape_ranges(data.get("scope") or {}),
            cited_rule_ids=tuple(str(x) for x in (data.get("cited_rule_ids") or ())),
            technique_tags=tuple(normalize_tag(x) for x in (data.get("technique_tags") or ()) if normalize_tag(x)),
            bottleneck=str(data.get("bottleneck") or "unknown"),
            failure_kind=str(data.get("failure_kind") or ""),
            guidance_hint=str(data.get("guidance_hint") or ""),
            diff_patterns=tuple(str(x) for x in (data.get("diff_patterns") or ())),
        )


@dataclass(frozen=True)
class DiffVerificationResult:
    """Evidence returned by code-diff adoption check."""

    adopted: bool
    matched_signals: list[str]
    unified_diff: str
    added_lines: int
    removed_lines: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_unified_diff(
    before_source: Mapping[str, str] | str,
    after_source: Mapping[str, str] | str,
) -> tuple[str, list[str], list[str]]:
    before_map = {"kernel.py": before_source} if isinstance(before_source, str) else dict(before_source)
    after_map = {"kernel.py": after_source} if isinstance(after_source, str) else dict(after_source)
    chunks: list[str] = []
    added: list[str] = []
    removed: list[str] = []
    for rel in sorted(set(before_map) | set(after_map)):
        b_lines = before_map.get(rel, "").splitlines(keepends=True)
        a_lines = after_map.get(rel, "").splitlines(keepends=True)
        if b_lines == a_lines:
            continue
        diff_lines = list(difflib.unified_diff(b_lines, a_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
        if not diff_lines:
            continue
        chunks.append("".join(diff_lines))
        for line in diff_lines:
            if line.startswith("+") and not line.startswith("+++"):
                added.append(line[1:])
            elif line.startswith("-") and not line.startswith("---"):
                removed.append(line[1:])
    return "\n".join(chunks), added, removed


def verify_code_diff_adoption(
    before_source: Mapping[str, str] | str,
    after_source: Mapping[str, str] | str,
    rule: RuleEntry,
) -> DiffVerificationResult:
    """Verify from actual code diff that the candidate truly implemented the retrieved rule."""
    diff_text, added_lines, removed_lines = compute_unified_diff(before_source, after_source)
    if not added_lines and not removed_lines:
        return DiffVerificationResult(False, [], diff_text, 0, 0)
    added_blob = "\n".join(added_lines)
    added_lower = added_blob.lower()
    matched: list[str] = []

    # 1. Explicit regex diff patterns attached to the rule
    for pat in rule.diff_patterns:
        if pat and re.search(pat, added_blob, flags=re.IGNORECASE):
            matched.append(f"pattern:{pat}")

    # 2. Declared APIs present in added/modified code lines
    for api in rule.apis:
        if api and api.lower() in added_lower:
            matched.append(f"api:{api}")

    # 3. Concrete mechanism tokens from rule key / mechanism_family (excluding generic stop words)
    if not matched:
        raw_tokens = re.findall(r"[a-z0-9]+", f"{rule.key} {rule.mechanism_family}".lower())
        meaningful = [t for t in dict.fromkeys(raw_tokens) if len(t) >= 4 and t not in _STOP_TOKENS]
        token_hits = [t for t in meaningful if t in added_lower]
        # Require at least 2 distinct mechanism tokens (or all tokens if only 1 exists) to prevent accidental hits
        needed = 1 if len(meaningful) == 1 else 2
        if len(token_hits) >= needed:
            matched.extend(f"token:{t}" for t in token_hits)

    return DiffVerificationResult(
        adopted=bool(matched),
        matched_signals=matched,
        unified_diff=diff_text,
        added_lines=len(added_lines),
        removed_lines=len(removed_lines),
    )


def _update_rule_stats(
    entry: RuleEntry,
    *,
    before_fp: Mapping[str, float] | None,
    after_fp: Mapping[str, float] | None,
    effect: float | None,
    positive: bool,
) -> None:
    if before_fp:
        vecs = [entry.before_fingerprint, before_fp] if entry.before_fingerprint else [before_fp]
        entry.before_fingerprint = average_fingerprint_vectors(vecs)
    if after_fp:
        vecs = [entry.after_fingerprint, after_fp] if entry.after_fingerprint else [after_fp]
        entry.after_fingerprint = average_fingerprint_vectors(vecs)
    summary = dict(entry.reward_summary)
    pos = int(summary.get("positive_count", 0)) + (1 if positive else 0)
    neg = int(summary.get("negative_count", 0)) + (0 if positive else 1)
    count = int(summary.get("effect_count", 0))
    log_sum = float(summary.get("log_effect_sum", 0.0))
    if effect is not None and math.isfinite(effect) and effect > 0.0:
        log_sum += math.log(float(effect))
        count += 1
        mean_eff = math.exp(log_sum / float(count))
        summary["last_effect"] = round(float(effect), 4)
        summary["mean_effect"] = round(mean_eff, 4)
        entry.sigma_score = round(mean_eff, 4)
    summary["positive_count"] = pos
    summary["negative_count"] = neg
    summary["effect_count"] = count
    summary["log_effect_sum"] = round(log_sum, 6)
    entry.reward_summary = summary


def narrow_rule_scope(entry: RuleEntry) -> bool:
    """Append counterexample exclusions to X_e and tighten positive scope hull."""
    neg_scopes = [ev.get("scope") for ev in entry.contradict if isinstance(ev.get("scope"), dict) and ev.get("scope")]
    pos_scopes = [ev.get("scope") for ev in entry.support if isinstance(ev.get("scope"), dict) and ev.get("scope")]
    if not neg_scopes:
        return False
    changed = False
    for neg in neg_scopes:
        if neg and not any(scope_contains(ex, neg) for ex in entry.exclusions):
            entry.exclusions.append(normalize_shape_ranges(neg))
            changed = True
    if not pos_scopes:
        return changed
    pos_hull: dict[str, list[float]] = {}
    for ps in pos_scopes:
        pos_hull = scope_union(pos_hull, ps)
    guard_clauses: list[str] = []
    for dim, p_bounds in sorted(pos_hull.items()):
        p_lo, p_hi = p_bounds
        cur = entry.scope.get(dim, [p_lo, p_hi])
        new_lo, new_hi = max(float(cur[0]), p_lo), min(float(cur[1]), p_hi)
        for neg in neg_scopes:
            nb = neg.get(dim)
            if not isinstance(nb, (list, tuple)) or len(nb) != 2:
                continue
            n_lo, n_hi = float(nb[0]), float(nb[1])
            if n_hi < p_lo and new_lo < p_lo:
                new_lo = p_lo
            elif n_lo > p_hi and new_hi > p_hi:
                new_hi = p_hi
            elif n_lo <= new_lo < n_hi < new_hi and p_hi > n_hi:
                new_lo = n_hi
            elif new_lo < n_lo < new_hi <= n_hi and p_lo < n_lo:
                new_hi = n_lo
        if new_lo <= new_hi and [new_lo, new_hi] != list(entry.scope.get(dim, [])):
            entry.scope[dim] = [new_lo, new_hi]
            guard_clauses.append(f"{dim} in [{new_lo:g}, {new_hi:g}]")
            changed = True
    if guard_clauses:
        clause = "narrowed_scope(" + "; ".join(guard_clauses[:4]) + ")"
        if clause not in entry.guard:
            entry.guard = f"{entry.guard} | {clause}".strip(" |") if entry.guard else clause
    return changed


@dataclass
class CurationReport:
    """Audit summary of K_v -> K_{v+1} offline knowledge curation."""

    from_version: int
    to_version: int
    added: list[str] = field(default_factory=list)
    strengthened: list[str] = field(default_factory=list)
    narrowed: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    unverified_citations: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _next_rule_id(entries: Sequence[RuleEntry], prefix: str = "KB") -> str:
    pat = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    max_num = 0
    existing = {e.rule_id for e in entries}
    for eid in existing:
        m = pat.match(eid)
        if m:
            max_num = max(max_num, int(m.group(1)))
    num = max_num + 1
    while f"{prefix}-{num:03d}" in existing:
        num += 1
    return f"{prefix}-{num:03d}"


def curate_knowledge_base(
    store: RuleStore,
    records: Sequence[ExecutionRecord],
    *,
    min_support_ops: int = 2,
    min_gain_ratio: float = 1.03,
    max_regress_ratio: float = 0.97,
    retire_neg_threshold: int = 2,
) -> tuple[RuleStore, CurationReport]:
    """Perform code-diff verified 4-way update K_{v+1} = U(K_v, E_v): Add, Strengthen, Narrow, Retire."""
    next_store = RuleStore(version=store.version + 1, entries=copy.deepcopy(store.entries))
    report = CurationReport(from_version=store.version, to_version=next_store.version)
    touched: set[str] = set()

    for rec in records:
        before_map, after_map = rec.normalized_sources()
        diff_text, added_lines, removed_lines = compute_unified_diff(before_map, after_map)
        has_diff = bool(added_lines or removed_lines)
        is_positive = rec.passed and rec.speedup_ratio >= min_gain_ratio
        is_negative = (not rec.passed) or (rec.speedup_ratio <= max_regress_ratio)

        # 1. Verify cited existing rules via code diff before crediting or penalizing them.
        verified_cited_ids: set[str] = set()
        for rid in rec.cited_rule_ids:
            entry = next_store.get(rid)
            if entry is None:
                continue
            check = verify_code_diff_adoption(before_map, after_map, entry)
            if not check.adopted:
                report.unverified_citations.append(
                    {
                        "record_id": rec.record_id,
                        "op_id": rec.op_id,
                        "rule_id": rid,
                        "reason": "no_code_diff_evidence",
                    }
                )
                continue
            verified_cited_ids.add(rid)
            ev = {
                "record_id": rec.record_id,
                "op_id": rec.op_id,
                "speedup_ratio": round(rec.speedup_ratio, 4),
                "passed": rec.passed,
                "scope": normalize_shape_ranges(rec.scope),
                "matched_signals": check.matched_signals,
            }
            if is_positive:
                entry.support.append(ev)
                if rec.scope:
                    entry.scope = scope_union(entry.scope, rec.scope)
                _update_rule_stats(
                    entry,
                    before_fp=rec.before_fingerprint,
                    after_fp=rec.after_fingerprint,
                    effect=rec.speedup_ratio,
                    positive=True,
                )
                if len(entry.support_ops()) >= min_support_ops and entry.status != "retired":
                    entry.status = "supported"
                entry.version_updated = next_store.version
                touched.add(entry.rule_id)
                if entry.rule_id not in report.strengthened:
                    report.strengthened.append(entry.rule_id)
            elif is_negative:
                entry.contradict.append(ev)
                eff = rec.speedup_ratio if (rec.passed and rec.speedup_ratio > 0.0) else 0.5
                _update_rule_stats(
                    entry,
                    before_fp=rec.before_fingerprint,
                    after_fp=rec.after_fingerprint,
                    effect=eff,
                    positive=False,
                )
                narrowed = narrow_rule_scope(entry)
                entry.version_updated = next_store.version
                touched.add(entry.rule_id)
                if narrowed and entry.rule_id not in report.narrowed:
                    report.narrowed.append(entry.rule_id)

        # 2. Add newly discovered verified positive mechanisms (must have real code diff).
        if is_positive and has_diff:
            for tag in rec.technique_tags:
                existing = next_store.find_by_key(tag, platform=rec.platform)
                if existing is not None:
                    if existing.rule_id in verified_cited_ids:
                        continue
                    # Check diff adoption before crediting an uncited existing rule by tag.
                    check = verify_code_diff_adoption(before_map, after_map, existing)
                    if check.adopted:
                        existing.support.append(
                            {
                                "record_id": rec.record_id,
                                "op_id": rec.op_id,
                                "speedup_ratio": round(rec.speedup_ratio, 4),
                                "passed": True,
                                "scope": normalize_shape_ranges(rec.scope),
                                "matched_signals": check.matched_signals,
                            }
                        )
                        if rec.scope:
                            existing.scope = scope_union(existing.scope, rec.scope)
                        _update_rule_stats(
                            existing,
                            before_fp=rec.before_fingerprint,
                            after_fp=rec.after_fingerprint,
                            effect=rec.speedup_ratio,
                            positive=True,
                        )
                        if len(existing.support_ops()) >= min_support_ops and existing.status != "retired":
                            existing.status = "supported"
                        existing.version_updated = next_store.version
                        touched.add(existing.rule_id)
                        if existing.rule_id not in report.strengthened:
                            report.strengthened.append(existing.rule_id)
                    continue
                new_id = _next_rule_id(next_store.entries, prefix="KB")
                new_entry = RuleEntry(
                    rule_id=new_id,
                    key=tag,
                    guidance=rec.guidance_hint
                    or f"Apply `{tag}` when bottleneck is `{rec.bottleneck}` (verified {rec.speedup_ratio:.2f}x on {rec.op_id}).",
                    platform=rec.platform,
                    bottleneck=rec.bottleneck,
                    kind="technique",
                    status="candidate",
                    mechanism_family=tag,
                    before_fingerprint=dict(rec.before_fingerprint),
                    after_fingerprint=dict(rec.after_fingerprint),
                    scope=normalize_shape_ranges(rec.scope),
                    sigma_score=round(rec.speedup_ratio, 4),
                    diff_patterns=list(rec.diff_patterns),
                    support=[
                        {
                            "record_id": rec.record_id,
                            "op_id": rec.op_id,
                            "speedup_ratio": round(rec.speedup_ratio, 4),
                            "passed": True,
                            "scope": normalize_shape_ranges(rec.scope),
                        }
                    ],
                    reward_summary={
                        "positive_count": 1,
                        "negative_count": 0,
                        "effect_count": 1,
                        "last_effect": round(rec.speedup_ratio, 4),
                        "mean_effect": round(rec.speedup_ratio, 4),
                        "log_effect_sum": round(math.log(rec.speedup_ratio), 6),
                    },
                    version_added=next_store.version,
                    version_updated=next_store.version,
                )
                next_store.entries.append(new_entry)
                touched.add(new_id)
                report.added.append(new_id)

    # 3. Retire rules with repeated verified regressions and negative net speedup.
    for entry in next_store.entries:
        if entry.status == "retired":
            continue
        neg_count = len(entry.contradict)
        pos_count = len(entry.support)
        if neg_count >= retire_neg_threshold and neg_count > pos_count and entry.sigma_score < 0.98:
            entry.status = "retired"
            entry.retired_reason = (
                f"Retired at v{next_store.version}: {neg_count} verified regressions vs {pos_count} supports "
                f"(sigma={entry.sigma_score:.2f}x)"
            )
            entry.version_updated = next_store.version
            touched.add(entry.rule_id)
            report.retired.append(entry.rule_id)
            if entry.rule_id in report.narrowed:
                report.narrowed.remove(entry.rule_id)

    for entry in next_store.entries:
        if entry.rule_id not in touched:
            report.unchanged.append(entry.rule_id)

    return next_store, report

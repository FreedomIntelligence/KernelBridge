"""Closed-loop fingerprint-guided context evolution: K_v, D_t, Milestone Replay, and C_t."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from kernelbridge_core.fingerprint import (
    BOTTLENECK_GROUPS,
    bottleneck_shift_bonus,
    fingerprint_similarity,
    normalize_tag,
)

_NOISE_PATTERNS = (
    (re.compile(r"(/[^\s:'\"]+)+"), "<path>"),
    (re.compile(r"0x[0-9a-fA-F]+"), "<hex>"),
    (re.compile(r"\b\d+(\.\d+)?(e[-+]?\d+)?\b", re.IGNORECASE), "<n>"),
    (re.compile(r"\s+"), " "),
)
_HARD_FAILURE_KINDS = frozenset({"resource", "ub_overflow", "smem_overflow", "oom"})


def scope_overlaps(a: Mapping[str, Sequence[float]], b: Mapping[str, Sequence[float]]) -> bool:
    shared = set(a) & set(b)
    return all(float(a[k][0]) <= float(b[k][1]) and float(b[k][0]) <= float(a[k][1]) for k in shared)


def scope_contains(outer: Mapping[str, Sequence[float]], inner: Mapping[str, Sequence[float]]) -> bool:
    return bool(outer) and set(outer) <= set(inner) and all(
        float(outer[k][0]) <= float(inner[k][0]) and float(inner[k][1]) <= float(outer[k][1]) for k in outer
    )


def scope_union(a: Mapping[str, Sequence[float]], b: Mapping[str, Sequence[float]]) -> dict[str, list[float]]:
    if not a:
        return {k: [float(v[0]), float(v[1])] for k, v in b.items()}
    if not b:
        return {k: [float(v[0]), float(v[1])] for k, v in a.items()}
    merged: dict[str, list[float]] = {}
    for k in sorted(set(a) | set(b)):
        if k in a and k in b:
            merged[k] = [min(float(a[k][0]), float(b[k][0])), max(float(a[k][1]), float(b[k][1]))]
        elif k in a:
            merged[k] = [float(a[k][0]), float(a[k][1])]
        else:
            merged[k] = [float(b[k][0]), float(b[k][1])]
    return merged


def normalize_shape_ranges(ranges: Mapping[str, Any]) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for key, val in ranges.items():
        if isinstance(val, (list, tuple)) and len(val) == 2:
            lo, hi = val[0], val[1]
        elif isinstance(val, (int, float)) and not isinstance(val, bool):
            lo, hi = val, val
        else:
            continue
        if (
            isinstance(lo, (int, float))
            and not isinstance(lo, bool)
            and isinstance(hi, (int, float))
            and not isinstance(hi, bool)
            and math.isfinite(float(lo))
            and math.isfinite(float(hi))
        ):
            out[str(key)] = [float(lo), float(hi)]
    return out


# ---------------------------------------------------------------------------
# External Rule Store K_v: e = (phi_e, c_e, X_e, sigma_e)  (Eq. 9 & Eq. 10)
# ---------------------------------------------------------------------------


@dataclass
class RuleEntry:
    """Structured external optimization rule e = (phi_e, c_e, X_e, sigma_e)."""

    rule_id: str
    key: str
    guidance: str  # c_e
    platform: str = "any"
    bottleneck: str = "unknown"
    kind: str = "technique"  # "technique" | "hard_constraint"
    status: str = "candidate"  # "candidate" | "supported" | "retired"
    mechanism_family: str = ""
    before_fingerprint: dict[str, float] = field(default_factory=dict)  # phi_e
    after_fingerprint: dict[str, float] = field(default_factory=dict)
    scope: dict[str, list[float]] = field(default_factory=dict)
    exclusions: list[dict[str, list[float]]] = field(default_factory=list)  # X_e
    sigma_score: float = 1.0  # sigma_e (running verified speedup record)
    guard: str = ""
    apis: list[str] = field(default_factory=list)
    diff_patterns: list[str] = field(default_factory=list)
    support: list[dict[str, Any]] = field(default_factory=list)
    contradict: list[dict[str, Any]] = field(default_factory=list)
    reward_summary: dict[str, Any] = field(default_factory=dict)
    version_added: int = 0
    version_updated: int = 0
    retired_reason: str = ""

    def support_ops(self) -> set[str]:
        return {str(ev.get("op_id") or ev.get("task") or "") for ev in self.support if ev.get("op_id") or ev.get("task")}

    def contradict_ops(self) -> set[str]:
        return {str(ev.get("op_id") or ev.get("task") or "") for ev in self.contradict if ev.get("op_id") or ev.get("task")}

    def is_excluded_for(self, shape_ranges: Mapping[str, Sequence[float]]) -> bool:
        if not self.exclusions or not shape_ranges:
            return False
        return any(scope_contains(ex, shape_ranges) for ex in self.exclusions)

    def render_l0(self) -> str:
        tag = "HC" if self.kind == "hard_constraint" else "T"
        summary = " ".join(self.guidance.split())
        if len(summary) > 96:
            summary = summary[:95].rsplit(" ", 1)[0] + "..."
        return f"- `{self.rule_id}` [{tag}/{self.status}, sigma={self.sigma_score:.2f}] {summary}"

    def render_l1(self) -> str:
        scope_str = ", ".join(f"{k} in [{v[0]:g}, {v[1]:g}]" for k, v in sorted(self.scope.items())) or "any"
        lines = [
            f"- **{self.rule_id}** ({self.status}, {self.kind}, bottleneck=`{self.bottleneck}`, "
            f"sigma={self.sigma_score:.2f}x, support={len(self.support_ops())} ops): {self.guidance}",
            f"  scope={scope_str}",
        ]
        if self.guard:
            lines.append(f"  guard: {self.guard}")
        if self.exclusions:
            lines.append(f"  exclusions: {len(self.exclusions)} shape region(s)")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuleEntry:
        return cls(
            rule_id=str(data["rule_id"]),
            key=str(data["key"]),
            guidance=str(data.get("guidance") or data.get("statement") or ""),
            platform=str(data.get("platform") or "any"),
            bottleneck=str(data.get("bottleneck") or "unknown"),
            kind=str(data.get("kind") or "technique"),
            status=str(data.get("status") or "candidate"),
            mechanism_family=str(data.get("mechanism_family") or ""),
            before_fingerprint=dict(data.get("before_fingerprint") or {}),
            after_fingerprint=dict(data.get("after_fingerprint") or {}),
            scope=normalize_shape_ranges(data.get("scope") or {}),
            exclusions=[normalize_shape_ranges(ex) for ex in (data.get("exclusions") or []) if ex],
            sigma_score=float(data.get("sigma_score", 1.0)),
            guard=str(data.get("guard") or ""),
            apis=[str(a) for a in (data.get("apis") or [])],
            diff_patterns=[str(p) for p in (data.get("diff_patterns") or [])],
            support=[dict(x) for x in (data.get("support") or [])],
            contradict=[dict(x) for x in (data.get("contradict") or [])],
            reward_summary=dict(data.get("reward_summary") or {}),
            version_added=int(data.get("version_added", 0)),
            version_updated=int(data.get("version_updated", 0)),
            retired_reason=str(data.get("retired_reason") or ""),
        )


@dataclass(frozen=True)
class RetrievalResult:
    """Output of q(phi_bar_p, K_v) with transparent ranking and exclusion audit."""

    selected: list[RuleEntry]
    scores: dict[str, float]
    skipped: dict[str, str]
    vector_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected_ids": [e.rule_id for e in self.selected],
            "scores": dict(self.scores),
            "skipped": dict(self.skipped),
            "vector_mode": self.vector_mode,
        }


class RuleStore:
    """Versioned external optimization rule store K_v with fingerprint-indexed retrieval."""

    SCHEMA = "kernelbridge.rule-store/v1"

    def __init__(self, version: int = 0, entries: Sequence[RuleEntry] | None = None) -> None:
        self.version = int(version)
        self.entries: list[RuleEntry] = list(entries or [])

    def get(self, rule_id: str) -> RuleEntry | None:
        return next((e for e in self.entries if e.rule_id == rule_id), None)

    def find_by_key(self, key: str, platform: str | None = None) -> RuleEntry | None:
        norm = normalize_tag(key)
        for e in self.entries:
            if normalize_tag(e.key) == norm and (platform is None or e.platform in {platform, "any"}):
                return e
        return None

    def digest(self) -> str:
        raw = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.SCHEMA,
            "version": self.version,
            "entries": [e.to_dict() for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RuleStore:
        return cls(
            version=int(data.get("version", 0)),
            entries=[RuleEntry.from_dict(e) for e in (data.get("entries") or [])],
        )

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.parent / f".{p.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        tmp.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(p)
        return p

    @classmethod
    def load(cls, path: str | Path) -> RuleStore:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(raw)

    def retrieve(
        self,
        query_fingerprint: Mapping[str, float],
        *,
        platform: str = "any",
        shape_ranges: Mapping[str, Any] | None = None,
        bottleneck: str = "unknown",
        top_k: int = 5,
        in_run_regressed_ids: set[str] | Sequence[str] | None = None,
        vector_mode: str = "coverage_weighted",
        query_coverage: Mapping[str, int] | None = None,
        workload_count: int | None = None,
        exclude_op_id: str | None = None,
        skip_exclusions: bool = False,
    ) -> RetrievalResult:
        """Select up to top_k matching rules C_t = q(phi_bar_p, K_v) (Eq. 10)."""
        ranges = normalize_shape_ranges(shape_ranges or {})
        regressed = set(in_run_regressed_ids or ())
        query_group = BOTTLENECK_GROUPS.get(bottleneck, bottleneck)
        skipped: dict[str, str] = {}
        scored: list[tuple[float, RuleEntry]] = []

        for entry in self.entries:
            if entry.status == "retired":
                skipped[entry.rule_id] = "retired"
                continue
            if entry.rule_id in regressed:
                skipped[entry.rule_id] = "in_run_regression"
                continue
            if platform not in {"", "any"} and entry.platform not in {"", "any", platform}:
                skipped[entry.rule_id] = "platform_mismatch"
                continue
            if exclude_op_id and entry.support_ops() == {exclude_op_id}:
                skipped[entry.rule_id] = "leave_one_op_out"
                continue
            if not skip_exclusions:
                if entry.is_excluded_for(ranges):
                    skipped[entry.rule_id] = "excluded_shape_region"
                    continue
                if entry.scope and ranges and not scope_overlaps(entry.scope, ranges):
                    skipped[entry.rule_id] = "scope_disjoint"
                    continue

            sim = (
                fingerprint_similarity(
                    query_fingerprint,
                    entry.before_fingerprint,
                    vector_mode=vector_mode,
                    query_coverage=query_coverage,
                    workload_count=workload_count,
                )
                if (query_fingerprint and entry.before_fingerprint)
                else 0.0
            )
            shift = (
                bottleneck_shift_bonus(query_fingerprint, entry.before_fingerprint, entry.after_fingerprint)
                if (query_fingerprint and entry.before_fingerprint and entry.after_fingerprint)
                else 0.0
            )
            entry_group = BOTTLENECK_GROUPS.get(entry.bottleneck, entry.bottleneck)
            bn_factor = 1.15 if (query_group != "unknown" and entry_group == query_group) else (
                0.70 if (query_group != "unknown" and entry_group not in {"unknown", "any", "mixed"}) else 1.0
            )
            status_factor = 1.05 if entry.status == "supported" else 1.0
            sigma = max(0.05, float(entry.sigma_score))
            # Core Eq. 10 ranking: similarity weighted by verified speedup score sigma_e
            score = round(((sim + shift) * sigma * bn_factor * status_factor), 6)
            scored.append((score, entry))

        scored.sort(key=lambda item: (-item[0], item[1].rule_id))
        selected = [entry for _, entry in scored[: max(0, int(top_k))]]
        scores = {entry.rule_id: sc for sc, entry in scored[: max(0, int(top_k))]}
        return RetrievalResult(selected=selected, scores=scores, skipped=skipped, vector_mode=vector_mode)


# ---------------------------------------------------------------------------
# Editable Hardware Constraints Ledger D_t
# ---------------------------------------------------------------------------


@dataclass
class ConditionEntry:
    entry_id: str
    kind: str  # "hard_constraint" | "failure_observation" | "negative_result"
    status: str  # "active" | "retracted"
    scope_workloads: list[str]
    failure_kind: str
    signature: str
    technique_tags: list[str]
    statement: str
    evidence: list[dict[str, Any]] = field(default_factory=list)
    created_step: int = 0
    updated_step: int = 0
    retraction_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LedgerUpdate:
    entry: ConditionEntry | None
    repeat: bool
    count: int = 1


def compute_failure_signature(failure_kind: str, error_summary: str) -> str:
    lines = [ln.strip() for ln in (error_summary or "").splitlines() if ln.strip()]
    first = next(
        (ln for ln in lines if re.search(r"error|overflow|exceed|mismatch|fail|oom", ln, re.IGNORECASE)),
        lines[0] if lines else "",
    )
    normalized = first.lower()
    for pat, repl in _NOISE_PATTERNS:
        normalized = pat.sub(repl, normalized)
    return hashlib.sha1(f"{failure_kind}|{normalized[:240]}".encode("utf-8")).hexdigest()[:12]


class ConditionLedger:
    """Editable in-run hardware constraints & slowdown ledger D_t."""

    def __init__(self, path: Path | None = None, *, enabled: bool = True) -> None:
        self.path = path
        self.enabled = enabled
        self.entries: list[ConditionEntry] = []
        self.version = 0
        self._seq = 0
        if self.path is not None and not self.path.exists():
            self.save()

    def _next_id(self) -> str:
        self._seq += 1
        return f"D{self._seq:03d}"

    def _bump(self) -> None:
        self.version += 1
        if self.path is not None:
            self.save()

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.version,
            "enabled": self.enabled,
            "entries": [e.to_dict() for e in self.entries],
        }
        self.path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def applicable(self, workload_ids: Sequence[str]) -> list[ConditionEntry]:
        if not self.enabled:
            return []
        scope = set(workload_ids)
        live = [e for e in self.entries if e.status == "active" and scope.intersection(e.scope_workloads)]
        order = {"hard_constraint": 0, "negative_result": 1, "failure_observation": 2}
        return sorted(live, key=lambda e: (order.get(e.kind, 3), -e.updated_step, e.entry_id))

    def record_failure(
        self,
        workload_ids: Sequence[str],
        *,
        failure_kind: str,
        error_summary: str,
        technique_tags: Sequence[str] = (),
        step: int = 0,
        candidate_sha256: str = "",
    ) -> LedgerUpdate:
        if not self.enabled:
            return LedgerUpdate(None, False, 0)
        sig = compute_failure_signature(failure_kind, error_summary)
        scope = set(workload_ids)
        tags = sorted({normalize_tag(t) for t in technique_tags if normalize_tag(t)})
        ev = {"step": step, "sha256": candidate_sha256}
        for entry in self.entries:
            if entry.status == "active" and entry.signature == sig and scope.intersection(entry.scope_workloads):
                entry.evidence.append(ev)
                entry.updated_step = step
                entry.technique_tags = sorted(set(entry.technique_tags) | set(tags))
                self._bump()
                return LedgerUpdate(entry, True, len(entry.evidence))
        kind = "hard_constraint" if failure_kind.lower() in _HARD_FAILURE_KINDS else "failure_observation"
        statement = " ".join((error_summary or f"{failure_kind} failure").split())[:280]
        entry = ConditionEntry(
            entry_id=self._next_id(),
            kind=kind,
            status="active",
            scope_workloads=sorted(scope),
            failure_kind=failure_kind,
            signature=sig,
            technique_tags=tags,
            statement=statement,
            evidence=[ev],
            created_step=step,
            updated_step=step,
        )
        self.entries.append(entry)
        self._bump()
        return LedgerUpdate(entry, False, 1)

    def record_regression(
        self,
        workload_ids: Sequence[str],
        *,
        technique_tags: Sequence[str],
        ratio: float,
        step: int = 0,
        candidate_sha256: str = "",
    ) -> ConditionEntry | None:
        tags = sorted({normalize_tag(t) for t in technique_tags if normalize_tag(t)})
        if not self.enabled or not tags:
            return None
        entry = ConditionEntry(
            entry_id=self._next_id(),
            kind="negative_result",
            status="active",
            scope_workloads=sorted(set(workload_ids)),
            failure_kind="regression",
            signature="regression:" + ",".join(tags),
            technique_tags=tags,
            statement=f"Measured {ratio:.3f}x of anchor on scope with techniques {', '.join(tags)}",
            evidence=[{"step": step, "ratio": round(float(ratio), 4), "sha256": candidate_sha256}],
            created_step=step,
            updated_step=step,
        )
        self.entries.append(entry)
        self._bump()
        return entry

    def record_improvement(
        self,
        workload_ids: Sequence[str],
        *,
        technique_tags: Sequence[str],
        step: int = 0,
    ) -> list[ConditionEntry]:
        """Automatically clear outdated soft slowdown warnings disproved by a cleaner design."""
        tags = {normalize_tag(t) for t in technique_tags if normalize_tag(t)}
        if not self.enabled or not tags:
            return []
        scope = set(workload_ids)
        retracted: list[ConditionEntry] = []
        for entry in self.entries:
            if entry.status != "active" or entry.kind != "negative_result":
                continue
            if scope.intersection(entry.scope_workloads) and set(entry.technique_tags) <= tags:
                entry.status = "retracted"
                entry.updated_step = step
                entry.retraction_reason = f"Disproved at step {step}: techniques improved anchor"
                retracted.append(entry)
        if retracted:
            self._bump()
        return retracted


# ---------------------------------------------------------------------------
# Milestone Replay (rewind broken code to anchor while preserving D_t)
# ---------------------------------------------------------------------------


def sources_digest(sources: Mapping[str, str]) -> str:
    h = hashlib.sha256()
    for rel in sorted(sources):
        h.update(rel.encode("utf-8") + b"\x00" + sources[rel].encode("utf-8") + b"\x00")
    return h.hexdigest()


@dataclass(frozen=True)
class MilestoneAnchor:
    anchor_id: str
    bucket_id: str
    step: int
    sha256: str
    sources: dict[str, str]
    latencies: dict[str, float]
    geomean: float
    arch_tag: str
    technique_tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "anchor_id": self.anchor_id,
            "bucket_id": self.bucket_id,
            "step": self.step,
            "sha256": self.sha256,
            "files": sorted(self.sources),
            "latencies": dict(self.latencies),
            "geomean": self.geomean,
            "arch_tag": self.arch_tag,
            "technique_tags": list(self.technique_tags),
        }


class MilestoneReplayManager:
    """Manage clean verified anchors and roll back broken drafts without wiping D_t."""

    def __init__(self) -> None:
        self._seq = 0
        self.anchors: dict[str, MilestoneAnchor] = {}
        self.latest_by_bucket: dict[str, str] = {}
        self.replay_events: list[dict[str, Any]] = []

    def commit_anchor(
        self,
        bucket_id: str,
        *,
        step: int,
        sources: Mapping[str, str],
        latencies: Mapping[str, float],
        geomean: float,
        arch_tag: str = "unnamed",
        technique_tags: Sequence[str] = (),
    ) -> MilestoneAnchor:
        self._seq += 1
        anchor_id = f"M{self._seq:04d}"
        copied = {str(k): str(v) for k, v in sources.items()}
        anchor = MilestoneAnchor(
            anchor_id=anchor_id,
            bucket_id=bucket_id,
            step=step,
            sha256=sources_digest(copied),
            sources=copied,
            latencies={str(k): float(v) for k, v in latencies.items()},
            geomean=round(float(geomean), 6),
            arch_tag=arch_tag,
            technique_tags=tuple(sorted({normalize_tag(t) for t in technique_tags if normalize_tag(t)})),
        )
        self.anchors[anchor_id] = anchor
        self.latest_by_bucket[bucket_id] = anchor_id
        return anchor

    def active_anchor(self, bucket_id: str) -> MilestoneAnchor | None:
        aid = self.latest_by_bucket.get(bucket_id)
        return self.anchors.get(aid) if aid else None

    @staticmethod
    def should_replay(
        *,
        failure_kind: str = "",
        repeat_failure_count: int = 0,
        consecutive_failures: int = 0,
        consecutive_regressions: int = 0,
        failure_patience: int = 2,
        regression_patience: int = 2,
    ) -> tuple[bool, str]:
        if failure_kind.lower() in _HARD_FAILURE_KINDS:
            return True, f"hard_resource_limit:{failure_kind}"
        if repeat_failure_count >= 2:
            return True, "repeated_failure_signature"
        if consecutive_failures >= failure_patience:
            return True, f"consecutive_failures>={failure_patience}"
        if consecutive_regressions >= regression_patience:
            return True, f"consecutive_regressions>={regression_patience}"
        return False, ""

    def replay(
        self,
        bucket_id: str,
        *,
        step: int,
        reason: str,
        ledger: ConditionLedger | None = None,
    ) -> tuple[dict[str, str], MilestoneAnchor]:
        """Rewind code to the bucket's last verified anchor while keeping D_t intact."""
        anchor = self.active_anchor(bucket_id)
        if anchor is None:
            raise KeyError(f"No verified milestone anchor exists for bucket {bucket_id}")
        restored = copy.deepcopy(anchor.sources)
        if sources_digest(restored) != anchor.sha256:
            raise RuntimeError(f"Anchor integrity mismatch for {anchor.anchor_id}")
        self.replay_events.append(
            {
                "bucket_id": bucket_id,
                "step": step,
                "restored_anchor": anchor.anchor_id,
                "reason": reason,
                "preserved_dt_entries": len([e for e in ledger.entries if e.status == "active"]) if ledger else 0,
            }
        )
        return restored, anchor


# ---------------------------------------------------------------------------
# Bounded Working Context Reconstruction C_t
# ---------------------------------------------------------------------------


@dataclass
class ContextSection:
    priority: int
    title: str
    lines: list[str]
    pinned: bool = False


@dataclass
class WorkingContext:
    op_id: str
    bucket_id: str
    sections: list[ContextSection]
    rendered: str
    dropped_sections: list[str]
    max_chars: int
    manifest: dict[str, Any] = field(default_factory=dict)

    @property
    def total_chars(self) -> int:
        return len(self.rendered)

    def to_dict(self) -> dict[str, Any]:
        return {
            "op_id": self.op_id,
            "bucket_id": self.bucket_id,
            "total_chars": self.total_chars,
            "max_chars": self.max_chars,
            "dropped_sections": list(self.dropped_sections),
            "manifest": dict(self.manifest),
            "rendered": self.rendered,
        }


class WorkingContextBuilder:
    """Rebuild clean, bounded working prompt C_t fresh each turn (raw logs externalized)."""

    def __init__(self, max_chars: int = 8000) -> None:
        if max_chars < 256:
            raise ValueError("max_chars must be >= 256")
        self.max_chars = int(max_chars)

    def build(
        self,
        *,
        op_id: str,
        bucket_id: str,
        platform: str,
        workload_ids: Sequence[str],
        bucket_fingerprint: Mapping[str, Any],
        ledger: ConditionLedger | None = None,
        retrieved_rules: Sequence[RuleEntry] = (),
        anchor: MilestoneAnchor | None = None,
        search_space: Mapping[str, Any] | None = None,
        external_log_ref: str = "",
        tried_arch_tags: Sequence[str] = (),
        kb_version: int = 0,
    ) -> WorkingContext:
        wids = list(workload_ids)
        conditions = ledger.applicable(wids) if ledger is not None else []
        hard_dt = [c for c in conditions if c.kind == "hard_constraint"]
        soft_dt = [c for c in conditions if c.kind != "hard_constraint"]

        fp_vec = bucket_fingerprint.get("vector") or {}
        dom_bn = str(bucket_fingerprint.get("dominant_bottleneck") or "unknown")
        fp_axes = ", ".join(f"{k}={v:.3g}" for k, v in sorted(fp_vec.items())[:10] if isinstance(v, (int, float)))

        contract_lines = [
            f"- Operator: `{op_id}` | Platform: `{platform}` | Bucket: `{bucket_id}` ({len(wids)} workloads)",
            "- Objective: maximize geometric-mean speedup while passing numerical tolerance on every workload.",
        ]
        if anchor is not None:
            contract_lines.append(
                f"- Active verified anchor: `{anchor.anchor_id}` (arch=`{anchor.arch_tag}`, geomean={anchor.geomean:.3f}x)"
            )

        state_lines = [
            f"- Dominant bottleneck: `{dom_bn}` (source=`{bucket_fingerprint.get('bottleneck_source', 'unknown')}`)",
        ]
        if fp_axes:
            state_lines.append(f"- Observed fingerprint phi_bar_p: {fp_axes}")
        if external_log_ref:
            state_lines.append(f"- Raw execution logs externalized at: `{external_log_ref}`")

        hard_lines = [f"- [{c.entry_id} HARD/{c.failure_kind}] {c.statement}" for c in hard_dt]
        rule_lines = [r.render_l1() for r in retrieved_rules]

        space_lines: list[str] = []
        if search_space:
            prio = search_space.get("prioritized") or []
            if prio:
                space_lines.append(
                    "- Prioritized mechanisms: "
                    + ", ".join(f"`{m['mechanism']}` ({m['score']:.2f})" for m in prio[:5])
                )
            pruned = search_space.get("pruned") or []
            if pruned:
                space_lines.append(
                    "- Pruned mechanisms: "
                    + ", ".join(f"`{p['mechanism']}` ({p['reason']})" for p in pruned[:4])
                )

        soft_lines = [f"- [{c.entry_id} {c.kind}] {c.statement}" for c in soft_dt]
        history_lines = (
            [f"- Previously tried architectures: {', '.join(tried_arch_tags[-12:])}"] if tried_arch_tags else []
        )

        sections = [
            ContextSection(0, "Task Contract & Anchor", contract_lines, pinned=True),
            ContextSection(0, "Active State & Profiling Fingerprint", state_lines, pinned=True),
            ContextSection(0, "Pinned Hardware Constraints (D_t)", hard_lines, pinned=True),
            ContextSection(1, f"Retrieved Optimization Rules (K_v v{kb_version})", rule_lines, pinned=False),
            ContextSection(2, "Evolving Search Space", space_lines, pinned=False),
            ContextSection(3, "Soft Warnings & Observations (D_t)", soft_lines, pinned=False),
            ContextSection(4, "Tried Architecture History", history_lines, pinned=False),
        ]

        # Enforce strict character budget by dropping lowest-priority non-pinned sections first.
        kept = [s for s in sections if s.lines]
        dropped: list[str] = []

        def _render(sec_list: Sequence[ContextSection]) -> str:
            out = [f"# KernelBridge Working Context: {op_id} ({bucket_id})"]
            for sec in sec_list:
                out.extend(["", f"## {sec.title}", *sec.lines])
            return "\n".join(out) + "\n"

        rendered = _render(kept)
        while len(rendered) > self.max_chars:
            droppable = [i for i, s in enumerate(kept) if not s.pinned]
            if not droppable:
                break
            worst_idx = max(droppable, key=lambda idx: (kept[idx].priority, idx))
            removed = kept.pop(worst_idx)
            dropped.append(removed.title)
            rendered = _render(kept)

        manifest = {
            "kb_version": kb_version,
            "ledger_version": ledger.version if ledger is not None else None,
            "anchor_id": anchor.anchor_id if anchor is not None else None,
            "pinned_hard_constraints": [c.entry_id for c in hard_dt],
            "injected_rule_ids": [r.rule_id for r in retrieved_rules],
            "dropped_sections": dropped,
            "total_chars": len(rendered),
            "max_chars": self.max_chars,
        }
        return WorkingContext(
            op_id=op_id,
            bucket_id=bucket_id,
            sections=kept,
            rendered=rendered,
            dropped_sections=dropped,
            max_chars=self.max_chars,
            manifest=manifest,
        )

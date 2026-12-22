"""Shape-aware runtime routing R(w) with verified-domain fallback guard p_fb."""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, cast

_RUNTIME_FEATURE_NAMES = """
    A B C D E F G H I J K L M N O P Q R S T U V W X Y Z B1 B2 S1 S2 N1 N2
    batch batch_size rows cols channels width height depth rank ndim numel elems
    seq_len head_dim head_size num_heads num_kv_heads group_size dtype layout
    input_layout inputLayout is_causal causal head_num Nq Nqi Nkv Hq Hkv H_q H_kv
    Sq Sk Skv S_q S_kv Tq Tkv query_len kv_len Dh Dk Dv Di Dr Dnope D_nope d_rope Drope Lw topK
    query_start sink_num sparse_mode sparse_block_size scale scale_value scaleValue
    totT dim state_len is_3d inplace conv_mode has_silu SB BH PW batch_first
    chunk_size axis stride block_size kernel_size num_groups hidden_size
    num_tokens num_pages valid_k topk top_k page_size
    num_qo_heads num_q_heads num_k_heads num_v_heads
    head_dim_ckv head_dim_kpe qk_dim vo_dim intermediate_size
    num_experts num_local_experts
""".split()
RUNTIME_FEATURES: frozenset[str] = frozenset(k.lower() for k in _RUNTIME_FEATURE_NAMES)
MEMBER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_DEPTH = 32


def is_runtime_feature(key: Any) -> bool:
    return isinstance(key, str) and key.lower() in RUNTIME_FEATURES


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _check_member(member: Any) -> str:
    if not isinstance(member, str) or not MEMBER_PATTERN.match(member):
        raise ValueError(f"Invalid route member identifier: {member!r}")
    return member


def _validate_node(node: Any, members: set[str], depth: int) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("Route tree exceeds maximum depth")
    if not isinstance(node, dict):
        raise ValueError("Route tree nodes must be objects")
    if "leaf" in node:
        if set(node) != {"leaf"}:
            raise ValueError("Leaf nodes must only contain 'leaf'")
        members.add(_check_member(node["leaf"]))
        return
    feature = node.get("feature")
    if not isinstance(feature, str) or not feature:
        raise ValueError("Split nodes require a feature name")
    if not is_runtime_feature(feature):
        raise ValueError(f"Undeclared runtime routing feature {feature!r}")
    if "threshold" in node:
        if set(node) != {"feature", "threshold", "le", "gt"} or not _is_number(node["threshold"]):
            raise ValueError("Numeric split nodes require feature, finite threshold, le, and gt")
        _validate_node(node["le"], members, depth + 1)
        _validate_node(node["gt"], members, depth + 1)
    elif "equals" in node:
        if set(node) != {"feature", "equals", "eq", "ne"} or not isinstance(node["equals"], str):
            raise ValueError("Categorical split nodes require feature, equals, eq, and ne")
        _validate_node(node["eq"], members, depth + 1)
        _validate_node(node["ne"], members, depth + 1)
    else:
        raise ValueError("Split nodes must be numeric (threshold) or categorical (equals)")


def _validate_verified_domain(domain: Any) -> dict[str, list[float]]:
    if not isinstance(domain, Mapping):
        raise ValueError("verified_domain must be a mapping")
    cleaned: dict[str, list[float]] = {}
    for key, bounds in domain.items():
        if not is_runtime_feature(key):
            raise ValueError(f"Undeclared verified_domain feature {key!r}")
        if (
            not isinstance(bounds, (list, tuple))
            or len(bounds) != 2
            or not _is_number(bounds[0])
            or not _is_number(bounds[1])
        ):
            raise ValueError(f"verified_domain bounds for {key!r} must be [lo, hi]")
        lo, hi = float(bounds[0]), float(bounds[1])
        if lo > hi:
            raise ValueError(f"verified_domain lower bound exceeds upper bound for {key!r}")
        cleaned[str(key)] = [lo, hi]
    return cleaned


@dataclass(frozen=True)
class RouteTable:
    """Compact shape decision tree R(w) with verified-domain fallback guard p_fb."""

    tree: dict[str, Any]
    default: str
    verified_domain: dict[str, list[float]] | None = None

    def __post_init__(self) -> None:
        _check_member(self.default)
        _validate_node(self.tree, set(), 0)
        if self.verified_domain is not None:
            object.__setattr__(self, "verified_domain", _validate_verified_domain(self.verified_domain))

    def members(self) -> set[str]:
        found: set[str] = set()
        _validate_node(self.tree, found, 0)
        return found | {self.default}

    def within_verified_domain(self, shape: Mapping[str, Any]) -> bool:
        if not self.verified_domain:
            return True
        for feature, bounds in self.verified_domain.items():
            value = shape.get(feature)
            if not _is_number(value):
                return False
            num = float(cast(float, value))
            if num < float(bounds[0]) or num > float(bounds[1]):
                return False
        return True

    def route(self, shape: Mapping[str, Any]) -> str:
        node = self.tree
        while "leaf" not in node:
            value = shape.get(node["feature"])
            if "threshold" in node:
                if not _is_number(value):
                    return self.default
                node = node["le"] if float(cast(float, value)) <= float(node["threshold"]) else node["gt"]
            else:
                if not isinstance(value, str):
                    return self.default
                node = node["eq"] if value == node["equals"] else node["ne"]
        return str(node["leaf"])

    def route_safe(self, shape: Mapping[str, Any], *, enforce_domain: bool = True) -> str:
        """Dispatch to a verified specialist, falling back to p_fb (default) outside verified_domain."""
        if enforce_domain and self.verified_domain and not self.within_verified_domain(shape):
            return self.default
        return self.route(shape)

    def mismatches(self, shapes: Mapping[str, Mapping[str, Any]], labels: Mapping[str, str]) -> list[str]:
        return sorted(w for w, label in labels.items() if self.route(shapes[w]) != label)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"version": 1, "default": self.default, "tree": self.tree}
        if self.verified_domain:
            payload["verified_domain"] = {
                k: [float(v[0]), float(v[1])] for k, v in sorted(self.verified_domain.items())
            }
        return payload

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RouteTable:
        if not isinstance(data, Mapping) or data.get("version") != 1:
            raise ValueError("Unsupported route table format")
        domain_raw = data.get("verified_domain")
        domain = _validate_verified_domain(domain_raw) if domain_raw is not None else None
        return cls(
            tree=json.loads(json.dumps(data["tree"])),
            default=str(data["default"]),
            verified_domain=domain,
        )

    @classmethod
    def single(cls, member: str) -> RouteTable:
        return cls(tree={"leaf": member}, default=member)

    def render_python(self) -> str:
        """Emit a standalone, zero-dependency Python runtime dispatcher for this route table."""
        payload = json.dumps(self.canonical_json())
        return "\n".join(
            [
                "from __future__ import annotations",
                "import json",
                "import math",
                "",
                f"ROUTE_TABLE = json.loads({payload})",
                "",
                "",
                "def _is_number(value):",
                "    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))",
                "",
                "",
                "def select_member(shape):",
                "    node = ROUTE_TABLE['tree']",
                "    while 'leaf' not in node:",
                "        value = shape.get(node['feature'])",
                "        if 'threshold' in node:",
                "            if not _is_number(value):",
                "                return ROUTE_TABLE['default']",
                "            node = node['le'] if float(value) <= float(node['threshold']) else node['gt']",
                "        else:",
                "            if not isinstance(value, str):",
                "                return ROUTE_TABLE['default']",
                "            node = node['eq'] if value == node['equals'] else node['ne']",
                "    return node['leaf']",
                "",
                "",
                "def select_member_safe(shape, enforce_domain=True):",
                "    domain = ROUTE_TABLE.get('verified_domain')",
                "    if enforce_domain and domain:",
                "        for feature, bounds in domain.items():",
                "            value = shape.get(feature)",
                "            if not _is_number(value) or float(value) < bounds[0] or float(value) > bounds[1]:",
                "                return ROUTE_TABLE['default']",
                "    return select_member(shape)",
                "",
            ]
        )


def routing_features(shapes: Mapping[str, Mapping[str, Any]]) -> tuple[list[str], list[str]]:
    """Return common numeric and categorical observable shape keys across all workloads."""
    if not shapes:
        return [], []
    keys = set.intersection(*(set(s) for s in shapes.values()))
    numeric = sorted(k for k in keys if is_runtime_feature(k) and all(_is_number(s[k]) for s in shapes.values()))
    categorical = sorted(
        k for k in keys if is_runtime_feature(k) and all(isinstance(s[k], str) for s in shapes.values())
    )
    return numeric, categorical


def candidate_splits(
    ids: Sequence[str],
    shapes: Mapping[str, Mapping[str, Any]],
    numeric: Sequence[str],
    categorical: Sequence[str],
) -> list[tuple[tuple[Any, ...], dict[str, Any], list[str], list[str]]]:
    """Enumerate all valid midpoint threshold and categorical equality predicates."""
    out: list[tuple[tuple[Any, ...], dict[str, Any], list[str], list[str]]] = []
    for feature in numeric:
        values = sorted({float(shapes[w][feature]) for w in ids})
        for lo, hi in zip(values, values[1:]):
            threshold = (lo + hi) / 2.0
            left = [w for w in ids if float(shapes[w][feature]) <= threshold]
            right = [w for w in ids if float(shapes[w][feature]) > threshold]
            out.append(((0, feature, threshold), {"feature": feature, "threshold": threshold}, left, right))
    for feature in categorical:
        for value in sorted({str(shapes[w][feature]) for w in ids}):
            left = [w for w in ids if shapes[w][feature] == value]
            right = [w for w in ids if shapes[w][feature] != value]
            if left and right:
                out.append(((1, feature, value), {"feature": feature, "equals": value}, left, right))
    return out


def _gini(labels: Sequence[str]) -> float:
    counts = Counter(labels)
    n = len(labels)
    return 1.0 - sum((c / n) ** 2 for c in counts.values())


def fit_verified_domain(shapes: Mapping[str, Mapping[str, Any]]) -> dict[str, list[float]]:
    """Compute per-feature [min, max] numeric bounds observed across verified workloads."""
    numeric, _ = routing_features(shapes)
    domain: dict[str, list[float]] = {}
    for feature in numeric:
        vals = [float(s[feature]) for s in shapes.values() if _is_number(s.get(feature))]
        if vals:
            domain[feature] = [min(vals), max(vals)]
    return domain


def fit_route_table(
    shapes: Mapping[str, Mapping[str, Any]],
    labels: Mapping[str, str],
    default: str,
    *,
    include_verified_domain: bool = True,
) -> tuple[RouteTable, list[str]]:
    """Synthesize a compact Gini-optimal decision tree R(w) mapping shapes to specialist IDs."""
    if set(shapes) != set(labels):
        raise ValueError("Shapes and labels must cover the same workloads")
    for label in labels.values():
        _check_member(label)
    numeric, categorical = routing_features(shapes)
    conflicts: list[str] = []

    def build(ids: list[str], depth: int) -> dict[str, Any]:
        present = sorted({labels[w] for w in ids})
        if len(present) == 1:
            return {"leaf": present[0]}
        splits = candidate_splits(ids, shapes, numeric, categorical) if depth < MAX_DEPTH else []
        if not splits:
            counts = Counter(labels[w] for w in ids)
            winner = sorted(counts, key=lambda m: (-counts[m], m))[0]
            conflicts.extend(sorted(w for w in ids if labels[w] != winner))
            return {"leaf": winner}
        n = len(ids)

        def score(item: tuple[tuple[Any, ...], dict[str, Any], list[str], list[str]]) -> tuple[float, tuple[Any, ...]]:
            key, _, left, right = item
            impurity = (
                len(left) * _gini([labels[w] for w in left]) + len(right) * _gini([labels[w] for w in right])
            ) / n
            return (round(impurity, 12), key)

        _, spec, left, right = min(splits, key=score)
        if "threshold" in spec:
            return {**spec, "le": build(left, depth + 1), "gt": build(right, depth + 1)}
        return {**spec, "eq": build(left, depth + 1), "ne": build(right, depth + 1)}

    ordered = sorted(shapes)
    domain = fit_verified_domain(shapes) if include_verified_domain and ordered else None
    table = RouteTable(
        tree=build(ordered, 0) if ordered else {"leaf": default},
        default=default,
        verified_domain=domain,
    )
    return table, sorted(set(conflicts))


def best_fingerprint_split(
    ids: Sequence[str],
    shapes: Mapping[str, Mapping[str, Any]],
    vectors: Mapping[str, Mapping[str, float]],
    *,
    min_side: int = 1,
) -> tuple[dict[str, Any], list[str], list[str], float, float] | None:
    """Find the observable shape split maximizing z-normalized multi-dimensional fingerprint SSE reduction."""
    ordered = list(ids)
    if len(ordered) < 2 * max(1, min_side):
        return None
    numeric, categorical = routing_features({w: shapes[w] for w in ordered})
    splits = candidate_splits(ordered, shapes, numeric, categorical)
    if not splits:
        return None
    all_dims = sorted({dim for w in ordered for dim in vectors.get(w, {})})
    z_map: dict[str, dict[str, float]] = {}
    for dim in all_dims:
        obs = [
            (w, float(vectors[w][dim]))
            for w in ordered
            if w in vectors and dim in vectors[w] and _is_number(vectors[w][dim])
        ]
        if len(obs) < 2:
            continue
        mean = sum(v for _, v in obs) / float(len(obs))
        var = sum((v - mean) ** 2 for _, v in obs) / float(len(obs))
        std = math.sqrt(var)
        if std <= 1e-9:
            continue
        z_map[dim] = {w: (v - mean) / std for w, v in obs}
    if not z_map:
        return None

    best: tuple[float, tuple[Any, ...], dict[str, Any], list[str], list[str], float, float] | None = None
    for key, spec, left, right in splits:
        if len(left) < min_side or len(right) < min_side:
            continue
        total_gain = 0.0
        sq_sep = 0.0
        active_dims = 0
        for vals_by_w in z_map.values():
            l_vals = [vals_by_w[w] for w in left if w in vals_by_w]
            r_vals = [vals_by_w[w] for w in right if w in vals_by_w]
            if not l_vals or not r_vals:
                continue
            comb = l_vals + r_vals
            c_mean = sum(comb) / float(len(comb))
            base_sse = sum((v - c_mean) ** 2 for v in comb)
            l_mean = sum(l_vals) / float(len(l_vals))
            r_mean = sum(r_vals) / float(len(r_vals))
            split_sse = sum((v - l_mean) ** 2 for v in l_vals) + sum((v - r_mean) ** 2 for v in r_vals)
            total_gain += max(0.0, base_sse - split_sse)
            sq_sep += (l_mean - r_mean) ** 2
            active_dims += 1
        if active_dims == 0 or total_gain <= 1e-12:
            continue
        centroid_dist = math.sqrt(sq_sep / float(active_dims))
        candidate = (round(-total_gain, 12), key, spec, left, right, round(total_gain, 6), round(centroid_dist, 6))
        if best is None or candidate[:2] < best[:2]:
            best = candidate
    if best is None:
        return None
    return best[2], best[3], best[4], best[5], best[6]


@dataclass
class CompositeOperator:
    """Assembled operator P(w) routing verified specialists with safe fallback p_fb (Eq. 7)."""

    route_table: RouteTable
    specialists: dict[str, Any]
    fallback: Any
    enforce_domain: bool = True

    def select(self, shape: Mapping[str, Any]) -> tuple[str, Any, bool]:
        member = self.route_table.route_safe(shape, enforce_domain=self.enforce_domain)
        if member == self.route_table.default or member not in self.specialists:
            return self.route_table.default, self.fallback, True
        return member, self.specialists[member], False

    def evaluate_suite(
        self,
        workloads: Mapping[str, Mapping[str, Any]],
        refs_ms: Mapping[str, float],
        latency_fn: Callable[[str, Any, str], float],
        *,
        dispatch_overhead_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Evaluate P(w) end-to-end across a suite, accounting for dispatch overhead."""
        per_workload: dict[str, dict[str, Any]] = {}
        log_speedups: list[float] = []
        fallback_count = 0
        for wid in sorted(workloads):
            shape = workloads[wid]
            member, impl, used_fb = self.select(shape)
            if used_fb:
                fallback_count += 1
            lat = float(latency_fn(member, impl, wid)) + float(dispatch_overhead_ms)
            ref = float(refs_ms[wid])
            sp = ref / lat
            log_speedups.append(math.log(sp))
            per_workload[wid] = {
                "selected_member": member,
                "used_fallback": used_fb,
                "latency_ms": round(lat, 6),
                "ref_ms": round(ref, 6),
                "speedup": round(sp, 4),
            }
        geomean = math.exp(sum(log_speedups) / float(len(log_speedups))) if log_speedups else 0.0
        return {
            "geomean_speedup": round(geomean, 4),
            "fallback_count": fallback_count,
            "workload_count": len(per_workload),
            "per_workload": per_workload,
        }

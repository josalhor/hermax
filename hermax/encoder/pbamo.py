"""Internal bindings for structured PB(AMO) encoders."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from ._compiled import EncodedConstraint
from dataclasses import dataclass
from math import gcd
from heapq import heapify, heappop, heappush

from hermax.formula import CNFPlus

from hermax.internal import _pbamo as _native_pbamo
from hermax.internal._clause_storage import ClauseStorage
from hermax.encoder.card import CardEnc, EncType as CardEncType, ITotalizer
from hermax.encoder.pb_enc import PBEnc, EncType as PBEncType
from hermax.encoder._cardinality_policy import prefer_sequential, prefer_shared_equality
from hermax.internal.kmerge import get_basis, get_conflict_depth, get_short_circuit_subsets


CARD_STRUCTURE_THRESHOLD = 0.27
CARD_FLAT_ENCODING = CardEncType.kmtotalizer


def _append_amo(cnf, lits, *, equality=False):
    clauses, cnf.nv = _native_pbamo._encode_amo_packed(list(lits), cnf.nv, equality)
    clauses = ClauseStorage._wrap(clauses)
    cnf.clauses.extend(clauses.to_lists() if isinstance(cnf.clauses, list) else clauses)


class EncType:
    best = "best"
    mdd = "mdd"
    gswc = "gswc"
    ggpw = "ggpw"
    glpw = "glpw"
    gmto = "gmto"
    rggt = "rggt"


class OverlapPolicy:
    baseline_paper = "baseline_paper"
    paper_best_fit_dynamic_future = "paper_best_fit_dynamic_future"


def _normalize_groups(groups):
    return [[int(lit) for lit in group] for group in groups]


def _normalize_candidate_groups(groups: Iterable[Iterable[int]] | None, *, keep_empty=False):
    if not groups:
        return []
    out = []
    for group in groups:
        uniq = []
        seen = set()
        for lit in group:
            if isinstance(lit, bool) or not isinstance(lit, int) or lit == 0:
                raise ValueError("AMO/EO candidate literals must be non-zero integers.")
            lit_i = lit
            if lit_i in seen:
                continue
            seen.add(lit_i)
            uniq.append(lit_i)
        if uniq or keep_empty:
            out.append(uniq)
    return out


def _pair_support_maps(lits, amo_groups, eo_groups):
    pair_support: dict[tuple[int, int], int] = {}
    eo_pair_support: dict[tuple[int, int], int] = {}
    mutex_neighbors = {int(lit): set() for lit in lits}

    def _add_group_support(group, target):
        for i in range(len(group)):
            li = int(group[i])
            for j in range(i + 1, len(group)):
                lj = int(group[j])
                key = (li, lj) if li < lj else (lj, li)
                target[key] = target.get(key, 0) + 1
                mutex_neighbors[li].add(lj)
                mutex_neighbors[lj].add(li)

    for group in amo_groups:
        _add_group_support(group, pair_support)
    for group in eo_groups:
        _add_group_support(group, pair_support)
        _add_group_support(group, eo_pair_support)

    return pair_support, eo_pair_support, mutex_neighbors


def _pair_score(pair_map, a: int, b: int) -> int:
    if a == b:
        return 0
    key = (a, b) if a < b else (b, a)
    return int(pair_map.get(key, 0))


def _group_is_compatible(mutex_neighbors, lit: int, group) -> bool:
    neighbors = mutex_neighbors.get(int(lit), set())
    return all(int(member) in neighbors for member in group)


def _partition_score(grouping):
    normalized = [tuple(sorted(int(l) for l in group)) for group in grouping if group]
    normalized.sort(key=lambda g: (len(g), g))
    return tuple(normalized)


def _disjoint_candidate_partition(lits, weights, amo_groups, eo_groups, policy):
    """Reuse disjoint cliques without changing the existing partition order."""
    positions = {lit: i for i, lit in enumerate(lits)}
    if len(positions) != len(lits):
        return None
    owners, counts = {}, {}
    for is_eo, candidates in ((False, amo_groups), (True, eo_groups)):
        for group in candidates:
            members = frozenset(group)
            if len(members) < 2:
                continue
            if members not in counts:
                if not members <= positions.keys() or any(lit in owners for lit in members):
                    return None
                counts[members] = [0, 0]
                owners.update((lit, members) for lit in members)
            counts[members][0] += 1
            counts[members][1] += is_eo
    counts.update((frozenset([lit]), [0, 0]) for lit in lits if lit not in owners)

    def priority(members):
        if policy == OverlapPolicy.baseline_paper:
            return min(positions[lit] for lit in members)
        # Each clique starts before the greedy algorithm fills existing cliques.
        degree = len(members) - 1
        pair_count, eo_count = counts[members]
        first = min(members, key=lambda lit: (-weights[lit], lit))
        return (-eo_count * degree, -pair_count * degree, -degree, -weights[first], first)

    return [sorted(group) for group in sorted(counts, key=priority)]


def _nested_candidate_partition(lits, weights, amo_groups, eo_groups, policy):
    """Recognize disjoint maximal cliques with arbitrary contained candidates.

    Nested candidates change support degrees, but not the clique graph. The
    dynamic policy starts each clique in the order of its best initial literal.
    """
    positions = {lit: i for i, lit in enumerate(lits)}
    if len(positions) != len(lits):
        return None
    candidates = {}
    for is_eo, groups in ((False, amo_groups), (True, eo_groups)):
        for group in groups:
            if len(group) < 2:
                continue
            members = frozenset(group)
            counts = candidates.setdefault(members, [0, 0])
            counts[0] += 1
            counts[1] += is_eo
    owners = {}
    maximal = []
    pair_degree, eo_degree = Counter(), Counter()
    for members in sorted(candidates, key=len, reverse=True):
        if not members <= positions.keys():
            return None
        owner = owners.get(next(iter(members)))
        if owner is None:
            if any(lit in owners for lit in members):
                return None
            owner = len(maximal)
            maximal.append(members)
            owners.update((lit, owner) for lit in members)
        elif any(owners.get(lit) != owner for lit in members):
            return None
        pair_count, eo_count = candidates[members]
        degree = len(members) - 1
        if policy != OverlapPolicy.baseline_paper:
            for lit in members:
                pair_degree[lit] += pair_count * degree
                eo_degree[lit] += eo_count * degree
    maximal.extend((lit,) for lit in lits if lit not in owners)

    def priority(members):
        if policy == OverlapPolicy.baseline_paper:
            return min(positions[lit] for lit in members)
        return min(
            (-eo_degree[lit], -pair_degree[lit], 1 - len(members), -weights[lit], lit)
            for lit in members
        )

    return [sorted(group) for group in sorted(maximal, key=priority)]


def choose_overlap_partition(
    lits,
    weights,
    *,
    amo_groups=None,
    eo_groups=None,
    policy: str = OverlapPolicy.paper_best_fit_dynamic_future,
):
    lits = [int(lit) for lit in lits]
    weight_by_lit = {int(lit): int(weight) for lit, weight in zip(lits, weights)}
    amo_groups = _normalize_candidate_groups(amo_groups)
    eo_groups = _normalize_candidate_groups(eo_groups)
    return _choose_overlap_partition_prepared(lits, weight_by_lit, amo_groups, eo_groups, policy)


def _choose_overlap_partition_prepared(lits, weight_by_lit, amo_groups, eo_groups, policy):
    if policy not in {OverlapPolicy.baseline_paper, OverlapPolicy.paper_best_fit_dynamic_future}:
        raise ValueError(f"Unknown overlap policy: {policy!r}")
    partition = _native_pbamo._overlap_partition(
        lits,
        weight_by_lit,
        amo_groups,
        eo_groups,
        policy == OverlapPolicy.baseline_paper,
    )
    if partition is not None:
        return partition
    return _choose_overlap_partition_reference(lits, weight_by_lit, amo_groups, eo_groups, policy)


def _choose_overlap_partition_reference(lits, weight_by_lit, amo_groups, eo_groups, policy):
    """Compatibility path for arbitrary-precision coefficients and aliases."""
    partition = _disjoint_candidate_partition(lits, weight_by_lit, amo_groups, eo_groups, policy)
    if partition is not None:
        return partition
    partition = _nested_candidate_partition(lits, weight_by_lit, amo_groups, eo_groups, policy)
    if partition is not None:
        return partition
    pair_support, eo_pair_support, mutex_neighbors = _pair_support_maps(lits, amo_groups, eo_groups)
    if policy == OverlapPolicy.baseline_paper:
        return _baseline_overlap_partition(lits, mutex_neighbors)
    return _DynamicOverlapPartition(
        lits,
        weight_by_lit,
        pair_support,
        eo_pair_support,
        mutex_neighbors,
    ).partition()


def _baseline_overlap_partition(lits, mutex_neighbors):
    groups: list[list[int]] = []
    for lit in lits:
        if mutex_neighbors[lit]:
            for group in groups:
                if _group_is_compatible(mutex_neighbors, lit, group):
                    group.append(lit)
                    break
            else:
                groups.append([lit])
        else:
            groups.append([lit])
    return [sorted(group) for group in groups]


class _DynamicOverlapPartition:
    """Per-call state for the existing greedy policy; no cross-call cache."""

    def __init__(self, lits, weights, pair_support, eo_support, neighbors):
        self.weights = weights
        self.pair_support = pair_support
        self.eo_support = eo_support
        self.neighbors = neighbors
        self.groups: list[list[int]] = []
        self.remaining = set(lits)
        # Sparse live compatibility in both directions. Each membership
        # corresponds to an edge to the first literal of a distinct group.
        # Unlike one-hot big integers, space is bounded by the graph size.
        self.compatible_members: list[set[int]] = []
        self.group_indices: dict[int, int] = {}
        self.compatible_groups: dict[int, set[int]] = {}
        self.compatible_counts = dict.fromkeys(self.remaining, 0)
        # These degrees never depend on the evolving groups or remaining set.
        # Multiplicity preserves the old score even for repeated input literals.
        counts = Counter(lits)
        self.pair_degrees = self._support_degrees(pair_support, counts)
        self.eo_degrees = self._support_degrees(eo_support, counts)

    def _support_degrees(self, support, counts):
        return {
            lit: sum(
                _pair_score(support, lit, other) * counts[other] for other in self.neighbors[lit]
            )
            for lit in self.remaining
        }

    def _priority(self, lit):
        compatible_count = self.compatible_counts[lit]
        return (
            compatible_count,
            -self.eo_degrees[lit],
            -self.pair_degrees[lit],
            -len(self.neighbors[lit]),
            -self.weights[lit],
            lit,
        )

    def _future_compatibility(self, lit, group):
        candidates = self.compatible_members[self.group_indices[id(group)]]
        neighbors = self.neighbors[lit]
        # Set intersection runs in C and visits the smaller set.
        return len(candidates.intersection(neighbors))

    def _group_score(self, lit, group):
        candidate_weights = [self.weights[member] for member in group] + [self.weights[lit]]
        return (
            sum(_pair_score(self.eo_support, lit, member) for member in group),
            sum(_pair_score(self.pair_support, lit, member) for member in group),
            self._future_compatibility(lit, group),
            len(group),
            -(max(candidate_weights) - min(candidate_weights)),
            sum(candidate_weights),
            -min(group),
        )

    def partition(self):
        # Only the compatibility count is dynamic. Lazy heap updates preserve
        # the full original priority tuple; periodic compaction bounds space.
        queue = [self._priority(lit) for lit in self.remaining]
        heapify(queue)
        while self.remaining:
            priority = heappop(queue)
            lit = priority[-1]
            if lit not in self.remaining or priority[0] != self.compatible_counts[lit]:
                continue

            compatible = self.compatible_groups.pop(lit, ())
            if compatible:
                # Match max() over the original group insertion order on ties.
                index = max(compatible, key=lambda i: (self._group_score(lit, self.groups[i]), -i))
            self.remaining.remove(lit)
            for i in compatible:
                self.compatible_members[i].remove(lit)
            changed = []
            if compatible:
                self.groups[index].append(lit)
                members = self.compatible_members[index]
                removed = members.difference(self.neighbors[lit])
                members.difference_update(removed)
                for other in removed:
                    memberships = self.compatible_groups[other]
                    memberships.remove(index)
                    if not memberships:
                        del self.compatible_groups[other]
                    self.compatible_counts[other] -= 1
                changed = removed
            else:
                group = [lit]
                index = len(self.groups)
                self.groups.append(group)
                self.group_indices[id(group)] = index
                members = self.neighbors[lit].intersection(self.remaining)
                self.compatible_members.append(members)
                for other in members:
                    self.compatible_groups.setdefault(other, set()).add(index)
                    self.compatible_counts[other] += 1
                changed = members

            if len(queue) + len(changed) > 2 * len(self.remaining) + 32:
                queue = [self._priority(other) for other in self.remaining]
                heapify(queue)
            else:
                for other in changed:
                    heappush(queue, self._priority(other))
        return [sorted(group) for group in self.groups]


def amo_upper_bound(weights, groups, lits=None) -> int:
    if lits is None:
        lits = list(range(1, len(weights) + 1))
    weight_by_lit = {int(lit): int(weight) for lit, weight in zip(lits, weights)}
    return sum(max(weight_by_lit[lit] for lit in group) for group in groups)


def extract_features(lits, weights, groups, bound):
    lits = [int(lit) for lit in lits]
    weights = [int(weight) for weight in weights]
    groups = _normalize_groups(groups)
    n_terms = len(lits)
    amo_cap = amo_upper_bound(weights, groups, lits=lits) if groups else 0
    return {
        "n_terms": float(n_terms),
        "n_groups": float(len(groups)),
        "bound_ratio_amo": (float(bound) / float(amo_cap)) if amo_cap > 0 else 0.0,
    }


def extract_cardinality_features(lits, groups, bound):
    lits = [int(lit) for lit in lits]
    groups = _normalize_groups(groups)
    n_terms = len(lits)
    non_singleton = [group for group in groups if len(group) > 1]
    covered = sum(len(group) for group in non_singleton)
    structured_coverage = (float(covered) / float(n_terms)) if n_terms > 0 else 0.0
    mutex_degree_sum = sum((len(group) - 1) * len(group) for group in non_singleton)
    mean_mutex_degree = (float(mutex_degree_sum) / float(n_terms)) if n_terms > 0 else 0.0
    amo_cap = float(len(groups)) if groups else 0.0
    amo_upper_bound_ratio = (float(bound) / amo_cap) if amo_cap > 0.0 else 0.0
    card_structure_score = (
        structured_coverage * (1.0 + mean_mutex_degree) * (amo_upper_bound_ratio**0.5)
    )
    return {
        "n_terms": float(n_terms),
        "n_groups": float(len(groups)),
        "non_singleton_groups": float(len(non_singleton)),
        "structured_coverage": structured_coverage,
        "mean_mutex_degree": mean_mutex_degree,
        "amo_upper_bound_ratio": amo_upper_bound_ratio,
        "card_structure_score": card_structure_score,
    }


def choose_portfolio(lits, weights, groups, bound):
    lits = [int(lit) for lit in lits]
    weights = [int(weight) for weight in weights]
    groups = _normalize_groups(groups)
    return _choose_portfolio_prepared(lits, weights, groups, bound)


def _choose_portfolio_prepared(lits, weights, groups, bound, capacity=None):
    if len(lits) <= 11 or not any(len(group) > 1 for group in groups):
        return "pblib"
    if capacity is None:
        by_lit = dict(zip(lits, weights))
        capacity = sum(max(by_lit[lit] for lit in group) for group in groups)
    if capacity > 3596 * (gcd(*weights) or 1):
        return "pblib"
    return "pbamo"


def choose_cardinality_portfolio(lits, groups, bound):
    n_terms = len(lits)
    features = extract_cardinality_features(lits, groups, bound)
    if n_terms <= 11:
        return "card"
    if features["non_singleton_groups"] == 0.0:
        return "card"
    amo_cap = features["n_groups"]
    card_score = features["card_structure_score"]
    structured_coverage = features["structured_coverage"]

    decision = "card"
    if amo_cap <= 46.5 and card_score > 0.235817:
        if amo_cap <= 31.5:
            decision = "pbamo"
        elif structured_coverage > 0.591751:
            decision = "pbamo"

    if decision == "pbamo":
        if n_terms >= 45 and amo_cap >= 22.0:
            return "card"
        if n_terms >= 40 and card_score < 1.0:
            return "card"
        return "pbamo"
    return "card"


def choose_encoding(lits, weights, groups, bound):
    """Select an encoder using the propagation-weighted tree.

    The original fit counts GGPW's sizes twice. Use GCD-reduced features
    and prefer GSWC over RGGT/GGPW for reduced bounds up to three.
    """
    weights = [int(weight) for weight in weights]
    groups = _normalize_groups(groups)
    return _choose_encoding_prepared(lits, weights, groups, int(bound))


def _choose_encoding_prepared(lits, weights, groups, bound):
    divisor = gcd(*weights) or 1
    reduced_bound = bound // divisor

    if len(groups) <= 24:
        if reduced_bound <= 2:
            return EncType.gswc
        if sum(len(group) > 1 for group in groups) <= 11:
            return EncType.mdd
        return EncType.gswc if reduced_bound <= 3 else EncType.rggt

    if reduced_bound <= 3:
        return EncType.gswc

    # Compare the reduced mean with the fitted threshold 971/64.
    # Integer arithmetic preserves the exact boundary and scale invariance.
    if 64 * sum(weights) <= 971 * len(weights) * divisor:
        return EncType.rggt if reduced_bound <= 95 else EncType.mdd
    return EncType.ggpw


@dataclass(frozen=True)
class _PreparedStructure:
    """Selected partition and original candidate facts for one encoding call."""

    groups: tuple[tuple[int, ...], ...]
    amo_groups: tuple[tuple[int, ...], ...]
    eo_groups: tuple[tuple[int, ...], ...]

    @property
    def is_flat(self) -> bool:
        return not (
            self.amo_groups or self.eo_groups or any(len(group) > 1 for group in self.groups)
        )

    def append_candidate_clauses(self, cnf: CNFPlus) -> None:
        candidates = [
            (group, equality)
            for groups, equality in ((self.amo_groups, False), (self.eo_groups, True))
            for group in groups
        ]
        if len(candidates) <= 1:
            for group, equality in candidates:
                _append_amo(cnf, sorted(set(group)), equality=equality)
            return
        # Detect disjoint maximal cliques. Contained candidates need only
        # their ALO (if EO); preserve the original order of emitted facts.
        # Fall back to the original path for genuinely overlapping maxima.
        keep = set()
        owners = {}
        for i in sorted(range(len(candidates)), key=lambda i: -len(candidates[i][0])):
            group, equality = candidates[i]
            if len(group) < 2:
                continue
            owner = owners.get(group[0])
            if owner is None:
                if any(lit in owners for lit in group):
                    keep = None
                    break
                keep.add(i)
                owners.update((lit, i) for lit in group)
            elif any(owners.get(lit) != owner for lit in group):
                keep = None
                break
        for i, (group, equality) in enumerate(candidates):
            if keep is None or i in keep:
                _append_amo(cnf, sorted(set(group)), equality=equality)
            elif equality:
                members = set(group)
                if not any(-lit in members for lit in members):
                    cnf.clauses.append(sorted(members))

    def append_eo_clauses(self, cnf: CNFPlus) -> None:
        for group in self.eo_groups:
            ordered = sorted(set(group))
            cnf.clauses.append(ordered)


class PBAMOEnc:
    _new_cnf = CNFPlus
    _pb_encoder = PBEnc
    _card_encoder = CardEnc
    _totalizer = ITotalizer
    _emit_candidate_facts = True

    @staticmethod
    def _encode_leq_native(**kwargs):
        return _native_pbamo.encode_leq(**kwargs)

    @staticmethod
    def _encode_eq_native(**kwargs):
        return _native_pbamo.encode_eq(**kwargs)

    @staticmethod
    def _validate_pb_input(lits, weights, bound) -> None:
        if len(lits) != len(weights):
            raise ValueError("Same number of literals and weights is expected.")
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise ValueError("PB bound must be an integer.")
        for lit in lits:
            if lit == 0 or (
                type(lit) is not int and (isinstance(lit, bool) or not isinstance(lit, int))
            ):
                raise ValueError("PB literals must be non-zero integers.")
        for weight in weights:
            if type(weight) is not int and (
                isinstance(weight, bool) or not isinstance(weight, int)
            ):
                raise ValueError("PB weights must be integers.")
            if weight < 0:
                raise ValueError("PB weights must be non-negative.")

    @staticmethod
    def _validate_partition_groups(lits, groups) -> None:
        """Check explicit structured-PB groups before calling the native layer."""
        seen: list[int] = []
        for group in groups:
            if not group:
                raise ValueError("PBAMO groups must be non-empty.")
            for lit in group:
                if lit == 0 or (
                    type(lit) is not int and (isinstance(lit, bool) or not isinstance(lit, int))
                ):
                    raise ValueError("PBAMO group literals must be non-zero integers.")
                seen.append(lit)
        members = set(seen)
        if len(seen) != len(lits) or len(members) != len(seen) or members != set(lits):
            raise ValueError(
                "PBAMO groups must form a duplicate-free partition of the PB literals."
            )

    @classmethod
    def multi_leq(cls, lits, stubs, top_id, kmerge_config=None):
        """Encode multiple PB constraints using a shared basis sum.

        Args:
            lits: The literal core (ordered dimacs IDs).
            stubs: List of PBConstraintStub (weights, bound, op).
            top_id: The current top variable ID.
        """

        for stub in stubs:
            cls._validate_pb_input(lits, stub.weights, stub.bound)
            if tuple(stub.lits) != tuple(lits):
                raise ValueError(
                    "PB constraint stub literals must align with the shared literal core."
                )
            if stub.op not in ("<=", "=="):
                raise ValueError(f"Unsupported PB comparison: {stub.op!r}")

        cnf = cls._new_cnf()
        cnf.nv = cls._auto_top(lits, top_id)

        # Resolve trivial constraints before building a shared circuit.
        # Retain nonzero redundant weights in basis selection when other
        # constraints remain, so this shortcut does not change their basis.
        active_stubs = []
        basis_stubs = []
        for stub in stubs:
            total = sum(stub.weights)
            bound = stub.bound
            if bound < 0 or (stub.op == "==" and bound > total):
                cnf.clauses.append([])
                return cnf
            if total:
                basis_stubs.append(stub)
            if (stub.op == "<=" and bound >= total) or total == 0:
                continue
            active_stubs.append(stub)
        if not active_stubs:
            return cnf

        stubs = active_stubs
        weights_list = [s.weights for s in basis_stubs]
        basis = get_basis(weights_list, config=kmerge_config)

        # 1. Decompose basis into bit columns and encode with Totalizers
        max_b = max(basis)
        num_bits = max_b.bit_length()

        # Column outputs: col_bits[bit_idx] = list of unary bits representing the count
        col_bits = []
        for b_idx in range(num_bits):
            mask = 1 << b_idx
            active_lits = [lit for i, lit in enumerate(lits) if basis[i] & mask]
            if not active_lits:
                col_bits.append([])
                continue

            # Use Totalizer for the column
            tot = cls._totalizer(lits=active_lits, ubound=len(active_lits), top_id=cnf.nv)
            cnf.clauses.extend(tot.cnf.clauses)
            cnf.nv = max(cnf.nv, tot.cnf.nv)
            # tot.rhs[k] corresponds to 'sum >= k+1'
            col_bits.append(tot.rhs)

        # 2. Build a carry adder for the Basis Sum
        # Binary representation of basis sum: basis_out[idx] is bit with weight 2^idx
        basis_out = []
        carry_bits = []  # bits to be added to the next column

        # Continue until every source column and every generated carry has
        # been consumed. A fixed overflow allowance is unsound for wide
        # unary columns.
        b_idx = 0
        while b_idx < num_bits or carry_bits:
            current_inputs = []
            if b_idx < len(col_bits):
                current_inputs.extend(col_bits[b_idx])
            current_inputs.extend(carry_bits)
            carry_bits = []

            if not current_inputs:
                basis_out.append(0)
                b_idx += 1
                continue

            # Simple Full Adder reduction of current_inputs
            while len(current_inputs) > 2:
                # FA(a, b, c) -> (sum, carry)
                a, b, c = current_inputs.pop(), current_inputs.pop(), current_inputs.pop()
                cnf.nv += 2
                s_bit, c_bit = cnf.nv - 1, cnf.nv

                # FA Clauses:
                # Sum bit: s <-> a^b^c
                for combo in [(1, 1, 1), (1, -1, -1), (-1, 1, -1), (-1, -1, 1)]:
                    cnf.clauses.append([-combo[0] * a, -combo[1] * b, -combo[2] * c, s_bit])
                    cnf.clauses.append([combo[0] * a, combo[1] * b, combo[2] * c, -s_bit])

                # Carry bit: c_out <-> (a&b)|(b&c)|(a&c)
                cnf.clauses.append([-a, -b, c_bit])
                cnf.clauses.append([-a, -c, c_bit])
                cnf.clauses.append([-b, -c, c_bit])
                cnf.clauses.append([a, b, -c_bit])
                cnf.clauses.append([a, c, -c_bit])
                cnf.clauses.append([b, c, -c_bit])

                current_inputs.append(s_bit)
                carry_bits.append(c_bit)

            if len(current_inputs) == 2:
                # Half Adder: a+b -> (sum, carry)
                a, b = current_inputs.pop(), current_inputs.pop()
                cnf.nv += 2
                s_bit, c_bit = cnf.nv - 1, cnf.nv
                # s <-> a^b
                cnf.clauses.append([-a, -b, -s_bit])
                cnf.clauses.append([a, b, -s_bit])
                cnf.clauses.append([-a, b, s_bit])
                cnf.clauses.append([a, -b, s_bit])
                # c <-> a&b
                cnf.clauses.append([-a, -b, c_bit])
                cnf.clauses.append([a, -c_bit])
                cnf.clauses.append([b, -c_bit])

                basis_out.append(s_bit)
                carry_bits.append(c_bit)
            elif len(current_inputs) == 1:
                basis_out.append(current_inputs.pop())
            else:
                basis_out.append(0)

            b_idx += 1

        # 3. Encode each constraint's Delta part
        for stub in stubs:
            delta_weights = [stub.weights[i] - basis[i] for i in range(len(lits))]

            if (
                kmerge_config is not None
                and kmerge_config.use_slack_tripwire
                and kmerge_config.use_short_circuit_penalty
            ):
                max_basis = sum(basis)
                if max_basis > int(stub.bound):
                    conflict_depth = get_conflict_depth(basis, int(stub.bound))
                    abort_depth = int(kmerge_config.slack_conflict_depth_abort)
                    if conflict_depth is not None and conflict_depth < abort_depth:
                        for subset in get_short_circuit_subsets(
                            basis, int(stub.bound), conflict_depth
                        ):
                            cnf.clauses.append([-int(lits[idx]) for idx in subset])

            # Final sum = S_basis + S_delta
            # Inputs to final encoder: BasisBits (weights 2^j) + DeltaLits (weights delta_w_i)
            final_lits = []
            final_weights = []

            for j, b_bit in enumerate(basis_out):
                if b_bit != 0:
                    final_lits.append(b_bit)
                    final_weights.append(1 << j)

            for i, d_w in enumerate(delta_weights):
                if d_w > 0:
                    final_lits.append(lits[i])
                    final_weights.append(d_w)

            # The shared basis circuit is a sound upper-bound encoding. An
            # equality additionally needs a lower bound, but encoding equality
            # directly over the shared binary sum is unsound. Keep the shared
            # upper bound and add only the missing direct lower bound.
            if stub.op not in ("<=", "=="):
                raise ValueError(f"Unsupported PB comparison: {stub.op!r}")
            sub_cnf = cls._encode_flat_pb(
                final_lits,
                final_weights,
                stub.bound,
                "<",
                cnf.nv,
                PBEncType.adder,
            )

            cnf.clauses.extend(sub_cnf.clauses)
            cnf.nv = max(cnf.nv, sub_cnf.nv)

            if stub.op == "==":
                lower_cnf = cls._encode_flat_pb(
                    list(lits),
                    list(stub.weights),
                    stub.bound,
                    ">",
                    cnf.nv,
                    PBEncType.adder,
                )
                cnf.clauses.extend(lower_cnf.clauses)
                cnf.nv = max(cnf.nv, lower_cnf.nv)

        return cnf

    @classmethod
    def leq(
        cls,
        lits,
        weights,
        groups,
        bound,
        top_id=None,
        encoding=EncType.best,
        emit_amo=True,
        *,
        _conditions=(),
        _track_enforcement=False,
    ):
        cls._validate_pb_input(lits, weights, bound)
        cls._validate_partition_groups(lits, groups)
        return cls._encode_grouped_leq(
            list(map(int, lits)),
            list(map(int, weights)),
            _normalize_groups(groups),
            bound,
            top_id,
            encoding,
            emit_amo,
            _conditions=_conditions,
            _track_enforcement=_track_enforcement,
        )

    @classmethod
    def _encode_grouped_leq(
        cls,
        lits,
        weights,
        groups,
        bound,
        top_id=None,
        encoding=EncType.best,
        emit_amo=True,
        *,
        _conditions=(),
        _track_enforcement=False,
    ):
        # Automatic partitions are either explicitly validated or constructed
        # from the inputs. Keep the legacy duplicate-input error; the native
        # encoder also checks the partition before use.
        if len(set(lits)) != len(lits):
            cls._validate_partition_groups(lits, groups)
        wlits = list(zip(lits, weights))
        grouped = list(map(list, groups))
        if top_id is None:
            top_id = max((abs(int(lit)) for lit in lits), default=0)
        if encoding == EncType.best:
            encoding = _choose_encoding_prepared(lits, weights, grouped, int(bound))
        kwargs = dict(conditionals=list(_conditions)) if _conditions else {}
        if _track_enforcement:
            if emit_amo or _conditions:
                raise ValueError("A guardable encoding requires unguarded caller-owned AMOs.")
            kwargs["track_enforcement"] = True
        result = cls._encode_leq_native(
            wlits=wlits,
            groups=grouped,
            bound=int(bound),
            top_id=int(top_id),
            encoder=str(encoding),
            emit_amo=bool(emit_amo),
            **kwargs,
        )
        if _track_enforcement:
            clauses, max_aux, enforcement = result
            return EncodedConstraint(clauses, max(int(top_id), int(max_aux)), enforcement)
        clauses, max_aux = result
        cnf = cls._new_cnf()
        cnf.clauses = clauses
        cnf.nv = max(int(top_id), int(max_aux))
        return cnf

    @classmethod
    def equals(
        cls, lits, weights, groups, bound, top_id=None, encoding=EncType.rggt, emit_amo=True
    ):
        """Encode a grouped equality with one shared RGGT sum tree.

        With ``emit_amo=False``, callers must enforce the supplied AMO groups.
        """
        cls._validate_pb_input(lits, weights, bound)
        cls._validate_partition_groups(lits, groups)
        return cls._encode_grouped_eq(
            list(map(int, lits)),
            list(map(int, weights)),
            _normalize_groups(groups),
            bound,
            top_id,
            encoding,
            emit_amo,
        )

    @classmethod
    def _encode_grouped_eq(
        cls, lits, weights, groups, bound, top_id=None, encoding=EncType.rggt, emit_amo=True
    ):
        if len(set(lits)) != len(lits):
            cls._validate_partition_groups(lits, groups)
        if encoding != EncType.rggt:
            raise ValueError("Native equality is supported only by the rggt encoder.")
        if top_id is None:
            top_id = max(map(abs, lits), default=0)
        clauses, nv = cls._encode_eq_native(
            wlits=list(zip(lits, weights)),
            groups=list(map(list, groups)),
            bound=bound,
            top_id=int(top_id),
            encoder=encoding,
            emit_amo=bool(emit_amo),
        )
        cnf = cls._new_cnf()
        cnf.clauses = clauses
        cnf.nv = int(nv)
        return cnf

    @classmethod
    def _normalize_structure(cls, lits, groups, amo_groups, eo_groups) -> _PreparedStructure:
        partition = [list(group) for group in groups] if groups is not None else None
        if partition is not None:
            cls._validate_partition_groups(lits, partition)
        amo = _normalize_candidate_groups(amo_groups)
        eo = _normalize_candidate_groups(eo_groups, keep_empty=True)
        if partition is not None and (amo or eo):
            raise ValueError(
                "Provide either disjoint groups or overlapping AMO/EO candidates, not both."
            )
        if amo or eo:
            available = set(lits)
            if any(lit not in available for group in amo + eo for lit in group):
                raise ValueError("AMO/EO candidate literals must belong to the PB inputs.")
        return _PreparedStructure(
            tuple(map(tuple, partition or ())),
            tuple(map(tuple, amo)),
            tuple(map(tuple, eo)),
        )

    @classmethod
    def _prepare_structure(cls, lits, weights, structure, policy) -> _PreparedStructure:
        if structure.groups:
            return structure
        partition = (
            _choose_overlap_partition_prepared(
                lits,
                dict(zip(lits, weights)),
                structure.amo_groups,
                tuple(group for group in structure.eo_groups if group),
                policy,
            )
            if structure.amo_groups or structure.eo_groups
            else [[lit] for lit in lits]
        )
        return _PreparedStructure(
            tuple(map(tuple, partition)), structure.amo_groups, structure.eo_groups
        )

    @classmethod
    def _encode_amo(cls, lits, top_id, structure, *, equality=False):
        cnf = cls._new_cnf()
        cnf.nv = top_id
        _append_amo(cnf, lits, equality=equality)
        # Global AMO implies all candidate AMOs; EO candidates still require a choice.
        if cls._emit_candidate_facts:
            structure.append_eo_clauses(cnf)
        cnf.nv = max(cnf.nv, top_id)
        return cnf

    @staticmethod
    def _auto_top(lits, top_id):
        if top_id is not None and (
            isinstance(top_id, bool) or not isinstance(top_id, int) or top_id < 0
        ):
            raise ValueError("top_id must be a non-negative integer.")
        top = max(max(map(abs, lits), default=0), top_id or 0)
        if top >= (1 << 31) - 1:
            raise ValueError("literal or top_id is outside the supported variable ID range.")
        return top

    @classmethod
    def _constant_result(cls, top_id, structure, *, impossible=False):
        cnf = cls._new_cnf()
        cnf.nv = top_id
        if impossible:
            cnf.clauses.append([])
        elif cls._emit_candidate_facts:
            structure.append_candidate_clauses(cnf)
        return cnf

    @staticmethod
    def _grouped_capacity(lits, weights, groups, total):
        if total == 0 or len(groups) == len(lits):
            return total
        by_lit = dict(zip(lits, weights))
        if len(by_lit) != len(lits):
            return total
        return sum(max(by_lit[lit] for lit in group) for group in groups)

    @staticmethod
    def _wide_pb(total_weight, bound):
        return max(total_weight, bound) > (1 << 63) - 1

    @classmethod
    def _wide_encode(cls, lits, weights, bound, top_id, structure, *, equality):
        # Normalize in Python before the native unsigned conversion. A wide
        # equality uses the direct sum tree, avoiding an overflowing complement.
        divisor = gcd(*weights) or 1
        if equality and bound % divisor:
            return cls._constant_result(top_id, structure, impossible=True)
        weights = [weight // divisor for weight in weights]
        bound //= divisor
        method = cls.equals if equality else cls.leq
        cnf = method(
            lits=lits,
            weights=weights,
            groups=structure.groups,
            bound=bound,
            top_id=top_id,
            encoding=EncType.rggt if equality else EncType.mdd,
            emit_amo=False,
        )
        if cls._emit_candidate_facts:
            structure.append_candidate_clauses(cnf)
        return cnf

    @staticmethod
    def _guard_result(cnf, conditions):
        # Unsupported encoders keep blanket guarding. No interpretation of
        # arbitrary CNF clauses as definitions.
        if conditions:
            clauses = cnf.clauses
            for condition in conditions:
                if hasattr(clauses, "with_literal"):
                    clauses = clauses.with_literal(-condition)
                else:
                    clauses = [list(row) + [-condition] for row in clauses]
            cnf.clauses = clauses
        return cnf

    @classmethod
    def auto_leq(
        cls,
        *,
        lits,
        weights,
        bound,
        groups=None,
        amo_groups=None,
        eo_groups=None,
        top_id=None,
        overlap_policy: str = OverlapPolicy.paper_best_fit_dynamic_future,
        structured_encoding=EncType.best,
        _conditions=(),
        _track_enforcement=False,
    ):
        if _track_enforcement and (_conditions or cls._emit_candidate_facts):
            raise ValueError("A guardable encoding requires unguarded caller-owned structure.")
        if _conditions and cls._emit_candidate_facts:
            raise ValueError("Conditional encoding requires caller-owned structure facts.")
        cls._validate_pb_input(lits, weights, bound)
        lits = [int(lit) for lit in lits]
        weights = [int(weight) for weight in weights]
        structure = cls._normalize_structure(lits, groups, amo_groups, eo_groups)
        top_id = max(cls._auto_top(lits, top_id), max(map(abs, _conditions), default=0))
        return cls._auto_leq_prepared(
            lits=lits,
            weights=weights,
            bound=bound,
            top_id=top_id,
            structure=structure,
            overlap_policy=overlap_policy,
            structured_encoding=structured_encoding,
            _conditions=_conditions,
            _track_enforcement=_track_enforcement,
        )

    @classmethod
    def _auto_leq_prepared(
        cls,
        *,
        lits,
        weights,
        bound,
        top_id,
        structure,
        overlap_policy=OverlapPolicy.paper_best_fit_dynamic_future,
        structured_encoding=EncType.best,
        _conditions=(),
        _track_enforcement=False,
    ):
        """Automatic upper bound on validated positive-weight inputs."""
        if bound < 0 or any(not group for group in structure.eo_groups):
            return cls._guard_result(
                cls._constant_result(top_id, structure, impossible=True), _conditions
            )
        if bound == 1 and all(weight == 1 for weight in weights):
            return cls._guard_result(cls._encode_amo(lits, top_id, structure), _conditions)
        structure = cls._prepare_structure(lits, weights, structure, overlap_policy)
        if _conditions:
            return cls._encode_leq_prepared(
                lits, weights, bound, top_id, structure, structured_encoding, conditions=_conditions
            )
        kwargs = dict(track_enforcement=True) if _track_enforcement else {}
        return cls._encode_leq_prepared(
            lits, weights, bound, top_id, structure, structured_encoding, **kwargs
        )

    @staticmethod
    def _prefer_small_mdd(lits, structure, encoding, conditions):
        # The small grouped decision tree is bounded independently of
        # coefficient magnitude. Preserve aliases and explicit choices.
        return (
            not conditions
            and encoding == EncType.best
            and len(lits) <= 11
            and any(len(group) > 1 for group in structure.groups)
            and len({abs(lit) for lit in lits}) == len(lits)
        )

    @classmethod
    def _encode_flat_pb(cls, lits, weights, bound, comparator, top_id, encoding, *, conditions=()):
        """Public PBAMO results retain the conventional encoder contract."""
        method = {"<": cls._pb_encoder.leq, ">": cls._pb_encoder.geq, "=": cls._pb_encoder.equals}[
            comparator
        ]
        return method(
            lits=lits,
            weights=weights,
            bound=bound,
            top_id=top_id,
            encoding=encoding,
            **({"conditionals": conditions} if conditions else {}),
        )

    @classmethod
    def _encode_flat_card(cls, lits, bound, comparator, top_id, encoding):
        method = {
            "<": cls._card_encoder.atmost,
            ">": cls._card_encoder.atleast,
            "=": cls._card_encoder.equals,
        }[comparator]
        return method(lits=lits, bound=bound, top_id=top_id, encoding=encoding)

    @classmethod
    def _encode_leq_prepared(
        cls,
        lits,
        weights,
        bound,
        top_id,
        structure,
        structured_encoding,
        *,
        conditions=(),
        small_hard=True,
        track_enforcement=False,
    ):
        """Encode the upper inequality without repeating structural analysis."""
        small_mdd = small_hard and cls._prefer_small_mdd(
            lits, structure, structured_encoding, conditions
        )
        if all(weight == 1 for weight in weights):
            if small_mdd:
                return cls._encode_atmost_prepared(
                    lits,
                    bound,
                    top_id,
                    structure,
                    structured_encoding,
                    CARD_FLAT_ENCODING,
                    small_mdd=True,
                    track_enforcement=track_enforcement,
                )
            if conditions:
                return cls._encode_atmost_prepared(
                    lits,
                    bound,
                    top_id,
                    structure,
                    structured_encoding,
                    CARD_FLAT_ENCODING,
                    conditions=conditions,
                )
            return cls._encode_atmost_prepared(
                lits,
                bound,
                top_id,
                structure,
                structured_encoding,
                CARD_FLAT_ENCODING,
                **({"track_enforcement": True} if track_enforcement else {}),
            )

        total_weight = sum(weights)
        capacity = cls._grouped_capacity(lits, weights, structure.groups, total_weight)
        if bound >= capacity:
            return cls._guard_result(cls._constant_result(top_id, structure), conditions)
        if cls._wide_pb(total_weight, bound):
            return cls._guard_result(
                cls._wide_encode(lits, weights, bound, top_id, structure, equality=False),
                conditions,
            )
        # With repeated literals, the legacy routing estimate uses the last
        # weight of each literal, not the conservative capacity used above.
        if (
            not small_mdd
            and _choose_portfolio_prepared(
                lits,
                weights,
                structure.groups,
                bound,
                capacity if len(set(lits)) == len(lits) else None,
            )
            == "pblib"
        ):
            cnf = cls._encode_flat_pb(
                lits, weights, bound, "<", top_id, PBEncType.best, conditions=conditions
            )
        else:
            enc = EncType.mdd if small_mdd else structured_encoding
            if enc == EncType.best:
                enc = _choose_encoding_prepared(lits, weights, structure.groups, bound)
            kwargs = dict(_conditions=conditions) if conditions else {}
            if track_enforcement:
                kwargs["_track_enforcement"] = True
            cnf = cls._encode_grouped_leq(
                lits=lits,
                weights=weights,
                groups=structure.groups,
                bound=bound,
                top_id=top_id,
                encoding=enc,
                emit_amo=False,
                **kwargs,
            )
        if cls._emit_candidate_facts:
            structure.append_candidate_clauses(cnf)
        cnf.nv = max(int(cnf.nv), top_id)
        return cnf

    @classmethod
    def auto_eq(
        cls,
        *,
        lits,
        weights,
        bound,
        groups=None,
        amo_groups=None,
        eo_groups=None,
        top_id=None,
        overlap_policy: str = OverlapPolicy.paper_best_fit_dynamic_future,
        structured_encoding=EncType.best,
    ):
        cls._validate_pb_input(lits, weights, bound)
        lits = [int(lit) for lit in lits]
        weights = [int(weight) for weight in weights]
        structure = cls._normalize_structure(lits, groups, amo_groups, eo_groups)
        top_id = cls._auto_top(lits, top_id)

        return cls._auto_eq_prepared(
            lits=lits,
            weights=weights,
            bound=bound,
            top_id=top_id,
            structure=structure,
            overlap_policy=overlap_policy,
            structured_encoding=structured_encoding,
        )

    @classmethod
    def _auto_eq_prepared(
        cls,
        *,
        lits,
        weights,
        bound,
        top_id,
        structure,
        overlap_policy=OverlapPolicy.paper_best_fit_dynamic_future,
        structured_encoding=EncType.best,
    ):
        """Automatic equality on validated positive-weight inputs."""
        total_weight = sum(weights)
        if bound < 0 or bound > total_weight or any(not group for group in structure.eo_groups):
            cnf = cls._new_cnf()
            cnf.nv = top_id
            cnf.clauses.append([])
            return cnf

        if bound == 1 and all(weight == 1 for weight in weights):
            return cls._encode_amo(lits, top_id, structure, equality=True)
        structure = cls._prepare_structure(lits, weights, structure, overlap_policy)

        capacity = cls._grouped_capacity(lits, weights, structure.groups, total_weight)
        if bound > capacity:
            return cls._constant_result(top_id, structure, impossible=True)
        if bound == capacity:
            # At the grouped maximum, every positive-capacity group must
            # attain its own maximum. A flat maximum also handles repeated
            # occurrences without collapsing their weights into a dict.
            cnf = cls._new_cnf()
            cnf.nv = top_id
            if capacity == total_weight:
                for lit, weight in zip(lits, weights):
                    if weight:
                        cnf.clauses.append([lit])
            else:
                by_lit = dict(zip(lits, weights))
                for group in structure.groups:
                    maximum = max(by_lit[lit] for lit in group)
                    if maximum:
                        allowed = []
                        for lit in group:
                            if by_lit[lit] == maximum:
                                allowed.append(lit)
                            else:
                                cnf.clauses.append([-lit])
                        cnf.clauses.append(allowed)
            if cls._emit_candidate_facts:
                structure.append_candidate_clauses(cnf)
            return cnf
        if cls._wide_pb(total_weight, bound):
            return cls._wide_encode(lits, weights, bound, top_id, structure, equality=True)

        # No structural signal: keep the stronger dedicated equals backend.
        if structure.is_flat:
            if all(weight == 1 for weight in weights):
                if bound == len(lits) - 1:
                    return cls._encode_amo([-lit for lit in lits], top_id, structure, equality=True)
                small_bound = min(bound, len(lits) - bound)
                if len({abs(lit) for lit in lits}) == len(lits):
                    shared = prefer_shared_equality(len(lits), bound)
                else:
                    # Alias inputs retain their existing equality route.
                    shared = 2 <= small_bound <= 3 and len(set(lits)) == len(lits)
                if shared:
                    counted = lits if bound == small_bound else [-lit for lit in lits]
                    return cls._encode_grouped_eq(
                        lits=counted,
                        weights=weights,
                        groups=[[lit] for lit in counted],
                        bound=small_bound,
                        top_id=top_id,
                        emit_amo=False,
                    )
                return cls._encode_flat_card(lits, bound, "=", top_id, CARD_FLAT_ENCODING)

            return cls._encode_flat_pb(lits, weights, bound, "=", top_id, PBEncType.best)

        return cls._encode_eq_prepared(
            lits,
            weights,
            bound,
            top_id,
            structure,
            overlap_policy,
            structured_encoding,
        )

    @classmethod
    def _encode_eq_prepared(
        cls, lits, weights, bound, top_id, structure, overlap_policy, structured_encoding
    ):
        upper = cls._encode_leq_prepared(
            lits, weights, bound, top_id, structure, structured_encoding, small_hard=False
        )
        # Original AMO/EO candidates apply only to the direct upper side.
        # Negating them for the lower side is unsound, particularly for EO.
        lower = cls.auto_leq(
            lits=[-lit for lit in lits],
            weights=weights,
            bound=sum(weights) - bound,
            top_id=max(top_id, int(upper.nv)),
            overlap_policy=overlap_policy,
            structured_encoding=structured_encoding,
        )
        cnf = cls._new_cnf()
        cnf.clauses.extend(upper.clauses)
        cnf.clauses.extend(lower.clauses)
        cnf.nv = max(int(upper.nv), int(lower.nv), top_id)
        return cnf

    @classmethod
    def _auto_atmost(
        cls,
        *,
        lits,
        bound,
        groups=None,
        amo_groups=None,
        eo_groups=None,
        top_id=None,
        overlap_policy: str = OverlapPolicy.paper_best_fit_dynamic_future,
        structured_encoding=EncType.best,
        flat_encoding=CARD_FLAT_ENCODING,
    ):
        lits = [int(lit) for lit in lits]
        structure = cls._normalize_structure(lits, groups, amo_groups, eo_groups)
        top_id = cls._auto_top(lits, top_id)
        bound = int(bound)
        if bound < 0 or any(not group for group in structure.eo_groups):
            return cls._constant_result(top_id, structure, impossible=True)
        if bound == 1:
            return cls._encode_amo(lits, top_id, structure)
        structure = cls._prepare_structure(lits, [1] * len(lits), structure, overlap_policy)
        return cls._encode_atmost_prepared(
            lits,
            bound,
            top_id,
            structure,
            structured_encoding,
            flat_encoding,
            small_mdd=cls._prefer_small_mdd(lits, structure, structured_encoding, ()),
        )

    @classmethod
    def _encode_atmost_prepared(
        cls,
        lits,
        bound,
        top_id,
        structure,
        structured_encoding,
        flat_encoding,
        *,
        conditions=(),
        small_mdd=False,
        track_enforcement=False,
    ):
        if bound >= len(lits) or (len(set(lits)) == len(lits) and bound >= len(structure.groups)):
            return cls._guard_result(cls._constant_result(top_id, structure), conditions)
        flat = structure.is_flat
        native_guarded = False
        if flat or (
            not small_mdd and choose_cardinality_portfolio(lits, structure.groups, bound) == "card"
        ):
            if (
                flat
                and flat_encoding == CardEncType.kmtotalizer
                and prefer_sequential(len(lits), bound)
                and len({abs(lit) for lit in lits}) == len(lits)
            ):
                flat_encoding = CardEncType.seqcounter
            cnf = cls._encode_flat_card(lits, bound, "<", top_id, flat_encoding)
        else:
            enc = EncType.mdd if small_mdd else structured_encoding
            if enc == EncType.best:
                enc = _choose_encoding_prepared(lits, [1] * len(lits), structure.groups, bound)
            native_guarded = bool(conditions)
            kwargs = dict(_conditions=conditions) if conditions else {}
            if track_enforcement:
                kwargs["_track_enforcement"] = True
            cnf = cls._encode_grouped_leq(
                lits=lits,
                weights=[1] * len(lits),
                groups=structure.groups,
                bound=bound,
                top_id=top_id,
                encoding=enc,
                emit_amo=False,
                **kwargs,
            )
        if conditions and not native_guarded:
            cnf = cls._guard_result(cnf, conditions)
        if cls._emit_candidate_facts:
            structure.append_candidate_clauses(cnf)
        cnf.nv = max(int(cnf.nv), top_id)
        return cnf


def available_encoders():
    return [EncType.best, *_native_pbamo.available_encoders()]


__all__ = [
    "CARD_FLAT_ENCODING",
    "CARD_STRUCTURE_THRESHOLD",
    "EncType",
    "OverlapPolicy",
    "PBAMOEnc",
    "amo_upper_bound",
    "available_encoders",
    "choose_cardinality_portfolio",
    "choose_encoding",
    "choose_overlap_partition",
    "choose_portfolio",
    "extract_cardinality_features",
    "extract_features",
]

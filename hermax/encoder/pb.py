from typing import List, Dict, Any, Optional, Set, Tuple
from hermax.encoder.pbamo import PBAMOEnc
from hermax.internal.pb_normalize import normalize_signed_terms
from hermax.internal.structure_facts import StructureFacts
from hermax.internal.kmerge import (
    DEFAULT_KMERGE_CONFIG,
    KMergeConfig,
    PBConstraintStub,
    get_shared_support_ratio,
    partition_constraints,
    resolve_cluster_config,
)
from dataclasses import dataclass


@dataclass(frozen=True)
class PBItem:
    """
    Represents a single Pseudo-Boolean or Cardinality constraint for compilation.

    :param lits: DIMACS-style literals.
    :param bound: The Right-Hand Side (RHS) value.
    :param weights: Signed integer weights. If None, all weights are assumed to be 1.
    :param cmp_op: Comparison operator (``'<='`` or ``'=='``).
    """

    lits: List[int]
    bound: int
    weights: Optional[List[int]] = None
    cmp_op: str = "<="

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validate the finite-domain PB contract before any encoder casts it."""
        if self.cmp_op not in {"<=", "=="}:
            raise ValueError("PBItem comparison operator must be '<=' or '=='.")
        if isinstance(self.bound, bool) or not isinstance(self.bound, int):
            raise ValueError("PBItem bound must be an integer.")
        if any(isinstance(lit, bool) or not isinstance(lit, int) or lit == 0 for lit in self.lits):
            raise ValueError("PBItem literals must be non-zero integers.")
        if self.weights is None:
            return
        if len(self.weights) != len(self.lits):
            raise ValueError("Same number of literals and weights is expected.")
        if any(isinstance(weight, bool) or not isinstance(weight, int) for weight in self.weights):
            raise ValueError("PBItem weights must be integers.")

    @property
    def is_cardinality(self) -> bool:
        """Returns True if all weights are 1 (or implicit)."""
        return self.weights is None or all(w == 1 for w in self.weights)

    def get_weights(self) -> List[int]:
        """Returns the actual weights list, materializing unit weights if necessary."""
        if self.weights is not None:
            return self.weights
        return [1] * len(self.lits)


def _overlap_components(items, candidates):
    """Enumerate nontrivial components in the historical BFS order.

    Candidate indices are ascending. Only unseen neighbours can extend
    the traversal; do not build a graph of every pairwise intersection.
    """
    remaining = list(candidates)
    while remaining:
        component = [remaining[0]]
        remaining = remaining[1:]
        for index in component:
            if not remaining:
                break
            support = set(items[index].lits)
            unseen = []
            for other in remaining:
                if support.isdisjoint(items[other].lits):
                    unseen.append(other)
                else:
                    component.append(other)
            remaining = unseen
        if len(component) > 1:
            yield component


class PBCompiler:
    """
    The central entry point for compiling batches of Pseudo-Boolean (PB) constraints.

    PBCompiler ensures that the SAT encoding is as compact and
    efficient as possible.
    """

    _encoder = PBAMOEnc

    @classmethod
    def compile_batch(
        cls,
        items: List[PBItem],
        amo_groups: List[List[int]],
        eo_groups: List[List[int]],
        top_id: int,
    ):
        """
        Compiles a batch of PB constraints into SAT.

        This method performs a multi-stage compilation process:

        1. **Clustering**: Analysis of variable connectivity to find related constraint sets.
        2. **K-Merge Extraction**: Solving for optimal shared bases within clusters.
        3. **Priority Encoding**: Sorting remaining constraints to maximize structural learning.
        4. **In-Batch Learning**: Updating the structural knowledge base in real-time.

        :param items: A list of :class:`PBItem` objects to be compiled.
        :param amo_groups: Known At-Most-One literal groups.
        :param eo_groups: Known Exactly-One literal groups.
        :param top_id: The current maximum variable ID in the solver.
        :return: A list of CNFPlus objects containing the generated SAT clauses and auxiliary variables.
        """
        return cls.compile_batch_with_options(
            items=items,
            amo_groups=amo_groups,
            eo_groups=eo_groups,
            top_id=top_id,
            merge_pb_optimization=True,
            kmerge_config=DEFAULT_KMERGE_CONFIG,
        )

    @classmethod
    def _compile_prepared(
        cls,
        lits,
        weights,
        bound,
        cmp_op,
        facts,
        top_id,
        *,
        local=None,
        conditions=(),
        track_enforcement=False,
    ):
        """Emit one positive-weight comparison using the current structural context.

        Public batch input is normalized before reaching this boundary.
        Model comparisons are already prepared. No new facts are published here.
        """
        amo, eo = facts.project(lits, local)
        return cls._compile_projected(
            lits,
            weights,
            bound,
            cmp_op,
            amo,
            eo,
            top_id,
            conditions=conditions,
            track_enforcement=track_enforcement,
        )

    @classmethod
    def _compile_projected(
        cls,
        lits,
        weights,
        bound,
        cmp_op,
        amo,
        eo,
        top_id,
        *,
        conditions=(),
        track_enforcement=False,
    ):
        kwargs = dict(
            lits=lits, weights=weights, bound=bound, amo_groups=amo, eo_groups=eo, top_id=top_id
        )
        if cmp_op == "<=":
            if conditions:
                kwargs["_conditions"] = conditions
            if track_enforcement:
                kwargs["_track_enforcement"] = True
            return cls._encoder.auto_leq(**kwargs)
        if conditions:
            raise ValueError("Conditional equality is not a prepared inequality.")
        return cls._encoder.auto_eq(**kwargs)

    @classmethod
    def compile_batch_with_options(
        cls,
        items: List[PBItem],
        amo_groups: List[List[int]],
        eo_groups: List[List[int]],
        top_id: int,
        *,
        merge_pb_optimization: bool,
        kmerge_config: KMergeConfig | None = None,
    ):
        items = [cls._normalize_item(item) for item in items]
        return cls._compile_normalized_batch(
            items,
            amo_groups,
            eo_groups,
            top_id,
            merge_pb_optimization=merge_pb_optimization,
            kmerge_config=kmerge_config,
        )

    @classmethod
    def _compile_normalized_batch(
        cls, items, amo_groups, eo_groups, top_id, *, merge_pb_optimization, kmerge_config=None
    ):
        """Shared batch pipeline for already normalized PB items."""
        results = []
        kmerge_indices = set()
        current_top = int(top_id)
        effective_kmerge_config = kmerge_config or DEFAULT_KMERGE_CONFIG

        facts = StructureFacts(amo_groups, eo_groups)
        local_facts = StructureFacts()

        def _amo_cap(weights: List[int], lits: List[int], groups: List[List[int]]) -> int:
            if not groups:
                return 0
            by_lit = {int(lit): int(weight) for lit, weight in zip(lits, weights)}
            cap = 0
            for group in groups:
                best = 0
                for lit in group:
                    best = max(best, by_lit.get(int(lit), 0))
                cap += best
            return int(cap)

        def _compile_item_with_overlap(item: PBItem, cur_top: int):
            return cls._compile_prepared(
                item.lits,
                item.get_weights(),
                item.bound,
                item.cmp_op,
                facts,
                cur_top,
            )

        # 1. K-MERGE Optimization
        # Group by connected components (shared variables)
        merge_candidates = [
            idx
            for idx, item in enumerate(items)
            if not item.is_cardinality and str(item.cmp_op) == "<=" and len(item.lits) > 2
        ]
        if bool(merge_pb_optimization) and len(merge_candidates) >= 2:
            for comp in _overlap_components(items, merge_candidates):
                comp_items = [items[idx] for idx in comp]
                mean_term_len = (
                    sum(len(item.lits) for item in comp_items) / float(len(comp_items))
                    if comp_items
                    else 0.0
                )
                if mean_term_len < float(effective_kmerge_config.min_mean_term_len_for_merge):
                    continue
                union_set = sorted(set().union(*(c.lits for c in comp_items)))
                core = tuple(union_set)

                stubs = []
                for c in comp_items:
                    lit_to_w = {lit: w for lit, w in zip(c.lits, c.get_weights())}
                    ordered_w = tuple(lit_to_w.get(l, 0) for l in core)
                    stubs.append(
                        PBConstraintStub(lits=core, weights=ordered_w, bound=c.bound, op=c.cmp_op)
                    )

                component_config = resolve_cluster_config(stubs, effective_kmerge_config)
                partitions = partition_constraints(stubs, config=component_config)
                for part in partitions:
                    if len(part) < 2:
                        continue

                    # Conservative default: only attempt k-merge when
                    # overlap structure indicates a likely net win.
                    safe_min_cluster_size = int(
                        effective_kmerge_config.safe_min_cluster_size_for_merge
                    )
                    safe_min_shared_support = float(
                        effective_kmerge_config.safe_min_shared_support_ratio
                    )
                    safe_max_union_ratio = float(effective_kmerge_config.safe_max_union_ratio)
                    safe_max_amo_easy_fraction = float(
                        effective_kmerge_config.safe_max_amo_easy_fraction
                    )
                    safe_min_mean_term_len_floor = float(
                        effective_kmerge_config.safe_min_mean_term_len_floor
                    )

                    cluster_items = [comp_items[p_idx] for p_idx in part]
                    cluster_size = len(cluster_items)
                    if cluster_size < safe_min_cluster_size:
                        continue
                    cluster_mean_term_len = sum(len(it.lits) for it in cluster_items) / float(
                        cluster_size
                    )
                    if cluster_mean_term_len < max(
                        float(effective_kmerge_config.min_mean_term_len_for_merge),
                        safe_min_mean_term_len_floor,
                    ):
                        continue
                    cluster_mean_size = sum(len(it.lits) for it in cluster_items) / float(
                        cluster_size
                    )
                    union_ratio = float(len(core)) / max(cluster_mean_size, 1.0)
                    if union_ratio > safe_max_union_ratio:
                        continue

                    cluster_stubs = [stubs[p_idx] for p_idx in part]
                    shared_support_ratio = get_shared_support_ratio(
                        cluster_stubs,
                        config=effective_kmerge_config,
                    )
                    if shared_support_ratio < safe_min_shared_support:
                        continue

                    amo_easy_count = 0
                    for item in cluster_items:
                        pb_amo, pb_eo = facts.project(item.lits)
                        pb_groups = pb_amo + pb_eo
                        if not pb_groups:
                            continue
                        weights = item.get_weights()
                        cap = _amo_cap(weights, item.lits, pb_groups)
                        if cap <= int(item.bound):
                            amo_easy_count += 1
                    if (amo_easy_count / float(cluster_size)) > safe_max_amo_easy_fraction:
                        continue

                    cluster_config = resolve_cluster_config(cluster_stubs, effective_kmerge_config)
                    cluster_cnf = cls._encoder.multi_leq(
                        lits=core,
                        stubs=cluster_stubs,
                        top_id=current_top,
                        kmerge_config=cluster_config,
                    )

                    # Safety acceptance: keep merged cluster only if it
                    # is at least as compact as baseline per-item route.
                    baseline_cnfs = []
                    baseline_top = int(current_top)
                    for item in cluster_items:
                        sub = _compile_item_with_overlap(item, baseline_top)
                        baseline_cnfs.append(sub)
                        baseline_top = max(baseline_top, int(sub.nv))
                    baseline_clauses = sum(len(cnf.clauses) for cnf in baseline_cnfs)
                    merged_clauses = len(cluster_cnf.clauses)
                    baseline_max_nv = max(
                        [int(current_top)] + [int(cnf.nv) for cnf in baseline_cnfs]
                    )
                    merged_max_nv = int(cluster_cnf.nv)

                    use_merged = (merged_clauses < baseline_clauses) or (
                        merged_clauses == baseline_clauses and merged_max_nv <= baseline_max_nv
                    )

                    for p_idx in part:
                        kmerge_indices.add(comp[p_idx])
                    if use_merged:
                        results.append(cluster_cnf)
                        current_top = max(current_top, int(cluster_cnf.nv))
                    else:
                        results.extend(baseline_cnfs)
                        current_top = max(current_top, baseline_max_nv)

        # 2. Sorting for remaining constraints
        remaining = [(idx, item) for idx, item in enumerate(items) if idx not in kmerge_indices]

        def _priority(item):
            cmp_op = str(item.cmp_op)
            bound = int(item.bound)
            is_card = item.is_cardinality
            is_amo_eo = is_card and bound == 1 and cmp_op in {"<=", "=="}
            if is_amo_eo:
                return 0
            if is_card:
                return 1
            return 2

        sorted_remaining = sorted(remaining, key=lambda x: (_priority(x[1]), x[0]))

        # 3. Compilation

        for idx, item in sorted_remaining:
            cnf = cls._compile_prepared(
                item.lits,
                item.get_weights(),
                item.bound,
                item.cmp_op,
                facts,
                current_top,
                local=local_facts,
            )

            results.append(cnf)
            current_top = max(current_top, cnf.nv)

            # EAGER LEARNING: Register if this was an AMO/EO
            if item.is_cardinality and item.bound == 1:
                if item.cmp_op == "<=":
                    local_facts.amo.add(item.lits)
                elif item.cmp_op == "==":
                    local_facts.eo.add(item.lits)

        return results

    @staticmethod
    def _normalize_item(item: PBItem) -> PBItem:
        """Return the private positive-weight form required by PB backends."""
        item.validate()
        if item.weights is None:
            return item
        normalized = normalize_signed_terms(
            zip(item.weights, item.lits),
            -item.bound,
            flip=lambda lit: -lit,
        )
        return PBItem(
            lits=[int(lit) for _weight, lit in normalized.terms],
            weights=[weight for weight, _lit in normalized.terms],
            bound=-normalized.constant,
            cmp_op=item.cmp_op,
        )

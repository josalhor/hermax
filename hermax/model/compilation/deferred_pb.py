"""Pending PB constraints and their model-local compilation cache."""

from hermax.encoder._packed import _ModelPBCompiler as PBCompiler
from hermax.encoder.pb import PBItem

from .compiled_constraint import CompiledConstraint
from .encoders import _canonical_pb_cache_key, _DeferredPBEntry, _PendingPB
from ..expressions import ClauseGroup


class DeferredPB:
    def __init__(self):
        self.pending: list[_DeferredPBEntry] = []
        self.cache: dict[tuple, CompiledConstraint] = {}

    def defer(self, model, constraint: _PendingPB) -> None:
        """Queue an already normalized comparison; facts and policy remain live."""
        current = model._encoding_profile.current_event() if model._encoding_profile is not None else None
        self.pending.append(
            _DeferredPBEntry(
                constraint=constraint,
                origin_event_id=None if current is None else current.event_id,
                origin_kind=None if current is None else current.kind,
                origin_label=None if current is None else current.label,
            )
        )

    def commit(self, model, *, route: bool = True) -> None:
        """Materialize all deferred PB/Card constraints into hard clauses.

        Idempotent: once pending constraints are flushed, repeated calls are
        no-ops until new PB/Card constraints are added to the model.
        """
        if not self.pending:
            return
        with model.profile_scope("commit_pb", metadata={"route": bool(route)}):
            hard0 = len(model._hard)
            soft0 = len(model._soft_store.rows)
            pending, self.pending = self.pending, []

            batch_entries: list[tuple[_DeferredPBEntry, PBItem]] = []
            staged_groups: list[ClauseGroup] = []

            def _register_post_compile(item: PBItem, *, allow: bool) -> None:
                if not allow:
                    return
                if item.is_cardinality and item.bound == 1:
                    if item.cmp_op == "<=":
                        model._register_amo_group(item.lits, exactly_one=False)
                    elif item.cmp_op == "==":
                        model._register_amo_group(item.lits, exactly_one=True)

            def _stage_group(group: ClauseGroup) -> None:
                model._hard.extend(group._enforcement_rows())
                staged_groups.append(group)

            def _compile_single(item: PBItem) -> CompiledConstraint:
                if model._debug_level >= model.DEBUG_COMPILE:
                    if item.is_cardinality:
                        model._debug(
                            model.DEBUG_COMPILE,
                            f"encode path=structured_card_auto op={item.cmp_op} bound={int(item.bound)} n={len(item.lits)}",
                        )
                    else:
                        model._debug(
                            model.DEBUG_COMPILE,
                            f"encode path=structured_pb_auto op={item.cmp_op} bound={int(item.bound)} n={len(item.lits)} weights_sum={sum(item.get_weights())}",
                        )
                cnf = PBCompiler._compile_prepared(
                    item.lits, item.get_weights(), item.bound, item.cmp_op,
                    model._structure_facts, model._top_id(), track_enforcement=True,
                )
                return model._compiled_pb_from_encoding(cnf)

            try:
                prepared_entries: list[tuple[int, _DeferredPBEntry, PBItem, tuple[str, int, tuple[tuple[int, int], ...]], bool]] = []
                for idx, entry in enumerate(pending):
                    literals, weights, comparator, bound = entry.constraint.comparison.for_batch()
                    lits = [model._lit_to_dimacs(lit) for lit in literals]
                    model._register_small_int_eq_family_from_lits(literals)
                    pb_item = PBItem(
                        lits=lits, weights=list(weights) if not all(w == 1 for w in weights) else None,
                        bound=bound, cmp_op=comparator,
                    )
                    cache_key = _canonical_pb_cache_key(pb_item.cmp_op, pb_item.bound, lits, weights)
                    prepared_entries.append((idx, entry, pb_item, cache_key, bool(entry.constraint.conditions)))

                def _priority(item: PBItem) -> tuple[int, int]:
                    is_card = item.is_cardinality
                    is_amo_eo = is_card and int(item.bound) == 1 and str(item.cmp_op) in {"<=", "=="}
                    if is_amo_eo:
                        return (0, 0)
                    if is_card:
                        return (1, 0)
                    return (2, 0)

                prepared_entries.sort(key=lambda row: (_priority(row[2]), row[0]))

                for _idx, entry, pb_item, cache_key, has_conditions in prepared_entries:
                    metadata = {
                        "origin_event_id": entry.origin_event_id,
                        "origin_kind": entry.origin_kind,
                        "origin_label": entry.origin_label,
                    }
                    with model.profile_scope("commit_pb_constraint", metadata=metadata):
                        cached = self.cache.get(cache_key)
                        if cached is not None:
                            if model._debug_level >= model.DEBUG_COMPILE:
                                model._debug(model.DEBUG_COMPILE, "pb_cache hit")
                            _stage_group(cached.materialize(entry.constraint.conditions))
                            _register_post_compile(pb_item, allow=not has_conditions)
                            continue
                        if model._debug_level >= model.DEBUG_COMPILE:
                            model._debug(model.DEBUG_COMPILE, "pb_cache miss")

                        if has_conditions:
                            compiled = _compile_single(pb_item)
                            self.cache[cache_key] = compiled
                            _stage_group(compiled.materialize(entry.constraint.conditions))
                            _register_post_compile(pb_item, allow=False)
                            continue

                        can_batch_merge = (
                            bool(model._merge_pb_optimization_enabled)
                            and not pb_item.is_cardinality
                            and pb_item.cmp_op == "<="
                            and len(pb_item.lits) > 2
                        )
                        if can_batch_merge:
                            batch_entries.append((entry, pb_item))
                            continue

                        compiled = _compile_single(pb_item)
                        self.cache[cache_key] = compiled
                        _stage_group(compiled.materialize())
                        _register_post_compile(pb_item, allow=True)

                if batch_entries:
                    cnfs = PBCompiler.compile_batch_with_options(
                        items=[item for _entry, item in batch_entries],
                        amo_groups=model._structure_facts.amo,
                        eo_groups=model._structure_facts.eo,
                        top_id=model._top_id(),
                        merge_pb_optimization=bool(model._merge_pb_optimization_enabled),
                        kmerge_config=model._kmerge_config,
                    )
                    for cnf in cnfs:
                        _stage_group(model._cnfplus_to_clausegroup(cnf))
                    for _entry, item in batch_entries:
                        _register_post_compile(item, allow=True)
            except (Exception, KeyboardInterrupt):
                # Definitions have not been realized yet. Keep the queued
                # assertions and discard any enforcement rows staged so far.
                del model._hard[hard0:]
                self.pending[:0] = pending
                raise

            # Posting definitions updates their realization state. Wait until
            # compilation and conversion succeed before updating that state.
            for group in staged_groups:
                model._ensure_deferred_defs_in_group(group)

            if model._debug_level >= model.DEBUG_DELTA:
                model._debug(
                    model.DEBUG_DELTA,
                    f"commit_pb count={len(pending)} hard_delta={len(model._hard) - hard0}",
                )
            if route:
                model._inc_state.route_deltas(hard0, soft0)

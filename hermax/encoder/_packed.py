"""Encoder adapters for the model's private clause storage."""

from threading import current_thread, main_thread

from hermax.formula import CNFPlus

import hermax_pycard
from hermax.internal import _pblib, _pbamo
from hermax.internal._clause_storage import ClauseStorage
from .card import (
    CardEnc as _CardEnc,
    ITotalizer as _ITotalizer,
    UnsupportedBound,
    NoSuchEncodingError,
)
from .pb_enc import PBEnc as _PBEnc
from .pbamo import PBAMOEnc as _PBAMOEnc, _PreparedStructure
from .pb import PBCompiler as _PBCompiler
from ._compiled import EncodedConstraint
from .pb_enc import EncType as PBEncType
from ._cardinality_policy import paired_atmost_two_size


class _EncodedCNF(CNFPlus):
    """Native formula returned directly by packed encoder bindings."""

    def __init__(self, clauses=(), nv=0, atmosts=()):
        super().__init__(from_clauses=clauses)
        self.nv = nv
        self.atmosts = atmosts


def encode_amo(lits, top_id, *, equality=False, _checkpoints=False, _guards=()):
    args = (list(lits), top_id, equality)
    if _guards:
        args += (True, list(_guards))
    elif _checkpoints:
        args += (True,)
    clauses, nv = _pbamo._encode_amo_packed(*args)
    return EncodedConstraint(ClauseStorage._wrap(clauses), nv)


def _wrap(result):
    if result is None:
        return None
    clauses, nv = result
    return ClauseStorage._wrap(clauses), nv


class PBEnc(_PBEnc):
    _new_cnf = _EncodedCNF

    @staticmethod
    def _encode_native(**kwargs):
        return _wrap(_pblib._encode_pb_packed(**kwargs))

    @staticmethod
    def encode_prepared(
        lits, weights, bound, comparator, top_id, encoding, *, conditions=()
    ) -> EncodedConstraint:
        """Encode validated, normalized PB input without a public CNF wrapper.

        The caller owns validation: equally sized integral literals and
        nonnegative weights, nonnegative bound, signed native coefficient
        range, reserved input/condition IDs, and a CNF-producing encoding.
        The native binding still checks its input and arithmetic ranges.
        """
        native_comparator = PBEncType._to_pbcmp[comparator]
        native_encoding = PBEncType._to_pbenc[encoding]
        if not lits:
            satisfied = comparator == "<" or bound == 0
            return EncodedConstraint(
                ClauseStorage(() if satisfied else (tuple(-c for c in conditions),)),
                top_id,
            )
        clauses, nv = _pblib._encode_pb_packed(
            wlits=list(zip(lits, weights)),
            comparator=native_comparator,
            bound=bound,
            top_id=top_id,
            pb_encoder=native_encoding,
            conditionals=list(conditions),
        )
        return EncodedConstraint(ClauseStorage._wrap(clauses), max(top_id, nv))


class CardEnc(_CardEnc):
    _new_cnf = _EncodedCNF

    @staticmethod
    def _encode_atmost_native(*args):
        return _wrap(hermax_pycard._encode_atmost_packed(*args))

    @staticmethod
    def _encode_atleast_native(*args):
        return _wrap(hermax_pycard._encode_atleast_packed(*args))

    @staticmethod
    def encode_prepared(
        lits, bound, comparator, top_id, encoding, *, _paired_am2=False
    ) -> EncodedConstraint:
        """Encode validated cardinality input with reserved DIMACS IDs.

        Only CNF encodings are supported. Equality retains the public
        encoder's lower-then-upper order and fresh-variable allocation.
        """
        if not 0 <= encoding < 9:
            raise NoSuchEncodingError(encoding)
        if comparator not in ("<", ">", "="):
            raise ValueError("Unsupported cardinality comparator.")
        if (comparator != ">" and bound < 0) or (comparator != "<" and bound > len(lits)):
            raise ValueError(f"Wrong bound: {bound}")
        if encoding in (0, 4, 5) and 1 < bound < len(lits) - 1:
            raise UnsupportedBound(encoding, bound)
        if not lits:
            return EncodedConstraint(nv=top_id)
        thread = int(current_thread() is main_thread())
        encode = (
            hermax_pycard._encode_atmost_packed
            if comparator == "<"
            else hermax_pycard._encode_atleast_packed
        )
        args = (lits, bound, top_id, encoding, thread)
        native = encode(*args, True) if _paired_am2 and comparator == "<" else encode(*args)
        if native is None:
            result = EncodedConstraint(nv=top_id)
        else:
            rows, nv = native
            result = EncodedConstraint(ClauseStorage._wrap(rows), max(top_id, nv))
        if comparator == "=":
            native = hermax_pycard._encode_atmost_packed(lits, bound, result.nv, encoding, thread)
            if native is not None:
                rows, nv = native
                result.clauses.extend(ClauseStorage._wrap(rows))
                result.nv = max(result.nv, nv)
        return result


class ITotalizer(_ITotalizer):
    _new_cnf = _EncodedCNF


class PBAMOEnc(_PBAMOEnc):
    _new_cnf = _EncodedCNF
    _pb_encoder = PBEnc
    _card_encoder = CardEnc
    _totalizer = ITotalizer

    @staticmethod
    def _encode_leq_native(**kwargs):
        result = _pbamo._encode_leq_packed(**kwargs)
        if kwargs.get("track_enforcement", False):
            clauses, nv, enforcement = result
            return ClauseStorage._wrap(clauses), nv, enforcement
        return _wrap(result)

    @staticmethod
    def _encode_eq_native(**kwargs):
        return _wrap(_pbamo._encode_eq_packed(**kwargs))


class PBCompiler(_PBCompiler):
    _encoder = PBAMOEnc


class _ModelPBAMOEnc(PBAMOEnc):
    """Model owns the AMO/EO facts, including pending unconditional constraints."""

    _emit_candidate_facts = False
    _new_cnf = EncodedConstraint

    @classmethod
    def _encode_flat_pb(cls, lits, weights, bound, comparator, top_id, encoding, *, conditions=()):
        return PBEnc.encode_prepared(
            lits,
            weights,
            bound,
            comparator,
            top_id,
            encoding,
            conditions=conditions,
        )

    @classmethod
    def _encode_flat_card(cls, lits, bound, comparator, top_id, encoding):
        paired_am2 = (
            comparator == "<"
            and bound == 2
            and paired_atmost_two_size(len(lits)) is not None
            and len({abs(lit) for lit in lits}) == len(lits)
        )
        if paired_am2:
            return CardEnc.encode_prepared(
                lits, bound, comparator, top_id, encoding, _paired_am2=True
            )
        return CardEnc.encode_prepared(lits, bound, comparator, top_id, encoding)


class _ModelPBCompiler(PBCompiler):
    _encoder = _ModelPBAMOEnc

    @classmethod
    def _compile_model_batch(
        cls, *, items, amo_groups, eo_groups, top_id, merge_pb_optimization, kmerge_config=None
    ):
        """Accept freshly constructed, validated positive-weight model items.

        Weighted duplicate signed IDs retain the public normalizer's exact
        coalescing behavior. Implicit unit weights retain multiplicities.
        This is not a public unchecked entry point for mutable PBItem input.
        """
        items = [
            item
            if item.weights is None or len(set(item.lits)) == len(item.lits)
            else cls._normalize_item(item)
            for item in items
        ]
        return cls._compile_normalized_batch(
            items,
            amo_groups,
            eo_groups,
            top_id,
            merge_pb_optimization=merge_pb_optimization,
            kmerge_config=kmerge_config,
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
        # The model owns validated arithmetic and signed structural facts.
        # Projection guarantees membership. Keep order-preserving
        # deduplication for batch-local facts, which may contain aliases.
        structure = _PreparedStructure(
            (),
            tuple(tuple(dict.fromkeys(g)) for g in amo),
            tuple(tuple(dict.fromkeys(g)) for g in eo),
        )
        encoder = cls._encoder
        top_id = max(encoder._auto_top(lits, top_id), max(map(abs, conditions), default=0))
        if cmp_op == "<=":
            if conditions and track_enforcement:
                raise ValueError("A guardable encoding requires unguarded caller-owned structure.")
            return encoder._auto_leq_prepared(
                lits=lits,
                weights=weights,
                bound=bound,
                top_id=top_id,
                structure=structure,
                _conditions=conditions,
                _track_enforcement=track_enforcement,
            )
        if conditions:
            raise ValueError("Conditional equality is not a prepared inequality.")
        if structure.is_flat and len(lits) >= 3:
            # One odd term is fixed by the parity of the target. Keep the
            # unit in this equality's formula so enclosing guards own it.
            odd = -1
            for index, weight in enumerate(weights):
                if weight & 1:
                    if odd >= 0:
                        break
                    odd = index
            else:
                if odd >= 0 and len({abs(lit) for lit in lits}) == len(lits):
                    value = bound & 1
                    reduced = encoder._auto_eq_prepared(
                        lits=lits[:odd] + lits[odd + 1 :],
                        weights=[weight // 2 for i, weight in enumerate(weights) if i != odd],
                        bound=(bound - value * weights[odd]) // 2,
                        top_id=top_id,
                        structure=structure,
                    )
                    reduced.clauses.append([lits[odd] if value else -lits[odd]])
                    return reduced
        return encoder._auto_eq_prepared(
            lits=lits,
            weights=weights,
            bound=bound,
            top_id=top_id,
            structure=structure,
        )

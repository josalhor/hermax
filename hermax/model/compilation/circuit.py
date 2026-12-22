"""Exact Boolean signals, either local CNF or model-owned definitions.

The builder must define its output for every legal input assignment.
Consumer clauses are not part of a reusable definition.
"""

from hermax.internal._clause_storage import ClauseStorage
from ..expressions import Clause, ClauseGroup


class ExactCircuit:
    def __init__(self, model, *, shared=False, packed=False):
        self.model = model
        self.shared = shared
        self.clauses = ClauseStorage() if packed else []
        self._new_signals = {}
        self._definitions = []

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if kind is None and self._new_signals:
            definition = ClauseGroup._from_dimacs_trusted(self.model, self._definitions)
            self.model._definitions.publish(self.model, self._new_signals, definition)
            self._new_signals.clear()
            self._definitions.clear()

    def define(self, key, rows, *, complement=False):
        """Emit rows of reserved, nonzero DIMACS IDs for a fresh output ID."""
        if not self.shared:
            out = self.model.bool()
            if isinstance(self.clauses, ClauseStorage):
                self.clauses.extend(rows(out.id))
            else:
                self.clauses.extend(
                    Clause._from_dimacs_trusted(self.model, row) for row in rows(out.id)
                )
            return out
        signal = self.model._definitions.lookup(key)
        if signal is None:
            signal = self._new_signals.get(key)
        if signal is None:
            out = self.model.fresh_internal_bool()
            self._definitions.extend(rows(out.id))
            # Store the canonical polarity, but keep the first emitted gate
            # positive. Later dual requests can return the opposite literal.
            signal = ~out if complement else out
            self._new_signals[key] = signal
        return ~signal if complement else signal

    def _dim(self, value):
        if value._model is not self.model:
            raise ValueError("Variables belong to different models.")
        return self.model._lit_to_dimacs(value)

    def _same_ladder(self, x, y):
        x, y = abs(x), abs(y)
        if x in self.model._lits_by_id or y in self.model._lits_by_id:
            return False
        low, high = (x, y) if x < y else (y, x)
        info = self.model._intvar_threshold_owner_by_litid.get(low)
        if info is None:
            return False
        integer, offset = info
        return high - low + offset < len(integer._threshold_lits)

    def and2(self, a, b):
        if isinstance(a, bool):
            return b if a else False
        if isinstance(b, bool):
            return a if b else False
        x, y = self._dim(a), self._dim(b)
        if x == y:
            return a
        if x == -y:
            return False
        if self._same_ladder(x, y):
            if (x > 0) == (y > 0):
                return a if x > y else b
            positive, negative = (x, y) if x > 0 else (y, x)
            if positive >= -negative:
                return False
        return self.define(
            ("circuit_and", tuple(sorted((x, y)))),
            lambda out: ((-out, x), (-out, y), (out, -x, -y)),
        )

    def or_many(self, inputs):
        inputs_by_dim = {}
        for value in inputs:
            if value is True:
                return True
            if value is False:
                continue
            dim = self._dim(value)
            if -dim in inputs_by_dim:
                return True
            inputs_by_dim.setdefault(dim, value)
        if not inputs_by_dim:
            return False
        if len(inputs_by_dim) == 1:
            return next(iter(inputs_by_dim.values()))
        dims = tuple(inputs_by_dim)
        ordered = tuple(sorted(dims))
        if len(ordered) == 2:
            x, y = ordered
            if self._same_ladder(x, y):
                if (x > 0) == (y > 0):
                    return inputs_by_dim[x]
                if y <= -x:
                    return True
        # OR(a,b) is the complement of AND(~a,~b).
        complement = len(dims) == 2
        key = ("circuit_and", (-ordered[1], -ordered[0])) if complement else ("circuit_or", ordered)
        return self.define(
            key,
            lambda out: [(-dim, out) for dim in dims] + [(*dims, -out)],
            complement=complement,
        )

    def or2(self, a, b):
        return self.or_many((a, b))

    def parity_inputs(self, inputs):
        """Return the constant parity and sorted, uncancelled positive literals."""
        parity = False
        remaining = {}
        for value in inputs:
            if isinstance(value, bool):
                parity ^= value
                continue
            dim = self._dim(value)
            parity ^= dim < 0
            if abs(dim) in remaining:
                del remaining[abs(dim)]
            else:
                remaining[abs(dim)] = value if dim > 0 else ~value
        return parity, [remaining[dim] for dim in sorted(remaining)]

    def xor2(self, a, b):
        parity, inputs = self.parity_inputs((a, b))
        if not inputs:
            return parity
        if len(inputs) == 1:
            return ~inputs[0] if parity else inputs[0]
        x, y = map(self._dim, inputs)
        out = self.define(
            ("circuit_xor", x, y),
            lambda out: ((x, y, -out), (-x, -y, -out), (-x, y, out), (x, -y, out)),
        )
        return ~out if parity else out

    def xor_many(self, inputs):
        parity, signals = self.parity_inputs(inputs)
        if not signals:
            return parity
        while len(signals) > 1:
            pairs = zip(signals[::2], signals[1::2])
            signals = [self.xor2(a, b) for a, b in pairs] + (
                signals[-1:] if len(signals) % 2 else []
            )
        result = signals[0]
        if isinstance(result, bool):
            return result ^ parity
        return ~result if parity else result

    def ite(self, condition, if_true, if_false):
        if isinstance(condition, bool):
            return if_true if condition else if_false
        c = self._dim(condition)
        if c < 0:
            return self.ite(~condition, if_false, if_true)
        if isinstance(if_true, bool):
            return self.or2(condition, if_false) if if_true else self.and2(~condition, if_false)
        if isinstance(if_false, bool):
            return self.or2(~condition, if_true) if if_false else self.and2(condition, if_true)
        a, b = self._dim(if_true), self._dim(if_false)
        if a == b:
            return if_true
        if a == -b:
            return self.xor2(~condition, if_true)
        return self.define(
            ("circuit_ite", c, a, b),
            lambda out: ((-c, -a, out), (-c, a, -out), (c, -b, out), (c, b, -out)),
        )

    def link_ranks(self, first, second):
        # Expose monotonicity even when the child counts are unresolved.
        row = (-self._dim(second), self._dim(first))
        if self.shared:
            self._definitions.append(row)
        elif isinstance(self.clauses, ClauseStorage):
            self.clauses.append(row)
        else:
            self.clauses.append(Clause._from_dimacs_trusted(self.model, row))

    def second_of_three(self, group):
        children = tuple(
            sorted((self._dim(a), self._dim(b) if b is not False else 0) for a, b in group)
        )

        def rows(out):
            for i, (_, second) in enumerate(children):
                left = children[i - 1][0]
                right = children[i - 2][0]
                yield -left, -right, out
                if second:
                    yield -second, out
                    yield -out, second, left, right
                else:
                    yield -out, left, right

        return self.define(("circuit_second_three", children), rows)

    def second(self, a, b, c, d):
        # The child signals satisfy b => a and d => c.
        # This is an exact definition relative to those ladder invariants.
        if b is False and d is False:
            return self.and2(a, c)
        if b is True or d is True:
            return True
        if a is False:
            return d
        if c is False:
            return b
        if a is True:
            return self.or2(b, c)
        if c is True:
            return self.or2(a, d)
        if a is c:
            return a

        def dim(lit):
            return 0 if lit is False else self._dim(lit)

        x, y, z, w = map(dim, (a, b, c, d))
        children = tuple(sorted(((x, y), (z, w))))

        def rows(out):
            return (
                [(-lit, out) for lit in (y, w) if lit]
                + [(-x, -z, out)]
                + [(-out, *(lit for lit in pair if lit)) for pair in ((x, w), (y, z))]
            )

        return self.define(("circuit_second", children), rows)

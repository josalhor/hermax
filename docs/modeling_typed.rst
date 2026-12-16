Enum, Int and Intervals
=============================

Typed finite-domain variables on top of Boolean literals:

* :class:`hermax.model.EnumVar`
* :class:`hermax.model.IntVar`

They emit domain constraints and decode back to typed values.

Enum Variables
--------------

Create an enum:

.. code-block:: python

   color = model.enum("color", choices=["red", "green", "blue"])

Choices may be all strings or all integers. Integer labels remain categorical;
use ``IntVar`` for arithmetic.

.. code-block:: python

   digit = model.enum("digit", choices=range(1, 10))
   model &= digit == 5

Enum variables expose equality to a choice label:

.. code-block:: python

   model &= (color == "red")

Enum subset membership
----------------------

``EnumVar.is_in(...)`` is a fast CNF helper for common subset-membership tests:

.. code-block:: python

   model &= shift_type.is_in(["morning", "day"])

This returns a :class:`Clause` over the underlying choice literals
without introducing auxiliary variables.

* Non-nullable enum -> Exactly one choice must be selected
* Nullable enum -> At most one choice, with ``None`` meaning no choice

Nullable enums are useful for optional assignment modelling.

Enum-Enum Comparisons
----------------------

Enum variables support:

* ``enum1 == enum2`` (returns :class:`ClauseGroup`)
* ``enum1 != enum2`` (returns :class:`ClauseGroup`)

The choices must match.

Integer Variables
-----------------------------------

Create a bounded integer in range ``[lb, ub]``:

.. code-block:: python

   x = model.int("x", lb=0, ub=10)

Integers use order encoding for domains with fewer than 64 values and binary
encoding otherwise.
Examples:

* ``lb=0, ub=10`` -> values ``0..10``
* ``lb=3, ub=7`` -> values ``3..7``

.. code-block:: python

   x = model.int("x", lb=3, ub=9)
   assert x.lower_bound() == 3
   assert x.upper_bound() == 9

These return declared bounds. ``upper_bound()`` returns ``ub``.

Bounded Int comparisons
-----------------------------------

Scalar comparisons return Boolean literals:

.. code-block:: python

   model &= (x <= 4)
   model &= (x > 1)
   model &= (x == 3)

These literals are exact. 

The model implements exact integer relations across int variables:

* ``x == y``
* ``x != y``
* ``x <= y``
* ``x < y``
* ``x >= y``
* ``x > y``

which return :class:`ClauseGroup`.

Boolean indicators can be tied to native integer relations:

.. code-block:: python

   b = model.bool("b")
   model &= (b == (x <= y))

This encodes full equivalence:

.. math::

   b \leftrightarrow (x \le y)

Similarly for ``<``, ``>=``, and ``>``.
Equality is also supported:

.. code-block:: python

   model &= (b == (x == y))

This uses ladder relation clauses in both directions, with
no PB/Card encoder dispatch being used for this reification shape.

Ladder constraints
-------------------------

The ladder encoding enables constraints that compile to small CNF without PB/Card encoders.

Distance bound: ``|x - y| <= D``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use :meth:`hermax.model.IntVar.distance_at_most`:

.. code-block:: python

   model &= x.distance_at_most(y, 3)

This compiles to ladder implications and introduces no auxiliary
variables.

Edge cases:

* ``D = 0`` behaves like equality (``x == y``)
* ``D < 0`` raises ``ValueError``

Skipping values in domains: ``forbid_value()``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use :meth:`hermax.model.IntVar.forbid_value` to remove a single value from a
domain:

.. code-block:: python

   for v in [4, 7, 9]:
       model &= x.forbid_value(v)

This exploits the ladder "cliff" pattern for an exact value and compiles to a
tiny clause, where:

* Interior values usually produce a binary clause
* Boundary values often collapse to a unit clause
* Values outside the declared domain return a tautological no-op clause

Skipping large value ranges: ``forbid_interval()``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use :meth:`hermax.model.IntVar.forbid_interval` to remove an entire closed
interval from the domain:

.. code-block:: python

   model &= x.forbid_interval(200, 800)

This uses the ladder jump implication:

.. math::

   x \ge \text{start} \;\Rightarrow\; x \ge \text{end}+1

and compiles to a single small clause after domain clipping.

Use this instead of many ``forbid_value()`` calls for large gaps.

Range membership indicator: ``in_range()``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Use :meth:`hermax.model.IntVar.in_range` to build a Boolean literal
representing inclusive range membership:

.. code-block:: python

   afternoon = task_end.in_range(13, 17)
   model &= afternoon

The returned object is a :class:`~hermax.model.Literal`, so it composes with
PB/cardinality constraints (for example, histogram/binning counts):

.. code-block:: python

   bins = [t.in_range(0, 12) for t in end_times]
   model &= (sum(bins) <= 10)

``x.in_range(start, end)`` represents:

.. math::

   \text{start} \le x \le \text{end}

Internally, this is the ladder predicate:

.. math::

   (x \ge \text{start}) \land (x < \text{end}+1)

and the returned indicator literal is defined lazily (via deferred helper
clauses), so constructing it does not immediately mutate the model.


Using ``IntVar`` in PB expressions
----------------------------------

``IntVar`` can be lifted into PB expressions:

.. code-block:: python

   model &= (a + x <= 7)
   model &= (a + 2 * x <= 7)
   model &= (a - x <= 0)


Piecewise Step Functions as PB
-----------------------------------------------

``IntVar`` can also be mapped to a step function as a lazy
:class:`~hermax.model.PBExpr`:

.. code-block:: python

   cost = x.piecewise(
       base_value=10,
       steps={
           10: 25,
           50: 100,
       },
   )
   model &= (cost <= budget)


``steps`` is a mapping ``{threshold: new_value}`` interpreted in sorted
threshold order. For every threshold ``t``:

* If ``x >= t``, the piecewise value becomes ``steps[t]``
* Otherwise, the previous value remains active

Formally, for a sorted threshold sequence ``t_1 < t_2 < \dots < t_m`` and
piecewise values ``v_0`` (the base value), ``v_1, \dots, v_m``, the returned
expression is represented as:

.. math::

   f(x) = v_0 + \sum_{i=1}^{m} (v_i - v_{i-1}) \cdot [x \ge t_i]

where ``[x >= t_i]`` is the ladder-threshold literal for the integer variable.

The expression:

* creates no variables
* Emits no clauses
* Reuses the existing ladder literals of ``x``
* Composes into later PB constraints

The result is a :class:`~hermax.model.PBExpr`.

Non-monotonic step functions
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The function values do not need to be monotone. If a later step decreases the
value, the corresponding delta is negative and is handled by the existing PB
normalization pipeline when the expression is compiled [1]_.

For example:

.. code-block:: python

   # 50 -> 80 at x>=2, then back down to 30 at x>=4
   penalty = x.piecewise(base_value=50, steps={2: 80, 4: 30})

Boundary handling
^^^^^^^^^^^^^^^^^

Thresholds are clipped against the integer domain:

* thresholds ``<= lb`` are folded into the effective base value
* thresholds ``>= ub`` are ignored (never active)
* zero-delta steps are elided

``IntVar`` in objective
-----------------------

You can add an integer variable to the weighted objective:

.. code-block:: python

   x = model.int("x", lb=0, ub=10)
   model.obj += 3 * x

This minimizes three times the integer value. Negative domains are supported.

``IntVar`` scaling (multiplication)
------------------------------------

The model can also scale an integer by a nonzero integer constant into a new integer
variable:

.. code-block:: python

   y = model.scale(x, 3)
   model &= (y <= 12)
   negated = model.scale(x, -1)

This uses direct ladder-threshold ties (no PB/Card encoder).

``x * 3`` remains the algebraic/PB syntax and produces a :class:`PBExpr`. The
compiler may still optimize PB comparisons containing scaled integers (for
example ``2*x + 3*y <= 17``) using internal ladder fast paths.

Unary ``-x`` is equivalent to ``-1 * x`` and also returns a ``PBExpr``.

Explicit products and absolute values
-------------------------------------

Use ``model.product(x, y)`` for an exact product of integer expressions or a
Boolean literal and an integer. It returns a derived integer and supports
signed domains:

.. code-block:: python

   total = model.product(quantity, price, name="total")
   optional = model.product(enabled, quantity)

.. warning::

   Products can introduce substantial circuits. MaxSAT is not the best domain to express non linearities. You are warned if you use this feature.

``model.abs(expr)`` materializes the exact absolute value. Python's
``abs(expr)`` is its lazy equivalent:

.. code-block:: python

   deviation = abs(actual - target)
   model &= deviation <= tolerance
   model.obj += deviation

Constant division via ``//``
------------------------------------------

``IntVar`` supports floor division by a **positive integer constant**:

.. code-block:: python

   q = x // 10
   model &= (q <= 3)

``x // d`` returns a **lazy derived integer expression** (``DivExpr``). It does
not mutate the model immediately.

If you want the explicit eager API, use:

.. code-block:: python

   q = model.floor_div(x, 10)

Both forms are equivalent. The lazy form is realized when used in a constraint,
objective, or PB expression.

Why it is fast
^^^^^^^^^^^^^^^^

For positive ``d``, if ``q = x // d``, then for every quotient threshold ``m``:

.. math::

   q_{\ge m} \;\leftrightarrow\; x_{\ge m \cdot d}

The model uses direct threshold equivalences, without PB or cardinality
encoders.
Divisors must be strictly positive integers.

Constant remainder via ``%``
----------------------------

Use ``x % d`` or ``model.modulo(x, d)`` for a positive integer constant ``d``.
The result follows Python remainder semantics, including for negative ``x``.

.. code-block:: python

   model &= (x % 3) == 0

Derived comparisons can be combined with a Boolean literal:

.. code-block:: python

   model &= ((x // 3) != 2) | y

Division and remainder toward zero
----------------------------------

Use ``model.trunc_div(x, d)`` and ``model.trunc_mod(x, d)`` for a C++ style truncating division and remainder
integer constant ``d`` of either sign. These are equivalent to ``x // d`` and ``x % d`` for positive ``d``, but differ for negative divisors.

Summing integers and Booleans
-----------------------------

``model.sum_var([x, b, ~c])`` returns an integer equal to their sum.
Boolean literals contribute zero or one.

Lazy array indexing via ``@``
-----------------------------

``IntVar`` also supports lazy array-indexing for arrays of integer constants:

.. code-block:: python

   costs = [10, 100, 1000]
   w = model.int("w", lb=0, ub=2)
   model &= (costs @ w <= 50)

The expression ``costs @ w`` is compiled by unrolling the index domain into a
:class:`ClauseGroup` when it is compared.

Positions are relative to the index's lower bound: ``array[k]`` is selected
when the index equals ``index.lb + k``. For example, ``[7, 50, 90] @ index``
selects 7 when ``index.lb == 3`` and ``index == 3``. This differs from the
zero-based indexing of ``IntVector``. The index lower bound must be
non-negative, and the array must cover the full domain width.

Supported forms:

* integer constant
* another ``IntVar``

Variable index on ``IntVector``
---------------------------------------------------

``IntVector`` also supports variable indexing:

.. code-block:: python

   vals = model.int_vector("vals", length=3, lb=0, ub=10)
   idx = model.int("idx", 0, 2)
   a = model.int("a", 0, 10)
   model &= (vals[idx] == a)

Equivalence rule:

.. math::

   (idx = i) \Rightarrow (vals_i \; OP \; rhs)

for ``OP`` in ``==, !=, <=, <, >=, >``.

Current constraints:

* ``idx.lb >= 0``
* vector length covers ``[idx.lb, idx.ub]``

For element equality/ordering shapes, this compiles to conditional
clauses and avoids generic PB/Card dispatch.

Directed circuits
-----------------

``model.circuit_arcs(arcs)`` requires the selected arcs to form one directed
tour through every node in the input. Supply triples ``(tail, head, selector)``
with integer or string node labels and Boolean selectors:

.. code-block:: python

   ab, bc, ca = (model.bool(label) for label in ("ab", "bc", "ca"))
   tour = model.circuit_arcs([("A", "B", ab), ("B", "C", bc), ("C", "A", ca)])
   model &= tour

The same selector literals can appear in side constraints and in the objective.
Self-loops must be false, and nodes appearing on disabled arcs are still part
of the tour. Use ``tour.only_if(guard)`` for conditional posting or
``tour.iff(guard)`` for equivalence. The negative encoder detects invalid
degrees or witnesses a disconnected subtour.

For successor variables use ``model.circuit(successors)``. The entry at
position ``i`` gives the successor index of node ``i``. There must be at least
two nodes. The successor form shares the positive and negative encoders.

Powers and partial integer functions
------------------------------------

``model.power(x, exponent)`` and ``x ** exponent`` accept nonnegative constant
integer exponents. A comparison such as ``x ** 2 <= 25`` encodes its exact
integer preimage. Arithmetic and objectives can use the full derived value.

``model.element(items, index)`` and ``model.nd_element(array, indices)`` return
a ``PartialInt``. An index must be valid in each dimension. With an integer
variable divisor, ``model.trunc_div(x, y)`` and ``model.trunc_mod(x, y)``
also return partial values. They are defined when ``y != 0``.

All six comparisons require defined operands. If ``q`` is undefined,
``q != 5`` is false and ``~(q == 5)`` is true. For arithmetic and objectives,
choose whether to require a valid value or supply a fallback. For example,
to require validity only when a guard is true::

   q = model.trunc_div(x, y)
   model &= q.defined.only_if(guard)
   model &= (q.value + z == 5).only_if(guard)

Alternatively, ``q.value_or(-1)`` returns an integer equal to -1 whenever
the divisor is zero. The compatibility property ``q.value`` uses zero as
its fallback.

Counting and finite-domain relations
------------------------------------

``model.count_equal(xs, value)``, ``model.among(xs, values)`` and
``model.nvalue(xs, excluded=())`` return expressions that can be compared or
used in objectives. ``among`` treats its values as a set. Its default uses
exact membership indicators, while ``backend="threshold"`` uses weighted
threshold differences. ``model.count(literals)`` remains the incremental
Boolean counting API.

``model.gcc(xs, values, occurrences, closed=True)`` applies the given
occurrence counts and restricts every item to a counted value. Use
``model.inverse(forward, reverse)`` for two inverse permutations of
zero-based indices.

``model.short_table(xs, allowed=rows)`` accepts the ``STAR`` wildcard
from ``hermax.model`` in any column. A wildcard imposes no condition on
its cell.

``model.xor(literals)`` requires odd parity, and
``model.ite(condition, if_true, if_false)`` requires the selected Boolean
branch to hold. Both support conditional enforcement and equivalence
with a Boolean indicator.

Optional scheduling and resource events
----------------------------------------

``model.cumulative(..., presence=flags)`` and
``model.no_overlap(..., presence=flags)`` accept Boolean flags alongside
the tasks. Absent tasks have no load and need not have nonnegative
durations or demands. ``no_overlap(..., backend="pairwise")`` selects
precedence disjunctions. The load-based backends are also available.

``model.reservoir(times, demands, min_capacity, max_capacity, presence=flags)``
changes the level by a fixed signed demand at each present event.
Demands at the same time are added simultaneously. The initial level is
zero, which must be allowed by the capacity bounds. Omit ``presence``
when every event is present.

Intervals
---------

The modelling layer also provides an interval scheduling object:

* :class:`hermax.model.IntervalVar`

Create intervals with a fixed duration and a bounded horizon:

.. code-block:: python

   task_a = model.interval("A", start=0, duration=5, end=24)
   task_b = model.interval("B", start=0, duration=3, end=24)

   model &= task_a.ends_before(task_b)
   model &= task_a.no_overlap(task_b)

The interval constructor uses:

* ``start`` = earliest start time (inclusive)
* ``end`` = latest end time (inclusive)
* ``duration`` = positive fixed duration

Internally, an interval owns two :class:`hermax.model.IntVar` objects:

* ``interval.start``
* ``interval.end``

and the model enforces:

* ``interval.end == interval.start + duration``

Methods
^^^^^^^

Implemented:

* ``ends_before(other)``  -> enforces ``self.end <= other.start``
* ``starts_after(other)`` -> enforces ``self.start >= other.end``
* ``no_overlap(other)``   -> disjunctive non-overlap (either orientation)

``no_overlap`` allows touching intervals (i.e. ``end == other.start`` is valid).

Encoding
^^^^^^^^^^^^^^^^^^^^^^^^^^^

The identity ``end == start + duration`` uses threshold equivalences instead of
the generic PB or cardinality encoders:

* ``start_t[i] <-> end_t[i]`` for each ladder position ``i``

This uses:

* **O(n)** binary clauses (where ``n`` is the ladder width)
* **zero auxiliary variables**

.. _global-cumulative:

Cumulative resources
--------------------

``model.cumulative()`` returns a resource constraint. Post it with
``model &=``; it also supports ``only_if()`` and explicit ``iff()``:

.. code-block:: python

   starts = model.int_vector("start", 2, lb=0, ub=10)
   resource = model.cumulative(starts, durations=[3, 2], demands=[2, 1], capacity=2)
   model &= resource

Durations, demands and capacity may also be same-model ``IntVar`` objects:

.. code-block:: python

   duration = model.int_vector("duration", 2, lb=0, ub=4)
   demand = model.int_vector("demand", 2, lb=0, ub=3)
   capacity = model.int("capacity", lb=0, ub=5)
   model &= model.cumulative(starts, duration, demand, capacity)

References
----------

.. [1] Niklas Eén and Niklas Sörensson. "Translating pseudo-boolean
   constraints into SAT." *Journal on Satisfiability, Boolean Modelling and
   Computation*, 2(1-4):1-26, 2006.

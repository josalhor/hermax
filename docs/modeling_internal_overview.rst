Modeling Internal Overview
==========================

Core Concepts
-------------

The modelling API has three main layers:

1. **Description objects** (immutable by operator)

   * :class:`hermax.model.Literal`
   * :class:`hermax.model.Clause`
   * :class:`hermax.model.ClauseGroup`
   * :class:`hermax.model.Term`
   * :class:`hermax.model.PBExpr`
   * :class:`hermax.model.PBConstraint`

2. **Typed variables / containers**

   * Booleans, enums, bounded integers
   * Vectors, matrices, keyed dictionaries

3. **Model accumulation and solving**

   * ``model &= ...`` for hard constraints
   * ``model.obj += expression`` for weighted numeric costs
   * ``model.tier_obj.set_lexicographic(...)`` for lexicographic (tiered) objectives
   * ``model.to_cnf()``, ``model.to_wcnf()``, ``model.solve()``

Eager vs. lazy evaluation
-----------------------------------------

The API is immediate, but compilation can be delayed:

* Boolean operators produce clauses/groups immediately.
* PB comparisons produce a **lazy** :class:`hermax.model.PBConstraint`. It is
  compiled when needed, such as during export or solve.

This preserves PB metadata for operations such as ``PB.implies(literal)``.

Strict compilation boundaries
-----------------------------

Use ``model.set_strict_compilation(True)`` or set the environment variable
``HERMAX_STRICT_COMPILATION=1`` before constructing models to detect accidental
integer materialization during symbolic intake. This diagnostic is opt-in while
the compiler transitions to strict scheduling.

The model grants reentrant compilation permission at ``compile()``,
``prepare()``, ``solve()``, ``to_cnf()``, and ``to_wcnf()``. Eager mode
intentionally permits materialization during modeling. Public
``PBConstraint.clauses()``, ``ClauseGroup.iter_enforcement_dimacs()``, and
``ClauseGroup.materialize_semantic()`` explicitly request physical inspection.
For other deliberate low-level inspection, use
``with model.physical_inspection():``. Such inspection can pin an encoding
before presolve.

Outside these scopes, primary integer allocation, product materialization,
integer PB lowering, new binary channels and complete threshold ladders, and
marked native constraint/definition realization raise
:class:`hermax.model.MaterializationError`. The guard is checked before
allocation changes state and is not disabled by Python's optimized mode.

Internal encoders must not call public inspection methods to obtain permission;
use the internal lowering methods instead. Symbolic Boolean literals, small
Boolean clause groups, and symbolic derived-value definitions remain legal
during intake. The guard does not measure encoding size or prove optimal
representation selection inside an authorized compilation scope.

To exercise strict scheduling across generated models::

    HERMAX_STRICT_COMPILATION=1 pytest tests/model/test_compiler_fuzz.py -q --tb=short

Mutability contract
-------------------

Operator syntax is **immutable by contract** for modelling objects:

* ``ClauseGroup &= ...`` returns a new ``ClauseGroup`` (it does not mutate).
* ``PBExpr += ...`` returns a new ``PBExpr`` (it does not mutate).

Model mutations are explicit, for example:

* ``model &= constraint``
* ``model.obj += expression``
* ``model.obj.update(term, weight=w)``

Inplace Mutation APIs
----------------------

For performance oriented or builder code, the model exposes explicit
mutators with a mandatory keyword guard:

* ``clause.append(lit, inplace=True)``
* ``group.extend(x, inplace=True)``
* ``expr.add(x, inplace=True)``
* ``expr.sub(x, inplace=True)``

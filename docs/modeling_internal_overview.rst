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

Lazy compilation and preprocessing
----------------------------------

Since version 1.4, the model compiler is lazy by default. Posting a constraint
records its meaning and defers encodings until solving.

Use ``model.set_eager_compilation(True)`` for explicit eager scheduling.
It uses the same compiler with smaller batches and fewer opportunities for
joint reasoning. For the distinction between compiling, loading and searching,
see :ref:`model-compilation-lifecycle`.

Use ``model.set_preprocessing(False)`` to disable semantic batch preprocessing
independently of eager scheduling. Local encoding simplifications remain
enabled, and already compiled representations are unchanged.

Strict compilation boundaries
-----------------------------

Compilation boundaries are enforced unconditionally. Lazy mode rejects
accidental integer or native encoding materialization during symbolic intake.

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

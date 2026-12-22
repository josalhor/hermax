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
records constraints and defers encoding work until needed.

Conceptually, the compilation pipeline is::

    Presolve → Variable encoding → CP constraints
        → AMO / EO → Cardinalities → Pseudo-Boolean constraints
        → Boolean clauses → Objectives → SAT / MaxSAT solver

Use ``model.set_eager_compilation(True)`` for explicit eager scheduling.
It uses the same compiler with smaller batches and fewer opportunities for
joint reasoning. For the distinction between compiling, loading and searching,
see :ref:`model-compilation-lifecycle`.

Use ``model.set_preprocessing(False)`` to disable semantic batch preprocessing
independently of eager scheduling. Local encoding simplifications remain
enabled, and already compiled representations are unchanged.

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

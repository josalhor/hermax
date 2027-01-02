Changelog
=========

Version 1.4.1
-------------

* Added ``CoreTrail.save()`` and ``CoreTrail.load()`` to store the complete MaxSAT and SAT solver state on disk.
* Added ``CoreTrail.enumerate()`` to enumerate solutions. The solver remains usable afterwards.
* CoreTrail is overall faster and now is floating point exact.
* Updated RC2 to the latest PySAT version
* Faster cardinality and PB encodings when an ``IDPool`` has occupied ranges.
* Improvements in automatic PB encoding for equalities
* Improvements in ``cumulative()``
* Improved Model compilation capabilities.
* Other improvements.
* Better error messages
* Ctrl-C is now more broadly supported.
* CoreTrail solves in different threads now run in parallel.

Version 1.4.0
-------------

* Added a preprocessor to the modelling layer.
* Switched the modelling compiler to lazy compilation by default.
* Improved compilation speed and reduced memory usage.
* Added new globals: ``count_equal()``, ``among()``, ``gcc()``, ``nvalue()``, ``reservoir()``, ``inverse()``, ``xor()``, ``ite()``, ``all_equal()``, ``increasing()``, ``decreasing()``, ``lex_chain()``, ``circuit()``, ``circuit_arcs()``, ``element()``, ``nd_element()`` and ``short_table()``.
* Improved existing global constraint encodings and reification.
* Improved incremental modelling and objective handling.

Version 1.3.8
-------------

* Added ``Model.trunc_div()`` and ``Model.trunc_mod()`` for division and remainder ala C++.
* Improved edge case consistency of floating point objectives.
* Added adaptive compression for structured table constraints.
* Extended ``Model.min()`` inputs and allowed integer lookups on either side of comparisons.

Version 1.3.7
-------------

* Added ``Model.compile()`` and ``Model.prepare()`` for performance testing.
* Reorganized the documentation.
* Added ``Model.count()`` backed by native incremental exact totalizers.
* Improved PB(AMO) guarded compilation.
* Improved PB(AMO) compilation speed.
* Improved binary all-different encoding and preserved objective insertion order.

Version 1.3.6
-------------

* Improved PBLib BDD and SWC
* Improved PB(AMO) RGGT compilation
* Reduced compilation overhead.
* Improved cumulative encodings
* Fixed an ignored override of ``model.cumulative(..., backend="time")`` 

Version 1.3.5
-------------

* Removed EvalMaxSAT and SCIP bundles
* Updated UWrMaxSAT to 2.0.6.
* Added solver version identifiers and included third party notices.
* Fixed some global reification issues and improved its performance.
* Further improvements and refinements to PB(AMO) encoders.
* Improvements to PBLib BDD and GSWC encoders.
* Improvements to PyCard KMTotalizer encoder.
* Improved CoreTrail implementation and resemblance to RC2.
* Fix some edge cases in floating point objective weights and precision changes.
* Other internal improvements and performance enhancements.

Version 1.3.4
-------------

Highlights
~~~~~~~~~~
* Added variable durations, demands and capacity to ``model.cumulative()``

Version 1.3.3
-------------

Highlights
~~~~~~~~~~
* Moved away from ``pybind11`` to native bindings.

Version 1.3.2
-------------

Highlights
~~~~~~~~~~
* Fixed edge cases in upstream PyCard and PbLib, specially around overflows and memory leaks
* Improved integer Big-M inequalities.
* Improved cumulative encodings when tasks >= capacity.
* Added direct threshold encodings for addition equalities with up to 32 values.
* Added automatic selection between existing integer-sum encodings.
* Added binary integers for wide domains used automatically for domains with at least 64 values.
* Added a new PBLib mode `bounded`
* Added explicit integer and Boolean products with ``model.product()``.
* Added exact absolute values with ``model.abs()`` and lazy ``abs(expr)``.
* Added ``model.all_different_except()``, ``model.all_equal_except()``, ``model.precedence()``, ``model.regular()``, ``model.mdd()``, ``model.no_overlap()`` 
* Added integer membership with ``IntVar.is_in()``.
* Added ``IntVector.lexicographic_less_or_equal()``.
* Added support for native floating point weights.

Version 1.3.1
-------------

Highlights
~~~~~~~~~~
* Added the generalized local polynomial watchdog (``glpw``) PBAMO encoder
* Other improvements to PBAMO encoder

Version 1.3.0
-------------

Breaking changes
~~~~~~~~~~~~~~~~
* ``cumulative()`` no longer posts automatically. Replace ``model.cumulative(...)``
  with ``model &= model.cumulative(...)``.
* ``obj[w]`` is no longer accepted. Use ``obj += w * expression`` for numeric
  costs or ``obj += w * ~literal`` for literals.
* ``tier_obj[t, w]`` is no longer accepted. Use
  ``tier_obj.add(expression, weight=w, tier=t)`` or
  ``tier_obj.add(~literal, weight=w, tier=t)`` for literals.
* ``obj.add()`` now returns a handle. Use ``obj.update(term, weight=w)`` to
  change its weight.
* ``add_soft`` and soft-weight update methods are deprecated. Use numeric
  objective terms and ``obj.update()``. Numeric ``add_soft`` inputs are no
  longer accepted; use ``obj.add(expression, weight=w)``.
* ``obj.set()`` now replaces the whole objective. Use ``obj +=`` to append.
* Tiered solving now requires a class.

See :doc:`modeling_objective_migration` for replacements.

Other Highlights
~~~~~~~~~~~~~~~~
* Made CoreTrail the default MaxSAT solver.
* Unified and reduced AMO and EO encodings.
* Improved cardinality encoder selection.
* Improved encodings of some reified constraints.
* Improved all-different encodings with domain filtering and encoder selection.
* Improved table constraints.
* Improved encodings of enums reificaiton and big domains.
* Improved encodings of sets.
* Fixed assumptions on unused variables and one-sided bounds of single-item vectors.
* Fixed decoding of derived variables with tiered objectives.
* Fixed saved-result decoding after creating new equality expressions.
* Rejected foreign-model constraints and fractional assumption terms.
* Fixed objective costs for expressions using both polarities on some edge cases.
* Improved encoding for division or scaling by one and repeated inputs to ``max()`` and ``min()``.
* Fixed cache reuse for temporary modeling objects.
* Added support for integer enum labels
* Added indexing by ``IntVar`` to ``BoolVector``
* Added and lazy integer inputs to ``max()``.
* Improved native encoding performance, including MDD, and automatic PBAMO encoder selection.
* Added a grouped weighted sum equality encoder to PBAMO.
* Avoided excessive encoding growth in weighted and mixed integer constraints, including AMO cases.
* Limited encoding growth in large integer and Boolean sums and reified all-different constraints.
* Improved integer-sum encodings, especially for narrow result domains.
* Improved encoding when comparing integers with different domains.
* Improved encoding of Interval variables and clauses with fixed duration.
* Improved performance when comparing integer variables.
* Improved variable reuse for repeated exact expressions.
* Reduced memory use for repeated vector lookups and objective replacement.
* Fixed some weight updates with precision changes.
* Fixed decoding edge cases of integer comparisons.
* Many other internal changes and performance improvements that should not impact the API.

Version 1.2.10
--------------

Highlights
~~~~~~~~~~
* Expanded ``.iff()`` support across modeling constraints.

Version 1.2.9
-------------

Highlights
~~~~~~~~~~
* Switched to RC2 with stratification as default solver model with support for solutions on time limits.
* Added ``SolveResult.proven`` to quickly check optimality.
* Added expression decoding and mixed Boolean/integer sums.
* Added constant integer remainder and negative scaling.
* Improved PB encoding and integer sum compilation performance.
* Fixed unnecessary raise on zero weight objective terms.
* PB comparisons support Boolean disjunction.

Version 1.2.8
-------------

Highlights
~~~~~~~~~~
* Added full reification for ``all_different()`` and ``table()``.

Version 1.2.7
-------------

Highlights
~~~~~~~~~~
* Added ``Model.as_int()`` for Boolean and constant conversion.
* Added support for Python 3.15.
* Further cleanup of MaxSAT solver output and logging.

Version 1.2.6
-------------

Highlights
~~~~~~~~~~
* Made multi-version wheel compilation x2-3 faster
* Added ``Model.table(items, *, allowed=rows)`` for allowed tuples.
* Fixed a bug in incremental MaxSAT formula replay in variable ID reservation
* Fixed constant only objectives to report an optimum status and their cost.
* Fixed a PBAMO equality batching soundness bug.
* Fixed PBAMO empty and constant batched constraints.
* ``PBCompiler`` now accepts signed integer weights.
* Fixed duplicate soft-clause weights when soft deduplication is disabled.
* Fixed EvalMaxSAT model aux variables leak.
* Fixed a bug in ``IntSetVar.contains(IntVar)`` on certain domains.
* PB constraints now reject floating point constant comparisons instead of truncating them.
* Fixed lexicographic solving to stop after an interrupted incumbent.
* Fixed ``ITotalizer`` extension from a zero bound.
* Cleaned up a lot of MaxSAT solver output and logging.
* UWrMaxSAT now returns control to Python on Ctrl-C. [EXPERIMENTAL]
* Fixed a bug in AMO cache polarity

Version 1.2.5
-------------

Highlights
~~~~~~~~~~
* Added ``time_limit`` support for incremental pySAT.
* Fixed an ``ERROR`` return from ``time_limit`` in MaxSAT.

Version 1.2.4
-------------

Highlights
~~~~~~~~~~
* Added ``time_limit`` support to model, portfolio, and subprocess solve APIs.
* Added Aperture solver except for MacOS.
* Added CoreTrail solver.
* Fixed some ValueError issues when comparin out of domain.

Version 1.2.3
-------------

Highlights
~~~~~~~~~~

* Fixed comparison operators that could evaluate to ``True`` or ``False`` instead of a model constraint.
* Unsupported comparisons now raise clear errors.
* Added numeric PB ordering comparisons.

Version 1.2.2
----------------

Highlights
~~~~~~~~~~

* Fixed soundness issues in mixed Boolean/``IntVar`` comparisons and Big-M constraints with negated indicators.

Version 1.2.1
-------------

Highlights
~~~~~~~~~~

* Disabled preprocessing for UWrMaxSATCompetition due to crashes.
* Disabled CGSS PMRES due to soundness issues.
* Started incorporating MaxSATRegressionSuite: https://github.com/tobipaxe/MaxSATRegressionSuite/tree/main
* Fixed an off by one error in ``IntVector.all_different``. It could reject a valid model.
* Moved SoftRef soft registration and updates under ``m.obj``.
* Improved the form ``X + Y <= Z + c`` fast path with a better encoding.
* Refined Big-M bool sum cases.
* Improved ``IntVar == sum(unit-bools)`` with a count ladder builder.
* Reduced formula size in ``IntVar + bool-sum`` fast path.
* Improved ``sum_var()`` for mixed integer widths.
* Improved ``cumulative(..., backend="auto")`` backend selection and overhead.
* Fixed ``IntSetVar.contains(IntVar)`` on upper bounds.
* Fixed expression decoding that could inject new vars.
* Raise on non nullable enums with empty choice domains.
* Fixed ``IntVector[IntVar]`` to use absolute index values.
* Fixed routing for ``IntSetVar`` algebra operations.
* Fixed incremental routing for certain constraints.
* Stopped ``IntSetVar`` algebra ops from mutating model too early.
* Added decoding for multiplexer and index integer element expressions.
* Fixed ``IntSetVector.is_in(...)`` for set-valued rows.
* Added ``EnumVar.is_in_or_none(...)`` for nullable enum subset checks.
* Deferred ``IntSetVar != ...`` and ``IntVector != IntVector`` until commit.
* Improved internal helper memoization.
* Improved encoding of ``IntSetVar.contains(IntVar)``.
* Improved ``sum_expr(...)`` performance.
* Improved performance of ``ClauseGroup.extend(..., inplace=True)`` and ``Clause.append(..., inplace=True)``.
* Improved performance of ``PBExpr.add/sub(..., inplace=True)``.
* Improved performance of ``m.obj.add(...)``.
* Registered implied AMO/EO structure from cardinalities for usage of PB(AMO).
* Switched enum domains to ``seqcounter`` (pairwise up to 8).



Version 1.2.0
-------------

Highlights
~~~~~~~~~~

* Reimplementesd GMTO to follow original PB(AMO) paper closely.
* Safer and more efficient PB(AMO) default auto-routing.
* More efficient constraint merging in Model, specially when PB(AMO) auto-routing is involved.
* Added MaxHS and iMaxHS support.
* Heavily simplified all solver wrappers with inheritance.

Version 1.1.1
-------------

Highlights
~~~~~~~~~~

* Added :class:`hermax.non_incremental.incomplete.TTOpenWBOInc`, a subprocess-isolated wrapper around the TT Open-WBO-Inc variant.
* New encoder API :mod:`hermax.encoder`.
* New PBAMO / structured pseudo-Boolean encoder support.
* Broader modeling-layer coverage for typed collections, element constraints,
  sets, and integer expressions.
* Integer modeling domains now use closed bounds ``[lb, ub]`` instead of half-open bounds ``[lb, ub)``.
* Better export/solve convenience and more examples in the docs.

Encoder API
~~~~~~~~~~~

* Added the :doc:`encoder_api` reference page.
* Added :doc:`encoder_pbamo` for PBAMO and structured PB encoders.
* Exposed the encoder package from Python as ``hermax.encoder``.

Structured PB / PBAMO
~~~~~~~~~~~~~~~~~~~~~

Pseudo-Boolean support was significantly expanded.

* Added PBAMO-backed structured PB encoders.
* Added documented encoder families including GGPW, GMTO, GSWC, MDD, and RGGT.
* Added overlap-aware structured PB compilation examples and tests.

Modeling Layer
~~~~~~~~~~~~~~

* Improved support for typed vectors and collections.
* Added clearer support for variable-index element constraints.
* Expanded set-oriented modeling helpers and examples.
* Broadened integer-expression coverage, including more aggregate and relation
  cases.
* Added more cumulative and scheduling-oriented regression coverage.

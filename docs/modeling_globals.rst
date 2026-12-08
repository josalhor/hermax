Global Constraints
==================

Hermax provides finite-domain constraints beyond Boolean and arithmetic
comparisons. Like other constraints, they can be posted with ``model &=``.
The following table collects the main entry points; see
:doc:`modeling_modifiers` for conditional enforcement and reification.

.. list-table::
   :header-rows: 1
   :widths: 23 48 29

   * - Constraint
     - Hermax API
     - Meaning
   * - AllDifferent
     - :meth:`IntVector.all_different <hermax.model.IntVector.all_different>`,
       :meth:`EnumVector.all_different <hermax.model.EnumVector.all_different>`
     - Pairwise distinct values.
   * - AllDifferentExcept
     - :meth:`Model.all_different_except <hermax.model.Model.all_different_except>`
     - Distinct except at excluded values.
   * - AllEqualExcept
     - :meth:`Model.all_equal_except <hermax.model.Model.all_equal_except>`
     - All non-excluded values equal.
   * - Increasing
     - :meth:`IntVector.increasing <hermax.model.IntVector.increasing>`
     - Nondecreasing sequence.
   * - Lexicographic order
     - :meth:`IntVector.lexicographic_less_than <hermax.model.IntVector.lexicographic_less_than>`,
       :meth:`IntVector.lexicographic_less_or_equal <hermax.model.IntVector.lexicographic_less_or_equal>`
     - Strict or non-strict vector ordering.
   * - Value precedence
     - :meth:`Model.precedence <hermax.model.Model.precedence>`
     - Order of first occurrences.
   * - Table
     - :meth:`Model.table <hermax.model.Model.table>`
     - Allowed tuples.
   * - Element
     - :ref:`vector[index] <global-element>`
     - Value selected by an integer variable.
   * - Membership
     - :meth:`IntVar.is_in <hermax.model.IntVar.is_in>`
     - Membership in a set of allowed integers.
   * - Regular
     - :meth:`Model.regular <hermax.model.Model.regular>`
     - Sequence accepted by an automaton.
   * - MDD
     - :meth:`Model.mdd <hermax.model.Model.mdd>`
     - Sequence accepted by a layered decision diagram.
   * - NoOverlap
     - :meth:`Model.no_overlap <hermax.model.Model.no_overlap>`,
       :meth:`IntervalVar.no_overlap <hermax.model.IntervalVar.no_overlap>`
     - Tasks do not overlap.
   * - Cumulative
     - :meth:`Model.cumulative <hermax.model.Model.cumulative>`
     - Resource usage stays within capacity.

The :ref:`all-different example <global-all-different-example>` compares
its encoding backends. For allowed tuples and variable indexing, see
:ref:`allowed configurations <global-table-example>` and the
:ref:`element example <global-element-example>`.

For scheduling, use :ref:`intervals <global-no-overlap-example>` for
pairwise non-overlap, or :ref:`cumulative resources <global-cumulative>`
for shared capacity. The latter also accepts variable durations, demands
and capacity.

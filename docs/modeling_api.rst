Modelling API Reference
========================

Documents the public API surface of :mod:`hermax.model`.

Module
------

.. automodule:: hermax.model
   :no-members:

Core Objects
------------

.. autoclass:: hermax.model.Model
   :members:

.. autoclass:: hermax.model.Literal
   :members:

.. autoclass:: hermax.model.Clause
   :members:

.. autoclass:: hermax.model.ClauseGroup
   :members:

.. py:class:: hermax.model.ObjectiveTerm

   A numeric contribution returned by ``model.obj.add(...)`` or
   ``model.tier_obj.add(...)``.

``SoftRef`` is retained for deprecated soft-preference methods.

.. autoclass:: hermax.model.SoftRef
   :members:
   :exclude-members: weight

PB Layer
--------

.. autofunction:: hermax.model.sum_expr

.. autoclass:: hermax.model.IncrementalCount
   :members:

For repeated bounds on a Boolean count, use ``model.count(xs)`` rather
than rebuilding a comparison of ``sum_expr(xs)``. Comparisons against
integer constants return exact literals, usable in hard constraints,
assumptions, reification and objectives.

.. code-block:: python

   count = model.count(xs)
   model.solve(assumptions=[count <= 5])
   model.solve(assumptions=[count <= 10])
   model &= count >= 2
   larger = count.extend(ys)
   model.solve(assumptions=[larger <= 8])

Extension and merging return new counts. Previously posted constraints
continue to refer to the original input occurrences. Hard bounds cannot
be relaxed simply by posting a new, weaker bound.

.. autoclass:: hermax.model.Term
   :members:

.. autoclass:: hermax.model.PBExpr
   :members:

.. autoclass:: hermax.model.PBConstraint
   :members:

.. autoclass:: hermax.model.IntRelation
   :members:

.. autoclass:: hermax.model.AbsExpr
   :members:

.. autoclass:: hermax.model.ScaleExpr
   :members:

.. autoclass:: hermax.model.DivExpr
   :members:

.. autoclass:: hermax.model.ModExpr
   :members:

.. autoclass:: hermax.model.MaxExpr
   :members:

Typed Variables
---------------

.. autoclass:: hermax.model.IntSetVar
   :members:

.. autoclass:: hermax.model.EnumVar
   :members:

.. autoclass:: hermax.model.IntVar
   :members:

.. autoclass:: hermax.model.IntervalVar
   :members:

Collections
-----------

.. autoclass:: hermax.model.BoolVector
   :members:

.. autoclass:: hermax.model.EnumVector
   :members:

.. autoclass:: hermax.model.IntVector
   :members:

.. autoclass:: hermax.model.IntSetVector
   :members:

.. autoclass:: hermax.model.BoolDict
   :members:

.. autoclass:: hermax.model.EnumDict
   :members:

.. autoclass:: hermax.model.IntDict
   :members:

.. autoclass:: hermax.model.IntSetDict
   :members:

.. autoclass:: hermax.model.BoolMatrix
   :members:

.. autoclass:: hermax.model.EnumMatrix
   :members:

.. autoclass:: hermax.model.IntMatrix
   :members:

.. autoclass:: hermax.model.BoolMatrixView
   :members:

.. autoclass:: hermax.model.EnumMatrixView
   :members:

.. autoclass:: hermax.model.IntMatrixView
   :members:

Decode / Solve Results
----------------------

.. autoclass:: hermax.model.AssignmentView
   :members:

.. autoclass:: hermax.model.EncodingEvent
   :members:

.. autoclass:: hermax.model.EncodingProfile
   :members:

.. autoclass:: hermax.model.SolveResult
   :members:

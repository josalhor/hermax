Available Solvers
=================

All solvers implement the common :class:`hermax.core.ipamir_solver_interface.IPAMIRSolver`
interface. See :doc:`interface` for methods and status codes, :doc:`portfolio`
for multi-solver execution, and :doc:`acknowledgments` for references.

.. _solver-catalogue-incremental:

Incremental Solvers
-------------------

Solvers in ``hermax.incremental`` support native incremental state reuse.
CoreTrail is Hermax's default MaxSAT backend. Its state can be reused across
changes and interrupted queries can be resumed.

.. autoclass:: hermax.incremental.UWrMaxSAT
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.incremental.UWrMaxSATCompetition
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.incremental.IMaxHS
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.incremental.Aperture
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.incremental.CoreTrail
   :no-members:
   :class-doc-from: both

   .. automethod:: enumerate

   .. automethod:: save

   .. automethod:: load

``CoreTrail`` can pause a solve and continue it in another process:

.. code-block:: python

   solver.solve(assumptions=[x], time_limit=60)
   solver.save("schedule.ctstate")

   # Later, possibly in another process:
   solver = CoreTrail.load("schedule.ctstate")
   solver.solve(assumptions=[x])  # the same query: continues where it stopped

Assumptions apply only to the ``solve()`` call that receives them, also after
loading. Calling ``solver.solve()`` in the last line would start a new query
*without* ``x``.

Clauses, weights and assumptions can be changed after loading, as on the
original solver. A reloaded solver reaches the same optimum, but may return a
different optimal model. The file holds the solver state only: keep the mapping
from your own variables to literals separately.

.. warning::
   In Hermax package builds, both ``UWrMaxSAT`` and ``UWrMaxSATCompetition``
   are compiled with SCIP integration disabled.

.. warning::
   On Windows and macOS, preprocessing is disabled for
   ``UWrMaxSATCompetition`` due to upstream undefined behavior (UB) that can
   cause native crashes.

.. _solver-catalogue-non-incremental:

Non-Incremental Solvers
-----------------------

These wrappers expose the same Hermax interface, but rebuild the solver
on each solve call.

.. autoclass:: hermax.non_incremental.RC2
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.MaxHS
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.CASHWMaxSAT
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.WMaxCDCL
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.CGSS
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.OpenWBOOLL
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.OpenWBOPartMSU3
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.OpenWBO
   :no-members:
   :class-doc-from: both

.. note::
   ``MaxHS`` and ``IMaxHS`` require optional CPLEX-backed builds.
   See :doc:`compilation`. ``CASHWMaxSAT`` defaults to ``disable_scip=True``.

The legacy ``hermax.non_incremental.UWrMaxSATCompetition`` wrapper is not
part of the namespace's ``__all__`` exports or default portfolios.

.. _solver-catalogue-incomplete:

Incomplete Non-Incremental Solvers
----------------------------------

These solvers may return a feasible solution that is not proven optimal
(``INTERRUPTED_SAT``). The wrappers cache the formula in Python and rebuild
it on each solve. Current implementations use subprocess isolation around
native bindings; see :doc:`incomplete_subprocess`.

``SPBMaxSATCFPS`` and ``NuWLSCIBR`` run a local search that can take 15 seconds
or more even on small formulas. Always pass ``time_limit``.

.. autoclass:: hermax.non_incremental.incomplete.OpenWBOInc
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.incomplete.TTOpenWBOInc
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.incomplete.SPBMaxSATCFPS
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.incomplete.NuWLSCIBR
   :no-members:
   :class-doc-from: both

.. autoclass:: hermax.non_incremental.incomplete.Loandra
   :no-members:
   :class-doc-from: both

Loading formula files
=====================

Use ``hermax.formula.load_formula`` to load a CNF or WCNF file, including
supported compressed files:

.. code-block:: python

   from hermax.formula import load_formula
   from hermax.incremental import CoreTrail

   formula = load_formula("problem.wcnf.gz")
   solver = CoreTrail(formula)
   solver.solve()

Hermax also accepts supported PySAT formula objects and :doc:`OptiLog formulas <utils>`.
Use ``to_pysat()`` on an exported formula when a PySAT object is needed.

.. autofunction:: hermax.formula.load_formula

.. autoclass:: hermax.formula.CNF
   :members:

.. autoclass:: hermax.formula.WCNF
   :members:

.. automethod:: hermax.formula.CNF.to_pysat

.. automethod:: hermax.formula.WCNF.to_pysat

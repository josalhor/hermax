:orphan:

Utilities
=========

See :doc:`formula` for the public formula API.

Optional OptiLog Compatibility
------------------------------

Install with OptiLog support using:

.. code-block:: bash

   pip install "hermax[optilog]"

OptiLog support is optional because OptiLog has **its own licensing model**.
PySAT remains a required dependency of Hermax.

Based on OptiLog's documented ``WCNF`` API (`hard_clauses` and
`soft_clauses`), Hermax converts OptiLog formulas [1]_ [2]_ as follows:

* each item in ``hard_clauses`` into a hard clause
* each pair ``(weight, clause)`` in ``soft_clauses`` into a soft clause
  with that weight.

References
----------

.. [1] Carlos Ansótegui, Jesus Ojeda, António Pacheco, Josep Pon, Josep M. Salvia, Eduard Torres. *Optilog: A framework for SAT-based systems*. SAT 2021.
.. [2] Josep Alos, Carlos Ansótegui, Josep M. Salvia, Eduard Torres. *Optilog V2: model, solve, tune and run*. SAT 2022.

Encoding Layer API
==================

The ``hermax.encoder`` package compiles pseudo Boolean and cardinality
constraints to CNF.

Examples
--------

.. toctree::
   :maxdepth: 1

   encoder_examples

PBCompiler
----------

.. autoclass:: hermax.encoder.PBCompiler
   :members:
   :undoc-members:
   :show-inheritance:
   :member-order: bysource

PBItem
------

.. autoclass:: hermax.encoder.PBItem
   :members:
   :undoc-members:
   :show-inheritance:
   :member-order: bysource

Cardinality and PB encoders
---------------------------

.. autoclass:: hermax.encoder.CardEnc
   :members:

.. autoclass:: hermax.encoder.CardEncType
   :members:

.. autoclass:: hermax.encoder.PBEnc
   :members:

.. autoclass:: hermax.encoder.PBEncType
   :members:

.. autoclass:: hermax.encoder.ITotalizer
   :members:

Exact incremental counting
~~~~~~~~~~~~~~~~~~~~~~~~~~

Unlike ``ITotalizer``, exact totalizers provide both polarities of each
threshold. They accept signed DIMACS literal occurrences (including
duplicates), and generate only requested ranks and their dependencies.
Use a single pool for counts sharing the same formula and variable namespace.

.. code-block:: python

   from hermax.encoder import ExactTotalizerPool

   pool = ExactTotalizerPool()
   count = pool.count([1, 2, 3])
   delta = count.thresholds([2], top_id=3)
   # Append delta.clauses to the formula and reserve delta.top_id.
   # delta.outputs[0] is true exactly when at least two inputs are true.

   larger = count.extend([delta.top_id + 1])
   update = larger.thresholds([3], top_id=delta.top_id + 1)
   # Append only update.clauses; count and its old outputs remain valid.

.. autoclass:: hermax.encoder.ExactTotalizerPool
   :members:

.. autoclass:: hermax.encoder.ExactTotalizer
   :members:

.. autoclass:: hermax.encoder.ExactTotalizerDelta
   :members:

See :doc:`encoder_pbamo` for structured PB encodings.

References
-----------------------

Hermax uses the following encoder libraries and papers:

* PySAT (Cardinality): Hermax uses pycard from the PySAT toolkit.

  * *Reference*: Ignatiev, A., Morgado, A., & Marques-Silva, J. (2018). *PySAT: A Python Toolkit for Prototyping with SAT Oracles*.

* PBLib (Pseudo-Boolean): Hermax uses PBLib for PB encodings.

  * *Reference*: Manthey, N., Philipp, T., & Steinke, P. (2015). *PBLib - A Library for Encoding Pseudo-Boolean Constraints into CNF*.

* PB(AMO) (PB + AMO): Hermax uses PB(AMO) encodings in the modelling layer.
   
  * *Reference*: Bofill, M., Garcia, J., Suy, J., & Villaret, M. (2021). *SAT Encodings for Pseudo-Boolean Constraints Together With At-Most-One Constraints*.

.. [11] Ruben Martins, Saurabh Joshi, Vasco M. Manquinho, Inês Lynce.
   *Incremental Cardinality Constraints for MaxSAT*. CP 2014. pp. 531-548

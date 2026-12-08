Native Bindings
===============

The C and C++ extensions are internal implementation details. Public
solver wrappers expose the common :class:`hermax.core.ipamir_solver_interface.IPAMIRSolver`
interface.

Conventions
-----------

* Literals are signed integers (DIMACS style), and literal ``0`` is invalid.
* Clause arguments use integer literals.
* Native entry points and supported operations differ by backend.

See :doc:`solvers` for the public wrappers, :doc:`compilation` for build
configuration, and :doc:`incomplete_subprocess` for subprocess isolation.

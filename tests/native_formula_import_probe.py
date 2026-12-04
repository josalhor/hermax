"""Fresh-interpreter test for the native formula import boundary."""

import sys


def check_formula_import():
    from hermax.formula import WCNF

    formula = WCNF()
    formula.append([1], weight=3)
    assert not any(name == "pysat" or name.startswith("pysat.") for name in sys.modules)

"""One-pass cofactoring by already enforced hard units."""


def cofactor_clause(row, units):
    """Return None for a satisfied clause, otherwise remove false literals.

    Callers retain the actual unit clauses. No assumptions, soft preferences,
    or derived but unenforced bounds may enter this index.
    """
    if not units or len(row) < 2:
        return row
    if any(lit in units for lit in row):
        return None
    if not any(-lit in units for lit in row):
        return row
    return tuple(lit for lit in row if -lit not in units)

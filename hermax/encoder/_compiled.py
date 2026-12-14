"""Internal packed encoding result, with optional selective enforcement."""

from dataclasses import dataclass, field

from hermax.internal._clause_storage import ClauseStorage


@dataclass(slots=True)
class EncodedConstraint:
    """Owned CNF fragment with an explicitly reserved maximum variable ID."""

    clauses: ClauseStorage = field(default_factory=ClauseStorage)
    nv: int = 0
    # None: every row is enforcement. Otherwise, the indexed rows are
    # enforcement and all remaining rows are extendable definitions.
    enforcement_rows: tuple[int, ...] | None = None

"""Results and decoded assignments for model solves."""

from typing import TYPE_CHECKING, Optional, Sequence

from ..variables import AssignmentView

if TYPE_CHECKING:
    from ..core import Model


class SolveResult:
    """Convenience result object returned by :meth:`Model.solve`."""

    __slots__ = (
        "status",
        "raw_model",
        "cost",
        "assignment",
        "backend",
        "tier_costs",
        "tier_models",
    )

    def __init__(
        self,
        model: "Model",
        *,
        status: str,
        raw_model: Sequence[int] | None,
        cost: int | float | None,
        backend: str,
        tier_costs: Optional[list[int | float]] = None,
        tier_models: Optional[list[list[int]]] = None,
    ):
        self.status = status
        self.raw_model = list(raw_model) if raw_model is not None else None
        self.cost = cost
        self.backend = backend
        self.assignment = AssignmentView(model, self.raw_model or [])
        self.tier_costs = list(tier_costs) if tier_costs is not None else None
        self.tier_models = [list(m) for m in tier_models] if tier_models is not None else None

    @property
    def ok(self) -> bool:
        """Return ``True`` when a feasible assignment is available."""
        return self.status in {"sat", "optimum", "interrupted_sat"}

    @property
    def proven(self) -> bool:
        """Return ``True`` when satisfiability, unsatisfiability or optimality is established."""
        return self.status in {"sat", "optimum", "unsat"}

    def __getitem__(self, obj):
        return self.assignment[obj]

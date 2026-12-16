"""Model-owned DIMACS reservations and variable registries."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional

from .integer.thresholds import ThresholdOwners
from .expressions import Literal, _PredicateLiteral

if TYPE_CHECKING:
    from .core import Model


class VariableState:
    __slots__ = (
        "next_id",
        "integer_declarations",
        "registry",
        "lits_by_id",
        "threshold_owners",
        "equality_owners",
        "container_names",
        "const_lits",
        "binary_bits",
        "anon_counter",
    )

    def __init__(self):
        self.next_id = 1
        self.integer_declarations = 0
        self.registry = {}
        self.lits_by_id = {}
        self.threshold_owners = ThresholdOwners()
        self.equality_owners = {}
        self.container_names = set()
        self.const_lits = {}
        self.binary_bits = set()
        self.anon_counter = 0

    def reserve_name(self, name: Optional[str]) -> str:
        if name is None:
            while True:
                self.anon_counter += 1
                candidate = f"_v{self.anon_counter}"
                if candidate not in self.registry and candidate not in self.container_names:
                    return candidate
        if not isinstance(name, str):
            raise TypeError("name must be a string or None.")
        if name.startswith("__"):
            raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
        if name in self.registry or name in self.container_names:
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        return name

    def reserve_container_name(self, name: str) -> None:
        if not isinstance(name, str):
            raise TypeError("name must be a string.")
        if name.startswith("__"):
            raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
        if name in self.registry or name in self.container_names:
            raise ValueError(f"Identifier '{name}' is already registered in this model.")
        self.container_names.add(name)

    def assert_names_available(self, *names: str) -> None:
        """Validate a batch of generated names without mutating the model."""
        seen: set[str] = set()
        for name in names:
            if not isinstance(name, str):
                raise TypeError("name must be a string.")
            if name.startswith("__"):
                raise ValueError(f"Identifier '{name}' is reserved for internal model constants.")
            if name in seen or name in self.registry or name in self.container_names:
                raise ValueError(f"Identifier '{name}' is already registered in this model.")
            seen.add(name)

    def new_literal_pair(
        self, model: "Model", name: str, *, var_id: int | None = None, evaluate=None
    ) -> Literal:
        if var_id is None:
            id_ = self.next_id
            # A live MaxSAT backend may own auxiliary IDs outside the model's
            # literal registry. Keep future model literals above them.
            if model._inc_state.bound:
                inc_state = model._inc_state
                id_ = max(id_, int(inc_state.ip_next_vid) + 1)
        else:
            id_ = int(var_id)
        if id_ <= 0:
            raise ValueError("Variable id must be positive.")
        if id_ in self.lits_by_id or (var_id is not None and id_ in self.threshold_owners):
            raise ValueError(f"Variable id {id_} is already allocated.")
        self.reserve_through(id_)
        if evaluate is None:
            pos = Literal(model, id_, name, True)
            neg = Literal(model, id_, name, False)
        else:
            pos = _PredicateLiteral(model, id_, name, True, evaluate)
            neg = _PredicateLiteral(model, id_, name, False, evaluate)
        pos._link_negation(neg)
        neg._link_negation(pos)
        self.lits_by_id[id_] = pos
        return pos

    def reserve_through(self, var_id: int) -> None:
        if int(var_id) > 0:
            self.next_id = max(self.next_id, int(var_id) + 1)

    def find_literal(self, var_id: int) -> Optional[Literal]:
        """Find an ordinary literal or materialize one from a reserved range."""
        lit = self.lits_by_id.get(var_id)
        if lit is not None:
            return lit
        info = self.threshold_owners.get(var_id)
        if info is None:
            return None
        owner, index = info
        return owner._threshold_lits[index]

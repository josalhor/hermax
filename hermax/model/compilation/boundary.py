"""Explicit compilation permissions for the integer modeling layer."""

from functools import wraps


class MaterializationError(RuntimeError):
    """A symbolic operation attempted to lower an integer representation."""


def compilation_entry(method):
    """A model compilation/export boundary; nesting is safe."""
    @wraps(method)
    def wrapped(model, *args, **kwargs):
        with model._compilation_context():
            return method(model, *args, **kwargs)
    return wrapped


def clause_inspection(method):
    """Deliberate public inspection of physical clause representations."""
    @wraps(method)
    def wrapped(formula, *args, **kwargs):
        with formula._model._compilation_context():
            return method(formula, *args, **kwargs)
    return wrapped

"""Compatibility name for the isolated, journal-backed Loandra adapter."""

from .loandra_subprocess import Loandra


class LoandraSolver(Loandra):
    """Use a fresh native one-shot worker for each IPAMIR solve."""

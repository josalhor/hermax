"""Compatibility name for the isolated, journal-backed NuWLS-c-IBR adapter."""

from .nuwls_c_ibr_subprocess import NuWLSCIBR


class NuWLSCIBRSolver(NuWLSCIBR):
    """Use a fresh native one-shot worker for each IPAMIR solve."""

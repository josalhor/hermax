"""Compatibility names for the isolated, journal-backed SPB-MaxSAT-c-FPS adapter."""

from .spb_maxsat_c_fps_subprocess import SPBMaxSATCFPS


class SPBMaxSATCFPSSolver(SPBMaxSATCFPS):
    """Use a fresh native one-shot worker for each IPAMIR solve."""


class SPBMaxSATCFPSReentrant(SPBMaxSATCFPSSolver):
    pass

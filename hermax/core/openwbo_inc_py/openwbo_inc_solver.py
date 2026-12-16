"""Compatibility name for the isolated, journal-backed OpenWBOInc adapter."""

from .openwbo_inc_subprocess import OpenWBOInc


class OpenWBOIncSolver(OpenWBOInc):
    """Use a fresh native one-shot worker for each IPAMIR solve."""

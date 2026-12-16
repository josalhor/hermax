"""Compatibility name for the isolated, journal-backed TTOpenWBOInc adapter."""

from .tt_openwbo_inc_subprocess import TTOpenWBOInc


class TTOpenWBOIncSolver(TTOpenWBOInc):
    """Use a fresh native one-shot worker for each IPAMIR solve."""

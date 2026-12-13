"""Compatibility import for the model encoder module."""

import sys

from .compilation import encoders

# Preserve module identity for callers that patch encoder globals.
sys.modules[__name__] = encoders

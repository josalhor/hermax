from pathlib import Path
import pytest


def test_totalizer_shared_algorithms_are_identical():
    root = Path(__file__).resolve().parents[1]
    library = root / "encodings/cardenc/itot_common.hh"
    coretrail = (
        root / "solvers/core-trail/ipamir/maxsat/core-trail/third_party/cardenc/itot_common.hh"
    )
    if not (root / "encodings/cardenc").is_dir():
        pytest.skip("Source tree required")
    assert library.read_bytes() == coretrail.read_bytes()

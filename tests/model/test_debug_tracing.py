from __future__ import annotations

import pytest

import io

from hermax.model import Model


def test_debug_level_zero_emits_no_output():
    m = Model()
    buf = io.StringIO()
    m.set_debug(0, stream=buf)
    a = m.bool("a")
    m &= a
    assert buf.getvalue() == ""


def test_debug_level_one_shows_delta_events():
    m = Model()
    buf = io.StringIO()
    m.set_debug(1, stream=buf)
    a = m.bool("a")
    m &= a
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(a, 3)
    out = buf.getvalue()
    assert "add_hard count=" in out
    assert "add_soft hard_delta=" in out
    assert "route_deltas mode=" in out


def test_debug_level_two_shows_normalized_pb_and_encoder_path():
    m = Model()
    buf = io.StringIO()
    m.set_debug(2, stream=buf)
    a = m.bool("a")
    b = m.bool("b")
    m &= a + b <= 1
    m._commit_pb()
    out = buf.getvalue()
    assert "pb_normalize" in out
    assert ("encode path=card" in out) or ("encode path=structured_card_auto" in out)


def test_debug_level_two_shows_cache_hit_on_repeat_pb_compare():
    m = Model()
    buf = io.StringIO()
    m.set_debug(2, stream=buf)
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 3 * b <= 3
    m._commit_pb()
    assert "pb_cache miss" in buf.getvalue()

    # Same-batch duplicate elimination happens before the cache lookup.
    # A separate compilation barrier exercises real cache reuse.
    buf.seek(0)
    buf.truncate(0)
    m &= 2 * a + 3 * b <= 3
    m._commit_pb()
    assert "pb_cache hit" in buf.getvalue()


def test_debug_level_two_duplicate_pb_is_compiled_once_per_batch():
    m = Model()
    buf = io.StringIO()
    m.set_debug(2, stream=buf)
    a = m.bool("a")
    b = m.bool("b")
    m &= 2 * a + 3 * b <= 3
    m &= 2 * a + 3 * b <= 3
    m._commit_pb()
    out = buf.getvalue()
    assert out.count("pb_cache miss") == 1
    assert "pb_cache hit" not in out
    assert "commit_pb count=2 hard_delta=1" in out


def test_debug_level_three_includes_clause_dumps():
    m = Model()
    buf = io.StringIO()
    m.set_debug(3, stream=buf)
    a = m.bool("a")
    m &= a
    with pytest.warns(FutureWarning, match=r"add_soft\(\) is deprecated"):
        m.obj.add_soft(~a, 2)
    out = buf.getvalue()
    assert "hard[0]=" in out
    assert "soft+[0]" in out

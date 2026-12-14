import pytest
from hermax.model import Model


@pytest.mark.parametrize("equality", [False, True])
@pytest.mark.parametrize("existing", [False, True])
def test_failed_pb_post_does_not_publish_inferred_fact(monkeypatch, equality, existing):
    m = Model()
    a, b, c, u, v = [m.bool(k) for k in ("a", "b", "c", "u", "v")]
    if existing:
        m &= u + v <= 1
    old_amo = dict(m._known_amo_groups)
    old_eo = dict(m._known_eo_groups)

    def fail(*args, **kwargs):
        raise MemoryError("injected preparation failure")

    with monkeypatch.context() as patch:
        patch.setattr(Model, "_prepare_pb_constraint", fail)
        with pytest.raises(MemoryError):
            m &= a + b == 1 if equality else a + b <= 1
    assert m._known_amo_groups == old_amo
    assert m._known_eo_groups == old_eo
    m &= a
    m &= b
    m &= c
    m &= 2 * a + 3 * b + c <= 5
    assert m.solve(backend="sat").status == "unsat"

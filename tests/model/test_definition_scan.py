import pytest

from hermax.internal._clause_storage import ClauseStorage
from hermax.model.compilation.definitions import LiteralDefinitions


@pytest.mark.parametrize("packed", [False, True])
def test_definition_scan_uses_snapshot_rows_and_live_registry(packed):
    wide = 1 << 100
    storage = ClauseStorage(((1, -wide), (), (2, 3), (4,)))
    visited = []

    class Definitions(LiteralDefinitions):
        def realize_id(self, model, key):
            visited.append(key)
            self.realized.add(key)
            if key == 1:
                self.realized.add(wide)
                del self.pending[2]
                self.pending[3] = None
                storage.clear()
                storage.append((5,))

    definitions = Definitions()
    definitions.pending.update(dict.fromkeys((1, wide, 2, 4, 5)))
    definitions.realize_in(None, storage if packed else iter(storage))
    assert visited == [1, 3, 4]


@pytest.mark.parametrize("packed", [False, True])
def test_definition_scan_propagates_callback_error_without_replay(packed):
    wide = 1 << 100
    storage = ClauseStorage(((1,), (-wide, 3)))
    visited = []

    class Definitions(LiteralDefinitions):
        def realize_id(self, model, key):
            visited.append(key)
            if key == wide:
                raise OverflowError("definition callback")
            self.realized.add(key)

    definitions = Definitions()
    definitions.pending.update(dict.fromkeys((1, wide, 3)))
    with pytest.raises(OverflowError, match="definition callback"):
        definitions.realize_in(None, storage if packed else iter(storage))
    assert visited == [1, wide]
    assert definitions.realized == {1}


def test_definition_scan_skips_empty_and_all_realized_rows():
    definitions = LiteralDefinitions()
    definitions.pending[1] = None
    definitions.realize_in(None, ClauseStorage())
    assert not definitions.realized
    definitions.realized.add(1)

    class UnusedRows:
        def __iter__(self):
            raise AssertionError("all definitions are realized")

    definitions.realize_in(None, UnusedRows())

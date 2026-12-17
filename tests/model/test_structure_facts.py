import random

from hermax.internal.structure_facts import FactGroups, StructureFacts


def test_signed_projection_and_exactly_one_downgrade():
    facts = StructureFacts()
    facts.register([3, -1, 2, 3])
    facts.register([-4, 2, 5], exactly_one=True)
    assert facts.project([3, -1, 2, -4]) == ([[3, -1, 2], [-4, 2]], [])
    assert facts.project([-4, 2, 5]) == ([], [[-4, 2, 5]])
    assert not facts.has_overlap([1, -2, 4, -5])


def test_upgrade_removes_old_index_and_preserves_group_order():
    facts = StructureFacts()
    facts.register([3, 1, 2])
    facts.register([2, 4])
    facts.register([2, 1, 3], exactly_one=True)
    facts.register([3, 1, 2])
    assert facts.project([1, 2, 3, 4]) == ([[2, 4]], [[2, 1, 3]])
    assert facts.project([1, 3]) == ([[1, 3]], [])
    assert len(facts.amo.groups) == len(facts.eo.groups) == 1


def test_batch_overlay_preserves_duplicates_and_does_not_publish():
    facts = StructureFacts([[1, 2], [1, 2]], [[2, 3, 4]])
    local = StructureFacts()
    local.amo.add([3, 4])
    local.eo.add([1, 4])
    assert facts.project([1, 2, 4], local) == (
        [[1, 2], [1, 2], [2, 4]],
        [[1, 4]],
    )
    assert facts.project([1, 2, 4]) == ([[1, 2], [1, 2], [2, 4]], [])
    assert not facts.has_overlap([1, 4])


def test_projection_does_not_scan_high_degree_history():
    class NoScan(dict):
        def __iter__(self):
            raise AssertionError("scanned largest incidence list")

        def items(self):
            raise AssertionError("scanned largest incidence list")

        def keys(self):
            raise AssertionError("scanned largest incidence list")

    facts = StructureFacts()
    for i in range(2, 1002):
        facts.register((1, i))
    facts.register((1000, 1001))
    facts.amo._by_lit[1] = NoScan(facts.amo._by_lit[1])
    assert facts.project([1, 2000]) == ([], [])
    assert facts.project([1, 1000, 1001]) == ([[1, 1000], [1, 1001], [1000, 1001]], [])


def test_projection_matches_direct_scan_with_signed_duplicates_and_discard():
    rng = random.Random(6317)
    universe = tuple(range(-12, 0)) + tuple(range(1, 13))
    for repeated in (False, True):
        facts = FactGroups()
        for k in range(100):
            group = rng.choices(universe, k=5) if repeated else rng.sample(universe, 5)
            facts.add(group, k)
        for k in range(0, 100, 3):
            facts.discard(k)
        for _ in range(200):
            support = set(rng.sample(universe, rng.randrange(len(universe) + 1)))
            expected = []
            for group in facts:
                overlap = [lit for lit in group if lit in support]
                if len(overlap) > 1:
                    expected.append((overlap, len(overlap) == len(group)))
            assert list(facts.project(support)) == expected


def test_large_group_incidence_does_not_rehash_group_keys():
    class CountingKey(tuple):
        calls = 0

        def __hash__(self):
            type(self).calls += 1
            return super().__hash__()

    group = tuple(range(1, 2001))
    key = CountingKey(group)
    facts = FactGroups()
    facts.add(group, key)
    assert CountingKey.calls <= 4
    CountingKey.calls = 0
    assert list(facts.containing(1)) == [group]
    assert list(facts.project({1, 1000, 2000})) == [([1, 1000, 2000], False)]
    assert CountingKey.calls == 0
    facts.discard(key)
    assert CountingKey.calls <= 4
    assert not facts
    assert not facts._by_lit


def test_reinsertion_uses_new_incidence_order():
    facts = FactGroups()
    facts.add([1, 2, 1], "first")
    facts.add([1, 3], "second")
    facts.discard("first")
    facts.add([1, 4], "first")
    assert list(facts.containing(1)) == [(1, 3), (1, 4)]
    assert list(facts.project({1, 3, 4})) == [([1, 3], True), ([1, 4], True)]

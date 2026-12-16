from hermax.internal.structure_facts import StructureFacts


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

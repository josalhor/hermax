import pytest
from pysat.formula import IDPool
from pysat.solvers import Solver

from hermax.encoder.pb_enc import EncType, PBEnc


def test_pb_encoder_handles_occupied_id_pool_ranges_with_auxiliaries():
    pool = IDPool()
    pool.top = 4
    pool.occupy(9, 11)

    cnf = PBEnc.leq(
        lits=[1, 2, 3, 4],
        weights=[1, 1, 1, 1],
        bound=2,
        vpool=pool,
        encoding=EncType.bdd,
    )

    with Solver(name="g3", bootstrap_with=cnf.clauses) as solver:
        assert solver.solve(assumptions=[1, 2, -3, -4])
        assert not solver.solve(assumptions=[1, 2, 3, -4])


@pytest.mark.parametrize("backend", ["public", "packed"])
@pytest.mark.parametrize("encoding", [1, 6, 7, 8])
@pytest.mark.parametrize("operation,bound", [("atmost", 1), ("atleast", 2), ("equals", 1)])
@pytest.mark.parametrize("occupied", [[[4, 10]], [[1, 3], [5, 20]], [[2, 8], [8, 12]], []])
def test_cardinality_pool_remapping_preserves_input_and_occupied_ids(
    backend, encoding, operation, bound, occupied
):
    import itertools
    from hermax.encoder.card import CardEnc
    from hermax.encoder._packed import CardEnc as PackedCardEnc

    encoder = CardEnc if backend == "public" else PackedCardEnc
    # Negative literals are deliberate; input IDs were not created by pool.
    lits = [1, -2, 3]
    pool = IDPool(occupied=[list(interval) for interval in occupied])
    cnf = getattr(encoder, operation)(lits, bound=bound, vpool=pool, encoding=encoding)
    aux = {abs(lit) for clause in cnf.clauses for lit in clause} - {1, 2, 3}
    assert all(not start <= lit <= end for lit in aux for start, end in occupied)
    assert pool.top >= max([3, *aux])
    with Solver(name="g3", bootstrap_with=cnf.clauses) as solver:
        for bits in itertools.product([False, True], repeat=3):
            count = sum(bits[abs(lit) - 1] == (lit > 0) for lit in lits)
            expected = {
                "atmost": count <= bound,
                "atleast": count >= bound,
                "equals": count == bound,
            }[operation]
            assert (
                solver.solve(assumptions=[i if value else -i for i, value in enumerate(bits, 1)])
                == expected
            )


@pytest.mark.parametrize("backend", ["public", "packed"])
@pytest.mark.parametrize("encoding", [0, 1, 2, 3, 4, 5, 7])
@pytest.mark.parametrize("operation", ["leq", "geq", "equals"])
def test_pb_pool_remapping_preserves_conditionals_and_arithmetic(backend, encoding, operation):
    import itertools
    from hermax.encoder._packed import PBEnc as PackedPBEnc

    encoder = PBEnc if backend == "public" else PackedPBEnc
    lits = [1, -2, 3, 4]
    weights = [2, 3, 4, 5]
    conditionals = [11, -12]
    pool = IDPool(occupied=[[5, 20]])
    cnf = getattr(encoder, operation)(
        lits=lits,
        weights=weights,
        bound=5,
        vpool=pool,
        encoding=encoding,
        conditionals=conditionals,
    )
    original = {1, 2, 3, 4, 11, 12}
    aux = {abs(lit) for clause in cnf.clauses for lit in clause} - original
    assert all(lit > 20 for lit in aux)
    assert pool.top >= max([12, *aux])
    with Solver(name="g3", bootstrap_with=cnf.clauses) as solver:
        for values in itertools.product([False, True], repeat=6):
            assignment = dict(zip([1, 2, 3, 4, 11, 12], values))
            active = lambda lit: assignment[abs(lit)] == (lit > 0)
            total = sum(weight for lit, weight in zip(lits, weights) if active(lit))
            comparison = {"leq": total <= 5, "geq": total >= 5, "equals": total == 5}[operation]
            expected = not all(active(lit) for lit in conditionals) or comparison
            assumptions = [var if value else -var for var, value in assignment.items()]
            assert solver.solve(assumptions=assumptions) == expected


@pytest.mark.parametrize("backend", ["public", "packed"])
def test_pool_reserves_inputs_when_no_auxiliary_is_generated(backend):
    from hermax.encoder.card import CardEnc
    from hermax.encoder._packed import CardEnc as PackedCardEnc, PBEnc as PackedPBEnc

    card = CardEnc if backend == "public" else PackedCardEnc
    pb = PBEnc if backend == "public" else PackedPBEnc
    for operation, bound in [("atmost", 3), ("atleast", 1)]:
        pool = IDPool(occupied=[[1, 10]])
        cnf = getattr(card, operation)([1, 2, 3], bound=bound, vpool=pool)
        assert cnf.nv >= 3
        assert pool.top >= 10
        assert pool.id() > 10
    for encoding in [0, 6]:
        pool = IDPool(occupied=[[1, 10]])
        cnf = pb.leq([1, 2, 3], weights=[1, 1, 1], bound=3, vpool=pool, encoding=encoding)
        assert cnf.nv >= 3
        assert pool.top >= 10
        assert pool.id() > 10


@pytest.mark.parametrize("backend", ["public", "packed"])
def test_empty_pb_reserves_conditional_and_pool_ids(backend):
    from hermax.encoder._packed import PBEnc as PackedPBEnc

    encoder = PBEnc if backend == "public" else PackedPBEnc
    pool = IDPool(occupied=[[4, 12]])
    cnf = encoder.equals([], weights=[], bound=1, conditionals=[-8], vpool=pool)
    assert list(cnf.clauses) == [(8,)]
    assert cnf.nv >= 8 and pool.top >= 12


def test_cardinality_trivial_results_preserve_top_id():
    from hermax.encoder.card import CardEnc, EncType as CardType

    for operation, bound in [("atmost", 3), ("atleast", 0), ("equals", 0)]:
        cnf = getattr(CardEnc, operation)(
            [1, 2, 3], bound=bound, top_id=100, encoding=CardType.kmtotalizer
        )
        assert cnf.nv >= 100


def test_pool_remapping_matches_one_by_one_allocation():
    import random
    from hermax.encoder._vpool import update_vids
    from hermax.formula import CNF

    rng = random.Random(7)
    for _ in range(300):
        top, nv = rng.randint(0, 5), rng.randint(6, 40)
        occupied, last = [], 0
        for _ in range(rng.randint(0, 5)):
            start = last + rng.randint(1, 9)
            last = start + rng.randint(0, 6)
            occupied.append([start, last])
        if rng.random() < 0.2:  # the remaining IDs do not fit in 32 bits
            occupied.append([last + 5, 2**31 + 3])
        clauses = [
            [rng.choice((1, -1)) * rng.randint(1, nv) for _ in range(rng.randint(0, 4))]
            for _ in range(20)
        ]
        cnf = CNF(from_clauses=clauses)
        cnf.nv = nv
        pool, reference = (IDPool(occupied=[list(o) for o in occupied]) for _ in range(2))
        reference.top = top
        while reference._occupied and reference._occupied[0][0] <= reference.top:
            reference.top = max(reference.top, reference._occupied.pop(0)[1])
        ids = {var: reference._next() for var in range(top + 1, nv + 1)}
        update_vids(cnf, top, pool)
        assert cnf.clauses.to_lists() == [
            [ids.get(abs(lit), abs(lit)) * (1 if lit > 0 else -1) for lit in clause]
            for clause in clauses
        ]
        assert cnf.nv == pool.top == reference.top
        assert pool.id() == reference.id()


@pytest.mark.parametrize("segments", [[(0, 1)], [(3, 1), (3, 2)], [(1, -1)], [(1, 2**63 - 1)]])
def test_clause_remapping_rejects_invalid_segments(segments):
    from hermax.internal._clause_storage import ClauseStorage

    with pytest.raises(ValueError):
        ClauseStorage([[1, -2]]).remap(segments)


def test_many_reservations_are_consumed_in_one_batch():
    from hermax.encoder._vpool import update_vids
    from hermax.formula import CNF

    class Reservations(list):
        def pop(self, index=-1):
            assert index != 0, "shifting all remaining reservations is quadratic"
            return super().pop(index)

    pool = IDPool()
    pool._occupied = Reservations([[i, i] for i in range(2, 2004, 2)])
    cnf = CNF(from_clauses=[[1, -2, 1001]])
    update_vids(cnf, 1, pool)
    assert cnf.clauses.to_lists() == [[1, -3, 2001]]
    assert pool.top == cnf.nv == 2001
    assert pool._occupied == [[2002, 2002]]

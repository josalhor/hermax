import pickle

import pytest

from hermax.core.formula_journal import FormulaJournal


def test_journal_tracks_vars_hard_clauses_and_soft_units():
    journal = FormulaJournal()

    assert journal.new_var() == 1
    journal.add_hard([1, -2])
    journal.set_soft(-2, 5)
    journal.set_soft(-2, 7)
    journal.set_soft(1, 3)
    journal.set_soft(1, 0)

    assert journal.num_vars == 2
    assert journal.hard_clauses == [[1, -2]]
    assert journal.soft_units == {-2: 7}
    assert list(journal.soft_nonunit) == []


def test_journal_tracks_stored_nonunit_soft_clauses():
    journal = FormulaJournal()
    journal.add_soft_nonunit([-1, 2], 4)

    assert journal.num_vars == 2
    assert journal.hard_clauses == []
    assert journal.soft_units == {}
    assert list(journal.soft_nonunit) == [((-1, 2), 4)]


def test_journal_adds_native_clauses_in_bulk():
    from hermax.internal._clause_storage import ClauseStorage

    clauses = ClauseStorage([[1, -2], [-7]])
    journal = FormulaJournal()
    journal.add_hards(clauses)
    clauses.append([9])

    assert journal.hard_clauses == [[1, -2], [-7]]
    assert journal.num_vars == 7


@pytest.mark.parametrize("operation", ["hard", "soft", "nonunit"])
def test_formula_journal_rejects_zero_literals(operation):
    journal = FormulaJournal()

    with pytest.raises((TypeError, ValueError), match="literal|zero"):
        if operation == "hard":
            journal.add_hard([0])
        elif operation == "soft":
            journal.set_soft(0, 1)
        else:
            journal.add_soft_nonunit([0, 1], 1)


@pytest.mark.parametrize("raw_literal", [1.5, True, "1"])
def test_formula_journal_rejects_non_integer_hard_literals(raw_literal):
    journal = FormulaJournal()

    with pytest.raises((TypeError, ValueError)):
        journal.add_hard([raw_literal])


def test_journal_exports_an_independent_native_formula_with_overwrite_semantics():
    from hermax.formula import WCNF

    journal = FormulaJournal()
    journal.ensure_var(8)
    journal.add_hard([1, -2])
    journal.set_soft(-1, 3)
    journal.set_soft(-1, 7)
    journal.add_soft_nonunit([1, 2], 5)
    formula = journal.to_formula(assumptions=[-3])
    assert isinstance(formula, WCNF)
    assert formula.nv == 8
    assert formula.hard == [[1, -2], [-3]]
    assert list(zip(formula.soft, formula.wght)) == [((-1,), 7), ((1, 2), 5)]
    formula.append([6])
    formula.wght[0] = 9
    assert journal.hard_clauses == [[1, -2]]
    assert journal.soft_units == {-1: 7}


@pytest.mark.parametrize("literal", [3, 2**40])
def test_journal_pickles_with_native_storage(literal):
    """Workers receive the formula this way."""
    from hermax.internal._clause_storage import ClauseStorage

    source = FormulaJournal()
    source.ensure_var(6)
    source.add_hard([1, -literal])
    source.add_hard([])
    source.set_soft(-2, 5)
    source.add_soft_nonunit([2, literal], 2.5)
    copied = pickle.loads(pickle.dumps(source, protocol=pickle.HIGHEST_PROTOCOL))

    assert isinstance(copied.hard_clauses, ClauseStorage)
    source.add_hard([4])
    assert copied.hard_clauses == [[1, -literal], []]
    assert list(copied.soft_nonunit) == [((2, literal), 2.5)]
    assert copied.soft_units == {-2: 5}
    assert copied.num_vars == max(6, literal)

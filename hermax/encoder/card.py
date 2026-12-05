#!/usr/bin/env python
#-*- coding:utf-8 -*-
##
## card.py
##
##  Created on: Sep 26, 2017
##      Author: Alexey S. Ignatiev
##      E-mail: aignatiev@ciencias.ulisboa.pt
##

"""
    ===============
    List of classes
    ===============

    .. autosummary::
        :nosignatures:

        EncType
        CardEnc
        ITotalizer

    ==================
    Module description
    ==================

    This module provides access to various *cardinality constraint* [1]_
    encodings to formulas in conjunctive normal form (CNF). These include
    pairwise [2]_, bitwise [2]_, ladder/regular [3]_ [4]_, sequential counters
    [5]_, sorting [6]_ and cardinality networks [7]_, totalizer [8]_, modulo
    totalizer [9]_, and modulo totalizer for :math:`k`-cardinality [10]_, as
    well as a *native* cardinality constraint representation supported by the
    `MiniCard solver <https://github.com/liffiton/minicard>`__.

    .. [1] Olivier Roussel, Vasco M. Manquinho. *Pseudo-Boolean and Cardinality
        Constraints*. Handbook of Satisfiability.  2009. pp. 695-733

    .. [2] Steven David Prestwich. *CNF Encodings*. Handbook of Satisfiability.
        2009. pp. 75-97

    .. [3] Carlos Ansótegui, Felip Manyà. *Mapping Problems with Finite-Domain
        Variables to Problems with Boolean Variables*. SAT (Selected Papers)
        2004. pp. 1-15

    .. [4] Ian P. Gent, Peter Nightingale. *A New Encoding of Alldifferent Into
        SAT*. In International workshop on modelling and reformulating
        constraint satisfaction problems 2004. pp. 95-110

    .. [5] Carsten Sinz. *Towards an Optimal CNF Encoding of Boolean
        Cardinality Constraints*. CP 2005. pp. 827-831

    .. [6] Kenneth E. Batcher. *Sorting Networks and Their Applications*.
        AFIPS Spring Joint Computing Conference 1968. pp. 307-314

    .. [7] Roberto Asin, Robert Nieuwenhuis, Albert Oliveras,
        Enric Rodriguez-Carbonell. *Cardinality Networks and Their
        Applications*. SAT 2009. pp. 167-180

    .. [8] Olivier Bailleux, Yacine Boufkhad. *Efficient CNF Encoding of
        Boolean Cardinality Constraints*. CP 2003. pp. 108-122

    .. [9] Toru Ogawa, Yangyang Liu, Ryuzo Hasegawa, Miyuki Koshimura,
        Hiroshi Fujita. *Modulo Based CNF Encoding of Cardinality Constraints
        and Its Application to MaxSAT Solvers*. ICTAI 2013. pp. 9-17

    .. [10] António Morgado, Alexey Ignatiev, Joao Marques-Silva. *MSCG: Robust
        Core-Guided MaxSAT Solving*. System Description. JSAT 2015. vol. 9,
        pp. 129-134

    A cardinality constraint is a constraint of the form:
    :math:`\\sum_{i=1}^n{x_i}\\leq k`. Cardinality constraints are ubiquitous
    in practical problem formulations. Note that the implementation of the
    pairwise, bitwise, and ladder encodings can only deal with AtMost1
    constraints, e.g. :math:`\\sum_{i=1}^n{x_i}\\leq 1`.

    Access to all cardinality encodings can be made through the main class of
    this module, which is :class:`.CardEnc`.

    Additionally, to the standard cardinality encodings that are basically
    "static" CNF formulas, the module is designed to able to construct
    *incremental* cardinality encodings, i.e. those that can be incrementally
    extended at a later stage. At this point only the *iterative totalizer*
    [11]_ encoding is supported. Iterative totalizer can be accessed with the
    use of the :class:`.ITotalizer` class.

    .. [11] Ruben Martins, Saurabh Joshi, Vasco M. Manquinho, Inês Lynce.
        *Incremental Cardinality Constraints for MaxSAT*. CP 2014. pp. 531-548

    ==============
    Module details
    ==============
"""

#
#==============================================================================
from hermax.encoder._vpool import update_vids

from hermax.formula import CNF, CNFPlus
from threading import current_thread, main_thread
import hermax_pycard as pycard
import signal


#
#==============================================================================
class NoSuchEncodingError(Exception):
    """
        This exception is raised when creating an unknown an AtMostK, AtLeastK,
        or EqualK constraint encoding.
    """

    pass


#
#==============================================================================
class UnsupportedBound(Exception):
    """
        This exception is raised when creating a pairwise, or bitwise, or
        ladder encoding of AtMostK, AtLeastK, or EqualsK with the bound
        different from ``1`` and ``N - 1``.
    """

    pass


#
#==============================================================================
class EncType(object):
    """
        This class represents a C-like ``enum`` type for choosing the
        cardinality encoding to use. The values denoting the encodings are:

        ::

            pairwise    = 0
            seqcounter  = 1
            sortnetwrk  = 2
            cardnetwrk  = 3
            bitwise     = 4
            ladder      = 5
            totalizer   = 6
            mtotalizer  = 7
            kmtotalizer = 8
            native      = 9

        The desired encoding can be selected either directly by its integer
        identifier, e.g. ``2``, or by its alphabetical name, e.g.
        ``EncType.sortnetwrk``.

        Note that while most of the encodings are produced as a list of
        clauses, the "native" encoding of `MiniCard
        <https://github.com/liffiton/minicard>`__ is managed as one clause.
        Given an AtMostK constraint :math:`\\sum_{i=1}^n{x_i\\leq k}`, the
        native encoding represents it as a pair ``[lits, k]``, where ``lits``
        is a list of size ``n`` containing literals in the sum.
    """

    pairwise    = 0
    seqcounter  = 1
    sortnetwrk  = 2
    cardnetwrk  = 3
    bitwise     = 4
    ladder      = 5
    totalizer   = 6
    mtotalizer  = 7
    kmtotalizer = 8
    native      = 9  # native representation used by Minicard


#
#==============================================================================
class CardEnc(object):
    """
        This abstract class is responsible for the creation of cardinality
        constraints encoded to a CNF formula. The class has three *class
        methods* for creating AtMostK, AtLeastK, and EqualsK constraints. Given
        a list of literals, an integer bound and an encoding type, each of
        these methods returns an object of class :class:`pysat.formula.CNFPlus`
        representing the resulting CNF formula.

        Since the class is abstract, there is no need to create an object of
        it. Instead, the methods should be called directly as class methods,
        e.g. ``CardEnc.atmost(lits, bound)`` or ``CardEnc.equals(lits,
        bound)``. An example usage is the following:

        .. code-block:: python

            >>> from pysat.card import *
            >>> cnf = CardEnc.atmost(lits=[1, 2, 3], encoding=EncType.pairwise)
            >>> print(cnf.clauses)
            [[-1, -2], [-1, -3], [-2, -3]]
            >>> cnf = CardEnc.equals(lits=[1, 2, 3], encoding=EncType.pairwise)
            >>> print(cnf.clauses)
            [[1, 2, 3], [-1, -2], [-1, -3], [-2, -3]]
    """

    @classmethod
    def _update_vids(cls, cnf, top, vpool):
        update_vids(cnf, top, vpool)

    _new_cnf = CNFPlus

    @staticmethod
    def _encode_atmost_native(*args):
        return pycard.encode_atmost(*args)

    @staticmethod
    def _encode_atleast_native(*args):
        return pycard.encode_atleast(*args)

    @classmethod
    def atmost(cls, lits, bound=1, top_id=None, vpool=None,
            encoding=EncType.seqcounter):
        """
            This method can be used for creating a CNF encoding of an AtMostK
            constraint, i.e. of :math:`\\sum_{i=1}^{n}{x_i}\\leq k`. The
            method shares the arguments and the return type with method
            :meth:`CardEnc.atleast`. Please, see it for details.
        """

        lits = list(lits)
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise TypeError("Cardinality bound must be an integer.")
        if any(isinstance(lit, bool) or not isinstance(lit, int) or lit == 0 for lit in lits):
            raise ValueError("Cardinality literals must be non-zero integers.")
        if encoding < 0 or encoding > 9:
            raise(NoSuchEncodingError(encoding))

        # checking if the bound is meaningless for any encoding
        if bound < 0:
            raise ValueError('Wrong bound: {0}'.format(bound))

        if encoding in (0, 4, 5) and 1 < bound < len(lits) - 1:
            raise(UnsupportedBound(encoding, bound))

        assert not top_id or not vpool, \
                'Use either a top id or a pool of variables but not both.'

        # we are going to return this formula
        ret = cls._new_cnf()

        # An empty formula still preserves the caller's variable-ID floor.
        if not lits:
            ret.nv = vpool.top if vpool else (top_id if top_id is not None else 0)
            return ret

        # obtaining the top id from the variable pool
        if vpool:
            top_id = vpool.top

        # choosing the maximum id among the current top and the list of literals
        top_id = max(map(lambda x: abs(x), lits + [top_id if top_id != None else 0]))

        ret.nv = top_id
        # MiniCard's native representation is handled separately
        if encoding == 9:
            ret.atmosts = [(lits, bound)]
            if vpool:
                cls._update_vids(ret, top_id, vpool)
            return ret

        res = cls._encode_atmost_native(lits, bound, top_id, encoding,
                int(current_thread() is main_thread()))

        if res:
            ret.clauses, ret.nv = res

        # Reserve input IDs even if the constraint generated no clauses.
        if vpool:
            cls._update_vids(ret, top_id, vpool)

        return ret

    @classmethod
    def atleast(cls, lits, bound=1, top_id=None, vpool=None,
            encoding=EncType.seqcounter):
        """
            This method can be used for creating a CNF encoding of an AtLeastK
            constraint, i.e. of :math:`\\sum_{i=1}^{n}{x_i}\\geq k`. The
            method takes 1 mandatory argument ``lits`` and 3 default arguments
            can be specified: ``bound``, ``top_id``, ``vpool``, and
            ``encoding``.

            :param lits: a list of literals in the sum.
            :param bound: the value of bound :math:`k`.
            :param top_id: top variable identifier used so far.
            :param vpool: variable pool for counting the number of variables.
            :param encoding: identifier of the encoding to use.

            :type lits: iterable(int)
            :type bound: int
            :type top_id: integer or None
            :type vpool: :class:`.IDPool`
            :type encoding: integer

            Parameter ``top_id`` serves to increase integer identifiers of
            auxiliary variables introduced during the encoding process. This
            is helpful when augmenting an existing CNF formula with the new
            cardinality encoding to make sure there is no collision between
            identifiers of the variables. If specified, the identifiers of the
            first auxiliary variable will be ``top_id+1``.

            Instead of ``top_id``, one may want to use a pool of variable
            identifiers ``vpool``, which is automatically updated during the
            method call. In many circumstances, this is more convenient than
            using ``top_id``. Also note that parameters ``top_id`` and
            ``vpool`` **cannot** be specified *simultaneously*.

            The default value of ``encoding`` is :attr:`EncType.seqcounter`.

            The method *translates* the AtLeast constraint into an AtMost
            constraint by *negating* the literals of ``lits``, creating a new
            bound :math:`n-k` and invoking :meth:`CardEnc.atmost` with the
            modified list of literals and the new bound.

            :raises CardEnc.NoSuchEncodingError: if encoding does not exist.
            :raises ValueError: if bound is meaningless for encoding.

            :rtype: a :class:`.CNFPlus` object where the new \
            clauses (or the new native atmost constraint) are stored.
        """

        lits = list(lits)
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise TypeError("Cardinality bound must be an integer.")
        if any(isinstance(lit, bool) or not isinstance(lit, int) or lit == 0 for lit in lits):
            raise ValueError("Cardinality literals must be non-zero integers.")
        if encoding < 0 or encoding > 9:
            raise(NoSuchEncodingError(encoding))

        # checking if the bound is meaningless for any encoding
        if bound > len(lits):
            raise ValueError('Wrong bound: {0}'.format(bound))

        if encoding in (0, 4, 5) and 1 < bound < len(lits) - 1:
            raise(UnsupportedBound(encoding, bound))

        assert not top_id or not vpool, \
                'Use either a top id or a pool of variables but not both.'

        # we are going to return this formula
        ret = cls._new_cnf()

        # An empty formula still preserves the caller's variable-ID floor.
        if not lits:
            ret.nv = vpool.top if vpool else (top_id if top_id is not None else 0)
            return ret

        # obtaining the top id from the variable pool
        if vpool:
            top_id = vpool.top

        # choosing the maximum id among the current top and the list of literals
        top_id = max(map(lambda x: abs(x), lits + [top_id if top_id != None else 0]))

        ret.nv = top_id
        # Minicard's native representation is handled separately
        if encoding == 9:
            ret.atmosts = [([-l for l in lits], len(lits) - bound)]
            if vpool:
                cls._update_vids(ret, top_id, vpool)
            return ret

        res = cls._encode_atleast_native(lits, bound, top_id, encoding,
                int(current_thread() is main_thread()))

        if res:
            ret.clauses, ret.nv = res

        # Reserve input IDs even if the constraint generated no clauses.
        if vpool:
            cls._update_vids(ret, top_id, vpool)

        return ret

    @classmethod
    def equals(cls, lits, bound=1, top_id=None, vpool=None,
            encoding=EncType.seqcounter):
        """
            This method can be used for creating a CNF encoding of an EqualsK
            constraint, i.e. of :math:`\\sum_{i=1}^{n}{x_i}= k`. The method
            makes consecutive calls of both :meth:`CardEnc.atleast` and
            :meth:`CardEnc.atmost`. It shares the arguments and the return type
            with method :meth:`CardEnc.atleast`. Please, see it for details.
        """

        lits = list(lits)
        if vpool:
            res1 = cls.atleast(lits, bound=bound, vpool=vpool, encoding=encoding)
            res2 = cls.atmost(lits, bound=bound, vpool=vpool, encoding=encoding)
        else:
            res1 = cls.atleast(lits, bound=bound, top_id=top_id, encoding=encoding)
            res2 = cls.atmost(lits, bound=bound, top_id=res1.nv, encoding=encoding)

        # merging together AtLeast and AtMost constraints
        res1.nv = max(res1.nv, res2.nv)
        res1.clauses.extend(res2.clauses)
        res1.atmosts.extend(res2.atmosts)

        return res1


#
#==============================================================================
class _AuxiliaryIDs:
    """Sorted, disjoint inclusive intervals of IDs allocated by a tree."""

    def __init__(self, ranges=()):
        self.ranges = list(ranges)

    def contains(self, value):
        from bisect import bisect_right
        i = bisect_right(self.ranges, (value, float("inf"))) - 1
        return i >= 0 and self.ranges[i][1] >= value

    def add(self, floor, top):
        if top <= floor:
            return
        if self.ranges and self.ranges[-1][1] + 1 == floor + 1:
            self.ranges[-1] = (self.ranges[-1][0], top)
        else:
            assert not self.ranges or self.ranges[-1][1] <= floor
            self.ranges.append((floor + 1, top))

    def merged(self, other):
        from heapq import merge
        result = _AuxiliaryIDs()
        for lo, hi in merge(self.ranges, other.ranges):
            if result.ranges and result.ranges[-1][1] >= lo:
                raise ValueError("Totalizers allocate overlapping auxiliary IDs.")
            result.add(lo - 1, hi)
        return result

    def check_inputs(self, literals, max_id):
        if not self.ranges or self.ranges[0][0] > max_id:
            return
        for lit in literals:
            if self.contains(abs(lit)):
                raise ValueError(f"Input {lit} collides with an allocated auxiliary ID.")


class ITotalizer(object):
    """
        This class implements the iterative totalizer encoding [11]_. Note that
        :class:`ITotalizer` can be used only for creating AtMostK constraints.
        In contrast to class :class:`EncType`, this class is not abstract and
        its objects once created can be reused several times. The idea is that
        a *totalizer tree* can be extended, or the bound can be increased, as
        well as two totalizer trees can be merged into one.

        The constructor of the class object takes 3 default arguments.

        :param lits: a list of literals to sum.
        :param ubound: the largest potential bound to use.
        :param top_id: top variable identifier used so far.

        :type lits: iterable(int)
        :type ubound: int
        :type top_id: integer or None

        The encoding of the current tree can be accessed with the use of
        :class:`.CNF` variable stored as ``self.cnf``. Potential bounds **are
        not** imposed by default but can be added as unit clauses in the final
        CNF formula. The bounds are stored in the list of Boolean variables as
        ``self.rhs``. A concrete bound :math:`k` can be enforced by considering
        a unit clause ``-self.rhs[k]``. **Note** that ``-self.rhs[0]`` enforces
        all literals of the sum to be *false*.

        Reserve globally used variable IDs with ``top_id``. Extending with
        fresh input IDs automatically raises the allocation floor; reusing
        an auxiliary ID owned by this totalizer or merging overlapping
        auxiliary namespaces raises ValueError. Previously exposed RHS
        literals remain valid bounds on their original sums.
        After an interrupted publication, discard the invalidated object.
        Direct calls to the native bindings require a valid ID namespace.

        An :class:`ITotalizer` object should be deleted if it is not needed
        anymore.

        Possible usage of the class is shown below:

        .. code-block:: python

            >>> from pysat.card import ITotalizer
            >>> t = ITotalizer(lits=[1, 2, 3], ubound=1)
            >>> print(t.cnf.clauses)
            [[-2, 4], [-1, 4], [-1, -2, 5], [-4, 6], [-5, 7], [-3, 6], [-3, -4, 7]]
            >>> print(t.rhs)
            [6, 7]
            >>> t.delete()

        Alternatively, an object can be created using the ``with`` keyword. In
        this case, the object is deleted automatically:

        .. code-block:: python

            >>> from pysat.card import ITotalizer
            >>> with ITotalizer(lits=[1, 2, 3], ubound=1) as t:
            ...     print(t.cnf.clauses)
            [[-2, 4], [-1, 4], [-1, -2, 5], [-4, 6], [-5, 7], [-3, 6], [-3, -4, 7]]
            ...     print(t.rhs)
            [6, 7]
    """

    _new_cnf = CNF

    @staticmethod
    def _new_native(*args):
        from hermax.internal._clause_storage import ClauseStorage
        tree, clauses, rhs, top = pycard._itot_new_packed(*args)
        return tree, ClauseStorage._wrap(clauses), rhs, top

    def __init__(self, lits=[], ubound=1, top_id=None):
        """
            Constructor.
        """

        # internal totalizer object
        self.tobj = None

        # its characteristics
        self.lits = []
        self._lits_set = set()
        self._max_abs_lit = 0
        self.ubound = 0
        self.top_id = 0

        # encoding result
        self.cnf = self._new_cnf()  # CNF formula encoding the totalizer object
        self.rhs = []     # upper bounds on the number of literals (rhs)

        # number of new clauses
        self.nof_new = 0

        # this newly created totalizer object is not yet merged in any other
        self._merged = False
        self._invalid = False
        self._epoch = 0
        self._aux_ids = _AuxiliaryIDs()

        lits = list(lits)
        self._validate_inputs(lits, ubound, top_id)
        if lits:
            self.new(lits=lits, ubound=ubound, top_id=top_id)
        else:
            self.top_id = top_id or 0
            self.ubound = ubound
            self.cnf.nv = self.top_id

    @staticmethod
    def _validate_inputs(lits, ubound, top_id=None) -> None:
        if isinstance(ubound, bool) or not isinstance(ubound, int) or ubound < 0:
            raise ValueError("ubound must be a non-negative integer.")
        if top_id is not None and (isinstance(top_id, bool) or not isinstance(top_id, int) or top_id < 0):
            raise ValueError("top_id must be a non-negative integer or None.")
        if any(isinstance(lit, bool) or not isinstance(lit, int) or lit == 0 for lit in lits):
            raise ValueError("ITotalizer literals must be non-zero integers.")

    def _require_unmerged(self):
        if self._invalid:
            raise ValueError("Totalizer was invalidated by an interrupted update; construct a new one.")
        if self._merged:
            raise ValueError("This totalizer has already been merged into another.")
        if self.tobj is not None and pycard._itot_epoch(self.tobj) != self._epoch:
            self._invalid = True
            raise ValueError("Totalizer was invalidated by an interrupted update; construct a new one.")

    @staticmethod
    def _increase_native(*args):
        from hermax.internal._clause_storage import ClauseStorage
        clauses, rhs, top = pycard._itot_inc_packed(*args)
        return ClauseStorage._wrap(clauses), rhs, top

    @staticmethod
    def _extend_native(*args):
        from hermax.internal._clause_storage import ClauseStorage
        tree, clauses, rhs, top = pycard._itot_ext_packed(*args)
        return tree, ClauseStorage._wrap(clauses), rhs, top

    @staticmethod
    def _merge_native(*args):
        from hermax.internal._clause_storage import ClauseStorage
        tree, clauses, rhs, top = pycard._itot_mrg_packed(*args)
        return tree, ClauseStorage._wrap(clauses), rhs, top

    def new(self, lits=[], ubound=1, top_id=None):
        """
            The actual constructor of :class:`ITotalizer`. Invoked from
            ``self.__init__()``. Creates an object of :class:`ITotalizer` given
            a list of literals in the sum, the largest potential bound to
            consider, as well as the top variable identifier used so far. See
            the description of :class:`ITotalizer` for details.
        """

        self._require_unmerged()
        lits = list(lits)
        self._validate_inputs(lits, ubound, top_id)
        maximum = max(map(abs, lits), default=0)
        floor = max(maximum, top_id or 0)
        if lits:
            tree, clauses, rhs, top = self._new_native(
                lits, ubound, floor, int(current_thread() is main_thread()))
        else:
            tree, clauses, rhs, top = None, [], [], floor
        # Construct the replacement before releasing the previous tree.
        new_cnf = self._new_cnf()
        new_cnf.clauses = clauses
        new_cnf.nv = top
        ids = _AuxiliaryIDs()
        ids.add(floor, top)
        literal_set = set(lits)
        epoch = pycard._itot_epoch(tree) if tree is not None else 0
        # The old native handle can be released without constructing an
        # intermediate empty formula; its capsule also owns its memory.
        self.delete()
        try:
            self.tobj, self.cnf, self.rhs, self.top_id = tree, new_cnf, rhs, top
            self.lits, self._lits_set = lits, literal_set
            self._max_abs_lit = maximum
            self.ubound = ubound
            self._aux_ids = ids
            self.nof_new = len(clauses)
            self._epoch = epoch
        except BaseException:
            self._invalid = True
            raise

    def delete(self):
        """
            Destroys a previously constructed :class:`ITotalizer` object.
            Internal variables ``self.cnf`` and ``self.rhs`` get cleaned.
        """

        if self.tobj:
            if not self._merged:
                pycard.itot_del(self.tobj)

                # otherwise, this totalizer object is merged into a larger one
                # therefore, this memory should be freed in its destructor

            self.tobj = None

        self.lits = []
        self._lits_set = set()
        self._max_abs_lit = 0
        self.ubound = 0
        self.top_id = 0

        self.cnf = self._new_cnf()
        self.rhs = []

        self.nof_new = 0
        self._aux_ids = _AuxiliaryIDs()
        self._merged = False
        self._invalid = False
        self._epoch = 0

    def __enter__(self):
        """
            'with' constructor.
        """

        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """
            'with' destructor.
        """

        self.delete()

    def __del__(self):
        """
            Destructor.
        """

        self.delete()

    def increase(self, ubound=1, top_id=None):
        """
            Increases a potential upper bound that can be imposed on the
            literals in the sum of an existing :class:`ITotalizer` object to a
            new value.

            :param ubound: a new upper bound.
            :param top_id: a new top variable identifier.

            :type ubound: int
            :type top_id: integer or None

            The top identifier ``top_id`` applied only if it is greater than
            the one used in ``self``.

            This method creates additional clauses encoding the existing
            totalizer tree up to the new upper bound given and appends them to
            the list of clauses of :class:`.CNF` ``self.cnf``. The number of
            newly created clauses is stored in variable ``self.nof_new``.

            Also, a list of bounds ``self.rhs`` gets increased and its length
            becomes ``ubound+1``.

            The method can be used in the following way:

            .. code-block:: python

                >>> from pysat.card import ITotalizer
                >>> t = ITotalizer(lits=[1, 2, 3], ubound=1)
                >>> print(t.cnf.clauses)
                [[-2, 4], [-1, 4], [-1, -2, 5], [-4, 6], [-5, 7], [-3, 6], [-3, -4, 7]]
                >>> print(t.rhs)
                [6, 7]
                >>>
                >>> t.increase(ubound=2)
                >>> print(t.cnf.clauses)
                [[-2, 4], [-1, 4], [-1, -2, 5], [-4, 6], [-5, 7], [-3, 6], [-3, -4, 7], [-3, -5, 8]]
                >>> print(t.cnf.clauses[-t.nof_new:])
                [[-3, -5, 8]]
                >>> print(t.rhs)
                [6, 7, 8]
                >>> t.delete()
        """

        self._require_unmerged()
        self._validate_inputs([], ubound, top_id)
        floor = max(self.top_id, top_id or 0)
        if self.tobj is None or ubound <= self.ubound or self.ubound >= len(self.lits):
            self.top_id = floor
            if self.tobj is None:
                self.ubound = max(self.ubound, ubound)
            self.nof_new = 0
            return
        clauses, rhs, top = self._increase_native(
            self.tobj, ubound, floor, int(current_thread() is main_thread()))
        try:
            self.cnf.clauses.extend(clauses)
            self.cnf.nv = top
            self.rhs, self.top_id, self.ubound = rhs, top, ubound
            self._aux_ids.add(floor, top)
            self.nof_new = len(clauses)
            self._epoch = pycard._itot_epoch(self.tobj)
        except BaseException:
            self._invalid = True
            raise

    def extend(self, lits=[], ubound=None, top_id=None):
        """
            Extends the list of literals in the sum and (if needed) increases a
            potential upper bound that can be imposed on the complete list of
            literals in the sum of an existing :class:`ITotalizer` object to a
            new value.

            :param lits: additional literals to be included in the sum.
            :param ubound: a new upper bound.
            :param top_id: a new top variable identifier.

            :type lits: iterable(int)
            :type ubound: int
            :type top_id: integer or None

            The top identifier ``top_id`` applied only if it is greater than
            the one used in ``self``.

            This method creates additional clauses encoding the existing
            totalizer tree augmented with new literals in the sum and updating
            the upper bound. As a result, it appends the new clauses to the
            list of clauses of :class:`.CNF` ``self.cnf``. The number of newly
            created clauses is stored in variable ``self.nof_new``.

            Also, if the upper bound is updated, a list of bounds ``self.rhs``
            gets increased and its length becomes ``ubound+1``. Otherwise, it
            is updated with new values.

            The method can be used in the following way:

            .. code-block:: python

                >>> from pysat.card import ITotalizer
                >>> t = ITotalizer(lits=[1, 2], ubound=1)
                >>> print(t.cnf.clauses)
                [[-2, 3], [-1, 3], [-1, -2, 4]]
                >>> print(t.rhs)
                [3, 4]
                >>>
                >>> t.extend(lits=[5], ubound=2)
                >>> print(t.cnf.clauses)
                [[-2, 3], [-1, 3], [-1, -2, 4], [-5, 6], [-3, 6], [-4, 7], [-3, -5, 7], [-4, -5, 8]]
                >>> print(t.cnf.clauses[-t.nof_new:])
                [[-5, 6], [-3, 6], [-4, 7], [-3, -5, 7], [-4, -5, 8]]
                >>> print(t.rhs)
                [6, 7, 8]
                >>> t.delete()
        """

        self._require_unmerged()
        lits = list(lits)
        self._validate_inputs(lits, 0 if ubound is None else ubound, top_id)
        lits = sorted(set(lits).difference(self._lits_set))
        new_bound = max(self.ubound, ubound or 0)
        if not lits:
            self.increase(ubound=new_bound, top_id=top_id)
            return
        maximum = max(map(abs, lits))
        self._aux_ids.check_inputs(lits, maximum)
        floor = max(self.top_id, top_id or 0, maximum)
        if self.tobj is None:
            self.new(lits=lits, ubound=new_bound, top_id=floor)
            return
        tree, clauses, rhs, top = self._extend_native(
            self.tobj, lits, new_bound, floor, int(current_thread() is main_thread()))
        try:
            self.tobj = tree
            self.cnf.clauses.extend(clauses)
            self.cnf.nv = top
            self.rhs, self.top_id, self.ubound = rhs, top, new_bound
            self._aux_ids.add(floor, top)
            self._max_abs_lit = max(self._max_abs_lit, maximum)
            self.lits.extend(lits)
            self._lits_set.update(lits)
            self.nof_new = len(clauses)
            self._epoch = pycard._itot_epoch(self.tobj)
        except BaseException:
            self._invalid = True
            raise

    def merge_with(self, another, ubound=None, top_id=None):
        """
            This method merges a tree of the current :class:`ITotalizer`
            object, with a tree of another object and (if needed) increases a
            potential upper bound that can be imposed on the complete list of
            literals in the sum of an existing :class:`ITotalizer` object to a
            new value.

            :param another: another totalizer to merge with.
            :param ubound: a new upper bound.
            :param top_id: a new top variable identifier.

            :type another: :class:`ITotalizer`
            :type ubound: int
            :type top_id: integer or None

            The top identifier ``top_id`` applied only if it is greater than
            the one used in ``self``.

            This method creates additional clauses encoding the existing
            totalizer tree merged with another totalizer tree into *one* sum
            and updating the upper bound. As a result, it appends the new
            clauses to the list of clauses of :class:`.CNF` ``self.cnf``. The
            number of newly created clauses is stored in variable
            ``self.nof_new``.

            Also, if the upper bound is updated, a list of bounds ``self.rhs``
            gets increased and its length becomes ``ubound+1``. Otherwise, it
            is updated with new values.

            The method can be used in the following way:

            .. code-block:: python

                >>> from pysat.card import ITotalizer
                >>> with ITotalizer(lits=[1, 2], ubound=1) as t1:
                ...     print(t1.cnf.clauses)
                [[-2, 3], [-1, 3], [-1, -2, 4]]
                ...     print(t1.rhs)
                [3, 4]
                ...
                ...     t2 = ITotalizer(lits=[5, 6], ubound=1)
                ...     print(t1.cnf.clauses)
                [[-6, 7], [-5, 7], [-5, -6, 8]]
                ...     print(t1.rhs)
                [7, 8]
                ...
                ...     t1.merge_with(t2)
                ...     print(t1.cnf.clauses)
                [[-2, 3], [-1, 3], [-1, -2, 4], [-6, 7], [-5, 7], [-5, -6, 8], [-7, 9], [-8, 10], [-3, 9], [-4, 10], [-3, -7, 10]]
                ...     print(t1.cnf.clauses[-t1.nof_new:])
                [[-6, 7], [-5, 7], [-5, -6, 8], [-7, 9], [-8, 10], [-3, 9], [-4, 10], [-3, -7, 10]]
                ...     print(t1.rhs)
                [9, 10]
                ...
                ...     t2.delete()
        """

        self._require_unmerged()
        another._require_unmerged()
        if self is another:
            raise ValueError("Cannot merge a totalizer with itself.")
        self._validate_inputs([], 0 if ubound is None else ubound, top_id)
        # Shared input variables are allowed; allocated auxiliaries must
        # be disjoint from all other inputs and owned auxiliary ranges.
        ids = self._aux_ids.merged(another._aux_ids)
        self._aux_ids.check_inputs(another._lits_set, another._max_abs_lit)
        another._aux_ids.check_inputs(self._lits_set, self._max_abs_lit)
        floor = max(self.top_id, another.top_id, top_id or 0)
        bound = max(self.ubound, another.ubound, ubound or 0)
        if another.tobj is None:
            self.increase(ubound=bound, top_id=floor)
            return
        if self.tobj is None:
            another.increase(ubound=bound, top_id=floor)
            # Prepare copies before transferring the handle.
            new_cnf = self._new_cnf()
            new_cnf.clauses = another.cnf.clauses
            new_cnf.nv = another.cnf.nv
            lits, literal_set = another.lits[:], set(another._lits_set)
            rhs = another.rhs[:]
            try:
                another._merged = True
                self.tobj, self.cnf, self.rhs, self.top_id = another.tobj, new_cnf, rhs, another.top_id
                self.ubound = bound
                self.lits, self._lits_set = lits, literal_set
                self._max_abs_lit = another._max_abs_lit
                self._aux_ids = another._aux_ids
                self.nof_new = len(another.cnf.clauses)
                self._epoch = another._epoch
                another.tobj = None
            except BaseException:
                self._invalid = True
                another._invalid = True
                raise
            return
        tree, clauses, rhs, top = self._merge_native(
            self.tobj, another.tobj, bound, floor, int(current_thread() is main_thread()))
        try:
            self.tobj = tree
            another._merged = True
            self.cnf.clauses.extend(another.cnf.clauses)
            self.cnf.clauses.extend(clauses)
            self.cnf.nv = top
            self.rhs, self.top_id, self.ubound = rhs, top, bound
            ids.add(floor, top)
            self._aux_ids = ids
            self.lits.extend(another.lits)
            self._lits_set.update(another._lits_set)
            self._max_abs_lit = max(self._max_abs_lit, another._max_abs_lit)
            self.nof_new = len(another.cnf.clauses) + len(clauses)
            self._epoch = pycard._itot_epoch(self.tobj)
        except BaseException:
            self._invalid = True
            another._invalid = True
            raise

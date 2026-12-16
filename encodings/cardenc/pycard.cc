/*
 * pycard.cc
 *
 *  Created on: Sep 25, 2017
 *      Author: Alexey S. Ignatiev
 *      E-mail: aignatiev@ciencias.ulisboa.pt
 */

#define PY_SSIZE_T_CLEAN

#include <setjmp.h>
#include <signal.h>
#include <stdio.h>
#include <stdint.h>
#include <Python.h>
#include <climits>
#include <stdexcept>

#include "card.hh"
#include <memory>
#include <deque>
#include <utility>
#include "native/clause_api.hpp"

using namespace std;

#ifndef HERMAX_PYCARD_ENABLE_PYINT_CACHE
#define HERMAX_PYCARD_ENABLE_PYINT_CACHE 1
#endif

// docstrings
//=============================================================================
static char module_docstring[] = "This module provides an interface for "
                                 "encoding a few types of cardinality "
                                 "constraints";
static char atmost_docstring[] = "Create an AtMost(k) constraint.";
static char atleast_docstring[] = "Create an AtLeast(k) constraint.";
static char itot_new_docstring[] = "Create an iterative totalizer object for "
                                   "an AtMost(k) constraint.";
static char itot_inc_docstring[] = "Increase bound in an iterative totalizer "
                                   "object.";
static char itot_ext_docstring[] = "Extends the set of inputs in an iterative"
                                   " totalizer object.";
static char itot_mrg_docstring[] = "Merge two totalizer objects into one.";
static char itot_del_docstring[] = "Delete an iterative totalizer object";

static PyObject* CardError;
static jmp_buf env;

// forward declaration (implemented in Python2/Python3 branches below)
extern "C" {
static PyObject* pyint_from_cint(int i);
}

#define PYINT_CACHE_SIZE (1u << 8)

typedef struct {
    int key;
    PyObject* obj; // cache-owned reference
    unsigned char used;
} PyIntCacheEntry;

typedef struct {
    PyIntCacheEntry slots[PYINT_CACHE_SIZE];
    uint16_t used_idx[PYINT_CACHE_SIZE];
    size_t used_count;
} PyIntCache;

static inline uint32_t pyint_cache_hash(int v) {
    return ((uint32_t)v * 2654435761u) & (PYINT_CACHE_SIZE - 1u);
}

static PyObject* pyint_cache_get_or_make(PyIntCache* cache, int v) {
#if HERMAX_PYCARD_ENABLE_PYINT_CACHE
    uint32_t idx = pyint_cache_hash(v);
    PyIntCacheEntry* e = &cache->slots[idx];
    if (e->used && e->key == v) {
        Py_INCREF(e->obj); // caller gets one ref
        return e->obj;
    }

    PyObject* obj = pyint_from_cint(v);
    if (obj == NULL)
        return NULL;

    if (e->used)
        Py_DECREF(e->obj);
    else
        cache->used_idx[cache->used_count++] = (uint16_t)idx;

    e->used = 1;
    e->key = v;
    e->obj = obj; // cache keeps one ref

    Py_INCREF(obj); // caller gets one ref
    return obj;
#else
    (void)cache;
    return pyint_from_cint(v);
#endif
}

static void pyint_cache_clear(PyIntCache* cache) {
#if HERMAX_PYCARD_ENABLE_PYINT_CACHE
    for (size_t i = 0; i < cache->used_count; ++i) {
        PyIntCacheEntry* e = &cache->slots[cache->used_idx[i]];
        if (e->used) {
            Py_DECREF(e->obj);
            e->obj = NULL;
            e->used = 0;
        }
    }
    cache->used_count = 0;
#else
    (void)cache;
#endif
}

struct PyIntCacheGuard {
    PyIntCache cache;

    PyIntCacheGuard() : cache{} {}

    ~PyIntCacheGuard() { pyint_cache_clear(&cache); }
};

// function declaration for functions available in module
//=============================================================================
extern "C" {
static PyObject* py_encode_atmost(PyObject*, PyObject*);
static PyObject* py_encode_atleast(PyObject*, PyObject*);
static PyObject* py_encode_atmost_packed(PyObject*, PyObject*);
static PyObject* py_encode_atleast_packed(PyObject*, PyObject*);
static PyObject* py_exact_pool(PyObject*, PyObject*);
static PyObject* py_exact_root(PyObject*, PyObject*);
static PyObject* py_exact_join(PyObject*, PyObject*);
static PyObject* py_exact_prepare(PyObject*, PyObject*);
static PyObject* py_exact_commit(PyObject*, PyObject*);
static PyObject* py_itot_new(PyObject*, PyObject*);
static PyObject* py_itot_new_packed(PyObject*, PyObject*);
static PyObject* py_itot_epoch(PyObject*, PyObject*);
static PyObject* py_itot_mrg_packed(PyObject*, PyObject*);
static PyObject* py_itot_ext_packed(PyObject*, PyObject*);
static PyObject* py_itot_inc_packed(PyObject*, PyObject*);
static PyObject* py_itot_inc(PyObject*, PyObject*);
static PyObject* py_itot_ext(PyObject*, PyObject*);
static PyObject* py_itot_mrg(PyObject*, PyObject*);
static PyObject* py_itot_del(PyObject*, PyObject*);
}

extern "C" {
static PyObject* py_kmtotalizer_cost(PyObject*, PyObject*);
static PyObject* py_kmtotalizer_optimum(PyObject*, PyObject*);
static PyObject* py_kmtotalizer_encode(PyObject*, PyObject*);
}

// module specification
//=============================================================================
static PyMethodDef module_methods[] = {
    {"_kmtotalizer_cost", py_kmtotalizer_cost, METH_VARARGS,
     "Exact (aux, unit, binary, ternary, quaternary) cost."},
    {"_kmtotalizer_optimum", py_kmtotalizer_optimum, METH_VARARGS,
     "Exact optimal modulus and cost."},
    {"_kmtotalizer_encode", py_kmtotalizer_encode, METH_VARARGS,
     "Encode with a specified modulus for validation."},
    {"_encode_atmost_packed", py_encode_atmost_packed, METH_VARARGS, NULL},
    {"_encode_atleast_packed", py_encode_atleast_packed, METH_VARARGS, NULL},
    {"encode_atmost", py_encode_atmost, METH_VARARGS, atmost_docstring},
    {"encode_atleast", py_encode_atleast, METH_VARARGS, atleast_docstring},
    {"itot_new", py_itot_new, METH_VARARGS, itot_new_docstring},
    {"_itot_new_packed", py_itot_new_packed, METH_VARARGS, NULL},
    {"_exact_pool", py_exact_pool, METH_NOARGS, NULL},
    {"_exact_root", py_exact_root, METH_VARARGS, NULL},
    {"_exact_join", py_exact_join, METH_VARARGS, NULL},
    {"_exact_prepare", py_exact_prepare, METH_VARARGS, NULL},
    {"_exact_commit", py_exact_commit, METH_O, NULL},
    {"_itot_epoch", py_itot_epoch, METH_VARARGS, NULL},
    {"_itot_mrg_packed", py_itot_mrg_packed, METH_VARARGS, NULL},
    {"_itot_ext_packed", py_itot_ext_packed, METH_VARARGS, NULL},
    {"_itot_inc_packed", py_itot_inc_packed, METH_VARARGS, NULL},
    {"itot_inc", py_itot_inc, METH_VARARGS, itot_inc_docstring},
    {"itot_ext", py_itot_ext, METH_VARARGS, itot_ext_docstring},
    {"itot_mrg", py_itot_mrg, METH_VARARGS, itot_mrg_docstring},
    {"itot_del", py_itot_del, METH_VARARGS, itot_del_docstring},

    {NULL, NULL, 0, NULL}};

extern "C" {

// signal handler for SIGINT
//=============================================================================
static void sigint_handler(int signum) { longjmp(env, -1); }

#if PY_MAJOR_VERSION >= 3 // for Python3
// PyInt_asLong()
//=============================================================================
static int pyint_to_cint(PyObject* i_obj) {
    long value = PyLong_AsLong(i_obj);
    if (PyErr_Occurred())
        return 0;
    if (value <= INT_MIN || value > INT_MAX) {
        PyErr_SetString(PyExc_OverflowError, "Literal exceeds signed DIMACS range");
        return 0;
    }
    return static_cast<int>(value);
}

// PyInt_fromLong()
//=============================================================================
static PyObject* pyint_from_cint(int i) { return PyLong_FromLong(i); }

// PyInt_Check()
//=============================================================================
static int pyint_check(PyObject* i_obj) { return PyLong_Check(i_obj); }

// module initialization
//=============================================================================
static struct PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT,
    "hermax_pycard",  /* m_name */
    module_docstring, /* m_doc */
    -1,               /* m_size */
    module_methods,   /* m_methods */
    NULL,             /* m_reload */
    NULL,             /* m_traverse */
    NULL,             /* m_clear */
    NULL,             /* m_free */
};

PyMODINIT_FUNC PyInit_hermax_pycard(void) {
    PyObject* m = PyModule_Create(&module_def);

    if (m == NULL)
        return NULL;

    CardError = PyErr_NewException((char*)"hermax_pycard.error", NULL, NULL);
    Py_INCREF(CardError);

    if (PyModule_AddObject(m, "error", CardError) < 0) {
        Py_DECREF(CardError);
        return NULL;
    }

    return m;
}
#else // for Python2
// PyInt_asLong()
//=============================================================================
static int pyint_to_cint(PyObject* i_obj) {
    long value = PyInt_AsLong(i_obj);
    if (PyErr_Occurred())
        return 0;
    if (value <= INT_MIN || value > INT_MAX) {
        PyErr_SetString(PyExc_OverflowError, "Literal exceeds signed DIMACS range");
        return 0;
    }
    return static_cast<int>(value);
}

// PyInt_fromLong()
//=============================================================================
static PyObject* pyint_from_cint(int i) { return PyInt_FromLong(i); }

// PyInt_Check()
//=============================================================================
static int pyint_check(PyObject* i_obj) { return PyInt_Check(i_obj); }

// module initialization
//=============================================================================
PyMODINIT_FUNC inithermax_pycard(void) {
    PyObject* m = Py_InitModule3("hermax_pycard", module_methods, module_docstring);

    if (m == NULL)
        return;

    CardError = PyErr_NewException((char*)"hermax_pycard.error", NULL, NULL);
    Py_INCREF(CardError);
    PyModule_AddObject(m, "error", CardError);
}
#endif

// auxiliary function for translating an iterable to a vector<int>
//=============================================================================
static bool pyiter_to_vector(PyObject* obj, vector<int>& vect) {
    // Lists and tuples can be inspected without consuming a one-shot iterator.
    // For other iterables, stream below so iteration errors are never discarded.
    if (PyList_Check(obj) || PyTuple_Check(obj)) {
        PyObject* seq = PySequence_Fast(obj, "iterable expected");
        if (seq == NULL)
            return false;
        Py_ssize_t n = PySequence_Fast_GET_SIZE(seq);
        if (n > 0)
            vect.reserve(vect.size() + (size_t)n);

        PyObject** items = PySequence_Fast_ITEMS(seq);
        for (Py_ssize_t i = 0; i < n; ++i) {
            PyObject* l_obj = items[i];
            if (!pyint_check(l_obj)) {
                Py_DECREF(seq);
                PyErr_SetString(PyExc_TypeError, "integer expected");
                return false;
            }

            int l = pyint_to_cint(l_obj);
            if (l == 0) {
                Py_DECREF(seq);
                if (!PyErr_Occurred())
                    PyErr_SetString(PyExc_ValueError, "non-zero integer expected");
                return false;
            }

            vect.push_back(l);
        }

        Py_DECREF(seq);
        return true;
    }

    PyObject* i_obj = PyObject_GetIter(obj);
    if (i_obj == NULL)
        return false;

    const Py_ssize_t hint = PyObject_LengthHint(i_obj, 0);
    if (hint < 0) {
        Py_DECREF(i_obj);
        return false;
    }
    if (hint > 0)
        vect.reserve(vect.size() + static_cast<size_t>(hint));

    PyObject* l_obj;
    while ((l_obj = PyIter_Next(i_obj)) != NULL) {
        if (!pyint_check(l_obj)) {
            Py_DECREF(l_obj);
            Py_DECREF(i_obj);
            PyErr_SetString(PyExc_TypeError, "integer expected");
            return false;
        }

        int l = pyint_to_cint(l_obj);
        Py_DECREF(l_obj);

        if (l == 0) {
            Py_DECREF(i_obj);
            if (!PyErr_Occurred())
                PyErr_SetString(PyExc_ValueError, "non-zero integer expected");
            return false;
        }

        vect.push_back(l);
    }

    if (PyErr_Occurred()) {
        Py_DECREF(i_obj);
        return false;
    }

    Py_DECREF(i_obj);
    return true;
}

// Auxiliary function for translating ClauseSet to Python list of lists
//=============================================================================
static PyObject* clauseset_to_pylist(ClauseSet& dest, PyIntCache* cache) {
    Py_ssize_t ncls = (Py_ssize_t)dest.size();
    PyObject* dest_obj = PyList_New(ncls);
    if (dest_obj == NULL)
        return NULL;

    for (Py_ssize_t i = 0; i < ncls; ++i) {
        const vector<int>& cl = dest[(size_t)i];
        Py_ssize_t nlit = (Py_ssize_t)cl.size();
        PyObject* cl_obj = PyList_New(nlit);
        if (cl_obj == NULL) {
            Py_DECREF(dest_obj);
            return NULL;
        }

        for (Py_ssize_t j = 0; j < nlit; ++j) {
            PyObject* lit_obj = pyint_cache_get_or_make(cache, cl[(size_t)j]);
            if (lit_obj == NULL) {
                Py_DECREF(cl_obj);
                Py_DECREF(dest_obj);
                return NULL;
            }

            PyList_SET_ITEM(cl_obj, j, lit_obj);
        }

        PyList_SET_ITEM(dest_obj, i, cl_obj);
    }

    return dest_obj;
}

// Auxiliary function for translating ClauseSet to Python list of lists
// without integer-cache lookups.
//=============================================================================
static PyObject* clauseset_to_pylist_nocache(ClauseSet& dest) {
    Py_ssize_t ncls = (Py_ssize_t)dest.size();
    PyObject* dest_obj = PyList_New(ncls);
    if (dest_obj == NULL)
        return NULL;

    for (Py_ssize_t i = 0; i < ncls; ++i) {
        const vector<int>& cl = dest[(size_t)i];
        Py_ssize_t nlit = (Py_ssize_t)cl.size();
        PyObject* cl_obj = PyList_New(nlit);
        if (cl_obj == NULL) {
            Py_DECREF(dest_obj);
            return NULL;
        }

        for (Py_ssize_t j = 0; j < nlit; ++j) {
            PyObject* lit_obj = pyint_from_cint(cl[(size_t)j]);
            if (lit_obj == NULL) {
                Py_DECREF(cl_obj);
                Py_DECREF(dest_obj);
                return NULL;
            }
            PyList_SET_ITEM(cl_obj, j, lit_obj);
        }

        PyList_SET_ITEM(dest_obj, i, cl_obj);
    }

    return dest_obj;
}

// Auxiliary function for translating vector<int> to Python list
//=============================================================================

//
//=============================================================================
static PyObject* clauseset_to_packed(ClauseSet& dest) {
    const auto* api = hermax::clauses::import_api();
    if (!api)
        return NULL;
    PyObject* output = api->create();
    if (!output)
        return NULL;
    for (auto& clause : dest.get_clauses()) {
        if (api->append(output, clause.data(), clause.size()) < 0) {
            Py_DECREF(output);
            return NULL;
        }
        vector<int>().swap(clause);
    }
    return output;
}

static bool valid_kmtotalizer(int n, int k, int p = 2) {
    if (n < 3 || k < 1 || k > n - 2 || p < 2 || p > n) {
        PyErr_SetString(PyExc_ValueError, "Require 3 <= n, 1 <= k <= n-2, 2 <= p <= n");
        return false;
    }
    return true;
}

static PyObject* kmtotalizer_stats(const hermax::kmtotalizer::Stats& s) {
    return Py_BuildValue("(KKKKK)", (unsigned long long)s.v, (unsigned long long)s.c1,
                         (unsigned long long)s.c2, (unsigned long long)s.c3,
                         (unsigned long long)s.c4);
}

static PyObject* py_kmtotalizer_cost(PyObject*, PyObject* args) {
    int n, k, p;
    if (!PyArg_ParseTuple(args, "iii", &n, &k, &p) || !valid_kmtotalizer(n, k, p))
        return NULL;
    return kmtotalizer_stats(hermax::kmtotalizer::Tree(n, k).size(p));
}

static PyObject* py_kmtotalizer_optimum(PyObject*, PyObject* args) {
    int n, k;
    PyObject* limit = NULL;
    if (!PyArg_ParseTuple(args, "ii|O", &n, &k, &limit) || !valid_kmtotalizer(n, k))
        return NULL;
    uint64_t max_aux = UINT64_MAX;
    if (limit) {
        max_aux = PyLong_AsUnsignedLongLong(limit);
        if (PyErr_Occurred())
            return NULL;
    }
    auto r =
        hermax::kmtotalizer::optimum({static_cast<uint64_t>(n), static_cast<uint64_t>(k)}, max_aux);
    if (!r.p) {
        PyErr_SetString(PyExc_OverflowError, "No modulus fits the auxiliary variable ID budget");
        return NULL;
    }
    PyObject* s = kmtotalizer_stats(r.s);
    if (!s)
        return NULL;
    return Py_BuildValue("(iN)", static_cast<int>(r.p), s);
}

static PyObject* py_kmtotalizer_encode(PyObject*, PyObject* args) {
    PyObject* lhs_obj;
    int k, top, p;
    if (!PyArg_ParseTuple(args, "Oiii", &lhs_obj, &k, &top, &p))
        return NULL;
    try {
        vector<int> lhs;
        if (!pyiter_to_vector(lhs_obj, lhs))
            return NULL;
        if (lhs.size() > INT_MAX) {
            PyErr_SetString(PyExc_OverflowError, "Too many inputs");
            return NULL;
        }
        if (!valid_kmtotalizer(static_cast<int>(lhs.size()), k, p))
            return NULL;
        for (int lit : lhs) {
            if (!lit || lit == INT_MIN || top < 0 || (lit < 0 ? -lit : lit) > top) {
                PyErr_SetString(PyExc_ValueError, "Invalid literal or variable ID floor");
                return NULL;
            }
        }
        auto s = hermax::kmtotalizer::Tree(lhs.size(), k).size(p);
        if (s.v > static_cast<uint64_t>(INT_MAX - top)) {
            PyErr_SetString(PyExc_OverflowError, "Cardinality auxiliary variable ID overflow");
            return NULL;
        }
        ClauseSet dest;
        kmto_encode_with_modulus(top, dest, lhs, k, p);
        PyIntCacheGuard cache_guard;
        PyObject* out = clauseset_to_pylist(dest, &cache_guard.cache);
        if (!out)
            return NULL;
        return Py_BuildValue("(Ni)", out, top);
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return NULL;
    }
}

// A leaf's second-rank witness is the conjunction of its two inputs.
struct PairedAm2Node {
    int first, second, second_input;
};

static PairedAm2Node paired_am2_node(ClauseSet& clauses, const vector<int>& inputs,
                                    size_t start, size_t pairs, int& top,
                                    bool root, int* root_children) {
    if (pairs == 1) {
        const int first = ++top;
        clauses.create_binary_clause(-inputs[start], first);
        clauses.create_binary_clause(-inputs[start + 1], first);
        return {first, inputs[start], inputs[start + 1]};
    }
    const size_t half = pairs / 2;
    const auto left = paired_am2_node(clauses, inputs, start, half, top, false, nullptr);
    const auto right = paired_am2_node(clauses, inputs, start + 2 * half, pairs - half, top, false, nullptr);
    const int second = ++top;
    for (auto child : {left, right}) {
        const int other = child.first == left.first ? right.first : left.first;
        if (child.second_input) {
            clauses.create_ternary_clause(-child.second, -child.second_input, second);
            clauses.create_ternary_clause(-child.second, -child.second_input, -other);
        } else {
            clauses.create_binary_clause(-child.second, second);
            clauses.create_binary_clause(-child.second, -other);
        }
    }
    clauses.create_ternary_clause(-left.first, -right.first, second);
    if (root) {
        root_children[0] = left.first;
        root_children[1] = right.first;
        return {0, second, 0};
    }
    const int first = ++top;
    clauses.create_binary_clause(-left.first, first);
    clauses.create_binary_clause(-right.first, first);
    return {first, second, 0};
}

static void encode_paired_am2(ClauseSet& clauses, const vector<int>& inputs, int& top) {
    const size_t singles = inputs.size() % 2 ? 1 : 2;
    const size_t pairs = (inputs.size() - singles) / 2;
    // A conservative limit also covers every allocation in the tree.
    if (top > INT_MAX - 2 * static_cast<int>(inputs.size()))
        throw std::overflow_error("AtMost2 auxiliary variable ID overflow");
    int children[2];
    const auto root = paired_am2_node(clauses, inputs, 0, pairs, top, true, children);
    for (size_t i = 2 * pairs; i < inputs.size(); ++i)
        clauses.create_binary_clause(-root.second, -inputs[i]);
    if (singles == 2)
        for (int child : children)
            clauses.create_ternary_clause(-child, -inputs[2 * pairs], -inputs[2 * pairs + 1]);
}

static PyObject* encode_atmost(PyObject* args, bool packed) {
    PyIntCacheGuard cache_guard;
    PyObject* lhs_obj;
    int rhs;
    int top;
    int enc;
    int main_thread;
    int paired_am2 = 0;

    if (!PyArg_ParseTuple(args, "Oiiii|p", &lhs_obj, &rhs, &top, &enc, &main_thread, &paired_am2))
        return NULL;

    vector<int> lhs;
    if (pyiter_to_vector(lhs_obj, lhs) == false)
        return NULL;

    PyOS_sighandler_t sig_save;
    if (main_thread) {
        sig_save = PyOS_setsig(SIGINT, sigint_handler);

        if (setjmp(env) != 0) {
            PyErr_SetString(CardError, "Caught keyboard interrupt");
            return NULL;
        }
    }

    // calling encoder
    ClauseSet dest;
    try {
        if (paired_am2 && rhs == 2 && lhs.size() >= 6 && lhs.size() <= 128)
            encode_paired_am2(dest, lhs, top);
        else
            _encode_atmost(dest, lhs, rhs, top, enc);
    } catch (const std::overflow_error& e) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        PyErr_SetString(PyExc_OverflowError, e.what());
        return NULL;
    } catch (const std::bad_alloc&) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return NULL;
    }

    if (main_thread)
        PyOS_setsig(SIGINT, sig_save);

    PyObject* dest_obj =
        packed ? clauseset_to_packed(dest) : clauseset_to_pylist(dest, &cache_guard.cache);
    if (dest_obj == NULL)
        return NULL;

    if (dest.size()) {
        PyObject* ret = PyTuple_New(2);
        if (ret == NULL) {
            Py_DECREF(dest_obj);
            return NULL;
        }

        PyObject* top_obj = pyint_from_cint(top);
        if (top_obj == NULL) {
            Py_DECREF(dest_obj);
            Py_DECREF(ret);
            return NULL;
        }

        PyTuple_SET_ITEM(ret, 0, dest_obj);
        PyTuple_SET_ITEM(ret, 1, top_obj);
        return ret;
    } else {
        Py_DECREF(dest_obj);
        Py_RETURN_NONE;
    }
}

//
//=============================================================================
static PyObject* encode_atleast(PyObject* args, bool packed) {
    PyIntCacheGuard cache_guard;
    PyObject* lhs_obj;
    int rhs;
    int top;
    int enc;
    int main_thread;

    if (!PyArg_ParseTuple(args, "Oiiii", &lhs_obj, &rhs, &top, &enc, &main_thread))
        return NULL;

    vector<int> lhs;
    if (pyiter_to_vector(lhs_obj, lhs) == false)
        return NULL;

    PyOS_sighandler_t sig_save;
    if (main_thread) {
        sig_save = PyOS_setsig(SIGINT, sigint_handler);

        if (setjmp(env) != 0) {
            PyErr_SetString(CardError, "Caught keyboard interrupt");
            return NULL;
        }
    }

    // calling encoder
    ClauseSet dest;
    try {
        _encode_atleast(dest, lhs, rhs, top, enc);
    } catch (const std::overflow_error& e) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        PyErr_SetString(PyExc_OverflowError, e.what());
        return NULL;
    } catch (const std::bad_alloc&) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        if (main_thread)
            PyOS_setsig(SIGINT, sig_save);
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return NULL;
    }

    if (main_thread)
        PyOS_setsig(SIGINT, sig_save);

    PyObject* dest_obj =
        packed ? clauseset_to_packed(dest) : clauseset_to_pylist(dest, &cache_guard.cache);
    if (dest_obj == NULL)
        return NULL;

    if (dest.size()) {
        PyObject* ret = PyTuple_New(2);
        if (ret == NULL) {
            Py_DECREF(dest_obj);
            return NULL;
        }

        PyObject* top_obj = pyint_from_cint(top);
        if (top_obj == NULL) {
            Py_DECREF(dest_obj);
            Py_DECREF(ret);
            return NULL;
        }

        PyTuple_SET_ITEM(ret, 0, dest_obj);
        PyTuple_SET_ITEM(ret, 1, top_obj);
        return ret;

    } else {
        Py_DECREF(dest_obj);
        Py_RETURN_NONE;
    }
}

//
//=============================================================================
static PyObject* py_encode_atmost(PyObject*, PyObject* args) { return encode_atmost(args, false); }
static PyObject* py_encode_atleast(PyObject*, PyObject* args) {
    return encode_atleast(args, false);
}
static PyObject* py_encode_atmost_packed(PyObject*, PyObject* args) {
    return encode_atmost(args, true);
}
static PyObject* py_encode_atleast_packed(PyObject*, PyObject* args) {
    return encode_atleast(args, true);
}

} // extern "C"
#include "itot.hh"
#include "itot_exact.hh"
extern "C" {
static PyObject* py_exact_pool(PyObject* s, PyObject* a) {
    return hermax::itot_exact::make_pool(s, a);
}
static PyObject* py_exact_root(PyObject* s, PyObject* a) {
    return hermax::itot_exact::make_root(s, a);
}
static PyObject* py_exact_join(PyObject* s, PyObject* a) {
    return hermax::itot_exact::join_roots(s, a);
}
static PyObject* py_exact_prepare(PyObject* s, PyObject* a) {
    return hermax::itot_exact::prepare(s, a);
}
static PyObject* py_exact_commit(PyObject* s, PyObject* a) {
    return hermax::itot_exact::commit(s, a);
}
static PyObject* py_itot_new(PyObject* s, PyObject* a) {
    return hermax::itot_native::make_list(s, a);
}
static PyObject* py_itot_new_packed(PyObject* s, PyObject* a) {
    return hermax::itot_native::make_packed(s, a);
}
static PyObject* py_itot_inc(PyObject* s, PyObject* a) {
    return hermax::itot_native::inc_list(s, a);
}
static PyObject* py_itot_inc_packed(PyObject* s, PyObject* a) {
    return hermax::itot_native::inc_packed(s, a);
}
static PyObject* py_itot_ext(PyObject* s, PyObject* a) {
    return hermax::itot_native::ext_list(s, a);
}
static PyObject* py_itot_ext_packed(PyObject* s, PyObject* a) {
    return hermax::itot_native::ext_packed(s, a);
}
static PyObject* py_itot_mrg(PyObject* s, PyObject* a) {
    return hermax::itot_native::mrg_list(s, a);
}
static PyObject* py_itot_mrg_packed(PyObject* s, PyObject* a) {
    return hermax::itot_native::mrg_packed(s, a);
}
static PyObject* py_itot_del(PyObject* s, PyObject* a) { return hermax::itot_native::del(s, a); }
static PyObject* py_itot_epoch(PyObject* s, PyObject* a) {
    return hermax::itot_native::epoch(s, a);
}
} // extern "C"

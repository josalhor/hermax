#define PY_SSIZE_T_CLEAN
#include <Python.h>

#include <cerrno>
#include <exception>
#include <optional>
#include <cmath>
#include <stdexcept>
#include <string>
#include <system_error>
#include <vector>

#include "coretrail/coretrail_solver.hpp"
#include "hermax_interrupt.h"

#if __has_include("clause_read_api.hpp")
#include "clause_read_api.hpp"
#define HERMAX_NATIVE_CLAUSE_READ 1
#endif

typedef struct {
    PyObject_HEAD
    coretrail::CoreTrailSolver* solver;
    bool solving;  // protected by the GIL
} PyCoreTrail;

static int py_to_literal(PyObject* value, int* out) {
    if (!PyLong_Check(value) || PyBool_Check(value)) {
        PyErr_SetString(PyExc_TypeError, "DIMACS literals must be integers.");
        return -1;
    }
    long literal = PyLong_AsLong(value);
    if (PyErr_Occurred()) return -1;
    if (literal < -INT32_MAX || literal > INT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "Literal exceeds CoreTrail's signed int32 range.");
        return -1;
    }
    if (!literal) {
        PyErr_SetString(PyExc_ValueError, "DIMACS literal zero is invalid.");
        return -1;
    }
    *out = static_cast<int>(literal);
    return 0;
}

static int py_to_weight(PyObject* value, coretrail::Weight* out) {
    if (PyBool_Check(value)) { PyErr_SetString(PyExc_TypeError, "Weights must be integers or floats, not bools."); return -1; }
    try {
        if (PyLong_Check(value)) {
            int overflow = 0;
            const long long v = PyLong_AsLongLongAndOverflow(value, &overflow);
            if (!overflow) {
                *out = coretrail::Weight(static_cast<std::int64_t>(v));
                return 0;
            }
            PyObject* str = PyObject_Str(value);
            const char* utf8 = str ? PyUnicode_AsUTF8(str) : nullptr;
            const std::string digits(utf8 ? utf8 : "");
            Py_XDECREF(str);
            if (!utf8) return -1;
            *out = coretrail::Weight::parse(digits);
            return 0;
        }
        if (PyFloat_Check(value)) {
            const double v = PyFloat_AS_DOUBLE(value);
            if (!std::isfinite(v)) {
                PyErr_SetString(PyExc_ValueError, "Weights must be finite.");
                return -1;
            }
            // The shortest decimal number that denotes this float: 0.1 is exactly 1/10.
            char* str = PyOS_double_to_string(v, 'r', 0, 0, nullptr);
            if (!str) return -1;
            const std::string number(str);
            PyMem_Free(str);
            *out = coretrail::Weight::parse(number);
            return 0;
        }
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return -1;
    }
    PyErr_SetString(PyExc_TypeError, "Weights must be integers or floats.");
    return -1;
}

static int py_to_int_vector(PyObject* seq, std::vector<int>* out) {
    PyObject* it = PyObject_GetIter(seq);
    if (!it) return -1;
    PyObject* value;
    while ((value = PyIter_Next(it)) != nullptr) {
        int literal;
        int status = py_to_literal(value, &literal);
        Py_DECREF(value);
        if (status < 0) { Py_DECREF(it); return -1; }
        out->push_back(literal);
    }
    Py_DECREF(it);
    return PyErr_Occurred() ? -1 : 0;
}

static int load_formula_from_wcnf(coretrail::CoreTrailSolver* solver, PyObject* formula) {
    PyObject* nv_obj = PyObject_GetAttrString(formula, "nv");
    if (nv_obj == nullptr) return -1;
    long nv = PyLong_AsLong(nv_obj);
    Py_DECREF(nv_obj);
    if (PyErr_Occurred()) return -1;
    if (nv < 0 || nv > INT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "Variable count exceeds CoreTrail's signed int32 range.");
        return -1;
    }
    solver->initialize_external_vars(static_cast<int>(nv));

    PyObject* hard = PyObject_GetAttrString(formula, "hard");
    PyObject* soft = PyObject_GetAttrString(formula, "soft");
    PyObject* wght = PyObject_GetAttrString(formula, "wght");
    PyObject* atms = PyObject_GetAttrString(formula, "atms");
    if (hard == nullptr || soft == nullptr || wght == nullptr) {
        Py_XDECREF(hard); Py_XDECREF(soft); Py_XDECREF(wght); Py_XDECREF(atms);
        return -1;
    }
    if (atms != nullptr) {
        Py_ssize_t asz = PySequence_Size(atms);
        if (asz < 0) {
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght); Py_DECREF(atms);
            return -1;
        }
        if (asz > 0) {
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght); Py_DECREF(atms);
            PyErr_SetString(PyExc_NotImplementedError, "CoreTrail does not support native cardinality constraints.");
            return -1;
        }
        Py_DECREF(atms);
    } else {
        PyErr_Clear();
    }

    Py_ssize_t hsz = PySequence_Size(hard);
    if (hsz < 0) {
        Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
        return -1;
    }
    for (Py_ssize_t i = 0; i < hsz; ++i) {
        PyObject* cl = PySequence_GetItem(hard, i);
        if (cl == nullptr) {
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            return -1;
        }
        std::vector<int> c;
        if (py_to_int_vector(cl, &c) < 0) {
            Py_DECREF(cl); Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            return -1;
        }
        Py_DECREF(cl);
        try {
            solver->add_hard_clause(c);
        } catch (const std::exception& e) {
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            PyErr_SetString(PyExc_ValueError, e.what());
            return -1;
        }
    }

    Py_ssize_t ssz = PySequence_Size(soft);
    if (ssz < 0) {
        Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
        return -1;
    }
    for (Py_ssize_t i = 0; i < ssz; ++i) {
        PyObject* cl = PySequence_GetItem(soft, i);
        PyObject* ww = PySequence_GetItem(wght, i);
        if (cl == nullptr || ww == nullptr) {
            Py_XDECREF(cl); Py_XDECREF(ww);
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            return -1;
        }
        coretrail::Weight w;
        int weight_status = py_to_weight(ww, &w);
        Py_DECREF(ww);
        if (weight_status < 0) {
            Py_DECREF(cl); Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            return -1;
        }
        std::vector<int> c;
        if (py_to_int_vector(cl, &c) < 0) {
            Py_DECREF(cl); Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            return -1;
        }
        Py_DECREF(cl);
        try {
            solver->add_clause(c, w);
        } catch (const std::exception& e) {
            Py_DECREF(hard); Py_DECREF(soft); Py_DECREF(wght);
            PyErr_SetString(PyExc_ValueError, e.what());
            return -1;
        }
    }

    Py_DECREF(hard);
    Py_DECREF(soft);
    Py_DECREF(wght);
    return 0;
}

static int PyCoreTrail_init(PyCoreTrail* self, PyObject* args, PyObject* kwargs) {
    PyObject* formula = nullptr;
    if (!PyArg_ParseTuple(args, "O", &formula)) return -1;
    coretrail::CoreTrailOptions opts;
    opts.minz = true;
    opts.trim = 0;
    opts.exhaust = false;
    opts.core_memory = false;
    opts.core_replay = 10;
    opts.solver = "g4";
    opts.adapt = true;
    opts.full_stratified = true;
    opts.nohard = true;

    if (kwargs != nullptr) {
        PyObject* v = nullptr;

        v = PyDict_GetItemString(kwargs, "minz");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.minz = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "trim");
        if (v) {
            long t = PyLong_AsLong(v);
            if (PyErr_Occurred()) return -1;
            opts.trim = static_cast<int>(t);
        }
        v = PyDict_GetItemString(kwargs, "exhaust");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.exhaust = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "core_memory");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.core_memory = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "core_replay");
        if (v) {
            long cr = PyLong_AsLong(v);
            if (PyErr_Occurred()) return -1;
            opts.core_replay = static_cast<int>(cr);
        }
        v = PyDict_GetItemString(kwargs, "solver");
        if (v) {
            const char* s = PyUnicode_AsUTF8(v);
            if (s == nullptr) return -1;
            opts.solver = s;
        }
        v = PyDict_GetItemString(kwargs, "adapt");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.adapt = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "full_stratified");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.full_stratified = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "exploit_overlap");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.exploit_overlap = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "blo");
        if (v) {
            const char* s = PyUnicode_AsUTF8(v);
            if (s == nullptr) return -1;
            opts.blo = s;
            if (!(opts.blo == "none" || opts.blo == "basic" || opts.blo == "div" ||
                  opts.blo == "cluster" || opts.blo == "full")) {
                PyErr_SetString(PyExc_AssertionError, "Unknown BLO strategy");
                return -1;
            }
        }
        v = PyDict_GetItemString(kwargs, "incr");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.incr = (b != 0);
        }
        v = PyDict_GetItemString(kwargs, "nohard");
        if (v) {
            int b = PyObject_IsTrue(v);
            if (b < 0) return -1;
            opts.nohard = (b != 0);
            if (!opts.nohard) {
                PyErr_SetString(PyExc_AssertionError, "Clause hardening not supported in Incremental MaxSAT");
                return -1;
            }
        }
        (void)PyDict_GetItemString(kwargs, "process");
        v = PyDict_GetItemString(kwargs, "verbose");
        if (v) {
            long vv = PyLong_AsLong(v);
            if (PyErr_Occurred()) return -1;
            opts.verbose = static_cast<int>(vv);
        }
    }
    try {
        self->solver = new coretrail::CoreTrailSolver(opts);
        if (self->solver == nullptr) {
            PyErr_NoMemory();
            return -1;
        }
        if (load_formula_from_wcnf(self->solver, formula) < 0) {
            delete self->solver;
            self->solver = nullptr;
            return -1;
        }
        return 0;
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return -1;
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return -1;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return -1;
    }
}

static void PyCoreTrail_dealloc(PyCoreTrail* self) {
    delete self->solver;
    self->solver = nullptr;
    Py_TYPE(self)->tp_free((PyObject*)self);
}

static inline coretrail::CoreTrailSolver* get_solver(PyCoreTrail* self) {
    if (self->solver == nullptr) {
        PyErr_SetString(PyExc_RuntimeError, "solver not initialized");
        return nullptr;
    }
    return self->solver;
}

// solve() runs without the GIL, so other threads can call methods meanwhile.
// Everything that touches the solver's data uses this check. Call it after
// converting the arguments, since that can run Python code and switch threads.
static inline coretrail::CoreTrailSolver* get_idle_solver(PyCoreTrail* self) {
    if (self->solving) {
        PyErr_SetString(PyExc_RuntimeError, "the solver cannot be used during solve");
        return nullptr;
    }
    return get_solver(self);
}

#ifdef HERMAX_NATIVE_CLAUSE_READ
static int add_packed_hard(void* context, const int32_t* values, size_t count) {
    try {
        std::vector<int> clause;
        if (count) clause.assign(values, values + count);
        static_cast<coretrail::CoreTrailSolver*>(context)->add_hard_clause(clause);
        return 0;
    } catch (const std::bad_alloc&) {
        PyErr_NoMemory();
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
    }
    return -1;
}

static PyObject* m_add_hard_packed(PyCoreTrail* self, PyObject* storage) {
    const auto* api = hermax::clauses::import_read_api();
    if (!api) return nullptr;
    auto* solver = get_idle_solver(self);
    if (!solver || api->visit(storage, solver, add_packed_hard) < 0) return nullptr;
    Py_RETURN_NONE;
}
#endif

static PyObject* m_add_clause(PyCoreTrail* self, PyObject* args, PyObject* kwargs) {
    PyObject* clause_obj = nullptr;
    PyObject* weight_obj = Py_None;
    if (!PyArg_ParseTuple(args, "O|O", &clause_obj, &weight_obj)) return nullptr;
    if (kwargs != nullptr) {
        PyObject* w = PyDict_GetItemString(kwargs, "weight");
        if (w != nullptr) weight_obj = w;
    }
    std::vector<int> clause;
    if (PyTuple_Check(clause_obj) && PyTuple_Size(clause_obj) >= 2 &&
        (PyList_Check(PyTuple_GetItem(clause_obj, 0)) || PyTuple_Check(PyTuple_GetItem(clause_obj, 0)))) {
        PyObject* lits_obj = PyTuple_GetItem(clause_obj, 0);  // borrowed
        if (lits_obj == nullptr) return nullptr;
        if (py_to_int_vector(lits_obj, &clause) < 0) return nullptr;
        PyErr_SetString(PyExc_NotImplementedError, "Native cardinality constraints are unsupported in CoreTrail.");
        return nullptr;
    }
    if (py_to_int_vector(clause_obj, &clause) < 0) return nullptr;
    std::optional<coretrail::Weight> w = std::nullopt;
    if (weight_obj != Py_None) {
        coretrail::Weight wi;
        if (py_to_weight(weight_obj, &wi) < 0) return nullptr;
        w = wi;
    }
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        s->add_clause(clause, w);
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return nullptr;
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyObject* m_set_soft(PyCoreTrail* self, PyObject* args, PyObject* kwargs) {
    PyObject* lit_object = nullptr;
    PyObject* weight_obj = nullptr;
    int lit;
    static const char* names[] = {"lit", "weight", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO", const_cast<char**>(names),
                                     &lit_object, &weight_obj)) return nullptr;
    if (py_to_literal(lit_object, &lit) < 0) return nullptr;
    coretrail::Weight weight;
    if (py_to_weight(weight_obj, &weight) < 0) return nullptr;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        s->set_soft(lit, weight);
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return nullptr;
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyObject* m_add_soft_unit(PyCoreTrail* self, PyObject* args, PyObject* kwargs) {
    PyObject* lit_object = nullptr;
    PyObject* weight_obj = nullptr;
    int lit;
    static const char* names[] = {"lit", "weight", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OO", const_cast<char**>(names),
                                     &lit_object, &weight_obj)) return nullptr;
    if (py_to_literal(lit_object, &lit) < 0) return nullptr;
    coretrail::Weight weight;
    if (py_to_weight(weight_obj, &weight) < 0) return nullptr;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        s->add_soft_unit(lit, weight);
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return nullptr;
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

// Run 'solve' without the GIL, and translate interrupts and exceptions.
template <class Solve> static PyObject* run_solve(PyCoreTrail* self, Solve solve) {
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        bool sat = false;
        std::exception_ptr solve_eptr;
        self->solving = true;
        {
            hermax::InterruptScope interrupt;
            s->set_interrupt_probe(hermax::InterruptScope::pending);
            Py_BEGIN_ALLOW_THREADS
            try {
                sat = solve(*s);
            } catch (...) {
                solve_eptr = std::current_exception();
            }
            Py_END_ALLOW_THREADS
            s->set_interrupt_probe(nullptr);
        }
        self->solving = false;
        if (PyErr_CheckSignals() < 0) return nullptr;
        if (solve_eptr) {
            std::rethrow_exception(solve_eptr);
        }
        if (sat) Py_RETURN_TRUE;
        Py_RETURN_FALSE;
    } catch (const std::runtime_error& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject* m_solve(PyCoreTrail* self, PyObject* args, PyObject* kwargs) {
    PyObject* assumptions_obj = Py_None;
    int raise_on_abnormal = 0;
    PyObject* time_limit_obj = Py_None;
    if (!PyArg_ParseTuple(args, "|OpO", &assumptions_obj, &raise_on_abnormal, &time_limit_obj)) return nullptr;
    if (kwargs != nullptr) {
        PyObject* a = PyDict_GetItemString(kwargs, "assumptions");
        PyObject* r = PyDict_GetItemString(kwargs, "raise_on_abnormal");
        PyObject* t = PyDict_GetItemString(kwargs, "time_limit");
        if (a) assumptions_obj = a;
        if (r) raise_on_abnormal = PyObject_IsTrue(r);
        if (t) time_limit_obj = t;
    }
    std::vector<int> assumptions;
    if (assumptions_obj != Py_None && py_to_int_vector(assumptions_obj, &assumptions) < 0) return nullptr;
    std::optional<double> time_limit;
    if (time_limit_obj != Py_None) {
        double value = PyFloat_AsDouble(time_limit_obj);
        if (PyErr_Occurred()) return nullptr;
        if (!std::isfinite(value) || value <= 0.0) {
            PyErr_SetString(PyExc_ValueError, "time_limit must be a finite positive number of seconds");
            return nullptr;
        }
        time_limit = value;
    }
    return run_solve(self, [&](coretrail::CoreTrailSolver& s) {
        return s.solve(assumptions, raise_on_abnormal != 0, time_limit);
    });
}

// Run a short operation on the idle solver, and translate exceptions.
template <class Operation> static PyObject* run_idle(PyCoreTrail* self, Operation operation) {
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        return operation(*s);
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject* m_begin_enumeration(PyCoreTrail* self, PyObject* args) {
    int exact_selectors;
    if (!PyArg_ParseTuple(args, "p", &exact_selectors)) return nullptr;
    return run_idle(self, [&](coretrail::CoreTrailSolver& s) {
        return PyLong_FromLong(s.begin_enumeration(exact_selectors != 0));
    });
}

static PyObject* m_solve_enumeration(PyCoreTrail* self, PyObject* args) {
    int guard;
    PyObject* assumptions_obj;
    if (!PyArg_ParseTuple(args, "iO", &guard, &assumptions_obj)) return nullptr;
    std::vector<int> assumptions;
    if (py_to_int_vector(assumptions_obj, &assumptions) < 0) return nullptr;
    return run_solve(self, [&](coretrail::CoreTrailSolver& s) {
        return s.solve_enumeration(guard, assumptions);
    });
}

static PyObject* m_block(PyCoreTrail* self, PyObject* args) {
    int kind, guard;
    if (!PyArg_ParseTuple(args, "ii", &kind, &guard)) return nullptr;
    return run_idle(self, [&](coretrail::CoreTrailSolver& s) {
        s.block(kind, guard);
        Py_RETURN_NONE;
    });
}

static PyObject* m_end_enumeration(PyCoreTrail* self, PyObject* args) {
    int guard;
    if (!PyArg_ParseTuple(args, "i", &guard)) return nullptr;
    return run_idle(self, [&](coretrail::CoreTrailSolver& s) {
        s.end_enumeration(guard);
        Py_RETURN_NONE;
    });
}

static PyObject* m_register_relaxation(PyCoreTrail* self, PyObject* args) {
    PyObject *relax_obj, *clause_obj;
    if (!PyArg_ParseTuple(args, "OO", &relax_obj, &clause_obj)) return nullptr;
    int relax;
    std::vector<int> clause;
    if (py_to_literal(relax_obj, &relax) < 0 || py_to_int_vector(clause_obj, &clause) < 0)
        return nullptr;
    return run_idle(self, [&](coretrail::CoreTrailSolver& s) {
        s.register_relaxation(relax, clause);
        Py_RETURN_NONE;
    });
}

static PyObject* m_get_status(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_solver(self);
    if (s == nullptr) return nullptr;
    return PyLong_FromLong(static_cast<long>(s->get_status()));
}

static PyObject* m_request_stop(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_solver(self);
    if (s == nullptr) return nullptr;
    s->request_stop();
    Py_RETURN_NONE;
}

static PyObject* m_clear_stop(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_solver(self);
    if (s == nullptr) return nullptr;
    s->clear_stop_request();
    Py_RETURN_NONE;
}

static PyObject* m_get_cost(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        const coretrail::Weight cost = s->get_cost();
        if (cost.is_int64()) return PyLong_FromLongLong(cost.as_int64());
        const std::string number = cost.to_string();
        if (cost.is_integer()) return PyLong_FromString(number.c_str(), nullptr, 10);
        const double value = PyOS_string_to_double(number.c_str(), nullptr, nullptr);
        if (value == -1.0 && PyErr_Occurred()) return nullptr;
        return PyFloat_FromDouble(value);
    } catch (const std::runtime_error& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject* m_val(PyCoreTrail* self, PyObject* args) {
    long lit = 0;
    if (!PyArg_ParseTuple(args, "l", &lit)) return nullptr;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        return PyLong_FromLong(s->val(static_cast<int>(lit)));
    } catch (const std::runtime_error& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject* m_get_model(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    try {
        std::vector<int> m = s->get_model();
        const auto size = static_cast<Py_ssize_t>(m.size());
        PyObject* out = PyList_New(size);
        if (out == nullptr) return nullptr;
        for (Py_ssize_t i = 0; i < size; ++i) {
            PyObject* value = PyLong_FromLong(m[i]);
            if (value == nullptr) {
                Py_DECREF(out);
                return nullptr;
            }
            PyList_SET_ITEM(out, i, value);
        }
        return out;
    } catch (const std::runtime_error& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject* m_signature(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_solver(self);
    if (s == nullptr) return nullptr;
    return PyUnicode_FromString(s->signature().c_str());
}

static PyObject* m_close(PyCoreTrail* self, PyObject* args) {
    (void)args;
    coretrail::CoreTrailSolver* s = get_idle_solver(self);
    if (s == nullptr) return nullptr;
    s->close();
    Py_RETURN_NONE;
}

static PyObject* m_flush(PyCoreTrail* self, PyObject*) {
    auto* solver = get_idle_solver(self);
    if (!solver) return nullptr;
    try {
        solver->flush();
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

// Convert a str, bytes or os.PathLike argument to the native path type.
static bool py_to_path(PyObject* value, coretrail::StatePath* out) {
    PyObject* converted = nullptr;
#ifdef _WIN32
    if (!PyUnicode_FSDecoder(value, &converted)) return false;
    Py_ssize_t size = 0;
    wchar_t* text = PyUnicode_AsWideCharString(converted, &size);
    Py_DECREF(converted);
    if (text == nullptr) return false;
    out->assign(text, static_cast<std::size_t>(size));
    PyMem_Free(text);
#else
    if (!PyUnicode_FSConverter(value, &converted)) return false;
    out->assign(PyBytes_AS_STRING(converted),
                static_cast<std::size_t>(PyBytes_GET_SIZE(converted)));
    Py_DECREF(converted);
#endif
    return true;
}

static void set_os_error(const std::system_error& e, PyObject* path) {
#ifdef _WIN32
    if (e.code().category() == std::system_category()) {
        PyErr_SetExcFromWindowsErrWithFilenameObject(PyExc_OSError, e.code().value(), path);
        return;
    }
#endif
    errno = e.code().value();
    PyErr_SetFromErrnoWithFilenameObject(PyExc_OSError, path);
}

static PyObject* m_save(PyCoreTrail* self, PyObject* path_object) {
    coretrail::StatePath path;
    if (!py_to_path(path_object, &path)) return nullptr;
    auto* solver = get_idle_solver(self);
    if (!solver) return nullptr;
    try {
        solver->save(path);
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::system_error& e) {
        set_os_error(e, path_object);
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyObject* m_load(PyObject* cls, PyObject* path_object) {
    coretrail::StatePath path;
    if (!py_to_path(path_object, &path)) return nullptr;
    try {
        auto solver = coretrail::CoreTrailSolver::load(path);
        PyTypeObject* type = reinterpret_cast<PyTypeObject*>(cls);
        PyObject* result = type->tp_alloc(type, 0);
        if (result) reinterpret_cast<PyCoreTrail*>(result)->solver = solver.release();
        return result;
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::system_error& e) {
        set_os_error(e, path_object);
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
    }
    return nullptr;
}

static PyObject* m_num_vars(PyCoreTrail* self, PyObject*) {
    auto* solver = get_solver(self);
    return solver ? PyLong_FromLong(solver->num_vars()) : nullptr;
}

static PyObject* m_new_var(PyCoreTrail* self, PyObject*) {
    auto* solver = get_idle_solver(self);
    if (!solver) return nullptr;
    try {
        return PyLong_FromLong(solver->new_var());
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
    }
    return nullptr;
}

static PyObject* m_reserve_vars(PyCoreTrail* self, PyObject* arg) {
    const long count = PyLong_AsLong(arg);
    if (PyErr_Occurred()) return nullptr;
    if (count < 0 || count > INT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "Variable count exceeds CoreTrail's signed int32 range.");
        return nullptr;
    }
    auto* solver = get_idle_solver(self);
    if (!solver) return nullptr;
    try {
        solver->reserve_vars(static_cast<int>(count));
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
    Py_RETURN_NONE;
}

static PyMethodDef CoreTrail_methods[] = {
    {"save", (PyCFunction)m_save, METH_O, "Save the complete solver state to a file."},
    {"load", (PyCFunction)m_load, METH_O | METH_CLASS, "Create a solver from a saved state file."},
    {"num_vars", (PyCFunction)m_num_vars, METH_NOARGS, "Number of external variables."},
    {"new_var", (PyCFunction)m_new_var, METH_NOARGS, "Allocate an external variable."},
    {"reserve_vars", (PyCFunction)m_reserve_vars, METH_O, "Raise the number of external variables."},
    {"flush", (PyCFunction)m_flush, METH_NOARGS, "Submit buffered hard clauses without search."},
#ifdef HERMAX_NATIVE_CLAUSE_READ
    {"_add_hard_packed", (PyCFunction)m_add_hard_packed, METH_O, nullptr},
#endif
    {"add_clause", (PyCFunction)(void(*)(void))m_add_clause, METH_VARARGS | METH_KEYWORDS, "Add hard/soft clause."},
    {"set_soft", (PyCFunction)(void(*)(void))m_set_soft, METH_VARARGS | METH_KEYWORDS, "Set soft literal."},
    {"add_soft_unit", (PyCFunction)(void(*)(void))m_add_soft_unit, METH_VARARGS | METH_KEYWORDS, "Add soft unit."},
    {"solve", (PyCFunction)(void(*)(void))m_solve, METH_VARARGS | METH_KEYWORDS, "Solve incremental query."},
    {"begin_enumeration", (PyCFunction)m_begin_enumeration, METH_VARARGS, "Start an enumeration and return its guard."},
    {"solve_enumeration", (PyCFunction)m_solve_enumeration, METH_VARARGS, "Find the best solution not blocked yet."},
    {"block", (PyCFunction)m_block, METH_VARARGS, "Block the last solution: model (0), MSS (1), or MCS (-1)."},
    {"end_enumeration", (PyCFunction)m_end_enumeration, METH_VARARGS, "Drop the blocking clauses of an enumeration."},
    {"register_relaxation", (PyCFunction)m_register_relaxation, METH_VARARGS, "State which soft clause a variable relaxes."},
    {"request_stop", (PyCFunction)m_request_stop, METH_VARARGS, "Request solver stop/interruption."},
    {"clear_stop", (PyCFunction)m_clear_stop, METH_VARARGS, "Clear solver stop/interruption request."},
    {"get_status", (PyCFunction)m_get_status, METH_VARARGS, "Get status."},
    {"get_cost", (PyCFunction)m_get_cost, METH_VARARGS, "Get objective value."},
    {"val", (PyCFunction)m_val, METH_VARARGS, "Get literal value."},
    {"get_model", (PyCFunction)m_get_model, METH_VARARGS, "Get model."},
    {"signature", (PyCFunction)m_signature, METH_VARARGS, "Get signature."},
    {"close", (PyCFunction)m_close, METH_VARARGS, "Close solver."},
    {NULL, NULL, 0, NULL}
};

static PyTypeObject CoreTrailType = {
    PyVarObject_HEAD_INIT(NULL, 0)
};

static struct PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT,
    "coretrail_native",
    "CoreTrail native incremental MaxSAT module.",
    -1,
    NULL
};

PyMODINIT_FUNC PyInit_coretrail_native(void) {
    CoreTrailType.tp_name = "coretrail_native.CoreTrail";
    CoreTrailType.tp_basicsize = sizeof(PyCoreTrail);
    CoreTrailType.tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE;
    CoreTrailType.tp_doc = "CoreTrail native incremental MaxSAT solver";
    CoreTrailType.tp_methods = CoreTrail_methods;
    CoreTrailType.tp_init = (initproc)PyCoreTrail_init;
    CoreTrailType.tp_dealloc = (destructor)PyCoreTrail_dealloc;
    CoreTrailType.tp_new = PyType_GenericNew;
    if (PyType_Ready(&CoreTrailType) < 0) return NULL;

    PyObject* m = PyModule_Create(&module_def);
    if (m == NULL) return NULL;
    Py_INCREF(&CoreTrailType);
    if (PyModule_AddObject(m, "CoreTrail", (PyObject*)&CoreTrailType) < 0) {
        Py_DECREF(&CoreTrailType);
        Py_DECREF(m);
        return NULL;
    }
    return m;
}

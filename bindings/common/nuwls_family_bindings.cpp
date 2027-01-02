#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include "hermax_exit_hook.h"
#include "hermax_formula.h"
#include "nuwls_family_native.h"
#include <cstdint>
#include <new>
#include <stdexcept>
#include <vector>
typedef struct {
    PyObject_HEAD nuwls_family::Solver* solver;
} PySolver;
static PyTypeObject SolverType = {PyVarObject_HEAD_INIT(nullptr, 0)};
static void translate() {
    try {
        throw;
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
    } catch (const std::bad_alloc&) {
        PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
    } catch (...) {
        PyErr_SetString(PyExc_RuntimeError, "Unknown C++ exception");
    }
}
static PyObject* create(PyTypeObject* t) {
    auto* s = reinterpret_cast<PySolver*>(t->tp_alloc(t, 0));
    if (!s)
        return nullptr;
    s->solver = nullptr;
    try {
        s->solver = new nuwls_family::Solver();
    } catch (...) {
        Py_DECREF(reinterpret_cast<PyObject*>(s));
        translate();
        return nullptr;
    }
    return reinterpret_cast<PyObject*>(s);
}
static PyObject* construct(PyTypeObject* t, PyObject* args, PyObject* kwargs) {
    static const char* names[] = {nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "", const_cast<char**>(names)))
        return nullptr;
    return create(t);
}
static void destroy(PySolver* s) {
    delete s->solver;
    s->solver = nullptr;
    Py_TYPE(s)->tp_free(reinterpret_cast<PyObject*>(s));
}
static int ints(PyObject* o, std::vector<int>& v, const char* m) {
    PyObject* q = PySequence_Fast(o, m);
    if (!q)
        return -1;
    Py_ssize_t n = PySequence_Fast_GET_SIZE(q);
    try {
        v.reserve(n);
        for (Py_ssize_t i = 0; i < n; ++i) {
            long x = PyLong_AsLong(PySequence_Fast_GET_ITEM(q, i));
            if (x == -1 && PyErr_Occurred()) {
                Py_DECREF(q);
                return -1;
            }
            if (x <= INT32_MIN || x > INT32_MAX) {
                Py_DECREF(q);
                PyErr_SetString(PyExc_OverflowError, "literal does not fit in C int");
                return -1;
            }
            v.push_back(static_cast<int>(x));
        }
    } catch (...) {
        Py_DECREF(q);
        translate();
        return -1;
    }
    Py_DECREF(q);
    return 0;
}
static PyObject* newvar(PySolver* s, PyObject*) {
    try {
        return PyLong_FromLong(s->solver->new_var());
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyObject* addclause(PySolver* s, PyObject* a, PyObject* k) {
    static const char* names[] = {"clause", "weight", nullptr};
    PyObject *c, *w = Py_None;
    if (!PyArg_ParseTupleAndKeywords(a, k, "O|O:addClause", const_cast<char**>(names), &c, &w))
        return nullptr;
    std::vector<int> l;
    if (ints(c, l, "clause must be an iterable of integers") < 0)
        return nullptr;
    bool has = w != Py_None;
    long long weight = 0;
    if (has) {
        weight = PyLong_AsLongLong(w);
        if (weight == -1 && PyErr_Occurred())
            return nullptr;
    }
    try {
        s->solver->add_clause(l, has, weight);
        Py_RETURN_NONE;
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyObject* solve(PySolver* s, PyObject* args) {
    try {
        return hermax::solve_with_exit_hook(args, [s] { return s->solver->solve(); });
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyObject* value(PySolver* s, PyObject* o) {
    long v = PyLong_AsLong(o);
    if (v == -1 && PyErr_Occurred())
        return nullptr;
    if (v <= INT32_MIN || v > INT32_MAX) {
        PyErr_SetString(PyExc_OverflowError, "variable does not fit in C int");
        return nullptr;
    }
    try {
        return PyBool_FromLong(s->solver->value((int)v));
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyObject* load(PySolver* s, PyObject* args) {
    try {
        return hermax::load_formula(
            args, [s] { s->solver->new_var(); },
            [s](const std::vector<int>& clause, bool soft, long long weight) {
                s->solver->add_clause(clause, soft, weight);
            });
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyObject* model(PySolver* s, PyObject* args) {
    try {
        return hermax::read_model(args, [s](int var) { return s->solver->value(var); });
    } catch (...) {
        translate();
        return nullptr;
    }
}
static PyMethodDef methods[] = {
    {"load", (PyCFunction)load, METH_VARARGS, nullptr},
    {"getModel", (PyCFunction)model, METH_VARARGS, nullptr},
    {"newVar", (PyCFunction)newvar, METH_NOARGS, nullptr},
    {"addClause", (PyCFunction)(void (*)(void))addclause, METH_VARARGS | METH_KEYWORDS, nullptr},
    {"solve", (PyCFunction)solve, METH_VARARGS, nullptr},
    {"getValue", (PyCFunction)value, METH_O, nullptr},
    {nullptr, nullptr, 0, nullptr}};
// The build defines HERMAX_MODULE and HERMAX_CLASS, the names seen by Python.
#define STRING_(x) #x
#define STRING(x) STRING_(x)
#define INIT_(x) PyInit_##x
#define INIT(x) INIT_(x)
static PyModuleDef module = {PyModuleDef_HEAD_INIT, STRING(HERMAX_MODULE), "MaxSAT solver binding",
                             -1, nullptr};
PyMODINIT_FUNC INIT(HERMAX_MODULE)() {
    SolverType.tp_name = STRING(HERMAX_MODULE) "." STRING(HERMAX_CLASS);
    SolverType.tp_basicsize = sizeof(PySolver);
    SolverType.tp_flags = Py_TPFLAGS_DEFAULT | Py_TPFLAGS_BASETYPE;
    SolverType.tp_new = construct;
    SolverType.tp_dealloc = (destructor)destroy;
    SolverType.tp_methods = methods;
    if (PyType_Ready(&SolverType) < 0)
        return nullptr;
    PyObject* m = PyModule_Create(&module);
    if (!m)
        return nullptr;
    Py_INCREF(&SolverType);
    if (PyModule_AddObject(m, STRING(HERMAX_CLASS), (PyObject*)&SolverType) < 0) {
        Py_DECREF(&SolverType);
        Py_DECREF(m);
        return nullptr;
    }
    return m;
}

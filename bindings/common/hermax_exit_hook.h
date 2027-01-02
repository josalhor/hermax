#pragma once

// For solvers that end their search with exit(). solve(hook) calls the Python
// callable `hook` at that point, while the last model can still be read.

#include <Python.h>

#include <cstdlib>
#include <exception>

namespace hermax {
namespace {

PyObject* exit_hook = nullptr;

void run_exit_hook() {
    if (!exit_hook)
        return;
    PyGILState_STATE gil = PyGILState_Ensure();
    PyObject* hook = exit_hook;
    exit_hook = nullptr;
    PyObject* result = PyObject_CallNoArgs(hook);
    if (!result)
        PyErr_WriteUnraisable(hook);
    Py_XDECREF(result);
    Py_DECREF(hook);
    PyGILState_Release(gil);
}

// Implements solve([hook]). Runs `search` without the GIL and returns its
// result as a bool, or rethrows its C++ exception.
template <typename Search> PyObject* solve_with_exit_hook(PyObject* args, Search search) {
    PyObject* hook = nullptr;
    if (!PyArg_ParseTuple(args, "|O:solve", &hook))
        return nullptr;
    static const bool registered = std::atexit(run_exit_hook) == 0;
    (void)registered;
    Py_XINCREF(hook);
    Py_XDECREF(exit_hook);
    exit_hook = hook;
    bool found = false;
    std::exception_ptr error;
    PyThreadState* state = PyEval_SaveThread();
    try {
        found = search();
    } catch (...) {
        error = std::current_exception();
    }
    PyEval_RestoreThread(state);
    Py_CLEAR(exit_hook);
    if (error)
        std::rethrow_exception(error);
    return PyBool_FromLong(found);
}

} // namespace
} // namespace hermax

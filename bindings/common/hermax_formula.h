#pragma once

// Moves whole formulas into a solver and whole models out of it, each in one
// Python call. The callbacks may throw C++ exceptions, which the caller handles.

#include <Python.h>

#include <climits>
#include <exception>
#include <vector>

#include "../../hermax/internal/native/clause_read_api.hpp"

namespace hermax {
namespace {

// Implements load(count, clauses, softs): adds `count` variables, the hard
// clauses of a hermax.internal._clauses.Storage, and the {literal: weight} softs.
// Calls new_var() and add(const std::vector<int>& clause, bool soft, long long weight).
template <typename NewVar, typename Add>
PyObject* load_formula(PyObject* args, NewVar new_var, Add add) {
    int count;
    PyObject *storage, *softs, *literal, *value;
    if (!PyArg_ParseTuple(args, "iOO!:load", &count, &storage, &PyDict_Type, &softs))
        return nullptr;
    const auto* api = clauses::import_read_api();
    if (!api)
        return nullptr;
    for (; count > 0; --count)
        new_var();

    struct Context {
        Add& add;
        std::vector<int> clause;
        std::exception_ptr error;
    } context{add, {}, {}};
    int status = api->visit(storage, &context, [](void* state, const int32_t* row, size_t size) {
        auto& context = *static_cast<Context*>(state);
        try {
            context.clause.assign(row, row + size);
            context.add(context.clause, false, 0);
            return 0;
        } catch (...) {
            context.error = std::current_exception();
            return -1;
        }
    });
    if (context.error)
        std::rethrow_exception(context.error);
    if (status < 0)
        return nullptr;

    for (Py_ssize_t position = 0; PyDict_Next(softs, &position, &literal, &value);) {
        long lit = PyLong_AsLong(literal);
        long long weight = PyErr_Occurred() ? -1 : PyLong_AsLongLong(value);
        if (PyErr_Occurred())
            return nullptr;
        if (lit == 0 || lit < -INT_MAX || lit > INT_MAX) {
            PyErr_SetString(PyExc_OverflowError, "soft literal out of range");
            return nullptr;
        }
        if (weight <= 0) {
            PyErr_SetString(PyExc_ValueError, "soft weight must be positive");
            return nullptr;
        }
        add({static_cast<int>(lit)}, true, weight);
    }
    Py_RETURN_NONE;
}

// Implements getModel(count): the literals of variables 1 to `count`, in order.
template <typename IsTrue> PyObject* read_model(PyObject* args, IsTrue is_true) {
    int count;
    if (!PyArg_ParseTuple(args, "i:getModel", &count))
        return nullptr;
    PyObject* model = PyList_New(count > 0 ? count : 0);
    if (!model)
        return nullptr;
    try {
        for (int var = 1; var <= count; ++var) {
            PyObject* literal = PyLong_FromLong(is_true(var) ? var : -var);
            if (!literal) {
                Py_DECREF(model);
                return nullptr;
            }
            PyList_SET_ITEM(model, var - 1, literal);
        }
    } catch (...) {
        Py_DECREF(model);
        throw;
    }
    return model;
}

} // namespace
} // namespace hermax

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include "native/clause_api.hpp"

#include <stdexcept>
#include <string_view>
#include <numeric>
#include <limits>
#include <algorithm>
#include <memory>
#include <cstdint>
#include <unordered_set>

#include "structuredpb/encoder.hpp"
#include "structuredpb/partition.hpp"
#include "structuredpb/rggt_equality.hpp"
#include "amo.hpp"
#include "unit_equality_plan.hpp"

namespace {

bool divide_common_factor(structuredpb::GroupedLeqConstraint& constraint, bool equality) {
    structuredpb::Weight divisor = 0;
    for (const auto& term : constraint.terms) {
        divisor = std::gcd(divisor, term.weight);
        if (divisor == 1) {
            return true;
        }
    }
    if (divisor <= 1) {
        return true;
    }
    if (equality && constraint.bound % divisor != 0) {
        return false;
    }
    for (auto& term : constraint.terms) {
        term.weight /= divisor;
    }
    // All weights and the upper bound are unsigned. The equivalent bound
    // rounds down; AMO groups and literal IDs do not change.
    constraint.bound /= divisor;
    return true;
}

PyObject* py_encode_grouped(PyObject* args, PyObject* kwargs, bool equality, bool packed = false) {
    PyObject* wlits_obj = nullptr;
    PyObject* groups_obj = nullptr;
    PyObject* bound_obj = nullptr;
    int top_id = 0;
    PyObject* encoder_obj = nullptr;
    int emit_amo = 1;
    PyObject* conditions_obj = Py_None;
    int track_enforcement = 0;

    static const char* kwlist[] = {"wlits",   "groups",   "bound", "top_id",
                                   "encoder", "emit_amo", "conditionals", "track_enforcement", nullptr};
    if (!PyArg_ParseTupleAndKeywords(args, kwargs, "OOOiOp|Op", const_cast<char**>(kwlist), &wlits_obj,
                                     &groups_obj, &bound_obj, &top_id, &encoder_obj, &emit_amo, &conditions_obj, &track_enforcement)) {
        return nullptr;
    }

    // Unlike the K parser format, this conversion rejects negative values
    // instead of silently wrapping them to an unsigned upper bound.
    const auto bound = PyLong_AsUnsignedLongLong(bound_obj);
    if (PyErr_Occurred()) {
        return nullptr;
    }
    if (top_id < 0 || top_id == std::numeric_limits<int>::max()) {
        PyErr_SetString(PyExc_ValueError, "top_id is outside the supported variable ID range");
        return nullptr;
    }

    if (!PyList_Check(wlits_obj)) {
        PyErr_SetString(PyExc_TypeError, "wlits must be a list of (lit, weight) pairs");
        return nullptr;
    }
    if (!PyList_Check(groups_obj)) {
        PyErr_SetString(PyExc_TypeError, "groups must be a list of literal lists");
        return nullptr;
    }

    const char* encoder_cstr = PyUnicode_AsUTF8(encoder_obj);
    if (encoder_cstr == nullptr) {
        return nullptr;
    }

    try {
        structuredpb::GroupedLeqConstraint constraint;
        constraint.bound = static_cast<structuredpb::Weight>(bound);
        constraint.emit_amo = emit_amo != 0;
        constraint.terms.reserve(static_cast<std::size_t>(PyList_GET_SIZE(wlits_obj)));
        constraint.groups.reserve(static_cast<std::size_t>(PyList_GET_SIZE(groups_obj)));

        bool has_zero_weight = false;
        for (Py_ssize_t i = 0; i < PyList_GET_SIZE(wlits_obj); ++i) {
            PyObject* item = PyList_GET_ITEM(wlits_obj, i);
            if (!PyTuple_Check(item) || PyTuple_GET_SIZE(item) != 2) {
                PyErr_SetString(PyExc_TypeError,
                                "each weighted literal must be a tuple (lit, weight)");
                return nullptr;
            }
            long lit = PyLong_AsLong(PyTuple_GET_ITEM(item, 0));
            if (PyErr_Occurred()) {
                return nullptr;
            }
            if (lit <= -std::numeric_limits<int>::max() || lit >= std::numeric_limits<int>::max()) {
                PyErr_SetString(PyExc_ValueError, "literal ID is outside the supported range");
                return nullptr;
            }
            top_id = std::max(top_id, static_cast<int>(lit < 0 ? -lit : lit));
            unsigned long long weight = PyLong_AsUnsignedLongLong(PyTuple_GET_ITEM(item, 1));
            if (PyErr_Occurred()) {
                return nullptr;
            }
            has_zero_weight |= weight == 0;
            constraint.terms.push_back(structuredpb::WeightedLiteral{
                static_cast<int>(lit), static_cast<structuredpb::Weight>(weight)});
        }

        for (Py_ssize_t i = 0; i < PyList_GET_SIZE(groups_obj); ++i) {
            PyObject* group_obj = PyList_GET_ITEM(groups_obj, i);
            if (!PyList_Check(group_obj)) {
                PyErr_SetString(PyExc_TypeError, "each group must be a list of literals");
                return nullptr;
            }
            std::vector<int> group;
            group.reserve(static_cast<std::size_t>(PyList_GET_SIZE(group_obj)));
            for (Py_ssize_t j = 0; j < PyList_GET_SIZE(group_obj); ++j) {
                long lit = PyLong_AsLong(PyList_GET_ITEM(group_obj, j));
                if (PyErr_Occurred()) {
                    return nullptr;
                }
                if (lit <= -std::numeric_limits<int>::max() ||
                    lit >= std::numeric_limits<int>::max()) {
                    PyErr_SetString(PyExc_ValueError, "literal ID is outside the supported range");
                    return nullptr;
                }
                group.push_back(static_cast<int>(lit));
            }
            constraint.groups.push_back(std::move(group));
        }

        std::vector<int> conditions;
        if (conditions_obj != Py_None) {
            if (!PyList_Check(conditions_obj))
                throw std::invalid_argument("conditionals must be a literal list");
            for (Py_ssize_t i=0; i<PyList_GET_SIZE(conditions_obj); ++i) {
                PyObject* value=PyList_GET_ITEM(conditions_obj,i);
                if (PyBool_Check(value) || !PyLong_Check(value))
                    throw std::invalid_argument("conditionals must be integer literals");
                const long lit=PyLong_AsLong(value);
                if (PyErr_Occurred())
                    return nullptr;
                if (!lit || lit<=-std::numeric_limits<int>::max() ||
                    lit>=std::numeric_limits<int>::max())
                    throw std::invalid_argument("invalid conditional literal ID");
                conditions.push_back(static_cast<int>(lit));
                top_id=std::max(top_id,static_cast<int>(std::abs(lit)));
            }
        }
        if ((!conditions.empty() || track_enforcement) &&
            (equality || constraint.emit_amo))
            throw std::invalid_argument("conditional encoding requires inequality and caller-owned AMOs");

        structuredpb::EncodeOptions options;
        options.top_id = top_id;
        options.conditions = std::move(conditions);
        options.track_enforcement = track_enforcement;
        const auto* api = packed ? hermax::clauses::import_api() : nullptr;
        if (packed && !api)
            return nullptr;
        if (packed)
            options.clause_memory = {PyMem_Malloc, PyMem_Free};
        if (equality) {
            if (std::string_view(encoder_cstr) != "rggt") {
                throw std::invalid_argument(
                    "structuredpb: native equality is supported only by rggt");
            }
        }
        // Validate the original partition before dropping any zero-weight
        // terms. The C++ encoders retain their strictly positive contract.
        if (has_zero_weight || equality)
            constraint.validate(!has_zero_weight);
        structuredpb::EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
        if (!divide_common_factor(constraint, equality)) {
            result.cnf.num_vars = options.top_id;
            result.cnf.add_enforcement({});
        } else {
            std::vector<std::vector<int>> original_amos;
            if (has_zero_weight) {
                std::unordered_set<int> zero_lits;
                for (const auto& term : constraint.terms)
                    if (!term.weight)
                        zero_lits.insert(term.lit);
                constraint.terms.erase(
                    std::remove_if(constraint.terms.begin(), constraint.terms.end(),
                                   [](const auto& term) { return !term.weight; }),
                    constraint.terms.end());
                if (constraint.emit_amo) {
                    // Preserve AMO facts involving zero-weight literals.
                    original_amos = constraint.groups;
                    constraint.emit_amo = false;
                }
                for (auto& group : constraint.groups)
                    group.erase(std::remove_if(group.begin(), group.end(),
                                               [&](int lit) { return zero_lits.count(lit); }),
                                group.end());
                constraint.groups.erase(
                    std::remove_if(constraint.groups.begin(), constraint.groups.end(),
                                   [](const auto& group) { return group.empty(); }),
                    constraint.groups.end());
            }
            if (equality) {
                result = structuredpb::encode_rggt_equality(constraint, options);
            } else {
                auto encoder = structuredpb::make_encoder(std::string_view(encoder_cstr));
                if (has_zero_weight && constraint.terms.empty())
                    result.cnf.num_vars = options.top_id;
                else
                    result = encoder->encode(constraint, options);
            }
            if (!original_amos.empty()) {
                structuredpb::VariableManager vm(result.cnf.num_vars);
                for (const auto& group : original_amos)
                    structuredpb::add_amo_group(group, result.cnf, vm);
                result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
            }
        }

        PyObject* py_clauses = nullptr;
        if (packed) {
            py_clauses = api->adopt(&result.cnf.clauses);
            if (!py_clauses)
                return nullptr;
        } else {
            py_clauses = PyList_New(static_cast<Py_ssize_t>(result.cnf.clauses.size()));
            if (py_clauses == nullptr) {
                return nullptr;
            }
            for (Py_ssize_t i = 0; i < static_cast<Py_ssize_t>(result.cnf.clauses.size()); ++i) {
                const auto& clause = result.cnf.clauses[static_cast<std::size_t>(i)];
                PyObject* py_clause = PyList_New(static_cast<Py_ssize_t>(clause.size()));
                if (py_clause == nullptr) {
                    Py_DECREF(py_clauses);
                    return nullptr;
                }
                for (Py_ssize_t j = 0; j < static_cast<Py_ssize_t>(clause.size()); ++j) {
                    PyObject* lit_obj =
                        PyLong_FromLong(static_cast<long>(clause[static_cast<std::size_t>(j)]));
                    if (lit_obj == nullptr) {
                        Py_DECREF(py_clause);
                        Py_DECREF(py_clauses);
                        return nullptr;
                    }
                    PyList_SET_ITEM(py_clause, j, lit_obj);
                }
                PyList_SET_ITEM(py_clauses, i, py_clause);
            }
        }

        PyObject* py_aux = PyLong_FromLong(static_cast<long>(result.cnf.num_vars));
        if (py_aux == nullptr) {
            Py_DECREF(py_clauses);
            return nullptr;
        }
        PyObject* out = PyTuple_New(track_enforcement ? 3 : 2);
        if (out == nullptr) {
            Py_DECREF(py_clauses);
            Py_DECREF(py_aux);
            return nullptr;
        }
        PyTuple_SET_ITEM(out, 0, py_clauses);
        PyTuple_SET_ITEM(out, 1, py_aux);
        if (track_enforcement) {
            const auto& indices = result.cnf.enforcement_rows;
            PyObject* rows = PyTuple_New(static_cast<Py_ssize_t>(indices.size()));
            if (!rows) { Py_DECREF(out); return nullptr; }
            for (std::size_t i = 0; i < indices.size(); ++i) {
                PyObject* index = PyLong_FromSize_t(indices[i]);
                if (!index) { Py_DECREF(rows); Py_DECREF(out); return nullptr; }
                PyTuple_SET_ITEM(rows, i, index);
            }
            PyTuple_SET_ITEM(out, 2, rows);
        }
        return out;
    } catch (const std::exception& exc) {
        if (!PyErr_Occurred())
            PyErr_SetString(PyExc_RuntimeError, exc.what());
        return nullptr;
    } catch (...) {
        PyErr_SetString(PyExc_RuntimeError, "unknown error in structuredpb encoder");
        return nullptr;
    }
}

PyObject* py_encode_leq(PyObject*, PyObject* args, PyObject* kwargs) {
    return py_encode_grouped(args, kwargs, false);
}

PyObject* py_encode_leq_packed(PyObject*, PyObject* args, PyObject* kwargs) {
    return py_encode_grouped(args, kwargs, false, true);
}
PyObject* py_encode_eq_packed(PyObject*, PyObject* args, PyObject* kwargs) {
    return py_encode_grouped(args, kwargs, true, true);
}

PyObject* py_encode_eq(PyObject*, PyObject* args, PyObject* kwargs) {
    return py_encode_grouped(args, kwargs, true);
}

PyObject* py_available_encoders(PyObject*, PyObject*) {
    try {
        const auto names = structuredpb::available_encoders();
        PyObject* out = PyList_New(static_cast<Py_ssize_t>(names.size()));
        if (out == nullptr) {
            return nullptr;
        }
        for (Py_ssize_t i = 0; i < static_cast<Py_ssize_t>(names.size()); ++i) {
            PyObject* name = PyUnicode_FromString(names[static_cast<std::size_t>(i)].c_str());
            if (name == nullptr) {
                Py_DECREF(out);
                return nullptr;
            }
            PyList_SET_ITEM(out, i, name);
        }
        return out;
    } catch (const std::exception& exc) {
        if (!PyErr_Occurred())
            PyErr_SetString(PyExc_RuntimeError, exc.what());
        return nullptr;
    }
}

PyObject* py_encode_amo_packed(PyObject*, PyObject* args) {
    PyObject* inputs = nullptr;
    int top_id = 0, equality = 0;
    if (!PyArg_ParseTuple(args, "Oip", &inputs, &top_id, &equality))
        return nullptr;
    if (!PyList_Check(inputs)) {
        PyErr_SetString(PyExc_TypeError, "AMO inputs must be a list");
        return nullptr;
    }
    if (top_id < 0 || top_id == std::numeric_limits<int>::max()) {
        PyErr_SetString(PyExc_ValueError, "top_id is outside the supported variable ID range");
        return nullptr;
    }
    try {
        std::vector<int> group;
        group.reserve(PyList_GET_SIZE(inputs));
        for (Py_ssize_t i = 0; i < PyList_GET_SIZE(inputs); ++i) {
            PyObject* item = PyList_GET_ITEM(inputs, i);
            if (!PyLong_Check(item) || PyBool_Check(item)) {
                PyErr_SetString(PyExc_TypeError, "AMO literals must be integers");
                return nullptr;
            }
            const long lit = PyLong_AsLong(item);
            if (PyErr_Occurred())
                return nullptr;
            if (!lit || lit <= -std::numeric_limits<int>::max() ||
                lit >= std::numeric_limits<int>::max()) {
                PyErr_SetString(PyExc_ValueError, "AMO literal ID is outside the supported range");
                return nullptr;
            }
            group.push_back(static_cast<int>(lit));
            top_id = std::max(top_id, std::abs(static_cast<int>(lit)));
        }
        const auto* api = hermax::clauses::import_api();
        if (!api)
            return nullptr;
        structuredpb::CnfFormula cnf({PyMem_Malloc, PyMem_Free});
        structuredpb::VariableManager variables(top_id);
        structuredpb::add_amo_group(group, cnf, variables, equality != 0);
        PyObject* clauses = api->adopt(&cnf.clauses);
        if (!clauses)
            return nullptr;
        return Py_BuildValue("Ni", clauses, variables.max_var());
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& error) {
        PyErr_SetString(PyExc_ValueError, error.what());
        return nullptr;
    }
}

PyObject* py_unit_equality_size(PyObject*, PyObject* args) {
    Py_ssize_t n, k;
    if (!PyArg_ParseTuple(args, "nn", &n, &k))
        return nullptr;
    if (n < 0 || k < 0 || k > n) {
        PyErr_SetString(PyExc_ValueError, "invalid unit equality size");
        return nullptr;
    }
    try {
        const auto cost = structuredpb::detail::plan_unit_equality(n, k).cost;
        return Py_BuildValue("(LL)", static_cast<long long>(cost.second),
                             static_cast<long long>(cost.first));
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& exc) {
        PyErr_SetString(PyExc_ValueError, exc.what());
        return nullptr;
    }
}

// A narrow binding for the normalized partitioning input. Returning None
// delegates the arbitrary-precision / alias domain to the Python reference.
struct PartitionRefDeleter {
    void operator()(PyObject* obj) const { Py_XDECREF(obj); }
};
using PartitionRef = std::unique_ptr<PyObject, PartitionRefDeleter>;

bool partition_literal(PyObject* value, int& out) {
    if (!PyLong_CheckExact(value)) return false;
    int overflow = 0;
    const auto lit = PyLong_AsLongLongAndOverflow(value, &overflow);
    if (overflow || PyErr_Occurred() || lit < std::numeric_limits<int>::min() ||
        lit > std::numeric_limits<int>::max() || !lit) return false;
    out = static_cast<int>(lit);
    return true;
}

bool partition_sequence(PyObject* obj) {
    return PyList_CheckExact(obj) || PyTuple_CheckExact(obj);
}

bool partition_groups(PyObject* object, structuredpb::PartitionGroups& result) {
    // Exact containers and exact ints ensure no user iterator or conversion
    // can mutate a sequence while its borrowed elements are being read.
    if (!partition_sequence(object)) return false;
    PartitionRef groups(PySequence_Fast(object, "expected candidate groups"));
    if (!groups) return false;
    const auto size = PySequence_Fast_GET_SIZE(groups.get());
    result.reserve(static_cast<std::size_t>(size));
    for (Py_ssize_t i = 0; i < size; ++i) {
        PyObject* item = PySequence_Fast_GET_ITEM(groups.get(), i);
        if (!partition_sequence(item)) return false;
        PartitionRef group(PySequence_Fast(item, "expected candidate literals"));
        if (!group) return false;
        const auto count = PySequence_Fast_GET_SIZE(group.get());
        std::vector<int> row;
        row.reserve(static_cast<std::size_t>(count));
        for (Py_ssize_t j = 0; j < count; ++j) {
            int lit;
            if (!partition_literal(PySequence_Fast_GET_ITEM(group.get(), j), lit))
                return false;
            row.push_back(lit);
        }
        result.push_back(std::move(row));
    }
    return true;
}

PyObject* py_overlap_partition(PyObject*, PyObject* args) {
    PyObject *lits_obj, *weights_obj, *amo_obj, *eo_obj;
    int baseline;
    if (!PyArg_ParseTuple(args, "OOOOp:_overlap_partition", &lits_obj,
                         &weights_obj, &amo_obj, &eo_obj, &baseline))
        return nullptr;
    if (!PyDict_CheckExact(weights_obj)) {
        PyErr_SetString(PyExc_TypeError, "expected a literal-to-weight dictionary");
        return nullptr;
    }
    try {
        if (!partition_sequence(lits_obj)) Py_RETURN_NONE;
        // A dict lookup may invoke equality on an unexpected custom key.
        // Snapshot literals so such a callback cannot invalidate iteration.
        PartitionRef inputs(PySequence_Tuple(lits_obj));
        if (!inputs) return nullptr;
        const auto size = PySequence_Fast_GET_SIZE(inputs.get());
        std::vector<int> lits;
        std::vector<std::uint64_t> weights;
        lits.reserve(static_cast<std::size_t>(size));
        weights.reserve(static_cast<std::size_t>(size));
        for (Py_ssize_t i = 0; i < size; ++i) {
            PyObject* item = PySequence_Fast_GET_ITEM(inputs.get(), i);
            int lit;
            if (!partition_literal(item, lit)) {
                if (PyErr_Occurred()) return nullptr;
                Py_RETURN_NONE;
            }
            PyObject* value = PyDict_GetItemWithError(weights_obj, item);
            if (PyErr_Occurred()) return nullptr;
            if (!value || !PyLong_CheckExact(value)) Py_RETURN_NONE;
            const auto weight = PyLong_AsUnsignedLongLong(value);
            if (PyErr_Occurred()) {
                if (!PyErr_ExceptionMatches(PyExc_OverflowError)) return nullptr;
                PyErr_Clear();
                Py_RETURN_NONE;
            }
            lits.push_back(lit);
            weights.push_back(weight);
        }
        structuredpb::PartitionGroups amo, eo;
        if (!partition_groups(amo_obj, amo) || !partition_groups(eo_obj, eo)) {
            if (PyErr_Occurred()) return nullptr;
            Py_RETURN_NONE;
        }
        auto result = structuredpb::overlap_partition(lits, weights, amo, eo, baseline != 0);
        if (!result) Py_RETURN_NONE;
        PartitionRef rows(PyList_New(static_cast<Py_ssize_t>(result->size())));
        if (!rows) return nullptr;
        for (std::size_t i = 0; i < result->size(); ++i) {
            const auto& group = (*result)[i];
            PartitionRef row(PyList_New(static_cast<Py_ssize_t>(group.size())));
            if (!row) return nullptr;
            for (std::size_t j = 0; j < group.size(); ++j) {
                PyObject* lit = PyLong_FromLong(group[j]);
                if (!lit) return nullptr;
                PyList_SET_ITEM(row.get(), static_cast<Py_ssize_t>(j), lit);
            }
            PyList_SET_ITEM(rows.get(), static_cast<Py_ssize_t>(i), row.release());
        }
        return rows.release();
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& error) {
        PyErr_SetString(PyExc_RuntimeError, error.what());
        return nullptr;
    } catch (...) {
        PyErr_SetString(PyExc_RuntimeError, "unknown error in overlap partitioner");
        return nullptr;
    }
}

PyMethodDef module_methods[] = {
    {"_overlap_partition", py_overlap_partition, METH_VARARGS, nullptr},
    {"_unit_equality_size", py_unit_equality_size, METH_VARARGS, nullptr},
    {"_encode_amo_packed", py_encode_amo_packed, METH_VARARGS, nullptr},
    {"_encode_leq_packed", reinterpret_cast<PyCFunction>(py_encode_leq_packed),
     METH_VARARGS | METH_KEYWORDS, nullptr},
    {"_encode_eq_packed", reinterpret_cast<PyCFunction>(py_encode_eq_packed),
     METH_VARARGS | METH_KEYWORDS, nullptr},
    {"encode_leq", reinterpret_cast<PyCFunction>(py_encode_leq), METH_VARARGS | METH_KEYWORDS,
     "Encode one grouped <= pseudo-Boolean constraint."},
    {"encode_eq", reinterpret_cast<PyCFunction>(py_encode_eq), METH_VARARGS | METH_KEYWORDS,
     "Encode one grouped equality with a shared sum tree."},
    {"available_encoders", py_available_encoders, METH_NOARGS, "Return the list of encoder names."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef module_def = {
    PyModuleDef_HEAD_INIT, "_pbamo", "PBAMO structured pseudo-Boolean encoders for Hermax", -1,
    module_methods,
};

} // namespace

PyMODINIT_FUNC PyInit__pbamo(void) {
    PyObject* m = PyModule_Create(&module_def);
    if (!m) {
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_MDD", "mdd") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_GSWC", "gswc") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_GGPW", "ggpw") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_GLPW", "glpw") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_GMTO", "gmto") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    if (PyModule_AddStringConstant(m, "ENC_RGGT", "rggt") < 0) {
        Py_DECREF(m);
        return nullptr;
    }
    return m;
}

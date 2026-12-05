/*
 * itot.hh
 *
 *  Created on: May 29, 2015
 *      Author: Antonio Morgado, Alexey S. Ignatiev
 *      Edited: Josep Maria Salvia Hornos with GPT 6 implementation
 *      E-mail: {ajmorgado,aignatiev}@ciencias.ulisboa.pt
 */

// Incremental totalizer staging and packed clause emission.
#ifndef HERMAX_ITOT_NATIVE_HH
#define HERMAX_ITOT_NATIVE_HH
#include <algorithm>
#include <climits>
#include <cstdint>
#include <deque>
#include <memory>
#include <stdexcept>
#include <utility>
#include <vector>
#include "itot_common.hh"
namespace hermax::itot_native {
using U = uint64_t;
using Buffer = hermax::clauses::PackedClauses;
constexpr size_t NONE = SIZE_MAX;
struct PythonError {};
struct Ref {
    PyObject* p = nullptr;
    explicit Ref(PyObject* p = nullptr) : p(p) {}
    Ref(const Ref&) = delete;
    Ref& operator=(const Ref&) = delete;
    ~Ref() { Py_XDECREF(p); }
    PyObject* release() {
        auto* q = p;
        p = nullptr;
        return q;
    }
    explicit operator bool() const { return p != nullptr; }
};
void check(bool ok) {
    if (!ok)
        throw PythonError();
}
void poll() { check(PyErr_CheckSignals() == 0); }
struct Node {
    std::vector<int> vars;
    U n;
    Node* left = nullptr;
    Node* right = nullptr;
    size_t pending = NONE;
    explicit Node(int lit) : vars{lit}, n(1) {}
    Node(Node* a, Node* b) : n(a->n + b->n), left(a), right(b) {
        if (n > INT_MAX)
            throw std::overflow_error("Too many totalizer inputs");
    }
};
void destroy(Node* t) noexcept {
    while (t) {
        if (t->left) {
            Node* a = t->left;
            t->left = a->right;
            a->right = t;
            t = a;
        } else {
            Node* b = t->right;
            delete t;
            t = b;
        }
    }
}
struct Handle {
    Node* root = nullptr;
    int top = 0;
    bool busy = false;
    uint64_t epoch = 0;
    ~Handle() { destroy(root); }
};
constexpr const char* NAME = "hermax_pycard.ITotalizer";
void capsule_destroy(PyObject* p) { delete static_cast<Handle*>(PyCapsule_GetPointer(p, NAME)); }
Handle* handle(PyObject* p, bool active = true) {
    auto* h = static_cast<Handle*>(PyCapsule_GetPointer(p, NAME));
    check(h != nullptr);
    if (h->busy)
        throw std::invalid_argument("Totalizer operation already in progress");
    if (active && !h->root)
        throw std::invalid_argument("Deleted or consumed totalizer");
    return h;
}
struct Busy {
    Handle* h;
    explicit Busy(Handle* h) : h(h) { h->busy = true; }
    ~Busy() { h->busy = false; }
};
struct Step {
    Node* t;
    U old, cap, first;
};
struct Plan {
    int top;
    itot_common::DeltaCount count;
    std::vector<Step> steps;
    std::vector<std::unique_ptr<Node>> owned;
    explicit Plan(int floor) : top(floor) {}
    ~Plan() {
        for (auto& s : steps)
            s.t->pending = NONE;
    }
    U size(Node* t) const { return t->pending == NONE ? t->vars.size() : steps[t->pending].cap; }
    int at(Node* t, U i) const {
        if (i < t->vars.size())
            return t->vars[i];
        if (t->pending == NONE)
            throw std::logic_error("Missing planned threshold");
        auto& s = steps[t->pending];
        if (i >= s.cap)
            throw std::logic_error("Rank outside planned prefix");
        return int(s.first + i - s.old);
    }
    template <class... Args> Node* make(Args... args) {
        owned.push_back(std::make_unique<Node>(args...));
        return owned.back().get();
    }
    void add(Node* t, U cap) {
        U old = t->vars.size();
        if (cap <= old)
            return;
        if (t->pending != NONE)
            throw std::logic_error("Duplicate planned node");
        U delta = cap - old;
        if (delta > U(INT_MAX - top))
            throw std::overflow_error("Totalizer auxiliary variable ID overflow");
        U a = t->left->n, b = t->right->n;
        count.add(a, b, old, cap);
        steps.push_back({t, old, cap, U(top) + 1});
        t->pending = steps.size() - 1;
        top += int(delta);
        if ((steps.size() & 4095) == 0)
            poll();
    }
    Node* build(const std::vector<int>& lits, U cap) {
        std::deque<Node*> q;
        for (int v : lits)
            q.push_back(make(v));
        return itot_common::fifo_reduce(q, [&](Node* a, Node* b) {
            auto* t = make(a, b);
            add(t, std::min(cap, t->n));
            return t;
        });
    }
    void increase(Node* root, U cap) {
        std::vector<std::pair<Node*, bool>> stack{{root, false}};
        while (!stack.empty()) {
            auto [t, seen] = stack.back();
            stack.pop_back();
            U k = std::min(cap, t->n);
            if (k <= size(t))
                continue;
            if (seen)
                add(t, k);
            else {
                stack.push_back({t, true});
                stack.push_back({t->right, false});
                stack.push_back({t->left, false});
            }
        }
    }
    Node* join(Node* a, Node* b, U cap) {
        auto* t = make(a, b);
        add(t, std::min(cap, t->n));
        return t;
    }
    void prepare(Buffer& buf) {
        U rows = count.binary + count.ternary, lits = 2 * count.binary + 3 * count.ternary;
        if (rows > buf.ends.max_size() - 1 || lits > buf.literals.max_size() ||
            rows > PY_SSIZE_T_MAX)
            throw std::overflow_error("Totalizer output size overflow");
        buf.ends.reserve(size_t(rows + 1));
        buf.literals.reserve(size_t(lits));
        for (auto& s : steps) {
            auto& v = s.t->vars;
            if (v.capacity() < s.cap) {
                U grow = std::min(s.t->n, 2 * U(v.capacity()));
                v.reserve(std::max(s.cap, grow));
            }
        }
    }
    void emit(Buffer& buf) {
        U counter = 0;
        auto bin = [&](int a, int b) {
            int row[]{a, b};
            buf.append(row, 2);
            if ((++counter & 4095) == 0)
                poll();
        };
        auto ter = [&](int a, int b, int c) {
            int row[]{a, b, c};
            buf.append(row, 3);
            if ((++counter & 4095) == 0)
                poll();
        };
        for (auto& s : steps) {
            Node *t = s.t, *a = t->left, *b = t->right;
            itot_common::emit_delta(
                size(a), size(b), s.old, s.cap, [&](U i) { return at(a, i); },
                [&](U i) { return at(b, i); }, [&](U i) { return at(t, i); }, bin, ter);
        }
        if (buf.size() != count.binary + count.ternary ||
            buf.literals.size() != 2 * count.binary + 3 * count.ternary)
            throw std::logic_error("Totalizer plan count mismatch");
    }
    void commit(Handle* a, Node* root, Handle* b = nullptr) noexcept {
        for (auto& s : steps)
            for (U i = s.old; i < s.cap; ++i)
                s.t->vars.push_back(int(s.first + i - s.old));
        for (auto& p : owned)
            p.release();
        a->root = root;
        a->top = top;
        ++a->epoch;
        if (b) {
            b->root = nullptr;
            ++b->epoch;
        }
    }
};
std::vector<int> inputs(PyObject* obj, int floor) {
    std::vector<int> out;
    check(pyiter_to_vector(obj, out));
    if (out.empty())
        throw std::invalid_argument("Empty totalizer inputs");
    if (out.size() > INT_MAX)
        throw std::overflow_error("Too many totalizer inputs");
    for (int x : out)
        if (x == 0 || x < -floor || x > floor)
            throw std::invalid_argument("Literal outside reserved ID floor");
    return out;
}
void valid(int k, int top) {
    if (k < 0 || top < 0)
        throw std::invalid_argument("Negative bound or ID floor");
}
PyObject* translate() {
    try {
        throw;
    } catch (const PythonError&) {
        return nullptr;
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::overflow_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return nullptr;
    } catch (const std::length_error& e) {
        PyErr_SetString(PyExc_OverflowError, e.what());
        return nullptr;
    } catch (const std::invalid_argument& e) {
        PyErr_SetString(PyExc_ValueError, e.what());
        return nullptr;
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}
PyObject* to_list(const Buffer& buf) {
    Ref out(PyList_New(buf.size()));
    check(bool(out));
    PyIntCacheGuard cache;
    for (size_t i = 0; i < buf.size(); ++i) {
        auto row = buf[i];
        Ref r(PyList_New(row.size()));
        check(bool(r));
        for (size_t j = 0; j < row.size(); ++j) {
            auto* v = pyint_cache_get_or_make(&cache.cache, row[j]);
            check(v != nullptr);
            PyList_SET_ITEM(r.p, j, v);
        }
        PyList_SET_ITEM(out.p, i, r.release());
        if ((i & 4095) == 0)
            poll();
    }
    return out.release();
}
PyObject* result(Plan& plan, Node* root, PyObject* capsule, Handle* h, Handle* donor, bool packed,
                 bool include) {
    poll();
    Buffer buf;
    plan.prepare(buf);
    plan.emit(buf);
    poll();
    Ref clauses;
    if (packed) {
        auto* api = hermax::clauses::import_api();
        check(api != nullptr);
        clauses.p = api->adopt(&buf);
    } else
        clauses.p = to_list(buf);
    check(bool(clauses));
    Ref rhs(PyList_New(plan.size(root)));
    check(bool(rhs));
    for (U i = 0; i < plan.size(root); ++i) {
        auto* v = PyLong_FromLong(plan.at(root, i));
        check(v != nullptr);
        PyList_SET_ITEM(rhs.p, i, v);
    }
    Ref top(PyLong_FromLong(plan.top));
    check(bool(top));
    Ref out(PyTuple_New(include ? 4 : 3));
    check(bool(out));
    unsigned i = 0;
    if (include) {
        Py_INCREF(capsule);
        PyTuple_SET_ITEM(out.p, i++, capsule);
    }
    PyTuple_SET_ITEM(out.p, i++, clauses.release());
    PyTuple_SET_ITEM(out.p, i++, rhs.release());
    PyTuple_SET_ITEM(out.p, i++, top.release());
    poll();
    plan.commit(h, root, donor);
    return out.release();
}
PyObject* make_impl(PyObject* args, bool packed) {
    PyObject* obj;
    int k, top, main_thread;
    if (!PyArg_ParseTuple(args, "Oiii", &obj, &k, &top, &main_thread))
        return nullptr;
    try {
        valid(k, top);
        auto lits = inputs(obj, top);
        Plan p(top);
        auto* t = p.build(lits, U(k) + 1);
        auto h = std::make_unique<Handle>();
        auto* ptr = h.get();
        Ref cap(PyCapsule_New(ptr, NAME, capsule_destroy));
        check(bool(cap));
        h.release();
        return result(p, t, cap.p, ptr, nullptr, packed, true);
    } catch (...) {
        return translate();
    }
}
PyObject* inc_impl(PyObject* args, bool packed) {
    PyObject* obj;
    int k, top, main_thread;
    if (!PyArg_ParseTuple(args, "Oiii", &obj, &k, &top, &main_thread))
        return nullptr;
    try {
        auto* h = handle(obj);
        Busy lock(h);
        valid(k, top);
        if (top < h->top)
            throw std::invalid_argument("ID floor below allocated top");
        Plan p(top);
        p.increase(h->root, U(k) + 1);
        return result(p, h->root, obj, h, nullptr, packed, false);
    } catch (...) {
        return translate();
    }
}
PyObject* ext_impl(PyObject* args, bool packed) {
    PyObject *obj, *ls;
    int k, top, main_thread;
    if (!PyArg_ParseTuple(args, "OOiii", &obj, &ls, &k, &top, &main_thread))
        return nullptr;
    try {
        auto* h = handle(obj);
        Busy lock(h);
        valid(k, top);
        if (top < h->top)
            throw std::invalid_argument("ID floor below allocated top");
        auto lits = inputs(ls, top);
        Plan p(top);
        auto* b = p.build(lits, U(k) + 1);
        p.increase(h->root, U(k) + 1);
        auto* t = p.join(h->root, b, U(k) + 1);
        return result(p, t, obj, h, nullptr, packed, true);
    } catch (...) {
        return translate();
    }
}
PyObject* mrg_impl(PyObject* args, bool packed) {
    PyObject *x, *y;
    int k, top, main_thread;
    if (!PyArg_ParseTuple(args, "OOiii", &x, &y, &k, &top, &main_thread))
        return nullptr;
    try {
        auto* a = handle(x);
        auto* b = handle(y);
        if (a == b)
            throw std::invalid_argument("Cannot merge tree with itself");
        Busy l(a), r(b);
        valid(k, top);
        if (top < std::max(a->top, b->top))
            throw std::invalid_argument("ID floor below allocated top");
        Plan p(top);
        p.increase(a->root, U(k) + 1);
        p.increase(b->root, U(k) + 1);
        auto* t = p.join(a->root, b->root, U(k) + 1);
        return result(p, t, x, a, b, packed, true);
    } catch (...) {
        return translate();
    }
}
PyObject* del(PyObject*, PyObject* args) {
    PyObject* obj;
    if (!PyArg_ParseTuple(args, "O", &obj))
        return nullptr;
    try {
        auto* h = handle(obj, false);
        destroy(h->root);
        h->root = nullptr;
        ++h->epoch;
        Py_RETURN_NONE;
    } catch (...) {
        return translate();
    }
}
PyObject* epoch(PyObject*, PyObject* args) {
    PyObject* obj;
    if (!PyArg_ParseTuple(args, "O", &obj))
        return nullptr;
    try {
        return PyLong_FromUnsignedLongLong(handle(obj, false)->epoch);
    } catch (...) {
        return translate();
    }
}
PyObject* make_list(PyObject*, PyObject* a) { return make_impl(a, false); }
PyObject* make_packed(PyObject*, PyObject* a) { return make_impl(a, true); }
PyObject* inc_list(PyObject*, PyObject* a) { return inc_impl(a, false); }
PyObject* inc_packed(PyObject*, PyObject* a) { return inc_impl(a, true); }
PyObject* ext_list(PyObject*, PyObject* a) { return ext_impl(a, false); }
PyObject* ext_packed(PyObject*, PyObject* a) { return ext_impl(a, true); }
PyObject* mrg_list(PyObject*, PyObject* a) { return mrg_impl(a, false); }
PyObject* mrg_packed(PyObject*, PyObject* a) { return mrg_impl(a, true); }
} // namespace hermax::itot_native
#endif

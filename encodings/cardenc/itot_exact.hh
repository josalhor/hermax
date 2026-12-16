/*
 * Sparse exact totalizer. Persistent roots share an arena and materialized
 * ranks; unlike ITotalizer, both implications of each rank are emitted.
 * A plan stages IDs and packed clauses before publication and commits
 * without allocation. No existing root or rank changes meaning.
 */
#ifndef HERMAX_ITOT_EXACT_HH
#define HERMAX_ITOT_EXACT_HH

#include <map>
#include <unordered_map>
#include <unordered_set>

namespace hermax::itot_exact {
using itot_native::Buffer;
using itot_native::Ref;
using itot_native::check;
using itot_native::poll;
using itot_native::translate;
using Index = size_t;
using Signal = int64_t;
constexpr Signal TRUE_SIGNAL = Signal(INT_MAX) + 1;
constexpr Signal FALSE_SIGNAL = -TRUE_SIGNAL;
constexpr const char* POOL_NAME = "hermax_pycard.ExactTotalizerPool";
constexpr const char* PLAN_NAME = "hermax_pycard.ExactTotalizerPlan";

struct Node {
    int size = 0;
    int literal = 0;
    Index left = 0, right = 0;
    std::map<int, Signal> ranks;
    bool public_root = false;
    Index direct_begin = 0;
};

struct Arena {
    std::vector<Node> nodes{Node{}}; // root 0 represents the empty sum
    int top = 0;
    int input_max = 0;
    uint64_t epoch = 0;
    bool busy = false;
    Index max_mapped_node = 0;

    Index join(Index a, Index b) {
        if (!a) return b;
        if (!b) return a;
        if (nodes[a].size > INT_MAX - nodes[b].size)
            throw std::overflow_error("Too many totalizer inputs");
        Node n;
        n.size = nodes[a].size + nodes[b].size;
        n.left = a;
        n.right = b;
        nodes.push_back(std::move(n));
        return nodes.size() - 1;
    }
};

using Pool = std::shared_ptr<Arena>;
void pool_destroy(PyObject* p) {
    delete static_cast<Pool*>(PyCapsule_GetPointer(p, POOL_NAME));
}
Pool pool(PyObject* p) {
    auto* ptr = static_cast<Pool*>(PyCapsule_GetPointer(p, POOL_NAME));
    check(ptr != nullptr);
    return *ptr;
}
struct Lock {
    Arena& arena;
    explicit Lock(Arena& a) : arena(a) {
        if (a.busy) throw std::invalid_argument("Exact totalizer operation already in progress");
        a.busy = true;
    }
    ~Lock() { arena.busy = false; }
};
Index root(const Arena& a, unsigned long long i) {
    if (i >= a.nodes.size()) throw std::invalid_argument("Unknown exact totalizer root");
    return static_cast<Index>(i);
}

PyObject* make_pool(PyObject*, PyObject*) {
    try {
        auto p = std::make_unique<Pool>(std::make_shared<Arena>());
        Ref capsule(PyCapsule_New(p.get(), POOL_NAME, pool_destroy));
        check(bool(capsule));
        p.release();
        return capsule.release();
    } catch (...) { return translate(); }
}

PyObject* make_root(PyObject*, PyObject* args) {
    PyObject *obj, *ls;
    if (!PyArg_ParseTuple(args, "OO", &obj, &ls)) return nullptr;
    try {
        auto a = pool(obj);
        Lock lock(*a);
        std::vector<int> lits;
        check(pyiter_to_vector(ls, lits));
        if (lits.size() > INT_MAX) throw std::overflow_error("Too many totalizer inputs");
        int maximum = a->input_max;
        for (int v : lits) {
            if (!v || v == INT_MIN) throw std::invalid_argument("Invalid exact totalizer literal");
            maximum = std::max(maximum, std::abs(v));
        }
        auto old = a->nodes.size();
        try {
            std::vector<Index> level;
            level.reserve(lits.size());
            for (int v : lits) {
                Node n;
                n.size = 1;
                n.literal = v;
                a->nodes.push_back(std::move(n));
                level.push_back(a->nodes.size()-1);
                if ((level.size() & 4095) == 0) poll();
            }
            // Adjacent-pair reduction preserves the former model tree shape.
            while (level.size() > 1) {
                size_t next = 0;
                for (size_t i = 0; i < level.size(); i += 2)
                    level[next++] = i+1 < level.size() ? a->join(level[i], level[i+1]) : level[i];
                level.resize(next);
                poll();
            }
            Ref result(PyLong_FromSize_t(level.empty() ? 0 : level[0]));
            check(bool(result));
            if (!level.empty()) {
                a->nodes[level[0]].public_root = true;
                a->nodes[level[0]].direct_begin = old;
            }
            a->input_max = maximum;
            ++a->epoch;
            return result.release();
        } catch (...) {
            a->nodes.resize(old);
            throw;
        }
    } catch (...) { return translate(); }
}

PyObject* join_roots(PyObject*, PyObject* args) {
    PyObject* obj;
    unsigned long long x, y;
    if (!PyArg_ParseTuple(args, "OKK", &obj, &x, &y)) return nullptr;
    try {
        auto a = pool(obj);
        Lock lock(*a);
        auto old = a->nodes.size();
        try {
            auto i = a->join(root(*a, x), root(*a, y));
            Ref result(PyLong_FromSize_t(i));
            check(bool(result));
            a->nodes[i].public_root = true;
            ++a->epoch;
            return result.release();
        } catch (...) {
            a->nodes.resize(old);
            throw;
        }
    } catch (...) { return translate(); }
}

struct Plan {
    Pool arena;
    uint64_t epoch;
    int floor, top;
    bool committed = false;
    Buffer clauses;
    std::unordered_map<Index, std::map<int,Signal>> staged;
    std::unordered_set<int> dependencies;
    uint64_t steps = 0;
    Index cap_root;

    Plan(Pool a, int requested, Index cap)
        : arena(std::move(a)), epoch(arena->epoch),
          floor(std::max({requested, arena->top, arena->input_max})), top(floor), cap_root(cap) {}

    Signal get(Index i, int64_t k) const {
        if (k <= 0) return TRUE_SIGNAL;
        const auto& n = arena->nodes[i];
        if (k > n.size) return FALSE_SIGNAL;
        if (n.literal) return n.literal;
        auto found = n.ranks.find(static_cast<int>(k));
        if (found != n.ranks.end()) return found->second;
        auto ns = staged.find(i);
        if (ns == staged.end()) return 0;
        auto rank = ns->second.find(static_cast<int>(k));
        return rank == ns->second.end() ? 0 : rank->second;
    }

    void original_row(int head, Signal a, Signal b) {
        if (a == TRUE_SIGNAL || b == TRUE_SIGNAL) return;
        int dims[3]{head, 0, 0};
        size_t n = 1;
        for (Signal value : {a,b}) {
            if (value == FALSE_SIGNAL) continue;
            if (!value) throw std::logic_error("Missing exact totalizer rank");
            int dim = static_cast<int>(value);
            dims[n++] = dim;
            int id = std::abs(dim);
            if (id <= floor) dependencies.insert(id);
        }
        clauses.append(dims, n);
        if ((clauses.size() & 4095) == 0) poll();
    }

    template<bool Mapping> void row(Signal head, Signal a, Signal b) {
        if constexpr (!Mapping) {
            original_row(static_cast<int>(head), a, b);
            return;
        }
        // Uncapped future request: the old emitter is exact for rows that
        // do not reference an owned constant (the plain sentinels are boundaries).
        if (!cap_root && a >= FALSE_SIGNAL && a <= TRUE_SIGNAL &&
            b >= FALSE_SIGNAL && b <= TRUE_SIGNAL) {
            original_row(static_cast<int>(head), a, b);
            return;
        }
        // Every ORIGINAL dependency is retained, even for an omitted row.
        // A stored constant carries its original publication group's first ID.
        bool taut = false;
        int dims[3];
        size_t count = 0;
        for(Signal v:{head,a,b}) {
            if(!v)throw std::logic_error("Missing exact totalizer rank");
            Signal magnitude=v>0?v:-v;
            if(magnitude>=TRUE_SIGNAL) {
                int owner=static_cast<int>(magnitude-TRUE_SIGNAL);
                if (owner) {
                    if (owner > floor) throw std::logic_error("Invalid constant owner");
                    dependencies.insert(owner);
                }
                if(v>0)taut=true;
            } else {
                dims[count++] = static_cast<int>(v);
                if(magnitude<=floor)dependencies.insert(static_cast<int>(magnitude));
            }
        }
        if(!taut)clauses.append(dims, count);
        if ((clauses.size() & 4095) == 0) poll();
    }
    int allocate() {
        if (top == INT_MAX) throw std::overflow_error("Totalizer auxiliary variable ID overflow");
        return ++top;
    }
    template<bool Mapping> void emit(Index i,int k) {
        const auto& n=arena->nodes[i];
        Signal out;
        bool fixed=Mapping && cap_root && (k>=2 || i==cap_root);
        if (!fixed) {
            out = allocate();
            staged[i].emplace(k, out);
        } else {
            out=(k==1)?TRUE_SIGNAL:FALSE_SIGNAL;
            if(n.public_root) {
                // Keep physical public outputs: their unit is the paid-for
                // publication anchor and makes all their rank handles stable.
                int id = allocate();
                staged[i].emplace(k, id);
                int unit = out==TRUE_SIGNAL?id:-id;
                clauses.append(&unit, 1);
            } else staged[i].emplace(k,out);
        }
        auto l=n.left,r=n.right;
        int a=arena->nodes[l].size,b=arena->nodes[r].size;
        // Exactly the reference loops; only the row image changes.
        for(int64_t j=std::max(0,k-b);j<=std::min(k,a);++j)row<Mapping>(out,-get(l,j),-get(r,k-j));
        for(int64_t j=std::max(0,k-1-b);j<=std::min(k-1,a);++j)row<Mapping>(-out,get(l,j+1),get(r,k-j));
    }
    template<bool Mapping> int request_impl(Index i,int k) {
        if(cap_root && cap_root!=i)throw std::logic_error("Cap request must target verified root");
        struct Work{Index node;int rank;bool ready;};
        std::vector<Work> stack{{i,k,false}};
        while(!stack.empty()) {
            auto w = stack.back();
            stack.pop_back();
            if ((++steps & 4095) == 0) poll();
            if(get(w.node,w.rank))continue;
            if (w.ready) {
                emit<Mapping>(w.node, w.rank);
                continue;
            }
            const auto& n = arena->nodes[w.node];
            int a = arena->nodes[n.left].size, b = arena->nodes[n.right].size;
            stack.push_back({w.node,w.rank,true});
            for(int64_t j=std::max(1,w.rank-b);j<=std::min(w.rank,a);++j)
                if(!get(n.left,j))stack.push_back({n.left,static_cast<int>(j),false});
            for(int64_t j=std::max(1,w.rank-a);j<=std::min(w.rank,b);++j)
                if(!get(n.right,j))stack.push_back({n.right,static_cast<int>(j),false});
        }
        auto v=get(i,k);
        if(!v || v>=TRUE_SIGNAL || v<=FALSE_SIGNAL)throw std::logic_error("Public rank must be physical");
        return static_cast<int>(v);
    }
    int request(Index i,int k) {
        Index begin = arena->nodes[i].direct_begin;
        if (cap_root || (arena->max_mapped_node && (!begin || begin <= arena->max_mapped_node)))
            return request_impl<true>(i, k);
        return request_impl<false>(i,k);
    }
    void commit() {
        Lock lock(*arena);
        if (committed || arena->epoch != epoch)
            throw std::invalid_argument("Stale exact totalizer plan");
        if (cap_root) {
            for (auto& [node, ranks] : staged)
                for (auto& [rank, value] : ranks)
                    if (value == TRUE_SIGNAL || value == FALSE_SIGNAL) {
                        if (top <= floor) throw std::logic_error("Missing publication anchor");
                        value = value > 0 ? TRUE_SIGNAL + floor + 1 : FALSE_SIGNAL - floor - 1;
                        arena->max_mapped_node = std::max(arena->max_mapped_node, node);
                    }
        }
        // Node transfer into std::map does not allocate.
        for (auto& entry : staged) arena->nodes[entry.first].ranks.merge(entry.second);
        arena->top = top;
        ++arena->epoch;
        committed = true;
    }
};

void plan_destroy(PyObject* p) {
    delete static_cast<Plan*>(PyCapsule_GetPointer(p, PLAN_NAME));
}

PyObject* prepare(PyObject*, PyObject* args) {
    PyObject *obj, *rs;
    unsigned long long index;
    int top, cap = 0;
    if (!PyArg_ParseTuple(args, "OKOi|p", &obj, &index, &rs, &top, &cap)) return nullptr;
    try {
        auto a = pool(obj);
        Lock lock(*a);
        auto i = root(*a,index);
        if (top < 0) throw std::invalid_argument("Negative variable ID floor");
        std::vector<int> ranks;
        check(pyiter_to_vector(rs,ranks));
        auto plan = std::make_unique<Plan>(a,top,cap && a->nodes[i].size > 1 ? i : 0);
        Ref outputs(PyTuple_New(ranks.size()));
        check(bool(outputs));
        for (size_t j=0; j<ranks.size(); ++j) {
            int k = ranks[j];
            if (k < 1 || k > a->nodes[i].size)
                throw std::invalid_argument("Rank outside exact totalizer range");
            auto* out = PyLong_FromLong(plan->request(i,k));
            check(out != nullptr);
            PyTuple_SET_ITEM(outputs.p,j,out);
        }
        std::vector<int> deps(plan->dependencies.begin(),plan->dependencies.end());
        std::sort(deps.begin(),deps.end());
        Ref dependencies(PyTuple_New(deps.size()));
        check(bool(dependencies));
        for (size_t j=0; j<deps.size(); ++j) {
            auto* v = PyLong_FromLong(deps[j]);
            check(v != nullptr);
            PyTuple_SET_ITEM(dependencies.p,j,v);
        }
        auto* api = hermax::clauses::import_api();
        check(api != nullptr);
        Ref clauses(api->adopt(&plan->clauses));
        check(bool(clauses));
        Ref first(PyLong_FromLongLong(static_cast<long long>(plan->floor)+1));
        Ref last(PyLong_FromLong(plan->top));
        check(bool(first) && bool(last));
        Ref capsule(PyCapsule_New(plan.get(), PLAN_NAME, plan_destroy));
        check(bool(capsule));
        plan.release();
        Ref result(PyTuple_New(6));
        check(bool(result));
        PyTuple_SET_ITEM(result.p,0,capsule.release());
        PyTuple_SET_ITEM(result.p,1,outputs.release());
        PyTuple_SET_ITEM(result.p,2,clauses.release());
        PyTuple_SET_ITEM(result.p,3,first.release());
        PyTuple_SET_ITEM(result.p,4,last.release());
        PyTuple_SET_ITEM(result.p,5,dependencies.release());
        poll();
        return result.release();
    } catch (...) { return translate(); }
}

PyObject* commit(PyObject*, PyObject* obj) {
    try {
        auto* p = static_cast<Plan*>(PyCapsule_GetPointer(obj,PLAN_NAME));
        check(p != nullptr);
        p->commit();
        Py_RETURN_NONE;
    } catch (...) { return translate(); }
}
} // namespace hermax::itot_exact
#endif

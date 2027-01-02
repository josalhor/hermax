#include "coretrail/coretrail_solver.hpp"

#include <algorithm>
#include <cassert>
#include <cmath>
#include <functional>
#include <queue>
#include <sstream>
#include <stdexcept>

#include "clset.hh"
#include "coretrail/state_archive.hpp"
#include "dag.hh"
#include "itot.hh"

namespace coretrail {

namespace {

// Keeps solve() and save() apart when one is called from a callback of
// the other or from another thread.
class BusyGuard {
  public:
    BusyGuard(std::atomic<bool>& flag, const char* message) : flag_(flag) {
        if (flag_.exchange(true))
            throw std::runtime_error(message);
    }
    ~BusyGuard() { flag_.store(false); }
    BusyGuard(const BusyGuard&) = delete;
    BusyGuard& operator=(const BusyGuard&) = delete;

  private:
    std::atomic<bool>& flag_;
};

static inline bool contains_lit(const std::vector<int>& v, int lit) {
    return std::find(v.begin(), v.end(), lit) != v.end();
}

// Edits a list of distinct literals with constant-time lookup and removal. The
// result has the same order as erase()/push_back() on the vector itself.
class LiteralListEditor {
  public:
    explicit LiteralListEditor(std::vector<int>& lits) : lits_(lits) {
        position_.reserve(lits_.size());
        for (std::size_t i = 0; i < lits_.size(); ++i)
            if (!position_.emplace(lits_[i], i).second)
                lits_[i] = 0;
    }
    ~LiteralListEditor() { finish(); }
    LiteralListEditor(const LiteralListEditor&) = delete;
    LiteralListEditor& operator=(const LiteralListEditor&) = delete;

    void push_unique(int lit) {
        if (position_.emplace(lit, lits_.size()).second)
            lits_.push_back(lit);
    }
    bool contains(int lit) const { return position_.find(lit) != position_.end(); }
    void erase(int lit) {
        const auto it = position_.find(lit);
        if (it == position_.end())
            return;
        lits_[it->second] = 0; // never a literal; removed by finish()
        position_.erase(it);
    }
    // Compact the vector. The editor must not be used afterwards.
    void finish() { lits_.erase(std::remove(lits_.begin(), lits_.end(), 0), lits_.end()); }

  private:
    std::vector<int>& lits_;
    std::unordered_map<int, std::size_t> position_;
};

static inline void remove_all(std::vector<int>* lits, const std::unordered_set<int>& removed) {
    if (removed.empty())
        return;
    lits->erase(std::remove_if(lits->begin(), lits->end(),
                               [&removed](int l) { return removed.find(l) != removed.end(); }),
                lits->end());
}

static inline void append_all(std::vector<int>* dst, const std::vector<int>& src) {
    dst->insert(dst->end(), src.begin(), src.end());
}

static inline std::vector<int> without_index(const std::vector<int>& v, size_t idx) {
    std::vector<int> out;
    out.reserve(v.size() - 1);
    for (size_t i = 0; i < v.size(); ++i) {
        if (i != idx)
            out.push_back(v[i]);
    }
    return out;
}

static inline int blomap_value(const std::string& blo) {
    if (blo == "none")
        return 0;
    if (blo == "basic")
        return 1;
    if (blo == "div")
        return 3;
    if (blo == "cluster")
        return 5;
    if (blo == "full")
        return 7;
    throw std::invalid_argument("Unknown BLO strategy");
}

} // namespace

void ConsequenceMap::add(int lit, const std::shared_ptr<Consequence>& c) {
    if (!c)
        return;
    map_[lit].push_back(c);
    inverse_[c->counter].push_back(lit);
}

void ConsequenceMap::remove(int consequence_counter) {
    auto it = inverse_.find(consequence_counter);
    if (it == inverse_.end())
        return;
    for (int lit : it->second) {
        auto mit = map_.find(lit);
        if (mit == map_.end())
            continue;
        auto& v = mit->second;
        v.erase(std::remove_if(v.begin(), v.end(),
                               [consequence_counter](const std::shared_ptr<Consequence>& c) {
                                   return c && c->counter == consequence_counter;
                               }),
                v.end());
    }
    inverse_.erase(it);
}

void ConsequenceMap::bulk_remove(const std::vector<int>& counters) {
    std::unordered_set<int> cs(counters.begin(), counters.end());
    std::unordered_set<int> lits;
    for (int c : counters) {
        auto it = inverse_.find(c);
        if (it == inverse_.end())
            continue;
        for (int l : it->second)
            lits.insert(l);
    }
    for (int l : lits) {
        auto mit = map_.find(l);
        if (mit == map_.end())
            continue;
        auto& v = mit->second;
        v.erase(std::remove_if(v.begin(), v.end(),
                               [&cs](const std::shared_ptr<Consequence>& c) {
                                   return c && cs.find(c->counter) != cs.end();
                               }),
                v.end());
    }
    for (int c : counters)
        inverse_.erase(c);
}

std::shared_ptr<Consequence> ConsequenceMap::new_consequence(Weight weight,
                                                             const std::vector<int>& core) {
    auto c = std::make_shared<Consequence>();
    c->counter = counter_++;
    c->weight = weight;
    c->core = core;
    return c;
}

const std::vector<std::shared_ptr<Consequence>>* ConsequenceMap::get(int lit) const {
    auto it = map_.find(lit);
    if (it == map_.end())
        return nullptr;
    return &it->second;
}

std::vector<std::shared_ptr<Consequence>> ConsequenceMap::all() const {
    std::unordered_map<int, std::shared_ptr<Consequence>> uniq;
    for (const auto& kv : map_) {
        for (const auto& c : kv.second) {
            if (!c)
                continue;
            uniq.emplace(c->counter, c);
        }
    }
    std::vector<std::shared_ptr<Consequence>> out;
    out.reserve(uniq.size());
    for (const auto& kv : uniq)
        out.push_back(kv.second);
    return out;
}

CoreTrailSolver::CoreTrailSolver(CoreTrailOptions opts) : opts_(std::move(opts)) {
    verbose_ = opts_.verbose;
    exhaust_ = opts_.exhaust;
    solver_name_ = opts_.solver;
    adapt_ = opts_.adapt;
    minz_ = opts_.minz;
    trim_ = opts_.trim;
    core_memory_ = opts_.core_memory;
    core_replay_ = opts_.core_replay;
    full_stratified_ = opts_.full_stratified;
    exploit_overlap_ = opts_.exploit_overlap;
    bstr_ = blomap_value(opts_.blo);
    hard_ = false;
    done_ = 0;
    levl_ = 0;
}

void CoreTrailSolver::initialize_external_vars(int nv) {
    ensure_open("initialize_external_vars");
    if (nv <= 0)
        return;
    num_vars_ = std::max(num_vars_, nv);
    for (int v = 1; v <= nv; ++v) {
        if (e2i_.find(v) == e2i_.end())
            e2i_[v] = v;
        if (i2e_.find(v) == i2e_.end())
            i2e_[v] = v;
    }
    if (pool_top_ < nv)
        pool_top_ = nv;
}

int CoreTrailSolver::new_var() {
    ensure_open("new_var");
    if (num_vars_ == INT32_MAX)
        throw std::overflow_error("Variable count exceeds CoreTrail's signed int32 range.");
    // The formula is unchanged: a paused optimization can still continue.
    forget_result();
    return ++num_vars_;
}

void CoreTrailSolver::reserve_vars(int nv) {
    ensure_open("reserve_vars");
    if (nv <= num_vars_)
        return;
    forget_result();
    num_vars_ = nv;
}

[[noreturn]] void CoreTrailSolver::not_impl(const char* fn) const {
    std::ostringstream oss;
    oss << fn << " is not implemented in pure C++ core yet";
    throw std::runtime_error(oss.str());
}

void CoreTrailSolver::ensure_open(const char* fn) const {
    if (closed_) {
        std::ostringstream oss;
        oss << fn << " called on closed solver";
        throw std::runtime_error(oss.str());
    }
}

void CoreTrailSolver::set_weight(int lit, Weight weight) {
    auto it = wght_.find(lit);
    if (it == wght_.end()) {
        wght_order_.push_back(lit);
        wght_[lit] = weight;
        return;
    }
    it->second = weight;
}

void CoreTrailSolver::apply_transition_weights() {
    if (transition_weights_.empty())
        return;
    sels_set_.clear();
    sels_set_.insert(sels_.begin(), sels_.end());

    std::unordered_set<int> removed;
    for (const auto& [l, w] : transition_weights_) {
        original_wght_[l] = w;
        all_sels_.insert(l);
        if (w == 0) {
            wght_.erase(l);
            sels_set_.erase(l);
            removed.insert(l);
            continue;
        }
        if (sels_set_.insert(l).second)
            sels_.push_back(l);
        set_weight(l, w);
    }
    remove_all(&wght_order_, removed);
    remove_all(&sels_, removed);
    remove_all(&sums_, removed);
    transition_weights_.clear();
}

void CoreTrailSolver::flush() {
    ensure_open("flush");
    ensure_backend_synced();
}

void CoreTrailSolver::ensure_backend_synced() {
    for (const auto& cl : pending_clauses_) {
        (void)sat_.add_clause(cl);
    }
    pending_clauses_.clear();
    pending_literals_ = 0;
}

// Hand clauses to the SAT solver in groups, so that a large formula is never
// held twice. The order is the same as with a single flush before solving.
void CoreTrailSolver::queue_clause(std::vector<int> clause) {
    constexpr std::size_t max_pending_literals = 4096;
    pending_literals_ += clause.size() + 1; // empty clauses count as well
    pending_clauses_.push_back(std::move(clause));
    if (pending_literals_ >= max_pending_literals)
        ensure_backend_synced();
}

std::vector<int> CoreTrailSolver::canonical_assumptions(const std::vector<int>& assumptions) const {
    std::vector<int> normalized;
    normalized.reserve(assumptions.size());
    for (int lit : assumptions) {
        if (lit == 0)
            throw std::invalid_argument("0 cannot be an assumption");
        normalized.push_back(lit);
    }
    std::sort(normalized.begin(), normalized.end(), [](int left, int right) {
        const int left_var = std::abs(left);
        const int right_var = std::abs(right);
        if (left_var != right_var)
            return left_var < right_var;
        return left < right;
    });
    normalized.erase(std::unique(normalized.begin(), normalized.end()), normalized.end());
    return normalized;
}

// The next solve() starts a new search, but the last result stays available.
void CoreTrailSolver::discard_session() noexcept {
    query_dirty_ = true;
    optimization_started_ = false;
    optimization_complete_ = false;
    terminal_status_ = SolveStatus::UNKNOWN;
    level_active_ = false;
}

void CoreTrailSolver::mark_query_dirty() noexcept {
    discard_session();
    incumbent_cost_.reset();
    incumbent_model_.clear();
    model_.clear();
    status_ = SolveStatus::UNKNOWN;
}

bool CoreTrailSolver::stop_or_interrupted(bool check_sat_unknown) {
    if (interrupt_probe_ != nullptr && interrupt_probe_()) {
        request_stop();
    }
    if (sat_.termination_requested())
        request_stop();
    if (stop_requested_.load(std::memory_order_relaxed)) {
        if (incumbent_cost_.has_value()) {
            restore_incumbent();
            status_ = SolveStatus::INTERRUPTED_SAT;
        } else {
            status_ = SolveStatus::INTERRUPTED;
        }
        interrupted_last_solve_ = true;
        return true;
    }
    if (sat_.time_limit_expired()) {
        if (incumbent_cost_.has_value()) {
            restore_incumbent();
            status_ = SolveStatus::INTERRUPTED_SAT;
        } else {
            status_ = SolveStatus::INTERRUPTED;
        }
        interrupted_last_solve_ = true;
        return true;
    }
    if (check_sat_unknown && sat_.get_last_status() == SatResult::UNKNOWN) {
        if (incumbent_cost_.has_value()) {
            restore_incumbent();
            status_ = SolveStatus::INTERRUPTED_SAT;
        } else {
            status_ = SolveStatus::INTERRUPTED;
        }
        interrupted_last_solve_ = true;
        return true;
    }
    return false;
}

// Keep the SAT solver's default for mapped variables beyond its model.
std::vector<signed char> CoreTrailSolver::external_values() const {
    const std::vector<int> internal = sat_.get_model();
    std::vector<signed char> values;
    values.reserve(static_cast<std::size_t>(num_vars_) + 1);
    for (const auto& [external_var, internal_var] : e2i_) {
        const auto e = static_cast<std::size_t>(external_var);
        if (e >= values.size())
            values.resize(e + 1, 0);
        const auto i = static_cast<std::size_t>(internal_var);
        values[e] = i <= internal.size() && internal[i - 1] < 0 ? -1 : 1;
    }
    return values;
}

// Fill gaps with false. A reserved suffix beyond the last mapped variable
// is implicitly false, including variables added while a query is paused.
static std::vector<int> dense_model(const std::vector<signed char>& values) {
    std::vector<int> model;
    model.reserve(values.size());
    for (std::size_t v = 1; v < values.size(); ++v)
        model.push_back(values[v] > 0 ? static_cast<int>(v) : -static_cast<int>(v));
    return model;
}

void CoreTrailSolver::publish_candidate() {
    // All user weights are nonnegative and ties keep the first model.
    if (incumbent_cost_ && *incumbent_cost_ == 0)
        return;
    const auto values = external_values();
    const Weight exact_cost = objective_.evaluate(values);
    if (incumbent_cost_.has_value() && exact_cost >= *incumbent_cost_)
        return;
    incumbent_model_ = dense_model(values);
    incumbent_cost_ = exact_cost;
}

void CoreTrailSolver::restore_incumbent() {
    if (!incumbent_cost_.has_value())
        return;
    model_ = incumbent_model_;
}

int CoreTrailSolver::map_extlit(int lit) {
    int v = std::abs(lit);
    num_vars_ = std::max(num_vars_, v);
    auto it = e2i_.find(v);
    int iv;
    if (it != e2i_.end()) {
        iv = it->second;
    } else {
        iv = ++pool_top_;
        e2i_[v] = iv;
        i2e_[iv] = v;
    }
    return lit >= 0 ? iv : -iv;
}

CoreSplit CoreTrailSolver::split_core_assumptions(const std::vector<int>& core) const {
    CoreSplit out;
    out.sels_ass.reserve(core.size());
    out.reduced_core.reserve(core.size());
    out.impossible_soft.reserve(core.size());

    marks_.reset(assumptions_);
    impossible_marks_.reset(impossible_lits_);

    for (int l : core) {
        if (marks_.contains(l)) {
            out.sels_ass.push_back(l);
        } else if (impossible_marks_.contains(l)) {
            out.impossible_soft.push_back(l);
        } else {
            out.reduced_core.push_back(l);
        }
    }
    return out;
}

std::shared_ptr<Consequence> CoreTrailSolver::new_consequence(std::optional<Weight> weight) {
    Weight w = weight.has_value() ? *weight : minw_;
    auto c = lit_to_consequence_.new_consequence(w, original_core_);
    for (int l : original_core_) {
        lit_to_consequence_.add(l, c);
    }
    return c;
}

void CoreTrailSolver::filter_assumps() {
    if (garbage_.empty())
        return;

    // Few literals are removed from long lists.  Marking them avoids a hash
    // table lookup for every literal which stays.  Callers still use 'marks_'.
    garbage_marks_.clear();
    for (int l : garbage_)
        garbage_marks_.insert(l);
    auto remove_garbage = [this](std::vector<int>& lits) {
        lits.erase(std::remove_if(lits.begin(), lits.end(),
                                  [this](int l) { return garbage_marks_.contains(l); }),
                   lits.end());
    };
    remove_garbage(sels_);
    remove_garbage(sums_);

    for (int l : garbage_) {
        auto ib = bnds_.find(l);
        if (ib != bnds_.end()) {
            bnds_history_[l] = ib->second;
            bnds_.erase(ib);
        }
        wght_.erase(l);
    }

    remove_garbage(wght_order_);

    for (int l : garbage_) {
        sels_set_.erase(l);
    }

    garbage_.clear();
}

void CoreTrailSolver::dedup(std::vector<int>* lits) const {
    marks_.clear();
    lits->erase(std::remove_if(lits->begin(), lits->end(),
                               [this](int l) { return !marks_.insert(l); }),
                lits->end());
}

void CoreTrailSolver::normalize_active_objective_assumptions() {
    dedup(&sels_);
    dedup(&sums_);
    sels_set_.clear();
    sels_set_.insert(sels_.begin(), sels_.end());
}

bool CoreTrailSolver::remove_contradictory_objective_assumptions() {
    auto remove_weight = [&](int lit, Weight delta, const std::shared_ptr<Consequence>& c) {
        if (delta <= 0)
            return;
        auto it = wght_.find(lit);
        if (it == wght_.end() || it->second < delta) {
            throw std::runtime_error(
                "remove_contradictory_objective_assumptions: bad weight delta");
        }

        c->wdelta[lit] -= delta;

        if (it->second == delta) {
            garbage_.insert(lit);
            c->removed_lits.push_back(lit);
        } else {
            it->second -= delta;
            if (done_ != -1 && levl_ >= 0 && levl_ < static_cast<int>(blop_.size()) &&
                it->second < blop_[levl_]) {
                wstr_[it->second].push_back(lit);
            }
        }
    };

    // Soft activation, relaxation and filtering maintain these lists.
    // Query initialization normalizes after incremental weight changes.
#ifndef NDEBUG
    const std::unordered_set<int> selectors(sels_.begin(), sels_.end());
    const std::unordered_set<int> sums(sums_.begin(), sums_.end());
    assert(selectors.size() == sels_.size() && selectors == sels_set_);
    assert(sums.size() == sums_.size());
#endif
    LiteralMarks& base = impossible_marks_;
    LiteralMarks& active = marks_;
    base.reset(assumptions_);
    for (int l : impossible_lits_)
        base.insert(l);
    active.clear();

    bool found = false;
    for (const auto* lits : {&sels_, &sums_}) {
        for (int l : *lits) {
            if (base.contains(l))
                continue;
            found = found || base.contains(-l) || active.contains(-l);
            active.insert(l);
        }
    }
    if (!found)
        return true;

    // Removing one contradiction creates no other, so one pass over each kind
    // finds them all, and the lists are filtered once.
    garbage_.clear();
    // Case 1: complementary active objective pair l and -l (objective-only).
    // Revisit the original lists in order only on a hit. They stay intact
    // until filter_assumps(), and active excludes literals in the base.
    for (const auto* lits : {&sels_, &sums_}) {
        for (int l : *lits) {
            if (l > 0 || !active.contains(l) || !active.contains(-l))
                continue;
            const Weight minw = weight_min(wght_.at(l), wght_.at(-l));
            original_core_ = {l, -l};
            const auto c = new_consequence(minw);
            cost_ += minw;
            remove_weight(l, minw, c);
            remove_weight(-l, minw, c);
        }
    }
    original_core_.clear();
    filter_assumps();

    // Case 2: base literal l falsifies objective literal -l.
    // The order of this set fixes the order of the recorded cores.
    std::unordered_set<int> base_order;
    base_order.reserve(assumptions_.size() + impossible_lits_.size());
    base_order.insert(assumptions_.begin(), assumptions_.end());
    base_order.insert(impossible_lits_.begin(), impossible_lits_.end());
    for (int l : base_order) {
        const int obj = -l;
        if (!active.contains(obj))
            continue;
        const auto iw = wght_.find(obj);
        if (iw == wght_.end())
            continue; // already removed with its complement
        const Weight w = iw->second;
        original_core_ = {l, obj};
        const auto c = new_consequence(w);
        cost_ += w;
        remove_weight(obj, w, c);
    }
    original_core_.clear();
    filter_assumps();
    return true;
}

Weight CoreTrailSolver::disable_old_consequences() {
    std::unordered_set<int> conflicting_lits;
    for (const auto& kv : transition_weights_)
        conflicting_lits.insert(kv.first);
    std::unordered_set<int> cur_ass(assumptions_.begin(), assumptions_.end());
    for (int l : last_assumptions_) {
        if (cur_ass.find(l) == cur_ass.end()) {
            conflicting_lits.insert(l);
        }
    }
    for (int l : assumptions_) {
        conflicting_lits.insert(-l);
    }
    std::unordered_set<int> new_lits = conflicting_lits;

    std::unordered_map<int, std::shared_ptr<Consequence>> consequences_to_disable;
    bool stable = false;
    while (!stable) {
        stable = true;
        std::unordered_set<int> left_to_mark = std::move(new_lits);
        new_lits.clear();

        for (int l : left_to_mark) {
            const std::vector<std::shared_ptr<Consequence>>* cons = lit_to_consequence_.get(l);
            if (cons == nullptr)
                continue;
            for (const auto& consequence : *cons) {
                if (!consequence)
                    continue;
                if (consequences_to_disable.find(consequence->counter) !=
                    consequences_to_disable.end()) {
                    continue;
                }
                consequences_to_disable.emplace(consequence->counter, consequence);
                stable = false;

                for (int added_lit : consequence->added_lits) {
                    if (conflicting_lits.insert(added_lit).second) {
                        new_lits.insert(added_lit);
                    }
                }
                for (const auto& wd : consequence->wdelta) {
                    if (wd.second < 0) {
                        int removed_lit = wd.first;
                        if (conflicting_lits.insert(removed_lit).second) {
                            new_lits.insert(removed_lit);
                        }
                    }
                }
            }
        }
    }

    Weight max_weight = 0;
    if (consequences_to_disable.empty())
        return max_weight;

    std::vector<std::shared_ptr<Consequence>> sorted;
    sorted.reserve(consequences_to_disable.size());
    for (const auto& kv : consequences_to_disable)
        sorted.push_back(kv.second);
    std::sort(sorted.begin(), sorted.end(),
              [](const std::shared_ptr<Consequence>& a, const std::shared_ptr<Consequence>& b) {
                  return a->counter > b->counter;
              });

    // Many consequences may be rolled back at once, e.g. when the objective is
    // replaced. Edit the lists without rescanning them for each consequence.
    LiteralListEditor sels(sels_), sums(sums_), weight_order(wght_order_);
    std::unordered_set<int> all_added;

    for (const auto& consequence : sorted) {
        if (!consequence->added_lits.empty()) {
            for (int l : consequence->added_lits) {
                sels.erase(l);
                sums.erase(l);
                sels_set_.erase(l);
                all_added.insert(l);
            }
        }

        for (int l : consequence->removed_lits) {
            if (all_sels_.find(l) != all_sels_.end() ||
                transition_weights_.find(l) != transition_weights_.end()) {
                if (sels_set_.insert(l).second)
                    sels.push_unique(l);
            } else {
                if (!sums.contains(l)) {
                    sums.push_unique(l);
                    if (bnds_.find(l) == bnds_.end()) {
                        auto ih = bnds_history_.find(l);
                        if (ih == bnds_history_.end()) {
                            throw std::runtime_error(
                                "disable_old_consequences: missing bound history for restored sum");
                        }
                        bnds_[l] = ih->second;
                        bnds_history_.erase(ih);
                    }
                    if (tobj_.find(l) == tobj_.end()) {
                        throw std::runtime_error(
                            "disable_old_consequences: missing totalizer object for restored sum");
                    }
                    if (swgt_.find(l) == swgt_.end()) {
                        throw std::runtime_error(
                            "disable_old_consequences: missing swgt for restored sum");
                    }
                }
            }
        }

        cost_ -= consequence->weight;

        for (const auto& wd : consequence->wdelta) {
            int l = wd.first;
            Weight delta = wd.second;
            auto iw = wght_.find(l);
            if (iw != wght_.end()) {
                iw->second -= delta;
                max_weight = weight_max(max_weight, iw->second);
                if (iw->second < 0) {
                    throw std::runtime_error(
                        "disable_old_consequences: negative weight after rollback");
                }
                if (iw->second == 0) {
                    wght_.erase(iw);
                    weight_order.erase(l);
                }
            } else {
                if (!(delta < 0)) {
                    throw std::runtime_error("disable_old_consequences: expected negative delta "
                                             "when re-adding missing weight");
                }
                wght_[l] = -delta;
                weight_order.push_unique(l);
                max_weight = weight_max(max_weight, wght_.at(l));
            }
        }

        for (int l : consequence->created_sum_deltas) {
            bnds_.erase(l);
            tobj_.erase(l);
            lit_to_totalizerid_.erase(l);
            auto is = swgt_.find(l);
            if (is == swgt_.end()) {
                throw std::runtime_error(
                    "disable_old_consequences: missing swgt for created_sum_deltas literal");
            }
            swgt_.erase(is);
        }
    }

    sels.finish();
    sums.finish();
    weight_order.finish();
    remove_all(&impossible_lits_, all_added);

    std::vector<int> to_remove;
    to_remove.reserve(sorted.size());
    for (const auto& c : sorted)
        to_remove.push_back(c->counter);
    lit_to_consequence_.bulk_remove(to_remove);

    for (int l : sels_) {
        auto iw = wght_.find(l);
        if (iw == wght_.end() || iw->second <= 0) {
            throw std::runtime_error(
                "disable_old_consequences: selector is not active with positive weight");
        }
        if (original_wght_.find(l) == original_wght_.end()) {
            throw std::runtime_error("disable_old_consequences: selector missing original weight");
        }
    }
    for (int l : sums_) {
        auto iw = wght_.find(l);
        if (iw == wght_.end() || iw->second <= 0) {
            throw std::runtime_error(
                "disable_old_consequences: sum is not active with positive weight");
        }
        if (swgt_.find(l) == swgt_.end())
            throw std::runtime_error("disable_old_consequences: sum missing swgt");
        if (tobj_.find(l) == tobj_.end())
            throw std::runtime_error("disable_old_consequences: sum missing tobj");
        if (bnds_.find(l) == bnds_.end())
            throw std::runtime_error("disable_old_consequences: sum missing bound");
    }
    for (int l : wght_order_) {
        auto it = wght_.find(l);
        if (it == wght_.end())
            continue;
        if (it->second <= 0)
            throw std::runtime_error(
                "disable_old_consequences: non-positive weight after rollback");
    }

    if (core_replay_ > 0 && !sorted.empty()) {
        std::sort(sorted.begin(), sorted.end(),
                  [](const std::shared_ptr<Consequence>& a, const std::shared_ptr<Consequence>& b) {
                      return a->counter < b->counter;
                  });
        std::vector<std::vector<int>> core_epoch;
        core_epoch.reserve(sorted.size());
        for (const auto& c : sorted) {
            core_epoch.push_back(c->core);
            dedup(&core_epoch.back());
        }
        if (core_history_.size() >= static_cast<size_t>(core_replay_)) {
            core_history_.pop_front();
        }
        core_history_.push_back(std::move(core_epoch));
    }

    return max_weight;
}

bool CoreTrailSolver::redo_conflicting_assumptions() {
    if (core_replay_ <= 0 || core_history_.empty())
        return true;

    LiteralMarks base_set;
    std::size_t base_size = 0;
    const auto collect_base = [&] {
        base_set.clear();
        base_size = 0;
        for (const auto* lits : {&assumptions_, &sels_, &sums_, &impossible_lits_})
            for (int l : *lits)
                base_size += base_set.insert(l);
    };
    collect_base();

    for (auto epoch_it = core_history_.rbegin(); epoch_it != core_history_.rend(); ++epoch_it) {
        auto& epoch = *epoch_it;
        for (size_t i = 0; i < epoch.size(); ++i) {
            auto& core = epoch[i];
            if (core.empty())
                continue;

            bool could_core_happen = core.size() <= base_size;
            if (could_core_happen) {
                for (int l : core) {
                    if (!base_set.contains(l)) {
                        could_core_happen = false;
                        break;
                    }
                }
            }
            if (!could_core_happen)
                continue;

            original_core_ = core;
            CoreSplit split = split_core_assumptions(original_core_);
            sels_ass_ = std::move(split.sels_ass);
            core_ = std::move(split.reduced_core);
            sels_impossible_ = std::move(split.impossible_soft);

            if (core_.empty()) {
                original_core_.clear();
                core_.clear();
                sels_ass_.clear();
                return false;
            }

            handle_core(false);
            if (!process_core())
                return false;

            original_core_.clear();
            core_.clear();
            sels_ass_.clear();

            collect_base();

            core.clear();
        }
    }

    return true;
}

bool CoreTrailSolver::preprocess_unit_cores_from_base() {
    if (stop_or_interrupted())
        return false;
    std::vector<int> base = assumptions_;
    append_all(&base, impossible_lits_);

    auto prop_res = sat_.prop_check(base, 2);
    bool st = prop_res.first;
    const std::vector<int>& props = prop_res.second;
    if (stop_or_interrupted())
        return false;
    if (!st) {
        return false;
    }

    std::vector<int> forced;
    for (int p : props) {
        int s = -p;
        if (sels_set_.find(s) != sels_set_.end())
            forced.push_back(s);
    }

    // Each forced selector is a core together with the base. Record them all,
    // then update the assumption lists once.
    if (!forced.empty()) {
        garbage_.clear();
        core_sums_.clear();
    }
    original_core_ = base;
    original_core_.push_back(0);
    for (int s : forced) {
        const auto iw = wght_.find(s);
        if (iw == wght_.end())
            continue;
        original_core_.back() = s;
        minw_ = iw->second;
        core_sels_ = {s};
        consequence_ = new_consequence();
        cost_ += minw_;
        relax_unit_core(s);
    }
    filter_assumps();

    original_core_.clear();
    sels_ass_.clear();
    core_.clear();
    sels_impossible_.clear();
    return true;
}

void CoreTrailSolver::init_wstr() {
    wstr_.clear();
    for (int l : wght_order_) {
        auto it = wght_.find(l);
        if (it == wght_.end())
            continue;
        wstr_[it->second].push_back(l);
    }

    blop_.clear();
    blop_.reserve(wstr_.size());
    for (const auto& kv : wstr_)
        blop_.push_back(kv.first);
    std::sort(blop_.begin(), blop_.end(), std::greater<Weight>());

    sdiv_ = blop_.empty() ? 0.0 : static_cast<double>(blop_.size()) / 2.0;
    done_ = 0;
}

void CoreTrailSolver::disable_strat_forever() {
    done_ = -1;
    levl_ = 0;

    std::vector<int> alive;
    for (int l : wght_order_) {
        auto it = wght_.find(l);
        if (it == wght_.end())
            continue;
        if (it->second > 0)
            alive.push_back(l);
    }

    std::unordered_set<int> imp(impossible_lits_.begin(), impossible_lits_.end());
    sels_.clear();
    sums_.clear();
    for (int l : alive) {
        if (imp.find(l) != imp.end())
            continue;
        if (original_wght_.find(l) != original_wght_.end())
            sels_.push_back(l);
        else
            sums_.push_back(l);
    }
    sels_set_.clear();
    sels_set_.insert(sels_.begin(), sels_.end());
}

void CoreTrailSolver::next_level() {
    if (levl_ >= static_cast<int>(blop_.size())) {
        levl_ = -1;
        return;
    }

    int div_str = (bstr_ >> 1) & 1;
    int clu_str = (bstr_ >> 2) & 1;

    std::vector<int> cluster;
    cluster.push_back(levl_);

    int n = static_cast<int>(blop_.size());

    std::vector<int> cnt(n, 0);
    for (int i = 0; i < n; ++i)
        cnt[i] = static_cast<int>(wstr_[blop_[i]].size());

    std::vector<std::int64_t> suf_cnt(n + 1, 0);
    std::vector<Weight> suf_sum(n + 1, 0);
    for (int i = n - 1; i >= 0; --i) {
        suf_cnt[i] = suf_cnt[i + 1] + cnt[i];
        suf_sum[i] = suf_sum[i + 1] + blop_[i] * cnt[i];
    }

    std::int64_t numc = 0;
    Weight sumc = 0;
    if (clu_str) {
        numc = cnt[levl_];
        sumc = blop_[levl_] * cnt[levl_];
    }

    while (levl_ < n - 1) {
        Weight wght = blop_[levl_];
        int start = levl_ + 1;
        if (start < 0) {
            start += n;
            if (start < 0)
                start = 0;
        } else if (start > n) {
            start = n;
        }

        std::int64_t numr = suf_cnt[start];
        Weight sumr = suf_sum[start];

        if (wght > sumr && sumr != 0)
            break;
        if (div_str && (n - levl_ - 1) > 0) {
            if (static_cast<double>(numr) / static_cast<double>(n - levl_ - 1) > sdiv_)
                break;
        }

        if (clu_str) {
            double left =
                std::fabs(wght.as_double() - sumc.as_double() / static_cast<double>(numc));
            double right =
                std::fabs(wght.as_double() - sumr.as_double() / static_cast<double>(numr));
            if (left > right) {
                levl_ = cluster.back();
                break;
            }
            cluster.push_back(levl_);
            numc += cnt[levl_];
            sumc += blop_[levl_] * cnt[levl_];
        }

        levl_ += 1;
    }
}

int CoreTrailSolver::activate_clauses(int beg) {
    int end = std::min(levl_ + 1, static_cast<int>(blop_.size()));
    std::unordered_set<int> active_sums(sums_.begin(), sums_.end());

    for (int l = beg; l < end; ++l) {
        const auto& candidates = wstr_[blop_[l]];
        for (int sel : candidates) {
            auto iw = wght_.find(sel);
            if (iw == wght_.end())
                continue;
            if (iw->second != blop_[l])
                continue;

            if (original_wght_.find(sel) != original_wght_.end()) {
                if (sels_set_.insert(sel).second)
                    sels_.push_back(sel);
            } else {
                if (active_sums.insert(sel).second)
                    sums_.push_back(sel);
            }
        }
    }
    return end;
}

void CoreTrailSolver::finish_level() {
    throw std::runtime_error("Hardening is not supported in incremental MaxSAT");
}

int CoreTrailSolver::am1_get_or_create_selector(const std::vector<int>& clique) {
    std::vector<int> key = clique;
    std::sort(key.begin(), key.end());
    auto it = am1_sel_cache_.find(key);
    if (it != am1_sel_cache_.end())
        return it->second;

    int sel = ++pool_top_;
    am1_sel_cache_.emplace(std::move(key), sel);

    std::vector<int> cl;
    cl.reserve(clique.size() + 1);
    for (int l : clique)
        cl.push_back(-l);
    cl.push_back(-sel);
    (void)sat_.add_clause(cl);
    all_sels_.insert(sel);
    return sel;
}

// Leaves two list updates to adapt_am1(), which does them once for all cliques:
// spent literals stay in garbage_, and literals that drop below the current
// stratum are added to 'deactivated'. The cliques of one call are disjoint.
void CoreTrailSolver::process_am1(std::vector<int> am1, std::unordered_set<int>& deactivated) {
    std::optional<Weight> cur_lvl_w = std::nullopt;
    if (done_ != -1 && levl_ >= 0 && levl_ < static_cast<int>(blop_.size())) {
        cur_lvl_w = blop_[levl_];
    }

    while (am1.size() > 1U) {
        minw_ = wght_.at(am1[0]);
        for (int l : am1)
            minw_ = weight_min(minw_, wght_.at(l));
        int b = static_cast<int>(am1.size()) - 1;

        Weight penalty = minw_ * b;
        cost_ += penalty;

        original_core_ = am1;
        consequence_ = new_consequence(penalty);
        consequence_->is_clique = true;

        core_sels_ = am1;
        process_sels(&deactivated);

        std::vector<int> am1_new;
        for (int l : am1)
            if (garbage_.find(l) == garbage_.end())
                am1_new.push_back(l);
        am1.swap(am1_new);

        int selv = am1_get_or_create_selector(rels_);

        if (original_wght_.find(selv) == original_wght_.end())
            original_wght_[selv] = minw_;
        set_weight(selv, minw_);

        if (consequence_) {
            consequence_->added_lits.push_back(selv);
            consequence_->wdelta[selv] = minw_;
        }

        if (done_ != -1)
            wstr_[minw_].push_back(selv);

        if (!cur_lvl_w.has_value() || minw_ >= *cur_lvl_w) {
            if (sels_set_.find(selv) == sels_set_.end()) {
                sels_.push_back(selv);
                sels_set_.insert(selv);
            }
        }
    }

    if (done_ != -1 && cur_lvl_w.has_value()) {
        for (int l : am1) {
            auto iw = wght_.find(l);
            if (iw != wght_.end() && iw->second < *cur_lvl_w && sels_set_.erase(l) != 0) {
                wstr_[iw->second].push_back(l);
                deactivated.insert(l);
            }
        }
    }
}

bool CoreTrailSolver::adapt_am1() {
    // Sorted once complete. Entries of removed literals stay; 'degree' counts
    // the remaining ones.
    std::unordered_map<int, std::vector<int>> conns;
    std::vector<int> confl;

    std::vector<int> sels_snapshot = sels_;
    LiteralMarks& selectors = marks_;
    selectors.reset(sels_);
    for (int l1 : sels_snapshot) {
        if (stop_or_interrupted())
            return false;
        auto prop_res = sat_.prop_check({l1}, 2);
        bool st = prop_res.first;
        const std::vector<int>& props = prop_res.second;
        if (stop_or_interrupted())
            return false;

        if (st) {
            std::vector<int>* own = nullptr;
            for (int l2 : props) {
                if (selectors.contains(-l2)) {
                    if (own == nullptr)
                        own = &conns[l1];
                    own->push_back(-l2);
                    conns[-l2].push_back(l1);
                }
            }
        } else {
            confl.push_back(l1);
        }
    }

    if (!confl.empty()) {
        // Each literal is a core by itself. Record them all, then update the
        // assumption lists once.
        garbage_.clear();
        core_sums_.clear();
        for (int l : confl) {
            original_core_ = {l};
            core_ = {l};
            minw_ = wght_.at(l);
            core_sels_ = {l};
            consequence_ = new_consequence();
            cost_ += minw_;
            relax_unit_core(l);
        }
        filter_assumps();
    }

    LiteralMarks& conflicting = marks_;
    conflicting.reset(confl);
    std::unordered_map<int, std::size_t> degree;
    for (auto& [l, neighbours] : conns) {
        if (conflicting.contains(l))
            continue;
        neighbours.erase(std::remove_if(neighbours.begin(), neighbours.end(),
                                        [&](int x) { return conflicting.contains(x); }),
                         neighbours.end());
        std::sort(neighbours.begin(), neighbours.end());
        neighbours.erase(std::unique(neighbours.begin(), neighbours.end()), neighbours.end());
        if (!neighbours.empty())
            degree.emplace(l, neighbours.size());
    }

    int nof_am1 = 0;
    std::vector<int> len_am1;
    std::unordered_set<int> lits;
    for (const auto& kv : degree)
        lits.insert(kv.first);

    // Literals by current degree, then ID. A degree change pushes a new entry;
    // the old one is skipped when popped.
    using Entry = std::pair<std::size_t, int>;
    std::vector<Entry> entries;
    entries.reserve(lits.size());
    for (int l : lits)
        entries.emplace_back(degree.at(l), l);
    std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>> queue(
        std::greater<Entry>(), std::move(entries));

    garbage_.clear();
    std::unordered_set<int> deactivated;
    while (!lits.empty()) {
        const auto [seed_degree, seed] = queue.top();
        queue.pop();
        if (lits.find(seed) == lits.end() || degree.at(seed) != seed_degree)
            continue;
        std::vector<int> am1 = {seed};

        std::vector<Entry> neigh;
        for (int l : conns.at(seed))
            if (lits.find(l) != lits.end())
                neigh.emplace_back(degree.at(l), l);
        std::sort(neigh.begin(), neigh.end());

        for (const auto& [d, l] : neigh) {
            (void)d;
            const auto& own = conns.at(l);
            if (std::all_of(am1.begin() + 1, am1.end(), [&](int added) {
                    return std::binary_search(own.begin(), own.end(), added);
                }))
                am1.push_back(l);
        }

        for (int l : am1)
            lits.erase(l);
        // Conflicts are symmetric, so only the neighbours mention these literals.
        std::unordered_set<int> changed;
        for (int l : am1) {
            for (int neighbour : conns.at(l)) {
                if (lits.find(neighbour) != lits.end()) {
                    --degree.at(neighbour);
                    changed.insert(neighbour);
                }
            }
        }
        for (int l : changed)
            queue.emplace(degree.at(l), l);

        if (am1.size() > 1U) {
            itot_dag_.add_mutex_clique(am1);
            process_am1(am1, deactivated);
            nof_am1 += 1;
            len_am1.push_back(static_cast<int>(am1.size()));
        }
    }

    remove_all(&sels_, deactivated);
    filter_assumps();

    sels_set_.clear();
    sels_set_.insert(sels_.begin(), sels_.end());
    (void)nof_am1;
    (void)len_am1;
    return true;
}

bool CoreTrailSolver::trim_core() {
    for (int i = 0; i < trim_; ++i) {
        bool sat = sat_.solve(original_core_);
        if (sat) {
            throw std::runtime_error("trim_core: expected UNSAT under original_core assumptions");
        }
        if (stop_or_interrupted(true))
            return false;

        std::vector<int> new_core = sat_.get_core();
        if (new_core.size() == original_core_.size()) {
            break;
        }
        original_core_ = std::move(new_core);
    }
    return true;
}

bool CoreTrailSolver::minimize_core() {
    if (!minz_)
        return true;

    CoreSplit split = split_core_assumptions(original_core_);
    std::vector<int> sels_ass = std::move(split.sels_ass);
    std::vector<int> obj_core = std::move(split.reduced_core);
    std::vector<int> impossible_soft = std::move(split.impossible_soft);

    if (obj_core.size() > 1U) {
        std::sort(obj_core.begin(), obj_core.end(),
                  [this](int a, int b) { return wght_.at(a) < wght_.at(b); });

        sat_.set_conf_budget(1000);

        original_core_.clear();
        append_all(&original_core_, sels_ass);
        append_all(&original_core_, impossible_soft);
        append_all(&original_core_, obj_core);

        size_t i = 0;
        while (i < original_core_.size()) {
            std::vector<int> to_test = without_index(original_core_, i);

            SatResult st = sat_.solve_limited(to_test);
            if (st == SatResult::UNSAT) {
                original_core_ = std::move(to_test);
            } else if (st == SatResult::SAT) {
                ++i;
            } else {
                sat_.budget_off();
                if (stop_or_interrupted())
                    return false;
                // The conflict budget is only a minimization heuristic. Its
                // UNKNOWN result still leaves original_core_ as a valid core.
                break;
            }
        }

        sat_.budget_off();
    }
    return true;
}

void CoreTrailSolver::handle_core(bool remember) {
    (void)remember;

    if (core_.empty()) {
        minw_ = 0;
        core_sels_.clear();
        core_sums_.clear();
        return;
    }

    Weight cur_min = 0;
    bool have_min = false;
    for (int l : core_) {
        auto it = wght_.find(l);
        if (it == wght_.end()) {
            std::ostringstream oss;
            oss << "handle_core: missing weight for core literal " << l;
            throw std::runtime_error(oss.str());
        }
        if (!have_min || it->second < cur_min) {
            cur_min = it->second;
            have_min = true;
        }
    }
    minw_ = cur_min;

    core_sels_.clear();
    core_sums_.clear();
    core_sels_.reserve(core_.size());
    core_sums_.reserve(core_.size());
    for (int l : core_) {
        if (sels_set_.find(l) != sels_set_.end()) {
            core_sels_.push_back(l);
        } else {
            core_sums_.push_back(l);
        }
    }
}

bool CoreTrailSolver::get_core(bool skip_heuristics) {
    original_core_ = sat_.get_core();
    consequence_ = nullptr;

    if (original_core_.empty()) {
        core_.clear();
        return false;
    }

    CoreSplit first = split_core_assumptions(original_core_);
    if (first.reduced_core.empty()) {
        core_.clear();
        return true;
    }

    if (!skip_heuristics) {
        if (!trim_core())
            return false;
        if (!minimize_core())
            return false;
    }

    CoreSplit second = split_core_assumptions(original_core_);
    sels_ass_ = std::move(second.sels_ass);
    core_ = std::move(second.reduced_core);
    sels_impossible_ = std::move(second.impossible_soft);
    if (core_.empty()) {
        return true;
    }

    handle_core(true);
    return true;
}

void CoreTrailSolver::process_sels(std::unordered_set<int>* deactivated) {
    rels_.clear();
    rels_.reserve(core_sels_.size());
    std::unordered_set<int> to_deactivate;

    for (int l : core_sels_) {
        if (!consequence_) {
            throw std::runtime_error("process_sels: consequence is not set");
        }
        consequence_->wdelta[l] = -minw_;
        if (wght_.at(l) == minw_) {
            garbage_.insert(l);
            consequence_->removed_lits.push_back(l);
        } else {
            wght_[l] -= minw_;
            if (done_ != -1 && levl_ >= 0 && levl_ < static_cast<int>(blop_.size()) &&
                wght_[l] < blop_[levl_]) {
                wstr_[wght_[l]].push_back(l);
                to_deactivate.insert(l);
            }
        }
        rels_.push_back(-l);
    }

    if (deactivated != nullptr) {
        for (int l : to_deactivate) {
            sels_set_.erase(l);
            deactivated->insert(l);
        }
        return;
    }
    if (!to_deactivate.empty()) {
        std::vector<int> new_sels;
        new_sels.reserve(sels_.size());
        for (int l : sels_) {
            if (to_deactivate.find(l) == to_deactivate.end())
                new_sels.push_back(l);
        }
        sels_.swap(new_sels);
        sels_set_.clear();
        sels_set_.insert(sels_.begin(), sels_.end());
    }
}

std::pair<TotTree*, int> CoreTrailSolver::update_sum(int assump) {
    auto it_t = tobj_.find(assump);
    if (it_t == tobj_.end()) {
        throw std::runtime_error("update_sum: missing totalizer object for assumption");
    }
    TotTree* t = it_t->second;

    auto it_b = bnds_.find(assump);
    if (it_b == bnds_.end()) {
        throw std::runtime_error("update_sum: missing bound for assumption");
    }
    int b = it_b->second + 1;

    ClauseSet delta;
    itot_increase(t, delta, static_cast<unsigned>(b), pool_top_);

    auto& clauses = delta.get_clauses();
    for (const auto& cl : clauses) {
        (void)sat_.add_clause(cl.data(), cl.size());
    }

    return {t, b};
}

void CoreTrailSolver::set_bound(TotTree* tobj, int rhs, std::optional<Weight> weight,
                                ItotDag::KeyId totalizer_id) {
    Weight w = weight.has_value() ? *weight : minw_;

    int lit = -tobj->vars[static_cast<size_t>(rhs)];

    auto ib = bnds_.find(lit);
    if (ib != bnds_.end()) {
        if (ib->second != rhs)
            throw std::runtime_error("set_bound: inconsistent bound for existing literal");
        if (tobj_[lit] != tobj)
            throw std::runtime_error("set_bound: inconsistent totalizer object for literal");
        if (lit_to_totalizerid_[lit] != totalizer_id)
            throw std::runtime_error("set_bound: inconsistent totalizer id");
        if (swgt_.find(lit) == swgt_.end() || swgt_.at(lit) != w)
            throw std::runtime_error("set_bound: inconsistent split weight");
        if (wght_.find(lit) == wght_.end())
            throw std::runtime_error("set_bound: reactivating dead bound layer");
    } else {
        tobj_[lit] = tobj;
        bnds_[lit] = rhs;
        lit_to_totalizerid_[lit] = totalizer_id;
        set_weight(lit, w);
        swgt_[lit] = w;

        if (consequence_) {
            consequence_->wdelta[lit] = w;
            consequence_->created_sum_deltas.push_back(lit);
        }
    }

    if (!contains_lit(sums_, lit)) {
        sums_.push_back(lit);
        if (consequence_)
            consequence_->added_lits.push_back(lit);
    }
}

void CoreTrailSolver::process_sums() {
    std::unordered_set<int> to_deactivate;
    for (int l : core_sums_) {
        if (!consequence_) {
            throw std::runtime_error("process_sums: consequence is not set");
        }

        consequence_->wdelta[l] = -minw_;
        if (wght_.at(l) == minw_) {
            garbage_.insert(l);
            consequence_->removed_lits.push_back(l);
        } else {
            wght_[l] -= minw_;
            if (done_ != -1 && levl_ >= 0 && levl_ < static_cast<int>(blop_.size()) &&
                wght_[l] < blop_[levl_]) {
                wstr_[wght_[l]].push_back(l);
                to_deactivate.insert(l);
            }
        }

        auto [t, b] = update_sum(l);

        if (b < static_cast<int>(t->vars.size())) {
            int lnew = -t->vars[static_cast<size_t>(b)];
            if (swgt_.find(lnew) == swgt_.end()) {
                auto it_tid = lit_to_totalizerid_.find(l);
                if (it_tid == lit_to_totalizerid_.end()) {
                    throw std::runtime_error(
                        "process_sums: missing totalizer id for core sum assumption");
                }
                set_bound(t, b, swgt_.at(l), it_tid->second);
            }
        }

        rels_.push_back(-l);
    }

    if (!to_deactivate.empty()) {
        std::vector<int> new_sums;
        new_sums.reserve(sums_.size());
        for (int l : sums_) {
            if (to_deactivate.find(l) == to_deactivate.end())
                new_sums.push_back(l);
        }
        sums_.swap(new_sums);
    }
}

std::pair<TotTree*, ItotDag::KeyId> CoreTrailSolver::create_sum() {
    const int bound = 1;
    ClauseSet delta;
    auto result = itot_dag_.build_counter(rels_, static_cast<unsigned>(bound),
                                          exploit_overlap_ ? DAG_OVERLAP_EXPLOIT : DAG_OVERLAP_NONE,
                                          pool_top_, pending_clauses_, delta);
    TotTree* t = result.root;
    if (t == nullptr) {
        throw std::runtime_error("create_sum: empty totalizer");
    }

    ItotDag::KeyId totalizer_id = result.key;

    // Every core sum contributes its negation to this counter. Keep the
    // metadata check without constructing unused flattened provenance.
    for (int l : core_sums_) {
        if (lit_to_totalizerid_.find(l) == lit_to_totalizerid_.end()) {
            throw std::runtime_error("create_sum: missing totalizer id for reused sum literal");
        }
    }

    auto& clauses = delta.get_clauses();
    for (const auto& cl : clauses) {
        (void)sat_.add_clause(cl.data(), cl.size());
    }
    return {t, totalizer_id};
}

bool CoreTrailSolver::exhaust_core(TotTree* tobj, ItotDag::KeyId totalizer_id) {
    // process_sums() appends to rels_ while the counter's inputs stay fixed.
    const size_t input_count = rels_.size();
    set_bound(tobj, 1, std::nullopt, totalizer_id);
    std::vector<int> base = assumptions_;
    append_all(&base, impossible_lits_);

    for (int b = 1; b < static_cast<int>(input_count); ++b) {
        int lit = -tobj->vars[static_cast<size_t>(b)];

        std::vector<int> q;
        q.reserve(base.size() + 1U);
        q.push_back(lit);
        append_all(&q, base);
        dedup(&q);

        if (sat_.solve(q)) {
            set_bound(tobj, b, std::nullopt, totalizer_id);
            filter_assumps();
            consequence_ = nullptr;
            return true;
        }
        if (stop_or_interrupted(true)) {
            // The current probe has not committed a new MaxSAT
            // transformation.  Keep the already encoded relaxation and let
            // ordinary OLL continue on the next call.
            return true;
        }

        if (!get_core(true) || core_.empty())
            return false;

        cost_ += minw_;
        consequence_ = new_consequence(minw_);

        process_sums();
        filter_assumps();
    }

    for (size_t i = 0; i < input_count; ++i) {
        const int relv = rels_[i];
        impossible_lits_.push_back(relv);
        if (consequence_)
            consequence_->added_lits.push_back(relv);
    }

    consequence_ = nullptr;
    return true;
}

// The selector l alone is a core: assume its negation from now on. The caller
// has created the consequence and calls filter_assumps().
void CoreTrailSolver::relax_unit_core(int l) {
    impossible_lits_.push_back(-l);
    consequence_->added_lits.push_back(-l);
    consequence_->removed_lits.push_back(l);
    consequence_->wdelta[l] = -minw_;
    garbage_.insert(l);
}

bool CoreTrailSolver::process_core() {
    consequence_ = new_consequence();
    cost_ += minw_;

    garbage_.clear();

    if (core_sels_.size() != 1U || !core_sums_.empty()) {
        process_sels();
        process_sums();

        if (rels_.size() > 1U) {
            std::unordered_set<int> uniq(rels_.begin(), rels_.end());
            if (uniq.size() != rels_.size()) {
                throw std::runtime_error(
                    "process_core: duplicate relaxation literals in non-unit core");
            }

            if (rels_.size() == 2U && rels_[0] == -rels_[1]) {
                if (core_.size() != 2U || core_[0] != -core_[1]) {
                    throw std::runtime_error(
                        "process_core: complementary rels from non-complementary core");
                }

                filter_assumps();
                return true;
            }

            auto [t, totalizer_id] = create_sum();

            if (!exhaust_) {
                int b = 1;
                set_bound(t, b, minw_, totalizer_id);
            } else {
                if (!exhaust_core(t, totalizer_id)) {
                    // The initial core's consequence is already recorded.
                    // Complete its pending removals even if exhaustion
                    // discovers hard UNSAT, so later rollback is exact.
                    filter_assumps();
                    return false;
                }
            }
        }
    } else {
        relax_unit_core(core_sels_[0]);
    }

    filter_assumps();
    return true;
}

bool CoreTrailSolver::compute_(bool run_pre) {
    int i = 0;
    ensure_backend_synced();
    if (stop_or_interrupted())
        return false;

    if (run_pre) {
        Weight max_updated_weight = disable_old_consequences();
        (void)max_updated_weight;

        apply_transition_weights();
        normalize_active_objective_assumptions();

        if (!remove_contradictory_objective_assumptions())
            return false;

        i = 1;
        ensure_backend_synced();
        if (!remove_contradictory_objective_assumptions())
            return false;

        std::vector<int> boot_assumps;
        boot_assumps.reserve(assumptions_.size() + impossible_lits_.size());
        append_all(&boot_assumps, assumptions_);
        append_all(&boot_assumps, impossible_lits_);
        dedup(&boot_assumps);

        if (!sat_.solve(boot_assumps)) {
            if (stop_or_interrupted(true))
                return false;
            return false;
        }
        publish_candidate();
        if (stop_or_interrupted(true))
            return false;
    }

    if (adapt_) {
        if (!preprocess_unit_cores_from_base())
            return false;
        if (!adapt_am1())
            return false;
    }

    bool is_sat = redo_conflicting_assumptions();
    if (stop_or_interrupted())
        return false;
    if (!is_sat) {
        return false;
    }

    i += 1;

    std::vector<int> loop_assumps;
    while (true) {
        if (stop_or_interrupted())
            return false;
        if (!remove_contradictory_objective_assumptions())
            return false;
        loop_assumps.clear();
        loop_assumps.reserve(assumptions_.size() + sels_.size() + sums_.size() +
                             impossible_lits_.size());
        append_all(&loop_assumps, assumptions_);
        append_all(&loop_assumps, sels_);
        append_all(&loop_assumps, sums_);
        append_all(&loop_assumps, impossible_lits_);
        dedup(&loop_assumps);

        if (sat_.solve(loop_assumps)) {
            publish_candidate();
            if (stop_or_interrupted(true))
                return false;
            return true;
        }
        if (stop_or_interrupted(true))
            return false;

        i += 1;
        (void)i;

        if (!get_core(false))
            return false;
        if (core_.empty()) {
            return false;
        }

        if (!process_core())
            return false;
    }
}

bool CoreTrailSolver::compute_base(const std::vector<int>& assumptions) {
    if (stop_or_interrupted())
        return false;
    assumptions_.clear();
    assumptions_.reserve(assumptions.size());
    for (int a : assumptions) {
        assumptions_.push_back(map_extlit(a));
    }
    if (enumeration_guard_ != 0)
        assumptions_.push_back(enumeration_guard_);
    dedup(&assumptions_);

    neg_ass_.clear();
    neg_ass_.reserve(assumptions_.size());
    for (int l : assumptions_)
        neg_ass_.push_back(-l);

    bool res = compute_(true);

    last_assumptions_ = assumptions_;
    if (interrupted_last_solve_) {
        return false;
    }
    if (res) {
        model_ = dense_model(external_values());
        optimization_complete_ = true;
        terminal_status_ = SolveStatus::OPTIMUM;
        status_ = SolveStatus::OPTIMUM;
        return true;
    }

    model_.clear();
    optimization_complete_ = true;
    terminal_status_ = SolveStatus::UNSAT;
    status_ = SolveStatus::UNSAT;
    return false;
}

bool CoreTrailSolver::begin_optimization(const std::vector<int>& assumptions) {
    if (stop_or_interrupted())
        return false;
    num_calls_ += 1;
    if (num_calls_ > 1 && !full_stratified_) {
        disable_strat_forever();
        return compute_base(assumptions);
    }

    assumptions_.clear();
    assumptions_.reserve(assumptions.size());
    for (int a : assumptions)
        assumptions_.push_back(map_extlit(a));
    if (enumeration_guard_ != 0)
        assumptions_.push_back(enumeration_guard_);
    dedup(&assumptions_);

    neg_ass_.clear();
    neg_ass_.reserve(assumptions_.size());
    for (int l : assumptions_)
        neg_ass_.push_back(-l);

    Weight max_updated_weight = disable_old_consequences();

    apply_transition_weights();
    normalize_active_objective_assumptions();

    if (!remove_contradictory_objective_assumptions())
        return false;

    ensure_backend_synced();
    // The first objective query can establish feasibility for a fresh solve.
    // Later solve sessions still establish a base model before reusing cores.
    const bool defer_feasibility =
        num_calls_ == 1 && assumptions_.empty() && impossible_lits_.empty() && !wght_.empty();
    if (!defer_feasibility) {
        std::vector<int> boot = assumptions_;
        append_all(&boot, impossible_lits_);
        dedup(&boot);
        if (!sat_.solve(boot)) {
            if (stop_or_interrupted(true)) {
                last_assumptions_ = assumptions_;
                model_.clear();
                return false;
            }
            last_assumptions_ = assumptions_;
            model_.clear();
            optimization_complete_ = true;
            terminal_status_ = SolveStatus::UNSAT;
            status_ = SolveStatus::UNSAT;
            return false;
        }
        publish_candidate();
    }

    init_wstr();
    sels_.clear();
    sels_set_.clear();
    sums_.clear();
    levl_ = 0;

    if (max_updated_weight > 0) {
        for (int i = 0; i < static_cast<int>(blop_.size()); ++i) {
            if (blop_[i] <= max_updated_weight) {
                levl_ = i;
                break;
            }
        }
    }

    optimization_started_ = true;
    return continue_optimization();
}

bool CoreTrailSolver::continue_optimization() {
    if (!optimization_started_) {
        throw std::logic_error("continue_optimization without an active CoreTrail session");
    }
    if (optimization_complete_) {
        if (terminal_status_ == SolveStatus::OPTIMUM)
            restore_incumbent();
        status_ = terminal_status_;
        return terminal_status_ == SolveStatus::OPTIMUM;
    }

    if (done_ == 0 && levl_ != -1) {
        next_level();
    }

    if (done_ != -1 && levl_ != -1) {
        while (levl_ != -1 && (level_active_ || done_ < static_cast<int>(blop_.size()))) {
            if (!level_active_) {
                done_ = activate_clauses(done_);
                level_active_ = true;
            }
            if (!remove_contradictory_objective_assumptions()) {
                last_assumptions_ = assumptions_;
                return false;
            }

            if (!compute_(false)) {
                last_assumptions_ = assumptions_;
                if (interrupted_last_solve_) {
                    return false;
                }
                model_.clear();
                optimization_complete_ = true;
                terminal_status_ = SolveStatus::UNSAT;
                status_ = SolveStatus::UNSAT;
                return false;
            }
            if (stop_or_interrupted()) {
                last_assumptions_ = assumptions_;
                return false;
            }

            level_active_ = false;
            // During a query weight buckets only grow. Appending selectors
            // to existing buckets leaves the sorted level keys unchanged.
            if (blop_.size() != wstr_.size()) {
                blop_.clear();
                for (const auto& kv : wstr_)
                    blop_.push_back(kv.first);
                std::sort(blop_.begin(), blop_.end(), std::greater<Weight>());
            }

            if (done_ < static_cast<int>(blop_.size())) {
                if (hard_)
                    finish_level();
                levl_ += 1;
                next_level();
            }
        }
    } else if (done_ == -1) {
        throw std::runtime_error("Enumeration not tested in stratified RC2");
    }

    for (int l : sels_) {
        auto iw = wght_.find(l);
        if (iw == wght_.end() || iw->second <= 0) {
            throw std::runtime_error(
                "All soft clauses should be active at end of stratified compute");
        }
    }
    for (int l : sums_) {
        auto iw = wght_.find(l);
        if (iw == wght_.end() || iw->second <= 0) {
            throw std::runtime_error(
                "All soft clauses should be active at end of stratified compute");
        }
    }
    const std::unordered_set<int> active_sums(sums_.begin(), sums_.end());
    for (int l : wght_order_) {
        auto it = wght_.find(l);
        if (it == wght_.end())
            continue;
        if (it->second <= 0)
            throw std::runtime_error("All weights should be positive at end of stratified compute");
        if (sels_set_.find(l) == sels_set_.end() && active_sums.find(l) == active_sums.end()) {
            throw std::runtime_error("All weights should correspond to active soft clauses at end "
                                     "of stratified compute");
        }
    }

    model_ = dense_model(external_values());
    optimization_complete_ = true;
    terminal_status_ = SolveStatus::OPTIMUM;
    status_ = SolveStatus::OPTIMUM;
    last_assumptions_ = assumptions_;
    return true;
}

bool CoreTrailSolver::compute(const std::vector<int>& assumptions) {
    if (optimization_complete_) {
        if (terminal_status_ == SolveStatus::OPTIMUM)
            restore_incumbent();
        status_ = terminal_status_;
        return terminal_status_ == SolveStatus::OPTIMUM;
    }
    if (stop_or_interrupted())
        return false;
    if (optimization_started_)
        return continue_optimization();
    return begin_optimization(assumptions);
}

void CoreTrailSolver::add_hard_clause(const std::vector<int>& clause) {
    ensure_open("add_hard_clause");
    std::vector<int> mapped;
    mapped.reserve(clause.size());
    for (int l : clause) {
        if (l == 0) {
            throw std::invalid_argument("0 cannot be in clause");
        }
        mapped.push_back(map_extlit(l));
    }
    queue_clause(std::move(mapped));
    mark_query_dirty();
}

void CoreTrailSolver::add_clause(const std::vector<int>& clause, std::optional<Weight> weight) {
    ensure_open("add_clause");
    for (int l : clause) {
        if (l == 0) {
            throw std::invalid_argument("0 cannot be in clause");
        }
    }

    if (!weight.has_value() || *weight == 0) {
        add_hard_clause(clause);
        return;
    }
    if (clause.empty()) {
        throw std::invalid_argument("soft clause cannot be empty");
    }

    objective_.validate_weight(0, *weight, false);
    std::vector<int> mapped;
    mapped.reserve(clause.size());
    for (int l : clause) {
        mapped.push_back(map_extlit(l));
    }

    int selv = mapped.front();
    const std::vector<int> objective_clause = clause;
    if (mapped.size() > 1) {
        selv = ++pool_top_;
        s2cl_[selv] = mapped;
        mapped.push_back(-selv);
        queue_clause(std::move(mapped));
        objective_.add_clause(selv, objective_clause, *weight);
    } else {
        objective_.add_unit(selv, clause.front(), *weight);
    }

    if (all_sels_.find(selv) != all_sels_.end()) {
        // WCNF may contain repeated unit soft clauses. They represent distinct
        // objective terms, so combine their weights on the shared literal.
        // Incremental replacement remains the responsibility of set_soft().
        if (mapped.size() != 1U) {
            throw std::invalid_argument("selector already exists");
        }
        // The working weight may already have been split by a core. Queue
        // the new objective weight so dependent consequences are undone
        // before it is installed, just as for set_soft().
        const Weight combined = objective_.unit_weight(selv);
        if (combined == original_wght_.at(selv)) {
            transition_weights_.erase(selv);
        } else {
            transition_weights_[selv] = combined;
        }
        mark_query_dirty();
        return;
    }

    sels_.push_back(selv);
    sall_.push_back(selv);
    sels_set_.insert(selv);
    all_sels_.insert(selv);
    set_weight(selv, *weight);
    original_wght_[selv] = *weight;
    smap_[selv] = static_cast<int>(sels_.size()) - 1;
    mark_query_dirty();
}

void CoreTrailSolver::set_soft(int lit, Weight weight) {
    ensure_open("set_soft");
    if (weight < 0) {
        throw std::invalid_argument("weight must be positive");
    }
    const auto mapped = e2i_.find(std::abs(lit));
    const int existing = mapped == e2i_.end() ? 0 : (lit > 0 ? mapped->second : -mapped->second);
    objective_.validate_weight(existing, weight, true);
    int lint = map_extlit(lit);
    if (all_sels_.find(lint) != all_sels_.end()) {
        auto it = original_wght_.find(lint);
        Weight ow = (it == original_wght_.end()) ? 0 : it->second;
        if (weight == ow) {
            transition_weights_.erase(lint);
        } else {
            transition_weights_[lint] = weight;
        }
        objective_.set_unit(lint, lit, weight);
        if (weight != ow)
            mark_query_dirty();
        else
            forget_result(); // same query: a paused optimization can continue
        return;
    }
    if (weight == 0) {
        forget_result();
        return;
    }
    add_clause({lit}, weight);
}

void CoreTrailSolver::add_soft_unit(int lit, Weight weight) {
    ensure_open("add_soft_unit");
    set_soft(lit, weight);
}

bool CoreTrailSolver::solve(const std::vector<int>& assumptions, bool raise_on_abnormal,
                            std::optional<double> time_limit) {
    ensure_open("solve");
    if (time_limit.has_value() && (!std::isfinite(*time_limit) || *time_limit <= 0.0)) {
        throw std::invalid_argument("time_limit must be a finite positive number of seconds");
    }
    const std::vector<int> requested_assumptions = canonical_assumptions(assumptions);
    const BusyGuard busy(busy_, "cannot solve while the solver is in use");
    forget_result();
    for (int lit : requested_assumptions)
        num_vars_ = std::max(num_vars_, std::abs(lit));
    if (!has_active_query_ || requested_assumptions != query_assumptions_) {
        query_assumptions_ = requested_assumptions;
        has_active_query_ = true;
        mark_query_dirty();
    }
    if (query_dirty_) {
        incumbent_cost_.reset();
        incumbent_model_.clear();
        query_dirty_ = false;
    }
    interrupted_last_solve_ = false;
    clear_stop_request();
    sat_.clear_termination_request();
    if (time_limit.has_value()) {
        sat_.set_time_limit(*time_limit);
    }
    bool sat = false;
    try {
        if (stop_or_interrupted()) {
            sat_.clear_time_limit();
            return false;
        }
        sat = compute(requested_assumptions);
        if (optimization_complete_) {
            sat_.clear_time_limit();
            return sat;
        }
        const bool interrupted = stop_or_interrupted(true);
        sat_.clear_time_limit();
        if (interrupted)
            return false;
    } catch (...) {
        sat_.clear_time_limit();
        forget_result();
        throw;
    }
    if (status_ == SolveStatus::UNKNOWN)
        status_ = SolveStatus::ERROR;
    if (!sat && raise_on_abnormal) {
        if (!(status_ == SolveStatus::UNSAT || status_ == SolveStatus::OPTIMUM)) {
            throw std::runtime_error("Abnormal solve status");
        }
    }
    return sat;
}

int CoreTrailSolver::begin_enumeration(bool exact_selectors) {
    ensure_open("begin_enumeration");
    const int guard = ++pool_top_;
    if (exact_selectors) {
        for (const auto& [selector, clause] : s2cl_)
            for (int l : clause)
                queue_clause({-guard, selector, -l});
    }
    return guard;
}

bool CoreTrailSolver::solve_enumeration(int guard, const std::vector<int>& assumptions) {
    ensure_open("solve_enumeration");
    // The guard is not part of query_assumptions_. Hence, this search can
    // neither continue that of another call nor be continued by one.
    struct Guard {
        CoreTrailSolver& solver;
        Guard(CoreTrailSolver& s, int guard) : solver(s) {
            solver.mark_query_dirty();
            solver.enumeration_guard_ = guard;
        }
        ~Guard() {
            solver.enumeration_guard_ = 0;
            solver.has_active_query_ = false;
            solver.discard_session();
        }
    } const scope(*this, guard);
    return solve(assumptions);
}

void CoreTrailSolver::block(int kind, int guard) {
    ensure_open("block");
    const std::vector<int> model = get_model();
    std::vector<int> blocking{-guard};
    if (kind == 0) {
        for (int l : model)
            blocking.push_back(-map_extlit(l));
    } else {
        for (int selector : objective_.active_selectors()) {
            const auto& clause = objective_.clause(selector);
            const bool satisfied = std::any_of(clause.begin(), clause.end(), [&](int l) {
                return model[static_cast<std::size_t>(std::abs(l)) - 1] == l;
            });
            if (satisfied == (kind == 1))
                blocking.push_back(satisfied ? -selector : selector);
        }
    }
    queue_clause(std::move(blocking));
}

void CoreTrailSolver::end_enumeration(int guard) {
    ensure_open("end_enumeration");
    queue_clause({-guard});
}

void CoreTrailSolver::register_relaxation(int relax_var, const std::vector<int>& clause) {
    ensure_open("register_relaxation");
    std::vector<int> mapped;
    mapped.reserve(clause.size());
    for (int l : clause)
        mapped.push_back(map_extlit(l));
    s2cl_[-map_extlit(relax_var)] = std::move(mapped);
}

void CoreTrailSolver::request_stop() noexcept {
    stop_requested_.store(true, std::memory_order_relaxed);
    sat_.interrupt();
}

void CoreTrailSolver::clear_stop_request() noexcept {
    stop_requested_.store(false, std::memory_order_relaxed);
    sat_.clear_interrupt();
}

void CoreTrailSolver::set_interrupt_probe(GlucoseBackend::InterruptProbe probe) noexcept {
    interrupt_probe_ = probe;
    sat_.set_interrupt_probe(probe);
}

void CoreTrailSolver::set_termination_callback(void* state, int (*callback)(void*)) {
    sat_.set_termination_callback(state, callback);
}

bool CoreTrailSolver::stop_requested() const noexcept {
    return stop_requested_.load(std::memory_order_relaxed);
}

bool CoreTrailSolver::interrupted_last_solve() const noexcept { return interrupted_last_solve_; }

SolveStatus CoreTrailSolver::get_status() const noexcept { return status_; }

Weight CoreTrailSolver::get_cost() const {
    if (!(status_ == SolveStatus::INTERRUPTED_SAT || status_ == SolveStatus::OPTIMUM)) {
        throw std::runtime_error("Objective not available; last status is not SAT/OPTIMUM");
    }
    if (!incumbent_cost_.has_value()) {
        throw std::runtime_error("No exact objective is available");
    }
    return *incumbent_cost_;
}

int CoreTrailSolver::val(int lit) const {
    if (!(status_ == SolveStatus::INTERRUPTED_SAT || status_ == SolveStatus::OPTIMUM)) {
        throw std::runtime_error("No model available");
    }
    if (lit == 0 || lit < -num_vars_ || lit > num_vars_)
        return 0;
    const auto var = static_cast<std::size_t>(std::abs(lit));
    if (var > model_.size())
        return lit < 0 ? 1 : -1;
    return model_[var - 1] == lit ? 1 : -1;
}

std::vector<int> CoreTrailSolver::get_model() const {
    if (!(status_ == SolveStatus::INTERRUPTED_SAT || status_ == SolveStatus::OPTIMUM)) {
        throw std::runtime_error("No model available");
    }
    std::vector<int> model;
    model.reserve(num_vars_);
    model.insert(model.end(), model_.begin(), model_.end());
    while (model.size() < static_cast<std::size_t>(num_vars_))
        model.push_back(-static_cast<int>(model.size() + 1));
    return model;
}

std::string CoreTrailSolver::signature() const { return "core-trail"; }

void CoreTrailSolver::close() noexcept {
    stop_requested_.store(false, std::memory_order_relaxed);
    interrupted_last_solve_ = false;
    query_dirty_ = true;
    has_active_query_ = false;
    query_assumptions_.clear();
    optimization_started_ = false;
    optimization_complete_ = false;
    terminal_status_ = SolveStatus::UNKNOWN;
    level_active_ = false;
    status_ = SolveStatus::UNKNOWN;
    model_.clear();
    last_assumptions_.clear();
    core_history_.clear();
    am1_sel_cache_.clear();
    blop_.clear();
    wstr_.clear();
    done_ = 0;
    levl_ = 0;
    sels_.clear();
    marks_ = {};
    impossible_marks_ = {};
    garbage_marks_ = {};
    smap_.clear();
    sall_.clear();
    s2cl_.clear();
    sneg_.clear();
    pool_top_ = 0;
    wght_.clear();
    wght_order_.clear();
    original_wght_.clear();
    objective_.clear();
    incumbent_cost_.reset();
    incumbent_model_.clear();
    all_sels_.clear();
    transition_weights_.clear();
    sums_.clear();
    bnds_.clear();
    bnds_history_.clear();
    tobj_.clear();
    swgt_.clear();
    consequence_ = nullptr;
    lit_to_totalizerid_.clear();
    itot_dag_.clear();
    impossible_lits_.clear();
    lit_to_consequence_ = ConsequenceMap();
    cost_ = 0;
    assumptions_.clear();
    neg_ass_.clear();
    sels_ass_.clear();
    sels_impossible_.clear();
    e2i_.clear();
    i2e_.clear();
    num_vars_ = 0;
    fix_nv_.reset();
    minw_ = 0;
    original_core_.clear();
    core_.clear();
    core_sels_.clear();
    core_sums_.clear();
    rels_.clear();
    garbage_.clear();
    sels_set_.clear();
    pending_clauses_.clear();
    pending_literals_ = 0;
    sat_.reset();
    closed_ = true;
}

// ---------------------------------------------------------------------------
// Snapshots

namespace {

constexpr char state_magic[8] = {'C', 'T', 'R', 'S', 'T', 'A', 'T', 'E'};
// Increase whenever the meaning or order of any stored field changes.
constexpr std::uint32_t state_version = 1;

template <class Archive> void transfer_options(Archive& ar, CoreTrailOptions& o) {
    ar(o.solver, o.adapt, o.blo, o.exhaust, o.incr, o.minz, o.nohard, o.core_memory,
       o.core_replay, o.full_stratified, o.exploit_overlap, o.trim, o.verbose);
}

template <class Archive> void transfer_consequence(Archive& ar, Consequence& c) {
    ar(c.counter, c.weight, c.is_clique, c.removed_lits, c.added_lits, c.core, c.wdelta,
       c.created_sum_deltas);
}

} // namespace

void ConsequenceMap::save(StateWriter& ar, const std::shared_ptr<Consequence>& current) const {
    std::unordered_map<int, Consequence*> by_counter;
    std::unordered_map<int, std::vector<int>> map;
    for (const auto& [lit, list] : map_) {
        auto& counters = map[lit];
        for (const auto& c : list) {
            counters.push_back(c->counter);
            by_counter.emplace(c->counter, c.get());
        }
    }
    if (current)
        by_counter.emplace(current->counter, current.get());
    std::vector<int> counters;
    for (const auto& kv : by_counter)
        counters.push_back(kv.first);
    std::sort(counters.begin(), counters.end());
    ar(static_cast<std::uint64_t>(counters.size()));
    for (int counter : counters)
        transfer_consequence(ar, *by_counter.at(counter));
    ar(map, inverse_, counter_, current ? current->counter : -1);
}

void ConsequenceMap::load(StateReader& ar, std::shared_ptr<Consequence>& current) {
    std::unordered_map<int, std::shared_ptr<Consequence>> by_counter;
    for (std::size_t n = ar.count(); n > 0; --n) {
        auto c = std::make_shared<Consequence>();
        transfer_consequence(ar, *c);
        ar.require(by_counter.emplace(c->counter, c).second);
    }
    const auto find = [&](int counter) {
        const auto it = by_counter.find(counter);
        ar.require(it != by_counter.end());
        return it->second;
    };
    std::unordered_map<int, std::vector<int>> map;
    int current_counter;
    ar(map, inverse_, counter_, current_counter);
    map_.clear();
    for (const auto& [lit, counters] : map) {
        auto& list = map_[lit];
        for (int counter : counters)
            list.push_back(find(counter));
    }
    current = current_counter < 0 ? nullptr : find(current_counter);
}

// Fields without pointers, in one list for both directions. Not stored:
//  - opts_ and its copies: the constructor restores them;
//  - marks_, impossible_marks_ and garbage_marks_: scratch space;
//  - stop requests, the interrupt probe and the busy flag.
template <class Archive> void CoreTrailSolver::transfer_state(Archive& ar) {
    ar(num_calls_, status_, last_assumptions_, core_history_, model_, am1_sel_cache_,
       levl_, blop_, wstr_, sdiv_, done_);
    ar(sels_, smap_, sall_, s2cl_, sneg_);
    ar(pool_top_, wght_, wght_order_, original_wght_);
    objective_.transfer(ar);
    ar(incumbent_cost_, incumbent_model_, all_sels_, transition_weights_, sums_, bnds_,
       bnds_history_, swgt_, impossible_lits_, cost_);
    ar(assumptions_, neg_ass_, sels_ass_, sels_impossible_, e2i_, i2e_, num_vars_, fix_nv_);
    ar(minw_, original_core_, core_, core_sels_, core_sums_, rels_, garbage_, sels_set_);
    ar(pending_clauses_, interrupted_last_solve_, query_dirty_, has_active_query_,
       query_assumptions_, optimization_started_, optimization_complete_, terminal_status_,
       level_active_);
}

// Pointers into the counter DAG, stored as node numbers.
void CoreTrailSolver::save_links(StateWriter& ar) const {
    itot_dag_.save(ar);
    const auto nodes = itot_dag_.node_ids();
    const auto keys = itot_dag_.key_ids();
    std::unordered_map<int, std::uint32_t> objects, totalizers;
    for (const auto& [lit, tree] : tobj_)
        objects.emplace(lit, nodes.at(tree));
    for (const auto& [lit, key] : lit_to_totalizerid_)
        totalizers.emplace(lit, keys.at(key));
    ar(objects, totalizers);
}

void CoreTrailSolver::load_links(StateReader& ar) {
    itot_dag_.load(ar);
    std::unordered_map<std::uint32_t, ItotDag::KeyId> keys;
    for (const auto& [key, id] : itot_dag_.key_ids())
        keys.emplace(id, key);
    std::unordered_map<int, std::uint32_t> objects, totalizers;
    ar(objects, totalizers);
    for (const auto& [lit, id] : objects) {
        // Core sums are always the roots of cached counters.
        ar.require(keys.count(id) != 0);
        tobj_.emplace(lit, itot_dag_.node_at(id));
    }
    for (const auto& [lit, id] : totalizers) {
        ar.require(keys.count(id) != 0);
        lit_to_totalizerid_.emplace(lit, keys.at(id));
    }
}

void CoreTrailSolver::save(const StatePath& path) {
    ensure_open("save");
    const BusyGuard busy(busy_, "cannot save the solver state during solve");
    StateFileWriter file(path);
    StateWriter ar(file);
    for (char c : state_magic)
        ar(c);
    ar(state_version);
    transfer_options(ar, opts_);
    transfer_state(ar);
    lit_to_consequence_.save(ar, consequence_);
    save_links(ar);
    sat_.save(ar);
    ar.flush();
    file.commit();
}

std::unique_ptr<CoreTrailSolver> CoreTrailSolver::load(const StatePath& path) {
    const std::string data = read_state_file(path);
    StateReader ar(data.data(), data.size());
    for (char expected : state_magic) {
        char c;
        ar(c);
        if (c != expected)
            throw StateFormatError("not a CoreTrail state file");
    }
    std::uint32_t version;
    ar(version);
    if (version != state_version)
        throw StateFormatError("unsupported CoreTrail state version " + std::to_string(version));
    CoreTrailOptions opts;
    transfer_options(ar, opts);
    auto solver = std::make_unique<CoreTrailSolver>(std::move(opts));
    solver->transfer_state(ar);
    solver->lit_to_consequence_.load(ar, solver->consequence_);
    solver->load_links(ar);
    solver->sat_.load(ar);
    ar.require(ar.remaining() == 0);
    // Older version-1 snapshots can contain sparse incumbents or positive
    // placeholders for unmapped IDs. Normalize both representations once.
    ar.require(solver->num_vars_ >= 0);
    for (auto* model : {&solver->model_, &solver->incumbent_model_}) {
        int previous = 0;
        for (int& lit : *model) {
            ar.require(lit != 0 && lit >= -solver->num_vars_ && lit <= solver->num_vars_);
            const int v = std::abs(lit);
            ar.require(v > previous);
            previous = v;
            if (lit > 0 && !solver->e2i_.count(v))
                lit = -v;
        }
        if (static_cast<std::size_t>(previous) != model->size()) {
            std::vector<int> dense;
            dense.reserve(previous);
            for (int lit : *model) {
                while (dense.size() + 1 < static_cast<std::size_t>(std::abs(lit)))
                    dense.push_back(-static_cast<int>(dense.size() + 1));
                dense.push_back(lit);
            }
            model->swap(dense);
        }
    }
    return solver;
}

} // namespace coretrail

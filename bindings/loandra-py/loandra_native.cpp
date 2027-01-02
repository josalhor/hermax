#include "loandra_native.h"
#include "algorithms/Alg_CBLIN.h"
#include "MaxSATFormula.h"
#include <algorithm>
#include <cstdlib>
#include <stdexcept>
#include <unordered_map>

namespace loandra_native {
using namespace openwbo;
// Core-boosted linear search with Loandra's command-line defaults.
class CBLINEx : public CBLIN {
  public:
    CBLINEx()
        : CBLIN(_VERBOSITY_MINIMAL_, _WEIGHT_DIVERSIFY_, /*linear=*/1, /*delsol=*/true,
                /*varR=*/true, /*varRCG=*/false, /*gcLim=*/30, /*r2strat=*/false,
                /*incrementalV=*/false, /*pre=*/true, /*u=*/false, /*m=*/true, /*m_strat=*/0,
                "[u]#[uvsrgVGc]") {
        // The base class reads these without initializing them.
        pif = nullptr;
        weightRemoved = 0;
    }
    ~CBLINEx() { delete pif; }
    bool has_model() const { return model.size() != 0; }
    bool is_true(int index) const {
        const auto& values = unfinished.size() ? unfinished : model;
        return index < values.size() && values[index] == l_True;
    }
    // Until the search ends, its best model describes the preprocessed formula.
    void load_unfinished() {
        vec<lbool> best;
        bestModel.copyTo(best);
        unfinished.clear();
        if (pif && best.size())
            reconstruct(best, unfinished);
    }

  private:
    vec<lbool> unfinished;
};
class Solver::Impl {
  public:
    MaxSATFormula* formula = new MaxSATFormula();
    CBLINEx* solver = new CBLINEx();
    // MaxPre's models end at the last variable that occurs in a clause, so the
    // native formula only gets variables that occur, numbered without gaps.
    std::unordered_map<int, int> index;
    int num_vars = 0;
    uint64_t soft_weight = 0;
    bool transferred = false;
    ~Impl() {
        if (!transferred && formula)
            delete formula;
        delete solver;
    }
};
Solver::Solver() : impl_(new Impl()) {}
Solver::~Solver() = default;
int Solver::new_var() { return ++impl_->num_vars; }
void Solver::add_clause(const std::vector<int>& clause, bool has_weight, long long weight) {
    if (impl_->transferred)
        throw std::runtime_error("Cannot add clauses after solve");
    for (int lit : clause)
        if (!lit)
            throw std::invalid_argument("Literal 0 is invalid");
    if (has_weight && weight <= 0)
        throw std::invalid_argument("Soft weight must be positive");
    vec<Lit> lits;
    lits.capacity(clause.size());
    for (int lit : clause) {
        int var = std::abs(lit);
        impl_->num_vars = std::max(impl_->num_vars, var);
        auto entry = impl_->index.emplace(var, impl_->formula->nVars());
        if (entry.second)
            impl_->formula->newVar();
        lits.push(mkLit(entry.first->second, lit < 0));
    }
    if (has_weight) {
        uint64_t w = static_cast<uint64_t>(weight);
        // The sum plus one marks hard clauses and MaxPre allows at most 2^63.
        if (w > INT64_MAX - impl_->soft_weight)
            throw std::overflow_error("Sum of soft weights is too large");
        impl_->soft_weight += w;
        impl_->formula->addSoftClause(w, lits);
        impl_->formula->updateSumWeights(w);
        if (w > impl_->formula->getMaximumWeight())
            impl_->formula->setMaximumWeight(w);
    } else
        impl_->formula->addHardClause(lits);
}
bool Solver::solve() {
    if (!impl_->transferred) {
        // Loandra treats clauses that weigh as much as the sum as hard.
        impl_->formula->updateSumWeights(1);
        impl_->formula->setProblemType(impl_->formula->getMaximumWeight() <= 1 ? _UNWEIGHTED_
                                                                               : _WEIGHTED_);
        impl_->solver->loadFormula(impl_->formula);
        impl_->transferred = true;
    }
    switch (impl_->solver->search()) {
    case _OPTIMUM_:
        return true;
    case _UNSATISFIABLE_:
        return false;
    default:
        throw std::runtime_error("Loandra stopped without an answer");
    }
}
void Solver::load_unfinished() { impl_->solver->load_unfinished(); }
uint64_t Solver::get_cost() { return impl_->solver->getUB(); }
bool Solver::get_value(int var) {
    if (var <= 0)
        throw std::invalid_argument("Variable id must be >= 1");
    auto entry = impl_->index.find(var);
    return entry != impl_->index.end() && impl_->solver->is_true(entry->second);
}
std::vector<int> Solver::get_model() const {
    std::vector<int> out;
    if (!impl_->solver->has_model())
        return out;
    out.reserve(impl_->num_vars);
    for (int var = 1; var <= impl_->num_vars; ++var) {
        auto entry = impl_->index.find(var);
        bool value = entry != impl_->index.end() && impl_->solver->is_true(entry->second);
        out.push_back(value ? var : -var);
    }
    return out;
}
} // namespace loandra_native

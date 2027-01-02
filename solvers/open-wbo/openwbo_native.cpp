#include "openwbo_native.h"
#include "algorithms/Alg_OLL.h"
#include "algorithms/Alg_PartMSU3.h"
#include "algorithms/Alg_MSU3.h"
#include "MaxSATFormula.h"
#include <cstdlib>
#include <memory>
#include <stdexcept>
using namespace openwbo;

namespace openwbo_native {
class Solver::Impl {
  public:
    Kind kind;
    // The search owns the formula once it has been loaded.
    std::unique_ptr<MaxSATFormula> formula{new MaxSATFormula()};
    std::unique_ptr<MaxSAT> search;
    int num_vars = 0;
    bool weighted = false;

    MaxSATFormula &open_formula() {
        if (!formula)
            throw std::runtime_error("formula has already been solved");
        return *formula;
    }

    void start_search() {
        if (kind == Kind::OLL || (kind == Kind::Auto && weighted)) {
            search.reset(new OLL(/*verbosity=*/0, /*cardinality=*/1));
            search->loadFormula(formula.release());
            return;
        }
        std::unique_ptr<PartMSU3> partitions(new PartMSU3(
            /*verbosity=*/0, /*partition_strategy=*/2, /*graph_type=*/2, /*cardinality=*/1));
        partitions->loadFormula(formula.release());
        if (partitions->chooseAlgorithm() == 2) { // Partitions do not help: use plain MSU3.
            search.reset(new MSU3(/*verbosity=*/0));
            search->loadFormula(partitions->releaseFormula());
        } else {
            search = std::move(partitions);
        }
    }
};

Solver::Solver(Kind kind) : impl_(new Impl()) { impl_->kind = kind; }
Solver::~Solver() = default;
int Solver::new_var() {
    impl_->open_formula().newVar();
    return ++impl_->num_vars;
}
void Solver::add_clause(const std::vector<int> &clause, bool soft, long long weight) {
    auto &formula = impl_->open_formula();
    if (soft && weight <= 0)
        throw std::invalid_argument("Soft weight must be positive");
    if (soft && weight != 1 && impl_->kind == Kind::PartMSU3)
        throw std::invalid_argument("PartMSU3 only supports soft weight == 1.");
    vec<Lit> lits;
    lits.capacity(clause.size());
    for (int lit : clause) {
        if (lit == 0)
            throw std::invalid_argument("Literal 0 is invalid");
        while (std::abs(lit) > impl_->num_vars)
            new_var();
        lits.push(mkLit(std::abs(lit) - 1, lit < 0));
    }
    if (soft) {
        // OLL starts stratification at the maximum weight.
        formula.setMaximumWeight(weight);
        formula.updateSumWeights(weight);
        formula.addSoftClause(weight, lits);
        impl_->weighted |= weight != 1;
    } else {
        formula.addHardClause(lits);
    }
}
bool Solver::solve(const std::vector<int> &assumptions) {
    auto &formula = impl_->open_formula();
    for (int lit : assumptions)
        add_clause({lit}, false, 0);
    formula.setProblemType(impl_->weighted ? _WEIGHTED_ : _UNWEIGHTED_);
    formula.setHardWeight(formula.getSumWeights() + 1);
    impl_->start_search();
    StatusCode status = impl_->search->search();
    return status == _OPTIMUM_ || status == _SATISFIABLE_;
}
uint64_t Solver::get_cost() const { return impl_->search ? impl_->search->getCost() : 0; }
bool Solver::get_value(int var) const {
    return impl_->search && var > 0 && var <= impl_->num_vars &&
           impl_->search->getValue(var - 1) > 0;
}
} // namespace openwbo_native

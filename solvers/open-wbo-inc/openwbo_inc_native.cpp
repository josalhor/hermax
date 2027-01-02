#include "openwbo_inc_native.h"
#include "algorithms/Alg_LinearSU_IncBMO.h"
#include "algorithms/Alg_OLL.h"
#include "MaxSATFormula.h"
#include <cstdlib>
#include <stdexcept>
using namespace openwbo;
struct OpenWBOIncNative::Impl {
    MaxSATFormula *formula = new MaxSATFormula();
    MaxSAT *solver = nullptr;
    bool transferred = false;
    ~Impl() {
        if (!transferred)
            delete formula;
        delete solver;
    }
};
OpenWBOIncNative::OpenWBOIncNative() : impl_(new Impl()) {}
OpenWBOIncNative::~OpenWBOIncNative() { delete impl_; }
int OpenWBOIncNative::new_var() {
    impl_->formula->newVar();
    return impl_->formula->nVars();
}
void OpenWBOIncNative::add_clause(const std::vector<int> &clause, bool soft, long long weight) {
    if (impl_->transferred)
        throw std::runtime_error("formula has already been loaded");
    vec<Lit> lits;
    for (int literal : clause) {
        if (!literal)
            throw std::invalid_argument("literal must be nonzero");
        int var = std::abs(literal) - 1;
        while (var >= impl_->formula->nVars())
            impl_->formula->newVar();
        lits.push(mkLit(var, literal < 0));
    }
    if (!soft)
        impl_->formula->addHardClause(lits);
    else {
        if (weight <= 0)
            throw std::invalid_argument("soft weight must be positive");
        impl_->formula->addSoftClause(weight, lits);
        impl_->formula->updateSumWeights(weight);
        impl_->formula->setMaximumWeight(weight);
    }
}
bool OpenWBOIncNative::solve() {
    if (!impl_->transferred) {
        impl_->formula->setProblemType(
            impl_->formula->getMaximumWeight() > 1 ? _WEIGHTED_ : _UNWEIGHTED_);
        if (impl_->formula->nSoft() == 0) {
            // The default search needs an objective.
            impl_->solver = new OLL(-1, _CARD_TOTALIZER_);
            impl_->solver->loadFormula(impl_->formula);
        } else {
            // The defaults of Main.cc. This search ends with exit().
            auto *search = new LinearSUIncBMO(
                _VERBOSITY_MINIMAL_, true, _CARD_TOTALIZER_, _PB_GTE_, ClusterAlg::_DIVISIVE_,
                Statistics::_MEAN_, 100000, true);
            impl_->solver = search;
            search->loadFormula(impl_->formula);
            search->initializeCluster();
        }
        impl_->transferred = true;
    }
    impl_->solver->search();
    return impl_->solver->getModel().size() > 0;
}
uint64_t OpenWBOIncNative::cost() const {
    if (!impl_->solver)
        throw std::runtime_error("solver has not been run");
    return impl_->solver->getUB();
}
bool OpenWBOIncNative::has_model() const {
    return impl_->solver && impl_->solver->getModel().size() > 0;
}
bool OpenWBOIncNative::value(int var) const {
    if (!impl_->solver || var <= 0)
        return false;
    const auto &model = impl_->solver->getModel();
    return var <= model.size() && model[var - 1] == l_True;
}

#include "nuwls_family_native.h"
#include "MaxSATFormulaExtended.h"
#include "MaxTypes.h"
#include "Torc.h"
#include "algorithms/Alg_LinearSU_Clustering.h"
#include "algorithms/Alg_OBV.h"
#include <cstdlib>
#include <stdexcept>
#ifdef HERMAX_SPB
#include "algorithms/global.h"
#endif

namespace nuwls_family {
using namespace openwbo;
namespace {
struct ModelAccess : MaxSAT {
    static const vec<lbool>& of(MaxSAT& solver) { return solver.*&ModelAccess::model; }
};

// The defaults of the solver's own command line, see its Main.cc.
void apply_defaults(bool weighted) {
#ifdef HERMAX_SPB
    p_sc_num = 6;
    p_sv_num = 23;
    cut_round = 11000000000;
    improve_ratio = 0.036;
#endif
    Torc& torc = *Torc::Instance();
    torc.SetBumpRelWeights(true);
    torc.SetTargetBumpMaxRandVal(552);
    torc.SetMsMutationClasses(1);
    torc.SetMsConflictsPerSatCall(1000);
    torc.SetMsSatCallsPerEpoch(150);
    torc.SetMsMaxEpochs(10000000);
    torc.SetMsConflictsLookNearMutation(1000);
    torc.SetMsSortLitsStrat(1);
    torc.SetMsAfterRepair(true);
    torc.SetMsModelPerSecThr(1.);
    torc.SetMsModelPerSecOnlyForFirstInv(false);
    torc.SetMsInitBadStrat(2);
    torc.SetConflToChrono(0);
    torc.SetMrsBeaverPolosatRegulateStrat(3);
    torc.SetMrsBeaverApplySizeThrDuringInitialPolosat(1);
    torc.SetPrintEveryModel(0);
    torc.SetMsVerbosity(0);
    if (!weighted) {
        torc.SetTargetVarsBumpVal(0);
        torc.SetMsModelPerSecThr(2.);
        torc.SetMsMutationClasses(0);
        torc.SetChrono(100);
    }
}
} // namespace

class Solver::Impl {
  public:
    // The search owns the formula once it has been loaded.
    std::unique_ptr<MaxSATFormulaExtended> formula{new MaxSATFormulaExtended()};
    std::unique_ptr<MaxSAT> search;

    MaxSATFormulaExtended& open_formula() {
        if (!formula)
            throw std::runtime_error("formula has already been solved");
        return *formula;
    }
};

Solver::Solver() : impl_(new Impl()) {}
Solver::~Solver() = default;
int Solver::new_var() {
    auto& formula = impl_->open_formula();
    formula.newVar();
    return formula.nVars();
}
void Solver::add_clause(const std::vector<int>& clause, bool soft, long long weight) {
    auto& formula = impl_->open_formula();
    if (soft && weight <= 0)
        throw std::invalid_argument("soft weight must be positive");
    vec<Lit> lits;
    for (int literal : clause) {
        if (!literal)
            throw std::invalid_argument("literal must be nonzero");
        int var = std::abs(literal) - 1;
        while (var >= formula.nVars())
            formula.newVar();
        lits.push(mkLit(var, literal < 0));
    }
    if (!soft) {
        formula.addHardClause(lits);
        return;
    }
    uint64_t w = static_cast<uint64_t>(weight);
    if (w > INT64_MAX - formula.getSumWeights())
        throw std::overflow_error("sum of soft weights is too large");
    formula.addSoftClause(w, lits);
    formula.updateSumWeights(w);
    formula.setMaximumWeight(w);
}
bool Solver::solve() {
    auto& formula = impl_->open_formula();
    const bool weighted = formula.getMaximumWeight() > 1;
    apply_defaults(weighted);
    formula.setProblemType(weighted ? _WEIGHTED_ : _UNWEIGHTED_);
    if (weighted) {
        auto* search = new LinearSUClustering(_VERBOSITY_MINIMAL_, true, _CARD_TOTALIZER_, _PB_GTE_,
                                              ClusterAlg::_DIVISIVE_, Statistics::_MEAN_, 100000);
        impl_->search.reset(search);
        search->loadFormula(impl_->formula.release());
        search->initializeCluster();
    } else {
        impl_->search.reset(new OBV(_VERBOSITY_MINIMAL_, _CARD_MTOTALIZER_, 1000, INT32_MAX, true));
        impl_->search->loadFormula(impl_->formula.release());
    }
    impl_->search->search();
    throw std::runtime_error("the search ended without an answer");
}
bool Solver::value(int var) const {
    if (!impl_->search || var <= 0)
        return false;
    const auto& model = ModelAccess::of(*impl_->search);
    return var <= model.size() && model[var - 1] == l_True;
}
} // namespace nuwls_family

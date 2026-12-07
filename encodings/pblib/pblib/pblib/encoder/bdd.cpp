#include "bdd.h"
#include "adderencoding.h"
#include "../preencoder.h"
#include <limits>
#include <numeric>

using namespace PBLib;
using namespace std;

bool BDD_Encoder::wasToBig() const { return canceled; }

namespace {
// DIMACS reserves zero and excludes INT32_MIN. Internal terminals never
// consume a solver variable and never appear in emitted clauses.
constexpr int32_t bdd_true = 0;
constexpr int32_t bdd_false = std::numeric_limits<int32_t>::min();

template <class Emit>
void node_clauses(bool both, int32_t selector, int32_t high, int32_t low, Emit&& emit) {
    if (both) {
        if (high == bdd_false)
            emit(-selector);
        else if (high != bdd_true && low != bdd_false)
            emit(-selector, high);
        if (low == bdd_false)
            emit(selector);
        else if (low != bdd_true && high != bdd_false)
            emit(selector, low);
        if (high != bdd_true && low != bdd_true) {
            if (high == bdd_false)
                emit(low);
            else if (low == bdd_false)
                emit(high);
            else if (high != -low)
                emit(high, low);
        }
    } else {
        if (low != bdd_true)
            emit(low);
        if (high == bdd_false)
            emit(-selector);
        else if (high != bdd_true)
            emit(high, -selector);
    }
}

// Preserve the historical literal order for non-root clauses.
int emit_node(ClauseDatabase* formula, bool both, int32_t selector, int32_t high, int32_t low,
              int32_t result) {
    int count = 0;
    node_clauses(both, selector, high, low, [&](auto... lits) {
        ++count;
        if (formula) {
            if (result == bdd_true)
                formula->addClause(lits...);
            else if (both)
                formula->addClause(-result, lits...);
            else
                formula->addClause(lits..., -result);
        }
    });
    return count;
}

bool can_fold_root(int64_t count, size_t guards) {
    // Resolve the unique positive root assertion against its definitions.
    // A root guard of length g is copied to each of d definitions. The
    // literal-count change is d*(g-1)-(g+1). Avoid expanding long guards.
    return guards <= 1 || (guards <= 3 && count * (guards - 1) <= guards + 1);
}
} // namespace

void BDD_Encoder::iterativeEncoding(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                                    AuxVarManager& auxvars, bool noLimit, int64_t maxClauses,
                                    Trial* trial) {

    stack.clear();
    stack.resize(pbconstraint.getN() + 1);
    intervalHistory.clear();
    intervalHistory.resize(pbconstraint.getN() + 1);

    const int64_t total = pbconstraint.getMaxSum();
    stack[0].maxsum = total;
    const bool isBoth = pbconstraint.getComparator() == BOTH;
    // Every zero-prefix suffix predicate is implied by an asserted
    // monotone upper bound. Only fold for unconditional direct emission;
    // bounded planning and trial scores keep the historical counts.
    const bool fold_zero_prefix = noLimit && !trial && !isBoth && config->use_real_robdds &&
                                  pbconstraint.getConditionals().empty() &&
                                  formula.getConditionals().empty();
    const int64_t geq = isBoth ? pbconstraint.getGeq() : 0;
    // Only a narrow accepted range can lie wholly between lattice points.
    // Compute divisors from the tail, stopping once they cannot help.
    vector<int64_t> suffix_divisor;
    if (isBoth && !inputVars.empty() && k - geq < inputVars.back().weight) {
        suffix_divisor.resize(inputVars.size(), 0);
        int64_t divisor = 0;
        for (size_t i = inputVars.size(); i-- > 0;) {
            divisor = std::gcd(divisor, inputVars[i].weight);
            if (divisor <= k - geq)
                break;
            suffix_divisor[i] = divisor;
        }
    }
    int32_t index = 0;

    while (index >= 0) {
        if (!noLimit &&
            (maxClauses < 0 ||
             (auxiliary_limit >= 0 && auxvars.getBiggestReturnedAuxVar() > auxiliary_limit))) {
            canceled = true;
            return;
        }
        auto& node = stack[index];
        auto& history = intervalHistory[index];
        if (node.phase == build_data::Enter) {
            // Terminal and interval tests are performed once per new frame.
            if (node.currentsum >= geq && node.currentsum + node.maxsum < k) {
                node.interval = {geq, k - 1 - node.maxsum, bdd_true};
                --index;
                continue;
            }
            if (node.currentsum + node.maxsum < geq || node.currentsum >= k) {
                node.interval = node.currentsum >= k
                                    ? SumInterval{k, total, bdd_false}
                                    : SumInterval{0, geq - 1 - node.maxsum, bdd_false};
                --index;
                continue;
            }
            if (!suffix_divisor.empty() && suffix_divisor[index] && node.currentsum < geq) {
                const auto divisor = suffix_divisor[index];
                const auto lower = geq - node.currentsum;
                const auto rem = lower % divisor;
                // The previous terminal checks ensure lower <= remaining sum,
                // which is itself divisible by divisor.
                if (rem && k - 1 - node.currentsum - lower < divisor - rem) {
                    const auto previous = lower - rem;
                    const auto next = previous + divisor;
                    node.interval = {max<int64_t>(0, k - next), geq - previous - 1, bdd_false};
                    --index;
                    continue;
                }
            }
            if (history.find(node.currentsum, node.interval)) {
                --index;
                continue;
            }
            node.phase = build_data::HighReturned;
            auto& child = stack[index + 1];
            child.maxsum = node.maxsum - inputVars[index].weight;
            child.currentsum = node.currentsum + inputVars[index].weight;
            child.phase = build_data::Enter;
            ++index;
            continue;
        }
        if (node.phase == build_data::HighReturned) {
            auto& child = stack[index + 1];
            node.high_interval = child.interval;
            node.phase = build_data::LowReturned;
            child.maxsum = node.maxsum - inputVars[index].weight;
            child.currentsum = node.currentsum;
            child.phase = build_data::Enter;
            ++index;
            continue;
        }
        const auto& low_interval = stack[index + 1].interval;
        const auto high = node.high_interval.result;
        const auto low = low_interval.result;

        // Intersection of the low-child interval with the high-child
        // interval shifted by the current weight. Restrict to nonnegative
        // prefix sums; all arithmetic stays within normalized int64 bounds.
        const auto weight = inputVars[index].weight;
        node.interval.lo = max<int64_t>(0, max(low_interval.lo, node.high_interval.lo - weight));
        node.interval.hi = min(low_interval.hi, node.high_interval.hi - weight);
        const auto remember = [&]() {
            if (!config->use_real_robdds)
                node.interval.lo = node.interval.hi = node.currentsum;
            history.emplace(node.interval);
        };

        if (low == high) {
            node.interval.result = low;
            remember();
            index--;
            continue;
        }

        // Each nonempty suffix function has a contiguous prefix-sum range.
        // The intersection memo already identifies its canonical node.
        // Empty functions can recur in disconnected ranges, but reduce
        // directly to the shared false terminal.
        if (fold_zero_prefix && node.interval.lo == 0) {
            node.interval.result = bdd_true;
            maxClauses -= emit_node(&formula, false, inputVars[index].lit, high, low, bdd_true);
        } else if (high == bdd_false && low == bdd_true) {
            node.interval.result = -inputVars[index].lit;
        } else if (isBoth && high == bdd_true && low == bdd_false) {
            node.interval.result = inputVars[index].lit;
        } else {
            const auto selector = inputVars[index].lit;
            int count = 0;
            if (index == 0)
                count = emit_node(nullptr, isBoth, selector, high, low, 0);
            if (index == 0 && can_fold_root(count, pbconstraint.getConditionals().size())) {
                // The root has no parent other than its guarded assertion.
                // Inline that assertion without allocating the root auxiliary.
                node.interval.result = bdd_true;
                if (trial) {
                    trial->root_definition = {selector, high, low};
                    trial->folded_root = true;
                    trial->clause_count += count;
                } else {
                    formula.addConditionals(pbconstraint.getConditionals());
                    emit_node(&formula, isBoth, selector, high, low, bdd_true);
                    for (size_t j = 0; j < pbconstraint.getConditionals().size(); ++j)
                        formula.getConditionals().pop_back();
                }
            } else {
                node.interval.result = auxvars.getVariable();
                count = emit_node(trial ? nullptr : &formula, isBoth, selector, high, low,
                                  node.interval.result);
                if (trial) {
                    trial->nodes.push_back({selector, high, low});
                    trial->clause_count += count;
                }
            }
            maxClauses -= count;
        }

        remember();

        index--;
    }

    if (trial) {
        trial->root = stack[0].interval.result;
        if (trial->root != bdd_true)
            ++trial->clause_count;
    } else if (stack[0].interval.result != bdd_true) {
        formula.addConditionals(pbconstraint.getConditionals());
        if (stack[0].interval.result == bdd_false)
            formula.addClause(vector<int32_t>{});
        else
            formula.addClause(stack[0].interval.result);
        for (size_t i = 0; i < pbconstraint.getConditionals().size(); ++i)
            formula.getConditionals().pop_back();
    }
}

int32_t BDD_Encoder::buildBDD(int index, int64_t currentsum, int64_t maxsum,
                              ClauseDatabase& formula, AuxVarManager& auxvars) {
    test_counter = max(test_counter, index);

    if (currentsum + maxsum < k)
        return true_lit;
    if (currentsum >= k)
        return -true_lit;

    if (sumHistory.count(pair<int32_t, int64_t>(inputVars[index].lit, currentsum)) > 0)
        return sumHistory[pair<int32_t, int64_t>(inputVars[index].lit, currentsum)];

    int32_t high = buildBDD(index + 1, currentsum + inputVars[index].weight,
                            maxsum - inputVars[index].weight, formula, auxvars);
    int32_t low =
        buildBDD(index + 1, currentsum, maxsum - inputVars[index].weight, formula, auxvars);

    if (high == low)
        return high;

    if (config->use_real_robdds &&
        nodeHistory.count(make_tuple(inputVars[index].lit, high, low)) > 0)
        return nodeHistory[make_tuple(inputVars[index].lit, high, low)];

    int32_t node;

    if (high == -true_lit && low == true_lit) {
        node = -inputVars[index].lit;
    } else {
        node = auxvars.getVariable();

        if (low != true_lit)
            formula.addClause(low, -node);

        if (high == -true_lit)
            formula.addClause(-inputVars[index].lit, -node);
        else
            formula.addClause(high, -inputVars[index].lit, -node);
    }

    sumHistory[pair<int32_t, int64_t>(inputVars[index].lit, currentsum)] = node;
    if (config->use_real_robdds)
        nodeHistory[make_tuple(inputVars[index].lit, high, low)] = node;

    return node;
}

void BDD_Encoder::recusiveEncoding(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                                   AuxVarManager& auxvars) {
    int32_t bdd_lit = buildBDD(0, 0, pbconstraint.getMaxSum(), formula, auxvars);

    formula.addConditionals(pbconstraint.getConditionals());
    formula.addClause(bdd_lit);
    for (int i = 0; i < pbconstraint.getConditionals().size(); ++i)
        formula.getConditionals().pop_back();
}

void BDD_Encoder::encode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                         AuxVarManager& auxvars) {
    if (config->print_used_encodings)
        cout << "c encode with BDD encoding" << endl;

    bddEncode(pbconstraint, formula, auxvars);
}

int64_t BDD_Encoder::encodingValue(const SimplePBConstraint& pbconstraint) {
    return encodingValue(pbconstraint, config->MAX_CLAUSES_PER_CONSTRAINT);
}

int64_t BDD_Encoder::encodingValue(const SimplePBConstraint& pbconstraint, int64_t clause_limit) {
    CountingClauseDatabase formula(config);
    AuxVarManager auxvars(1000000);
    bddEncode(pbconstraint, formula, auxvars, false,
              std::min(clause_limit, config->MAX_CLAUSES_PER_CONSTRAINT));

    if (canceled)
        return -1;

    return valueFunction(formula.getNumberOfClauses(),
                         auxvars.getBiggestReturnedAuxVar() - 1000000);
}

void BDD_Encoder::bddEncode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                            AuxVarManager& auxvars, bool noLimit, int64_t maxClauses,
                            int64_t maxAuxiliaries) {
    build(pbconstraint, formula, auxvars, noLimit, maxClauses, maxAuxiliaries, nullptr);
}

void BDD_Encoder::build(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                        AuxVarManager& auxvars, bool noLimit, int64_t maxClauses,
                        int64_t maxAuxiliaries, Trial* trial) {
    canceled = false;
    auxiliary_limit =
        maxAuxiliaries < 0
            ? -1
            : static_cast<int64_t>(auxvars.getBiggestReturnedAuxVar()) + maxAuxiliaries;

    sumHistory.clear();
    nodeHistory.clear();
    intervalHistory.clear();

    k = pbconstraint.getLeq() + 1;
    inputVars = pbconstraint.getWeightedLiterals();

    sort(inputVars.begin(), inputVars.end(), WeightedLit::compVariable_des);

    if (config->use_recursive_bdd_test && noLimit && pbconstraint.getComparator() == LEQ) {
        true_lit = auxvars.getVariable();
        formula.addClause(true_lit);
        recusiveEncoding(pbconstraint, formula, auxvars);
    } else
        iterativeEncoding(pbconstraint, formula, auxvars, noLimit, maxClauses, trial);

    sumHistory.clear();
    nodeHistory.clear();
    intervalHistory.clear();
}

BDD_Encoder::Trial BDD_Encoder::prepareTrial(const SimplePBConstraint& constraint,
                                             int64_t clause_limit, int64_t variable_limit) {
    Trial trial;
    auto inputs = constraint.getWeightedLiterals();
    unordered_map<int32_t, int32_t> dense;
    for (auto& input : inputs) {
        auto entry =
            dense.emplace(abs(input.lit), static_cast<int32_t>(trial.input_ids.size()) + 1);
        if (entry.second)
            trial.input_ids.push_back(abs(input.lit));
        input.lit = input.lit < 0 ? -entry.first->second : entry.first->second;
    }

    // BDD ordering depends only on weights, so dense renaming preserves the
    // traversal and avoids collisions even when caller IDs exceed one million.
    const auto base = static_cast<int32_t>(trial.input_ids.size());
    AuxVarManager vars(static_cast<int64_t>(base) + 1);
    CountingClauseDatabase database(config);
    if (constraint.getComparator() == BOTH) {
        SimplePBConstraint local(constraint.getMaxSum(), constraint.getMaxWeight(),
                                 constraint.getType(), inputs, BOTH, constraint.getLeq(),
                                 constraint.getGeq());
        local.addConditionals(constraint.getConditionals());
        build(local, database, vars, false, clause_limit, variable_limit, &trial);
    } else {
        SimplePBConstraint local(constraint.getMaxSum(), constraint.getMaxWeight(),
                                 constraint.getType(), inputs, LEQ, constraint.getLeq());
        local.addConditionals(constraint.getConditionals());
        build(local, database, vars, false, clause_limit, variable_limit, &trial);
    }
    trial.complete = !canceled;
    trial.aux_count = vars.getBiggestReturnedAuxVar() - base;
    if (!trial.complete) {
        Trial empty;
        return empty;
    }
    return trial;
}

void BDD_Encoder::Trial::emit(const SimplePBConstraint& constraint, ClauseDatabase& formula,
                              AuxVarManager& auxvars) const {
    assert(complete);
    vector<int32_t> ids(input_ids.size() + nodes.size() + 1, 0);
    std::copy(input_ids.begin(), input_ids.end(), ids.begin() + 1);
    const auto base = input_ids.size() + 1;
    const bool both = constraint.getComparator() == BOTH;
    // The unguarded root assertion implies every node on its
    // unconditional low-edge chain. Mark only private positive
    // auxiliaries; public aliases are still emitted as units.
    if (!both && constraint.getConditionals().empty() && formula.getConditionals().empty()) {
        auto forced = folded_root ? root_definition.low : root;
        while (forced > 0 && static_cast<size_t>(forced) >= base) {
            assert(static_cast<size_t>(forced) < ids.size());
            ids[forced] = bdd_false;
            forced = nodes[static_cast<size_t>(forced) - base].low;
        }
    }
    const auto translate = [&ids](int32_t lit) {
        if (lit == bdd_true || lit == bdd_false)
            return lit;
        const auto mapped = ids[abs(lit)];
        if (mapped == bdd_false)
            return lit > 0 ? bdd_true : bdd_false;
        return lit < 0 ? -mapped : mapped;
    };
    for (size_t i = 0; i < nodes.size(); ++i) {
        const auto& node = nodes[i];
        auto& id = ids[base + i];
        if (id != bdd_false)
            id = auxvars.getVariable();
        emit_node(&formula, both, translate(node.selector), translate(node.high),
                  translate(node.low), id == bdd_false ? bdd_true : id);
    }
    formula.addConditionals(constraint.getConditionals());
    if (folded_root)
        emit_node(&formula, both, translate(root_definition.selector),
                  translate(root_definition.high), translate(root_definition.low), bdd_true);
    else if (root == bdd_false)
        formula.addClause(vector<int32_t>{});
    else if (translate(root) != bdd_true)
        formula.addClause(translate(root));
    for (size_t i = 0; i < constraint.getConditionals().size(); ++i)
        formula.getConditionals().pop_back();
}

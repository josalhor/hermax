#include "SWC.h"

using namespace PBLib;
using namespace std;

void SWC_Encoder::encode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                         AuxVarManager& auxvars) {
    if (config->print_used_encodings)
        cout << "c encode with SWC" << endl;

    encode_intern(pbconstraint, formula, auxvars);
}

void SWC_Encoder::encode(const shared_ptr<IncSimplePBConstraint>& pbconstraint,
                         ClauseDatabase& formula, AuxVarManager& auxvars) {
    if (config->print_used_encodings)
        cout << "c encode incremental with SWC" << endl;

    isInc = true;
    encode_intern(*pbconstraint, formula, auxvars, true);
    isInc = false;

    pbconstraint->setIncrementalData(make_shared<SWCIncData>(outlits));

    outlits.clear();
}

void SWC_Encoder::encode_intern(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                                AuxVarManager& auxvars, bool encodeComplete) {
    outlits.clear();
    if (pbconstraint.getComparator() == BOTH || isInc)
        encodeComplete = true;

    int n = pbconstraint.getN();
    int64_t k = pbconstraint.getLeq();

    vector<WeightedLit> const& lits = pbconstraint.getWeightedLiterals();

    // In a one-shot upper bound, a threshold can contribute to overflow
    // only when it and the entire remaining suffix exceed k. Project away
    // all other counter cells (including the unused final row). The first
    // row's live thresholds can all use the first input literal directly.

    const auto has_sparse_suffix = [&]() {
        int64_t covered = 0;
        for (int i = n - 1; i > 0; --i) {
            const auto weight = lits[i].weight;
            if (weight - 1 > covered)
                return true;
            covered += weight;
        }
        // Every suffix realizes each sum from zero to its maximum.
        // Every cell in the original live interval is demanded.
        return false;
    };
    if (!encodeComplete && k >= 32 && n >= 3 && has_sparse_suffix()) {
        struct Run {
            int64_t lo, hi;
        };
        struct DemandRow {
            vector<Run> runs;
            uint64_t count = 0;
            void add(int64_t lo, int64_t hi) {
                if (lo > hi)
                    return;
                if (!runs.empty() && lo - runs.back().hi <= 1) {
                    if (hi > runs.back().hi) {
                        count += static_cast<uint64_t>(hi - runs.back().hi);
                        runs.back().hi = hi;
                    }
                } else {
                    runs.push_back({lo, hi});
                    count += static_cast<uint64_t>(hi - lo + 1);
                }
            }
        };
        vector<DemandRow> plan(n);
        vector<Run> limits(n);
        int64_t prefix = 0;
        int64_t suffix = pbconstraint.getMaxSum();
        long double dense_cells = 0;
        for (int i = 0; i < n; ++i) {
            prefix += lits[i].weight;
            suffix -= lits[i].weight;
            limits[i] = {max<int64_t>(1, k - suffix + 1), min(k, prefix)};
            if (i && limits[i].lo <= limits[i].hi)
                dense_cells += limits[i].hi - limits[i].lo + 1;
        }
        // Only a bounded number of interval records may be planned.
        // On dense cases the rows are single ranges.
        constexpr size_t max_plan_runs = 262144;
        size_t plan_runs = 0;
        long double sparse_cells = 0;
        bool usable = true;
        for (int i = n - 1; i > 0; --i) {
            const auto& next = plan[i].runs;
            auto& row = plan[i - 1];
            const auto w = lits[i].weight;
            const auto limit = limits[i - 1];
            size_t a = 0, b = 0;
            bool overflow = true;
            const auto of = k - w + 1;
            // Merge next, next-w, and the overflow threshold in
            // sorted order. Clip before storing the union.
            while (a < next.size() || b < next.size() || overflow) {
                const auto x = a < next.size() ? next[a].lo : INT64_MAX;
                const auto y = b < next.size() ? next[b].lo - w : INT64_MAX;
                Run r;
                if (overflow && of <= x && of <= y) {
                    r = {of, of};
                    overflow = false;
                } else if (x <= y && a < next.size()) {
                    r = next[a++];
                } else {
                    r = {next[b].lo - w, next[b].hi - w};
                    ++b;
                }
                row.add(max(r.lo, limit.lo), min(r.hi, limit.hi));
                if (row.runs.size() > max_plan_runs - plan_runs) {
                    usable = false;
                    break;
                }
            }
            if (!usable)
                break;
            plan_runs += row.runs.size();
            if (i > 1)
                sparse_cells += row.count;
        }
        // If there are no meaningful savings, preserve the original
        // streaming path to avoid paying sparse indexing costs for dense rows.
        if (usable && sparse_cells < dense_cells * 0.90L) {
            struct SparseRow {
                vector<int64_t> ranks;
                vector<int32_t> vars;
                int32_t at(int64_t rank) const {
                    auto it = lower_bound(ranks.begin(), ranks.end(), rank);
                    return it != ranks.end() && *it == rank ? vars[it - ranks.begin()] : 0;
                }
            };
            SparseRow previous;
            for (int i = 0; i < n; ++i) {
                const auto w = lits[i].weight;
                const auto x = lits[i].lit;
                SparseRow current;
                current.ranks.reserve(plan[i].count);
                current.vars.reserve(plan[i].count);
                for (auto run : plan[i].runs) {
                    for (int64_t j = run.lo;; ++j) {
                        current.ranks.push_back(j);
                        current.vars.push_back(i == 0 ? x : auxvars.getVariable());
                        if (j == run.hi)
                            break;
                    }
                }
                if (i > 0) {
                    size_t a = 0, b = 0;
                    for (size_t t = 0; t < previous.ranks.size(); ++t) {
                        const auto j = previous.ranks[t];
                        const auto old = previous.vars[t];
                        while (a < current.ranks.size() && current.ranks[a] < j)
                            ++a;
                        if (a < current.ranks.size() && current.ranks[a] == j)
                            formula.addClause(-old, current.vars[a]);
                        if (j <= k - w) {
                            while (b < current.ranks.size() && current.ranks[b] < j + w)
                                ++b;
                            if (b < current.ranks.size() && current.ranks[b] == j + w)
                                formula.addClause(-old, -x, current.vars[b]);
                        }
                    }
                    for (size_t j = 0; j < current.ranks.size() && current.ranks[j] <= w; ++j)
                        formula.addClause(-x, current.vars[j]);
                    if (const auto threshold = previous.at(k - w + 1)) {
                        formula.addConditionals(pbconstraint.getConditionals());
                        formula.addClause(-threshold, -x);
                        for (size_t j = 0; j < pbconstraint.getConditionals().size(); ++j)
                            formula.getConditionals().pop_back();
                    }
                }
                previous = std::move(current);
            }
            return;
        }
    }

    if (!encodeComplete) {
        struct Row {
            int64_t lo = 1;
            vector<int32_t> vars;
            int32_t at(int64_t j) const {
                return j >= lo && j - lo < static_cast<int64_t>(vars.size()) ? vars[j - lo] : 0;
            }
        };
        Row previous;
        int64_t prefix = 0;
        int64_t suffix = pbconstraint.getMaxSum();
        for (int i = 0; i < n; ++i) {
            const auto w = lits[i].weight;
            const auto x = lits[i].lit;
            suffix -= w;
            prefix += w;
            const int64_t hi = min(k, prefix);
            Row current;
            current.lo = max<int64_t>(1, k - suffix + 1);
            if (current.lo <= hi) {
                current.vars.resize(hi - current.lo + 1);
                for (auto& v : current.vars)
                    v = i == 0 ? x : auxvars.getVariable();
            }
            if (i > 0) {
                for (size_t t = 0; t < previous.vars.size(); ++t) {
                    const int64_t j = previous.lo + t;
                    const auto old = previous.vars[t];
                    if (auto v = current.at(j))
                        formula.addClause(-old, v);
                    if (j <= k - w)
                        if (auto v = current.at(j + w))
                            formula.addClause(-old, -x, v);
                }
                for (int64_t j = current.lo; j <= min(w, hi); ++j)
                    formula.addClause(-x, current.at(j));

                const auto threshold = previous.at(k - w + 1);
                if (threshold) {
                    formula.addConditionals(pbconstraint.getConditionals());
                    formula.addClause(-threshold, -x);
                    for (size_t j = 0; j < pbconstraint.getConditionals().size(); ++j)
                        formula.getConditionals().pop_back();
                }
            }
            previous = std::move(current);
        }
        return;
    }

    // A prefix cannot reach a threshold larger than the sum of its weights.
    // Store only reachable thresholds; an absent entry represents false.
    vector<vector<int>> s(n + 1);
    int64_t prefix = 0;
    for (int i = 1; i <= n; ++i) {
        prefix = min(k, prefix + lits[i - 1].weight);
        s[i].resize(prefix + 1, 0);
        for (int64_t j = 1; j <= prefix; ++j)
            s[i][j] = auxvars.getVariable();
    }
    const auto cell = [&s](int i, int64_t j) -> int {
        return j > 0 && j < static_cast<int64_t>(s[i].size()) ? s[i][j] : 0;
    };

    for (int i = 2; i <= n; ++i)
        for (int j = 1; j < s[i - 1].size(); ++j)
            formula.addClause(-s[i - 1][j], s[i][j]);

    for (int i = 1; i <= n; ++i)
        for (int j = 1; j <= lits[i - 1].weight; ++j)
            formula.addClause(-lits[i - 1].lit, s[i][j]);

    for (int i = 2; i <= n; ++i)
        for (int j = 1; j < s[i - 1].size() && j <= (k - lits[i - 1].weight); ++j)
            formula.addClause(-s[i - 1][j], -lits[i - 1].lit, s[i][j + lits[i - 1].weight]);

    if (encodeComplete) {
        for (int i = 2; i <= (int)n; ++i)
            for (int j = 1; j < s[i].size(); ++j) {
                int previous = cell(i - 1, j);
                if (previous)
                    formula.addClause(-s[i][j], lits[i - 1].lit, previous);
                else
                    formula.addClause(-s[i][j], lits[i - 1].lit);
            }

        for (int i = 2; i <= (int)n; ++i)
            for (int j = lits[i - 1].weight + 1; j < s[i].size(); ++j) {
                int previous = cell(i - 1, j);
                int reduced = cell(i - 1, j - lits[i - 1].weight);
                if (previous && reduced)
                    formula.addClause(-s[i][j], previous, reduced);
                else if (previous || reduced)
                    formula.addClause(-s[i][j], previous ? previous : reduced);
                else
                    formula.addClause(-s[i][j]);
            }

        for (int j = 1; j <= lits[0].weight; ++j)
            formula.addClause(-s[1][j], lits[0].lit);
    }

    if (isInc) {
        outlits.clear();
        for (int i = 1; i <= k; ++i) {
            outlits.push_back(s[n][i]);
        }
    }

    formula.addConditionals(pbconstraint.getConditionals());

    for (int i = 2; i <= n; ++i) {
        int threshold = cell(i - 1, k + 1 - lits[i - 1].weight);
        if (threshold)
            formula.addClause(-threshold, -lits[i - 1].lit);
    }

    if (pbconstraint.getComparator() == BOTH) {
        assert(pbconstraint.getGeq() <= k);
        for (int j = 1; j <= pbconstraint.getGeq(); ++j)
            formula.addClause(s[n][j]);
    }

    for (int i = 0; i < pbconstraint.getConditionals().size(); ++i)
        formula.getConditionals().pop_back();
}

void SWC_Encoder::SWCIncData::encodeNewGeq(int64_t newGeq, ClauseDatabase& formula, AuxVarManager&,
                                           vector<int32_t> conditionals) {
    formula.addConditionals(conditionals);

    if (newGeq > 0)
        formula.addClause(outlits[newGeq - 1]); // setting newGeq to true forcing the sum to be at
                                                // least equal newGeq

    for (int i = 0; i < conditionals.size(); ++i)
        formula.getConditionals().pop_back();
}

void SWC_Encoder::SWCIncData::encodeNewLeq(int64_t newLeq, ClauseDatabase& formula, AuxVarManager&,
                                           vector<int32_t> conditionals) {
    formula.addConditionals(conditionals);

    assert(newLeq < outlits.size());

    formula.addClause(
        -outlits[newLeq]); // setting newLeq + 1 to false forcing the sum to be less equal newLeq

    for (int i = 0; i < conditionals.size(); ++i)
        formula.getConditionals().pop_back();
}

SWC_Encoder::SWCIncData::SWCIncData(vector<int32_t>& outlits) : outlits(outlits) {}

int64_t SWC_Encoder::encodingValue(const SimplePBConstraint& pbconstraint) {
    int n = pbconstraint.getN();
    int64_t k = pbconstraint.getLeq();

    return valueFunction(n * k * (pbconstraint.getComparator() == BOTH ? 4 : 2), n * k);
}

int64_t SWC_Encoder::encodingValue(const shared_ptr<IncSimplePBConstraint>& pbconstraint) {
    int n = pbconstraint->getN();
    int64_t k = pbconstraint->getLeq();

    return valueFunction(n * k * 4, n * k);
}

SWC_Encoder::SWC_Encoder(PBConfig config) : Encoder(config) {}

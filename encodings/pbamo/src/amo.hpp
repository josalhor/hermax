#ifndef STRUCTUREDPB_AMO_HPP
#define STRUCTUREDPB_AMO_HPP

#include "structuredpb/cnf.hpp"
#include "structuredpb/types.hpp"

#include <unordered_set>

namespace structuredpb {

inline void add_amo_group(const std::vector<int>& group, CnfFormula& cnf,
                          VariableManager& variables, bool equality = false) {
    const auto n = group.size();
    // One complementary pair already selects exactly one occurrence.
    // All remaining occurrences must be false, even repeated polarities.
    // Avoid allocating a hash table on the common single-polarity path.
    std::size_t positive = 0;
    for (int lit : group)
        positive += lit > 0;
    if (positive && positive < n) {
        int pair_lit = 0;
        if (n <= 6) {
            for (std::size_t i = 0; i < n && !pair_lit; ++i)
                for (std::size_t j = i + 1; j < n; ++j)
                    if (group[i] == -group[j]) {
                        pair_lit = group[i];
                        break;
                    }
        } else {
            const bool minority_positive = positive <= n - positive;
            std::unordered_set<int> minority;
            minority.reserve(std::min(positive, n - positive));
            for (int lit : group)
                if ((lit > 0) == minority_positive)
                    minority.insert(lit);
            for (int lit : group)
                if ((lit > 0) != minority_positive && minority.count(-lit)) {
                    pair_lit = lit;
                    break;
                }
        }
        if (pair_lit) {
            bool first = true, second = true;
            for (int lit : group) {
                if (lit == pair_lit && first)
                    first = false;
                else if (lit == -pair_lit && second)
                    second = false;
                else
                    cnf.add_clause({-lit});
            }
            return;
        }
    }
    if (n <= (equality ? 5u : 6u)) {
        for (std::size_t i = 0; i < n; ++i) {
            for (std::size_t j = i + 1; j < n; ++j) {
                cnf.add_clause({-group[i], -group[j]});
            }
        }
        if (equality)
            cnf.add_clause(group);
        return;
    }
    // A cut means no input in this prefix has been selected.
    std::vector<int> cuts(n - 1);
    for (auto& cut : cuts)
        cut = variables.new_var();
    cnf.add_clause({-group.front(), -cuts.front()});
    for (std::size_t i = 1; i < cuts.size(); ++i) {
        cnf.add_clause({cuts[i - 1], -cuts[i]});
        cnf.add_clause({-group[i], cuts[i - 1]});
        cnf.add_clause({-group[i], -cuts[i]});
    }
    cnf.add_clause({cuts.back(), -group.back()});
    if (equality) {
        cnf.add_clause(group);
    } else {
        // Close the counter: it cannot invent a selection when all inputs are false.
        Clause closing{cuts.back()};
        closing.insert(closing.end(), group.begin(), group.end() - 1);
        cnf.add_clause(std::move(closing));
    }
}

inline void add_amo_groups(const GroupedLeqConstraint& constraint, CnfFormula& cnf,
                           VariableManager& variables) {
    if (!constraint.emit_amo)
        return;
    for (const auto& group : constraint.groups) {
        add_amo_group(group, cnf, variables);
    }
}

} // namespace structuredpb

#endif

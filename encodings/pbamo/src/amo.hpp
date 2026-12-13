#ifndef STRUCTUREDPB_AMO_HPP
#define STRUCTUREDPB_AMO_HPP

#include "structuredpb/cnf.hpp"
#include "structuredpb/types.hpp"

#include <cmath>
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
    // A shared selector is true exactly when the right side is occupied.
    // These small splits improve or tie both the clause and literal budgets
    // of the closed sequential encoding, with fewer auxiliary variables.
    std::size_t split = 0;
    if (equality && n <= 8)
        split = 3;
    else if (!equality && n <= 10)
        split = (n == 7 || n == 9) ? 4 : 3;
    if (split) {
        const int right_occupied = variables.new_var();
        std::vector<int> left(group.begin(), group.begin() + split);
        std::vector<int> right(group.begin() + split, group.end());
        left.push_back(right_occupied);
        right.push_back(-right_occupied);
        add_amo_group(left, cnf, variables, equality);
        add_amo_group(right, cnf, variables, true);
        return;
    }
    // A balanced rectangle minimizes rows + columns. With sequential axes,
    // a closed product costs 2s-2 auxiliaries, 2n+4s-6 clauses and
    // 6n+8s-16 literals (s = rows + columns). The literal budget is
    // tightest. Recursing on either axis can only improve these bounds.
    const auto width = static_cast<std::size_t>(std::ceil(std::sqrt(n)));
    const auto height = (n + width - 1) / width;
    if (8 * (height + width - 1) <= n) {
        auto axis = [&](std::size_t count, std::size_t stride, bool exact) {
            Clause occupied;
            occupied.reserve(count);
            for (std::size_t i = 0; i < count; ++i) {
                const int flag = variables.new_var();
                occupied.push_back(flag);
                Clause support{-flag};
                const auto first = stride == 1 ? i * width : i;
                const auto end = stride == 1 ? std::min(first + width, n) : n;
                for (auto j = first; j < end; j += stride) {
                    cnf.add_clause({-group[j], flag});
                    support.push_back(group[j]);
                }
                cnf.add_clause(std::move(support));
            }
            add_amo_group(occupied, cnf, variables, exact);
        };
        axis(height, 1, equality);
        axis(width, width, false);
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

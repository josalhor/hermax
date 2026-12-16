#ifndef STRUCTUREDPB_AMO_HPP
#define STRUCTUREDPB_AMO_HPP

#include "structuredpb/cnf.hpp"
#include "structuredpb/types.hpp"

#include <array>
#include <cmath>
#include <unordered_set>

namespace structuredpb {

template <bool Guarded>
inline void add_amo_exclusion(CnfFormula& cnf, std::initializer_list<int> clause) {
    if constexpr (Guarded)
        cnf.add_enforcement(clause.begin(), clause.size());
    else
        cnf.add_clause(clause);
}

// Grouped cuts with one support clause per four adjacent blocks.
// Each end block has three inputs; interior blocks have at most two.
// Forward occupancy and interior support remain active when enforcement is off.
template <bool Guarded>
inline void add_amo_checkpoint_chain(const std::vector<int>& group, CnfFormula& cnf,
                                     VariableManager& variables, bool known_eo) {
    const std::size_t n = group.size();
    const std::size_t blocks = 2 + (n - 5) / 2;
    const int first = variables.new_var();
    for (std::size_t i = 1; i < blocks - 1; ++i)
        variables.new_var();

    int a = -group[0], b = -group[1], c = -group[2];
    add_amo_exclusion<Guarded>(cnf, {a, b});
    add_amo_exclusion<Guarded>(cnf, {a, c});
    cnf.add_clause({a, -first});
    add_amo_exclusion<Guarded>(cnf, {b, c});
    cnf.add_clause({b, -first});
    cnf.add_clause({c, -first});

    std::size_t i = 3;
    int left = first;
    for (; i + 1 < n - 3; i += 2, ++left) {
        const int right = left + 1;
        a = -group[i];
        b = -group[i + 1];
        add_amo_exclusion<Guarded>(cnf, {a, b});
        add_amo_exclusion<Guarded>(cnf, {a, left});
        cnf.add_clause({a, -right});
        add_amo_exclusion<Guarded>(cnf, {b, left});
        cnf.add_clause({b, -right});
        cnf.add_clause({left, -right});
    }
    if (i < n - 3) {
        const int right = left + 1;
        a = -group[i];
        add_amo_exclusion<Guarded>(cnf, {a, left});
        cnf.add_clause({a, -right});
        cnf.add_clause({left, -right});
        left = right;
    }
    a = -group[n - 3];
    b = -group[n - 2];
    c = -group[n - 1];
    add_amo_exclusion<Guarded>(cnf, {a, b});
    add_amo_exclusion<Guarded>(cnf, {a, c});
    add_amo_exclusion<Guarded>(cnf, {a, left});
    add_amo_exclusion<Guarded>(cnf, {b, c});
    add_amo_exclusion<Guarded>(cnf, {b, left});
    add_amo_exclusion<Guarded>(cnf, {c, left});

    constexpr std::size_t gap = 4;
    std::array<int, 2 * gap + 4> support;
    auto end = [&](std::size_t block) {
        return block == blocks ? n : std::min(2 * block + 1, n - 3);
    };
    const auto stop = known_eo ? blocks : blocks - 1;
    for (std::size_t prev = 0; prev < stop;) {
        const auto next = std::min(prev + gap, stop);
        std::size_t count = 0;
        if (prev)
            support[count++] = -(first + static_cast<int>(prev - 1));
        if (next < blocks)
            support[count++] = first + static_cast<int>(next - 1);
        const auto start = prev ? end(prev) : 0;
        const auto finish = end(next);
        std::copy(group.begin() + start, group.begin() + finish, support.begin() + count);
        if (Guarded && next == blocks)
            cnf.add_enforcement(support.data(), count + finish - start);
        else
            cnf.add_clause(support.data(), count + finish - start);
        prev = next;
    }
}

template <bool Guarded = false>
inline void add_amo_group(const std::vector<int>& group, CnfFormula& cnf,
                          VariableManager& variables, bool equality = false,
                          bool checkpoints = false, bool known_eo = false, int parent = 0) {
    const auto n = group.size();
    // One complementary pair already selects exactly one occurrence.
    // All remaining occurrences must be false, even repeated polarities.
    // The asserted checkpoint caller has already normalized aliases.
    // Recursive groups preserve distinct absolute IDs.
    std::size_t positive = 0;
    if (!checkpoints) {
        for (int lit : group)
            positive += lit > 0;
    }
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
                if (Guarded && group[i] != parent && group[j] != parent)
                    add_amo_exclusion<Guarded>(cnf, {-group[i], -group[j]});
                else
                    cnf.add_clause({-group[i], -group[j]});
            }
        }
        if (equality) {
            if (Guarded && !parent)
                cnf.add_enforcement(group.data(), group.size());
            else
                cnf.add_clause(group);
        }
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
        // An inherited parent is the last input, so it remains on the right.
        add_amo_group<Guarded>(left, cnf, variables, equality, checkpoints, known_eo,
                               parent ? right_occupied : 0);
        add_amo_group<Guarded>(right, cnf, variables, true, checkpoints, true,
                               parent ? parent : -right_occupied);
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
            Clause support;
            for (std::size_t i = 0; i < count; ++i) {
                const auto first = stride == 1 ? i * width : i;
                const auto end = stride == 1 ? std::min(first + width, n) : n;
                if (checkpoints && first + stride >= end) {
                    occupied.push_back(group[first]);
                    continue;
                }
                const int flag = variables.new_var();
                occupied.push_back(flag);
                support.clear();
                support.push_back(-flag);
                for (auto j = first; j < end; j += stride) {
                    cnf.add_clause({-group[j], flag});
                    support.push_back(group[j]);
                }
                cnf.add_clause(support.data(), support.size());
            }
            add_amo_group<Guarded>(occupied, cnf, variables, exact, checkpoints, known_eo);
        };
        axis(height, 1, equality);
        axis(width, width, false);
        return;
    }
    if (checkpoints) {
        add_amo_checkpoint_chain<Guarded>(group, cnf, variables, known_eo);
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

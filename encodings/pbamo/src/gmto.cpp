#include "amo.hpp"
#include "structuredpb/mdd.hpp"
#include "structuredpb/gmto.hpp"

#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <stdexcept>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

// All threshold lists contain exactly the contiguous indices 0..maximum.
using DigitList = std::vector<int>;

struct Node {
    std::vector<DigitList> digits;
    std::vector<int> carries;
};

std::unordered_map<int, Weight> make_weight_map(const GroupedLeqConstraint& constraint) {
    std::unordered_map<int, Weight> out;
    out.reserve(constraint.terms.size());
    for (const auto& term : constraint.terms) {
        out.emplace(term.lit, term.weight);
    }
    return out;
}

std::vector<std::vector<int>>
preprocess_groups(const GroupedLeqConstraint& constraint,
                  const std::unordered_map<int, Weight>& weight_by_lit, CnfFormula& cnf) {
    std::vector<std::vector<int>> groups;
    groups.reserve(constraint.groups.size());
    for (const auto& group : constraint.groups) {
        std::vector<int> filtered;
        filtered.reserve(group.size());
        for (int lit : group) {
            const auto it = weight_by_lit.find(lit);
            if (it == weight_by_lit.end()) {
                throw std::invalid_argument(
                    "structuredpb: literal missing weight in gmto preprocess");
            }
            if (it->second > constraint.bound) {
                cnf.add_enforcement({-lit});
                continue;
            }
            filtered.push_back(lit);
        }
        if (!filtered.empty()) {
            groups.push_back(std::move(filtered));
        }
    }
    return groups;
}

Weight grouped_capacity(const std::vector<std::vector<int>>& groups,
                        const std::unordered_map<int, Weight>& weight_by_lit) {
    Weight total = 0;
    for (const auto& group : groups) {
        Weight best = 0;
        for (int lit : group) {
            const auto it = weight_by_lit.find(lit);
            if (it == weight_by_lit.end()) {
                throw std::invalid_argument("structuredpb: missing literal in grouped_capacity");
            }
            best = std::max(best, it->second);
        }
        if (std::numeric_limits<Weight>::max() - total < best) {
            return std::numeric_limits<Weight>::max();
        }
        total += best;
    }
    return total;
}

std::vector<int> weight_digits(Weight value, const std::vector<int>& base) {
    const std::size_t beta = base.size();
    std::vector<int> digits(beta + 1, 0);
    Weight q = value;
    for (std::size_t h = 0; h < beta; ++h) {
        const Weight lambda = static_cast<Weight>(base[h]);
        digits[h] = static_cast<int>(q % lambda);
        q /= lambda;
    }
    digits[beta] = static_cast<int>(q);
    return digits;
}

int select_radix(const std::vector<Weight>& quotients) {
    // Zero quotients contribute equally to every candidate. Any winning
    // radix >= 2 must divide at least one positive quotient.
    // Bounded candidates avoid factoring large coefficients and huge digit arrays.
    int best_radix = 2;
    std::size_t best_count = 0;
    for (int radix = 2; radix <= 256; ++radix) {
        std::size_t count = 0;
        for (Weight q : quotients) {
            if (q != 0 && q % static_cast<Weight>(radix) == 0)
                ++count;
        }
        if (count > best_count || (count == best_count && count > 0 && radix > best_radix)) {
            best_count = count;
            best_radix = radix;
        }
    }
    return best_radix;
}

std::vector<int> select_base_greedy(const GroupedLeqConstraint& constraint,
                                    const std::vector<std::vector<int>>& groups,
                                    const std::unordered_map<int, Weight>& weights) {
    std::vector<int> base;
    if (constraint.bound <= 1) {
        return base;
    }

    std::vector<Weight> reduced;
    reduced.reserve(constraint.terms.size());
    for (const auto& group : groups) {
        for (int lit : group)
            reduced.push_back(weights.at(lit));
    }

    Weight product = 1;
    while (product <= constraint.bound) {
        const int best_lambda = select_radix(reduced);
        base.push_back(best_lambda);

        const Weight lambda_w = static_cast<Weight>(best_lambda);
        if (product > std::numeric_limits<Weight>::max() / lambda_w) {
            break;
        }
        product *= lambda_w;

        for (Weight& q : reduced) {
            q /= lambda_w;
        }
    }

    return base;
}

int make_true_var(CnfFormula& cnf, VariableManager& vm) {
    const int lit = vm.new_var();
    cnf.add_clause({lit});
    return lit;
}

int get_lit(const DigitList& list, int idx) {
    return idx >= 0 && static_cast<std::size_t>(idx) < list.size() ? list[idx] : 0;
}

std::unique_ptr<Node> make_leaf(const std::vector<int>& group,
                                const std::unordered_map<int, Weight>& weight_by_lit,
                                const std::vector<int>& base, CnfFormula& cnf, VariableManager& vm,
                                int true_lit) {
    const std::size_t beta = base.size();
    auto node = std::make_unique<Node>();
    node->digits.resize(beta + 1);
    for (std::size_t h = 0; h <= beta; ++h) {
        node->digits[h].push_back(true_lit);
    }

    std::vector<std::vector<int>> group_digits;
    group_digits.reserve(group.size());
    for (int lit : group) {
        const auto it = weight_by_lit.find(lit);
        if (it == weight_by_lit.end()) {
            throw std::invalid_argument("structuredpb: literal missing weight in gmto");
        }
        group_digits.push_back(weight_digits(it->second, base));
    }

    for (std::size_t h = 0; h <= beta; ++h) {
        int max_digit = 0;
        for (const auto& dvec : group_digits) {
            max_digit = std::max(max_digit, dvec[h]);
        }
        auto& thresholds = node->digits[h];
        if (!max_digit)
            continue;
        if (group.size() == 1) {
            thresholds.resize(static_cast<std::size_t>(max_digit) + 1, group.front());
            continue;
        }
        // Each nonzero digit contributes to exactly one exact-weight bin.
        // Lower thresholds reuse the next threshold and add only new inputs.
        std::vector<std::vector<int>> exact(static_cast<std::size_t>(max_digit) + 1);
        for (std::size_t i = 0; i < group.size(); ++i) {
            const int digit = group_digits[i][h];
            if (digit)
                exact[digit].push_back(group[i]);
        }
        thresholds.resize(static_cast<std::size_t>(max_digit) + 1);
        int higher = 0;
        for (int sigma = max_digit; sigma > 0; --sigma) {
            const auto& sources = exact[sigma];
            if (!sources.empty()) {
                if (!higher && sources.size() == 1) {
                    higher = sources.front();
                } else {
                    const int output = vm.new_var();
                    if (higher)
                        cnf.add_clause({-higher, output});
                    for (int lit : sources)
                        cnf.add_clause({-lit, output});
                    higher = output;
                }
            }
            thresholds[sigma] = higher;
        }
    }

    return node;
}

std::unique_ptr<Node> make_parent(const Node* left, const Node* right, const std::vector<int>& base,
                                  CnfFormula& cnf, VariableManager& vm, int true_lit) {
    const std::size_t beta = base.size();
    auto node = std::make_unique<Node>();
    node->digits.resize(beta + 1);
    node->carries.assign(beta, 0);

    for (std::size_t h = 0; h <= beta; ++h) {
        node->digits[h].push_back(true_lit);
    }

    for (std::size_t h = 0; h < beta; ++h) {
        const int lambda = base[h];
        const bool has_carry_in = (h > 0 && node->carries[h - 1] != 0);

        const auto maximum = left->digits[h].size() - 1 + right->digits[h].size() - 1 +
                             static_cast<std::size_t>(has_carry_in);
        if (maximum >= static_cast<std::size_t>(lambda))
            node->carries[h] = vm.new_var();

        // Every count from zero to maximum is reachable in the threshold
        // abstraction. The modulo output never needs an index >= lambda.
        const auto max_idx = std::min(maximum, static_cast<std::size_t>(lambda - 1));
        for (std::size_t idx = 1; idx <= max_idx; ++idx)
            node->digits[h].push_back(vm.new_var());
    }

    {
        const bool has_carry_in = (beta > 0 && node->carries[beta - 1] != 0);
        const auto left_max = left->digits[beta].size() - 1;
        const auto right_max = right->digits[beta].size() - 1;
        // The signed indices below must also have room for an incoming carry.
        const auto limit = static_cast<std::size_t>(std::numeric_limits<int>::max() - 1);
        if (left_max > limit || right_max > limit - left_max ||
            static_cast<std::size_t>(has_carry_in) > limit - left_max - right_max)
            throw std::overflow_error("structuredpb: GMTO digit index range exhausted");
        const auto max_idx = left_max + right_max + static_cast<std::size_t>(has_carry_in);
        for (std::size_t idx = 1; idx <= max_idx; ++idx)
            node->digits[beta].push_back(vm.new_var());
    }

    for (std::size_t h = 0; h < beta; ++h) {
        const int lambda = base[h];
        const int carry = node->carries[h];
        const bool has_carry_in = (h > 0 && node->carries[h - 1] != 0);
        const int carry_in = has_carry_in ? node->carries[h - 1] : 0;

        for (int i = 0; static_cast<std::size_t>(i) < left->digits[h].size(); ++i) {
            const int li = get_lit(left->digits[h], i);
            for (int j = 0; static_cast<std::size_t>(j) < right->digits[h].size(); ++j) {
                const int rj = get_lit(right->digits[h], j);
                const int s = i + j;

                if (s < lambda) {
                    const int out = get_lit(node->digits[h], s);
                    if (out != 0) {
                        Clause cl{-li, -rj, out};
                        if (carry != 0) {
                            cl.push_back(carry);
                        }
                        cnf.add_clause(std::move(cl));
                    }
                }

                if (s >= lambda && carry != 0) {
                    cnf.add_clause({-li, -rj, carry});
                }

                if (s > lambda) {
                    const int out = get_lit(node->digits[h], s % lambda);
                    if (out != 0) {
                        cnf.add_clause({-li, -rj, out});
                    }
                }

                if (!has_carry_in) {
                    continue;
                }

                const int s1 = s + 1;
                if (s1 < lambda) {
                    const int out = get_lit(node->digits[h], s1);
                    if (out != 0) {
                        Clause cl{-carry_in, -li, -rj, out};
                        if (carry != 0) {
                            cl.push_back(carry);
                        }
                        cnf.add_clause(std::move(cl));
                    }
                }

                if (s1 >= lambda && carry != 0) {
                    cnf.add_clause({-carry_in, -li, -rj, carry});
                }

                if (s1 > lambda) {
                    const int out = get_lit(node->digits[h], s1 % lambda);
                    if (out != 0) {
                        cnf.add_clause({-carry_in, -li, -rj, out});
                    }
                }
            }
        }
    }

    {
        const bool has_carry_in = (beta > 0 && node->carries[beta - 1] != 0);
        const int carry_in = has_carry_in ? node->carries[beta - 1] : 0;

        for (int i = 0; static_cast<std::size_t>(i) < left->digits[beta].size(); ++i) {
            const int li = get_lit(left->digits[beta], i);
            for (int j = 0; static_cast<std::size_t>(j) < right->digits[beta].size(); ++j) {
                const int rj = get_lit(right->digits[beta], j);
                const int s = i + j;

                const int out = get_lit(node->digits[beta], s);
                if (out != 0) {
                    cnf.add_clause({-li, -rj, out});
                }

                if (has_carry_in) {
                    const int out1 = get_lit(node->digits[beta], s + 1);
                    if (out1 != 0) {
                        cnf.add_clause({-carry_in, -li, -rj, out1});
                    }
                }
            }
        }
    }

    return node;
}

std::unique_ptr<Node> build_balanced_tree(std::vector<std::unique_ptr<Node>> leaves,
                                          const std::vector<int>& base, CnfFormula& cnf,
                                          VariableManager& vm, int true_lit) {
    if (leaves.empty()) {
        return nullptr;
    }
    while (leaves.size() > 1) {
        std::vector<std::unique_ptr<Node>> next;
        next.reserve((leaves.size() + 1) / 2);
        for (std::size_t i = 0; i < leaves.size(); i += 2) {
            if (i + 1 == leaves.size()) {
                next.push_back(std::move(leaves[i]));
            } else {
                next.push_back(
                    make_parent(leaves[i].get(), leaves[i + 1].get(), base, cnf, vm, true_lit));
                // The parent owns its own thresholds; children are no longer read.
                leaves[i].reset();
                leaves[i + 1].reset();
            }
        }
        leaves = std::move(next);
    }
    return std::move(leaves.front());
}

void add_comparator(Node* root, const std::vector<int>& base, Weight bound, CnfFormula& cnf) {
    if (root == nullptr) {
        return;
    }

    if (bound == std::numeric_limits<Weight>::max()) {
        return;
    }

    const Weight strict_k = bound + static_cast<Weight>(1);
    const auto kdigits = weight_digits(strict_k, base);
    const std::size_t beta = base.size();

    auto add_for_digit = [&](std::size_t h, int threshold, const std::vector<int>& prefix,
                             bool include_threshold) {
        for (int idx = 0; static_cast<std::size_t>(idx) < root->digits[h].size(); ++idx) {
            const bool beyond = include_threshold ? (idx >= threshold) : (idx > threshold);
            if (!beyond) {
                continue;
            }
            const int lit = get_lit(root->digits[h], idx);
            if (lit == 0) {
                continue;
            }
            Clause cl;
            cl.reserve(prefix.size() + 1);
            for (int guard : prefix) {
                cl.push_back(guard);
            }
            cl.push_back(-lit);
            cnf.add_enforcement(std::move(cl));
        }
    };

    if (beta == 0) {
        add_for_digit(0, kdigits[0], {}, true);
        return;
    }

    std::vector<int> prefix;
    add_for_digit(beta, kdigits[beta], prefix, false);

    if (kdigits[beta] > 0) {
        const int eq_lit = get_lit(root->digits[beta], kdigits[beta]);
        if (eq_lit == 0) {
            return;
        }
        prefix.push_back(-eq_lit);
    }

    for (std::size_t h = beta; h-- > 1;) {
        add_for_digit(h, kdigits[h], prefix, false);
        if (kdigits[h] > 0) {
            const int eq_lit = get_lit(root->digits[h], kdigits[h]);
            if (eq_lit == 0) {
                return;
            }
            prefix.push_back(-eq_lit);
        }
    }

    add_for_digit(0, kdigits[0], prefix, true);
}

} // namespace

EncodeResult GmtoEncoder::encode(const GroupedLeqConstraint& constraint,
                                 const EncodeOptions& options) const {
    constraint.validate();
    if (constraint.bound == std::numeric_limits<Weight>::max())
        return MddEncoder().encode(constraint, options);
    const int top_id = options.effective_top_id(constraint);

    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    VariableManager vm(top_id);
    result.cnf.num_vars = top_id;

    add_amo_groups(constraint, result.cnf, vm);
    const auto weight_by_lit = make_weight_map(constraint);
    const auto groups = preprocess_groups(constraint, weight_by_lit, result.cnf);

    if (groups.empty()) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    if (grouped_capacity(groups, weight_by_lit) <= constraint.bound) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    const auto base = select_base_greedy(constraint, groups, weight_by_lit);

    const int true_lit = make_true_var(result.cnf, vm);

    std::vector<std::unique_ptr<Node>> leaves;
    leaves.reserve(groups.size());
    for (const auto& group : groups) {
        leaves.push_back(make_leaf(group, weight_by_lit, base, result.cnf, vm, true_lit));
    }

    auto root = build_balanced_tree(std::move(leaves), base, result.cnf, vm, true_lit);
    add_comparator(root.get(), base, constraint.bound, result.cnf);

    result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

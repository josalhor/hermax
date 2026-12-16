#include "amo.hpp"
#include "structuredpb/rggt_equality.hpp"

#include "min_ratio_tree.hpp"
#include "compressed_domain.hpp"
#include "unit_equality_plan.hpp"

#include <algorithm>
#include <functional>
#include <memory>
#include <queue>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

struct Signal {
    int lit = 0;
    bool value = false;

    static Signal constant(bool value) { return {0, value}; }
    static Signal literal(int lit) { return {lit, false}; }
    Signal operator!() const { return lit ? literal(-lit) : constant(!value); }
    bool operator==(Signal other) const { return lit == other.lit && value == other.value; }
};

void add_clause(CnfFormula& cnf, std::initializer_list<Signal> signals) {
    Clause clause;
    for (Signal signal : signals) {
        if (!signal.lit) {
            if (signal.value)
                return;
            continue;
        }
        if (std::find(clause.begin(), clause.end(), -signal.lit) != clause.end())
            return;
        if (std::find(clause.begin(), clause.end(), signal.lit) == clause.end()) {
            clause.push_back(signal.lit);
        }
    }
    cnf.add_clause(std::move(clause));
}

struct Node {
    detail::ReachableDomain vals; // planning domain
    std::vector<Weight> support;  // exact surviving threshold values
    std::vector<WeightedLiteral> terms;
    std::vector<Signal> thresholds;
    Node* left = nullptr;
    Node* right = nullptr;
};

struct SumTree {
    std::vector<std::unique_ptr<Node>> nodes;
    Node* root = nullptr;
};

SumTree build_tree(const GroupedLeqConstraint& sum,
                   const std::unordered_map<int, Weight>& weights) {
    SumTree tree;
    std::vector<Node*> leaves;
    for (const auto& group : sum.groups) {
        auto node = std::make_unique<Node>();
        std::vector<Weight> values{0};
        for (int lit : group) {
            const Weight weight = weights.at(lit);
            node->terms.push_back({lit, weight});
            if (weight <= sum.bound)
                values.push_back(weight);
        }
        std::sort(values.begin(), values.end());
        values.erase(std::unique(values.begin(), values.end()), values.end());
        node->vals = detail::ReachableDomain::from_points(std::move(values), sum.bound, false);
        leaves.push_back(node.get());
        tree.nodes.push_back(std::move(node));
    }
    const auto merge = [&](Node* left, Node* right) {
        auto parent = std::make_unique<Node>();
        parent->left = left;
        parent->right = right;
        parent->vals = detail::domain_sum(left->vals, right->vals, sum.bound, false);
        Node* result = parent.get();
        tree.nodes.push_back(std::move(parent));
        return result;
    };
    const auto final_merge = [&](Node* left, Node* right) {
        auto parent = std::make_unique<Node>();
        parent->left = left;
        parent->right = right;
        if (detail::visit_fixed_sum(left->vals, right->vals, sum.bound,
                                    [](Weight, Weight) { return true; }))
            parent->vals = detail::ReachableDomain::from_points({sum.bound}, sum.bound, false);
        Node* result = parent.get();
        tree.nodes.push_back(std::move(parent));
        return result;
    };
    // Alias inputs retain their original tree. All independent unit-weight
    // groups have the same {0,1} planning domain, regardless of group size.
    if (sum.bound > 0 && sum.bound < leaves.size() &&
        std::all_of(
            sum.terms.begin(), sum.terms.end(),
            [&](const auto& t) { return t.weight == 1 && !weights.count(-t.lit); })) {
        const auto plan = detail::plan_unit_equality(leaves.size(), sum.bound);
        const auto build = [&](auto&& self, std::size_t first, std::size_t n, bool root) -> Node* {
            if (n == 1)
                return leaves[first];
            const auto a = plan.splits[n];
            auto left = self(self, first, a, false);
            auto right = self(self, first + a, n - a, false);
            return root ? final_merge(left, right) : merge(left, right);
        };
        tree.root = build(build, 0, leaves.size(), true);
    } else {
        tree.root = detail::merge_min_ratio_tree(
            std::move(leaves),
            [&](const Node* left, const Node* right) {
                return detail::domain_sum_size(left->vals, right->vals, sum.bound, false);
            },
            merge, final_merge,
            [&](const Node* node) { return node->vals.size() - 1 == sum.bound; });
    }

    return tree;
}

void restrict_to_support(Node* node) {
    if (!node->left)
        return;
    auto& left_domain = node->left->vals;
    auto& right_domain = node->right->vals;
    auto& left = node->left->support;
    auto& right = node->right->support;
    // A fixed root sum (and other fixed sums deeper in the tree) can
    // restrict huge compressed domains without materializing either one.
    if (node->support.size() == 1) {
        detail::visit_fixed_sum(left_domain, right_domain, node->support.front(),
                                [&](Weight a, Weight b) {
                                    left.push_back(a);
                                    right.push_back(b);
                                    return false;
                                });
        std::reverse(right.begin(), right.end());
        left_domain = {};
        right_domain = {};
        restrict_to_support(node->left);
        restrict_to_support(node->right);
        return;
    }
    left = std::move(left_domain).take_points();
    right = std::move(right_domain).take_points();
    left_domain = {};
    right_domain = {};
    std::vector<bool> keep_left(left.size(), false), keep_right(right.size(), false);
    const Weight maximum = node->support.back();
    if (maximum - node->support.front() == node->support.size() - 1) {
        // For a contiguous parent support, a child value survives iff
        // some sibling value places the sum inside that interval.
        // The largest sibling value below the upper bound is sufficient.
        const Weight minimum = node->support.front();
        const auto mark = [&](const auto& a, const auto& b, auto& keep) {
            std::size_t end = b.size();
            for (std::size_t i = 0; i < a.size() && a[i] <= maximum; ++i) {
                while (end && b[end - 1] > maximum - a[i])
                    --end;
                if (!end)
                    break;
                keep[i] = a[i] >= minimum || b[end - 1] >= minimum - a[i];
            }
        };
        mark(left, right, keep_left);
        mark(right, left, keep_right);
    } else if (node->support.size() <= std::min(left.size(), right.size()) / 2) {
        // For sparse parent support, enumerate each target diagonal instead
        // of the Cartesian product. No extra storage beyond the keep masks.
        for (Weight total : node->support) {
            detail::fixed_sum_pairs(left, right, total, [&](std::size_t i, std::size_t j) {
                keep_left[i] = keep_right[j] = true;
                return false;
            });
        }
    } else {
        for (std::size_t i = 0; i < left.size(); ++i) {
            if (left[i] > maximum)
                continue;
            for (std::size_t j = 0; j < right.size() && right[j] <= maximum - left[i]; ++j) {
                if (std::binary_search(node->support.begin(), node->support.end(),
                                       left[i] + right[j])) {
                    keep_left[i] = keep_right[j] = true;
                }
            }
        }
    }
    const auto retain = [](std::vector<Weight>& values, const std::vector<bool>& keep) {
        std::size_t out = 0;
        for (std::size_t i = 0; i < values.size(); ++i) {
            if (keep[i])
                values[out++] = values[i];
        }
        values.resize(out);
    };
    retain(left, keep_left);
    retain(right, keep_right);
    restrict_to_support(node->left);
    restrict_to_support(node->right);
}

Signal at_least(const Node& node, Weight value) {
    const auto it = std::lower_bound(node.support.begin(), node.support.end(), value);
    if (it == node.support.end())
        return Signal::constant(false);
    return node.thresholds[static_cast<std::size_t>(it - node.support.begin())];
}

Signal at_most(const Node& node, Weight value) {
    const auto it = std::upper_bound(node.support.begin(), node.support.end(), value);
    if (it == node.support.end())
        return Signal::constant(true);
    return !node.thresholds[static_cast<std::size_t>(it - node.support.begin())];
}

void encode_leaf(Node& node, VariableManager& vm, CnfFormula& cnf) {
    Clause allowed;
    std::vector<Clause> exact(node.support.size());
    for (const auto& term : node.terms) {
        const auto it = std::lower_bound(node.support.begin(), node.support.end(), term.weight);
        if (it == node.support.end() || *it != term.weight) {
            cnf.add_clause({-term.lit});
        } else {
            allowed.push_back(term.lit);
            exact[static_cast<std::size_t>(it - node.support.begin())].push_back(term.lit);
        }
    }
    if (node.support.front() != 0)
        cnf.add_clause(allowed);

    // Every non-minimal reachable weight is represented by at least one
    // literal. Only a singleton highest weight can alias an input.
    for (std::size_t i = 1; i < node.support.size(); ++i) {
        if (i + 1 == node.support.size() && exact[i].size() == 1)
            node.thresholds[i] = Signal::literal(exact[i].front());
        else
            node.thresholds[i] = Signal::literal(vm.new_var());
    }
    // Factor the nested ORs. Every original implication and reverse OR
    // clause is obtainable by unit propagation along this chain.
    for (std::size_t i = 1; i < node.support.size(); ++i) {
        auto& sources = exact[i];
        if (i + 1 == node.support.size() && sources.size() == 1)
            continue;
        if (i + 1 < node.support.size())
            sources.push_back(node.thresholds[i + 1].lit);
        const int output = node.thresholds[i].lit;
        for (int lit : sources)
            cnf.add_clause({-lit, output});
        sources.push_back(-output);
        cnf.add_clause(std::move(sources));
    }
}

void encode_fixed_sum(const Node& node, CnfFormula& cnf) {
    const auto& left = *node.left;
    const auto& right = *node.right;
    // Support filtering makes the child domains complementary around total.
    // Every threshold on the left is equivalent to one upper bound on the right.
    for (std::size_t i = 1; i < left.support.size(); ++i) {
        const Signal a = left.thresholds[i];
        const Signal b = !right.thresholds[right.support.size() - i];
        add_clause(cnf, {!a, b});
        add_clause(cnf, {a, !b});
    }
}

void encode_addition(const Node& node, CnfFormula& cnf) {
    const auto& left = *node.left;
    const auto& right = *node.right;
    const Weight maximum = node.support.back();
    // When the parent domain is small, skip entire runs of identical
    // consequents. The first j in each run is exactly the original one.
    std::size_t log_right = 1;
    for (auto n = right.support.size(); n > 1; n /= 2)
        ++log_right;
    const bool jump = node.support.size() <= right.support.size() / log_right / 2;
    for (std::size_t i = 0; i < left.support.size(); ++i) {
        Signal previous;
        bool have_previous = false;
        for (std::size_t j = 0; j < right.support.size();) {
            const bool fits =
                left.support[i] <= maximum && right.support[j] <= maximum - left.support[i];
            const Signal consequence =
                fits ? at_least(node, left.support[i] + right.support[j]) : Signal::constant(false);
            if (!have_previous || !(consequence == previous)) {
                add_clause(cnf, {!left.thresholds[i], !right.thresholds[j], consequence});
            }
            previous = consequence;
            have_previous = true;
            if (jump) {
                if (!fits)
                    break;
                const auto next_parent = std::lower_bound(node.support.begin(), node.support.end(),
                                                          left.support[i] + right.support[j]);
                j = static_cast<std::size_t>(std::upper_bound(right.support.begin() + j + 1,
                                                              right.support.end(),
                                                              *next_parent - left.support[i]) -
                                             right.support.begin());
            } else
                ++j;
        }
        have_previous = false;
        for (std::size_t end = right.support.size(); end > 0;) {
            const auto j = end - 1;
            const bool fits =
                left.support[i] <= maximum && right.support[j] <= maximum - left.support[i];
            const Signal consequence =
                fits ? at_most(node, left.support[i] + right.support[j]) : Signal::constant(true);
            if (!have_previous || !(consequence == previous)) {
                const Signal a =
                    i + 1 < left.support.size() ? !left.thresholds[i + 1] : Signal::constant(true);
                const Signal b = j + 1 < right.support.size() ? !right.thresholds[j + 1]
                                                              : Signal::constant(true);
                add_clause(cnf, {!a, !b, consequence});
            }
            previous = consequence;
            have_previous = true;
            if (jump) {
                const auto next_parent =
                    fits ? std::upper_bound(node.support.begin(), node.support.end(),
                                            left.support[i] + right.support[j])
                         : node.support.end();
                if (next_parent == node.support.begin())
                    break;
                const auto boundary = *std::prev(next_parent);
                if (boundary <= left.support[i])
                    break;
                end = static_cast<std::size_t>(std::lower_bound(right.support.begin(),
                                                                right.support.begin() + j,
                                                                boundary - left.support[i]) -
                                               right.support.begin());
            } else
                --end;
        }
    }
}

void encode_tree(Node& node, VariableManager& vm, CnfFormula& cnf) {
    node.thresholds.assign(node.support.size(), Signal::constant(true));
    if (!node.left) {
        encode_leaf(node, vm, cnf);
        return; // The leaf chain already includes threshold monotonicity.
    } else {
        encode_tree(*node.left, vm, cnf);
        encode_tree(*node.right, vm, cnf);
        for (std::size_t i = 1; i < node.support.size(); ++i) {
            node.thresholds[i] = Signal::literal(vm.new_var());
        }
        if (node.support.size() == 1)
            encode_fixed_sum(node, cnf);
        else
            encode_addition(node, cnf);
    }
    for (std::size_t i = 2; i < node.thresholds.size(); ++i) {
        add_clause(cnf, {!node.thresholds[i], node.thresholds[i - 1]});
    }
}

} // namespace

EncodeResult encode_rggt_equality(const GroupedLeqConstraint& sum, const EncodeOptions& options) {
    if (!options.conditions.empty())
        throw std::invalid_argument("conditional native equality is not supported");
    sum.validate();
    const int top_id = sum.effective_top_id(options.top_id);
    EncodeResult result(options.clause_memory);
    result.cnf.num_vars = top_id;
    VariableManager vm(top_id);
    add_amo_groups(sum, result.cnf, vm);
    std::unordered_map<int, Weight> weights;
    weights.reserve(sum.terms.size());
    for (const auto& term : sum.terms)
        weights.emplace(term.lit, term.weight);
    Weight capacity = 0;
    bool above = false;
    for (const auto& group : sum.groups) {
        Weight maximum = 0;
        for (int lit : group)
            maximum = std::max(maximum, weights.at(lit));
        if (maximum > sum.bound - capacity) {
            above = true;
            break;
        }
        capacity += maximum;
    }
    if (!above) {
        if (capacity < sum.bound)
            result.cnf.add_clause({});
        else {
            // At maximum every group must select one of its maximum weights.
            for (const auto& group : sum.groups) {
                Weight maximum = 0;
                for (int lit : group)
                    maximum = std::max(maximum, weights.at(lit));
                Clause allowed;
                for (int lit : group) {
                    if (weights.at(lit) == maximum)
                        allowed.push_back(lit);
                    else
                        result.cnf.add_clause({-lit});
                }
                result.cnf.add_clause(std::move(allowed));
            }
        }
    } else {
        auto tree = build_tree(sum, weights);
        std::unordered_map<int, Weight>().swap(weights);
        if (!tree.root || !tree.root->vals.contains(sum.bound)) {
            result.cnf.add_clause({});
        } else {
            tree.root->support = {sum.bound};
            tree.root->vals = {};
            restrict_to_support(tree.root);
            encode_tree(*tree.root, vm, result.cnf);
        }
    }
    result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

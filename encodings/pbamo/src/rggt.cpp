#include "amo.hpp"
#include "preprocess_leq.hpp"
#include "structuredpb/mdd.hpp"
#include "structuredpb/rggt.hpp"

#include "min_ratio_tree.hpp"
#include "compressed_domain.hpp"

#include <algorithm>
#include <cstddef>
#include <functional>
#include <limits>
#include <memory>
#include <optional>
#include <queue>
#include <stdexcept>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

struct TermRef {
    int lit = 0;
    Weight weight = 0;
};

using Interval = detail::DomainInterval;

struct Node {
    bool leaf = false;
    detail::ReachableDomain vals;
    std::vector<Interval> intervals;
    std::vector<TermRef> terms;
    Node* left = nullptr;
    Node* right = nullptr;
    bool is_root = false;
};

Weight clip_sum(Weight lhs, Weight rhs, Weight cap) {
    if (lhs >= cap || rhs >= cap) {
        return cap;
    }
    if (lhs > cap - rhs) {
        return cap;
    }
    return lhs + rhs;
}

void sort_unique(std::vector<Weight>& vals) {
    std::sort(vals.begin(), vals.end());
    vals.erase(std::unique(vals.begin(), vals.end()), vals.end());
}

std::vector<std::vector<TermRef>> build_mutable_groups(const GroupedLeqConstraint& constraint) {
    std::unordered_map<int, Weight> weight_by_lit;
    weight_by_lit.reserve(constraint.terms.size());
    for (const auto& term : constraint.terms) {
        weight_by_lit.emplace(term.lit, term.weight);
    }
    std::vector<std::vector<TermRef>> groups;
    groups.reserve(constraint.groups.size());
    for (const auto& group : constraint.groups) {
        std::vector<TermRef> terms;
        terms.reserve(group.size());
        for (int lit : group) {
            terms.push_back(TermRef{lit, weight_by_lit.at(lit)});
        }
        groups.push_back(std::move(terms));
    }
    return groups;
}

std::vector<Weight> leaf_vals(const std::vector<TermRef>& terms, Weight cap) {
    std::vector<Weight> vals;
    vals.reserve(terms.size() + 1);
    vals.push_back(0);
    for (const auto& term : terms) {
        vals.push_back(std::min(term.weight, cap));
    }
    sort_unique(vals);
    return vals;
}

Node* build_leaf(std::vector<std::unique_ptr<Node>>& storage, const std::vector<TermRef>& terms,
                 Weight cap) {
    auto node = std::make_unique<Node>();
    node->leaf = true;
    node->terms = terms;
    node->vals = detail::ReachableDomain::from_points(leaf_vals(terms, cap), cap);
    storage.push_back(std::move(node));
    return storage.back().get();
}

Node* merge_nodes(std::vector<std::unique_ptr<Node>>& storage, Node* left, Node* right,
                  Weight cap) {
    auto node = std::make_unique<Node>();
    node->left = left;
    node->right = right;
    node->vals = detail::domain_sum(left->vals, right->vals, cap);
    storage.push_back(std::move(node));
    return storage.back().get();
}

Node* build_min_ratio_tree(std::vector<std::vector<TermRef>> const& groups,
                           std::vector<std::unique_ptr<Node>>& storage, Weight cap) {
    std::vector<Node*> active;
    active.reserve(groups.size());
    for (const auto& group : groups) {
        active.push_back(build_leaf(storage, group, cap));
    }
    if (active.empty()) {
        return nullptr;
    }
    Node* root = detail::merge_min_ratio_tree(
        std::move(active),
        [cap](const Node* left, const Node* right) {
            return detail::domain_sum_size(left->vals, right->vals, cap);
        },
        [&](Node* left, Node* right) { return merge_nodes(storage, left, right, cap); },
        [&](Node* left, Node* right) {
            auto node = std::make_unique<Node>();
            node->left = left;
            node->right = right;
            // Only the root's overflow predicate matters, not its sumset.
            storage.push_back(std::move(node));
            return storage.back().get();
        }, [&](const Node* node) {
            return node->vals.size() - 1 == cap;
        });
    root->is_root = true;
    return root;
}

std::size_t interval_index(const std::vector<Interval>& intervals, Weight value) {
    const auto it =
        std::lower_bound(intervals.begin(), intervals.end(), value,
                         [](const Interval& interval, Weight v) { return interval.hi < v; });
    if (it != intervals.end() && it->lo <= value) {
        return static_cast<std::size_t>(it - intervals.begin());
    }
    throw std::logic_error("structuredpb: interval lookup failed");
}

void merge_adjacent_child_intervals(const Node* parent, Node* child, const Node* sibling,
                                    Weight cap) {
    detail::partition_by_sum(parent->intervals, child->vals, sibling->vals, cap, child->intervals);
}

void make_child_intervals(Node* node, Weight cap) {
    if (node == nullptr || node->leaf) {
        return;
    }
    merge_adjacent_child_intervals(node, node->left, node->right, cap);
    merge_adjacent_child_intervals(node, node->right, node->left, cap);
    make_child_intervals(node->left, cap);
    make_child_intervals(node->right, cap);
}

void initialize_root_intervals(Node* root, Weight cap) {
    root->intervals.clear();
    if (root == nullptr) {
        return;
    }
    if (!root->leaf) {
        // All reachable non-overflow sums belong to the same interval.
        // Its unreachable gaps and endpoint have no effect on the encoding.
        root->intervals.push_back({0, cap - 1});
        if (clip_sum(root->left->vals.back(), root->right->vals.back(), cap) == cap)
            root->intervals.push_back({cap, cap});
        return;
    }
    root->intervals.push_back({0, *root->vals.predecessor(cap - 1)});
    if (root->vals.back() == cap)
        root->intervals.push_back({cap, cap});
}

bool reduce_leaf_terms(std::vector<std::vector<TermRef>>& groups,
                       const std::vector<std::unique_ptr<Node>>& storage, Weight cap) {
    bool changed = false;
    std::size_t group_index = 0;
    for (const auto& node_ptr : storage) {
        const Node& node = *node_ptr;
        if (!node.leaf) {
            continue;
        }
        auto& group = groups[group_index++];
        // A clipped term belongs to exactly one interval. No need to
        // scan the entire group once per interval that was merged.
        if (std::any_of(node.intervals.begin(), node.intervals.end(),
                        [](const Interval& i) { return i.lo < i.hi; })) {
            for (auto& term : group) {
                const Weight clipped = std::min(term.weight, cap);
                const auto& interval = node.intervals[interval_index(node.intervals, clipped)];
                if (interval.lo < clipped) {
                    term.weight = interval.lo;
                    changed = true;
                }
            }
        }
        group.erase(std::remove_if(group.begin(), group.end(),
                                   [](const TermRef& term) { return term.weight == 0; }),
                    group.end());
    }
    groups.erase(std::remove_if(groups.begin(), groups.end(),
                                [](const std::vector<TermRef>& group) { return group.empty(); }),
                 groups.end());
    return changed;
}

struct BuiltTree {
    std::vector<std::vector<TermRef>> groups;
    std::vector<std::unique_ptr<Node>> storage;
    Node* root = nullptr;
};

BuiltTree build_reduced_tree(const GroupedLeqConstraint& constraint, Weight cap) {
    BuiltTree built;
    built.groups = build_mutable_groups(constraint);
    bool changed = false;
    do {
        changed = false;
        built.storage.clear();
        built.root = build_min_ratio_tree(built.groups, built.storage, cap);
        if (built.root == nullptr) {
            return built;
        }
        initialize_root_intervals(built.root, cap);
        make_child_intervals(built.root, cap);
        changed = reduce_leaf_terms(built.groups, built.storage, cap);
    } while (changed);
    // The last pass made no reductions, so its tree and intervals already
    // describe built.groups. Keep that tree instead of rebuilding it unchanged.
    return built;
}

struct EncodedNodeInfo {
    std::vector<int> interval_vars;
};

int parent_interval_var(const Node* node, std::size_t idx, Weight cap,
                        const std::unordered_map<const Node*, EncodedNodeInfo>& info) {
    if (node->is_root) {
        const auto& interval = node->intervals[idx];
        if (interval.lo == cap) {
            const auto& vars = info.at(node).interval_vars;
            return vars[idx];
        }
        return 0;
    }
    return info.at(node).interval_vars[idx];
}

void encode_internal(Node* node, Weight cap, VariableManager& vm, CnfFormula& cnf,
                     std::unordered_map<const Node*, EncodedNodeInfo>& info) {
    if (node == nullptr) {
        return;
    }
    if (node->leaf) {
        EncodedNodeInfo leaf_info;
        leaf_info.interval_vars.resize(node->intervals.size(), 0);
        // Bucket terms in a compact linked index. Reverse insertion
        // retains the original clause order without per-interval vectors.
        if (node->intervals.size() == 2 && node->intervals.front().lo == 0) {
            const auto lo = node->intervals[1].lo;
            int first = 0, aux = 0;
            for (const auto& term : node->terms) {
                if (std::min(term.weight, cap) != lo)
                    continue;
                if (!first)
                    first = term.lit;
                else {
                    if (!aux) {
                        aux = vm.new_var();
                        cnf.add_clause({-first, aux});
                    }
                    cnf.add_clause({-term.lit, aux});
                }
            }
            if (!first)
                throw std::logic_error("structuredpb: missing linked term for leaf interval");
            leaf_info.interval_vars[1] = aux ? aux : first;
        } else if (node->intervals.size() > 1 || node->intervals.front().lo != 0) {
            const auto missing = std::numeric_limits<std::size_t>::max();
            std::vector<std::size_t> heads(node->intervals.size(), missing);
            std::vector<std::size_t> next(node->terms.size(), missing);
            for (std::size_t i = node->terms.size(); i-- > 0;) {
                const Weight clipped = std::min(node->terms[i].weight, cap);
                const auto idx = interval_index(node->intervals, clipped);
                const auto lo = node->intervals[idx].lo;
                if (lo == 0)
                    continue;
                if (clipped != lo)
                    throw std::logic_error("structuredpb: unreduced leaf term");
                next[i] = heads[idx];
                heads[idx] = i;
            }
            for (std::size_t idx = 0; idx < node->intervals.size(); ++idx) {
                if (node->intervals[idx].lo == 0)
                    continue;
                const auto first = heads[idx];
                if (first == missing)
                    throw std::logic_error("structuredpb: missing linked term for leaf interval");
                if (next[first] == missing) {
                    leaf_info.interval_vars[idx] = node->terms[first].lit;
                } else {
                    const int aux = vm.new_var();
                    leaf_info.interval_vars[idx] = aux;
                    for (auto i = first; i != missing; i = next[i])
                        cnf.add_clause({-node->terms[i].lit, aux});
                }
            }
        }
        info.emplace(node, std::move(leaf_info));
        return;
    }

    encode_internal(node->left, cap, vm, cnf, info);
    encode_internal(node->right, cap, vm, cnf, info);

    EncodedNodeInfo node_info;
    node_info.interval_vars.resize(node->intervals.size(), 0);
    for (std::size_t idx = 0; idx < node->intervals.size(); ++idx) {
        const Interval interval = node->intervals[idx];
        if (interval.lo == 0) {
            continue;
        }
        if (node->is_root && interval.lo < cap) {
            continue;
        }
        node_info.interval_vars[idx] = vm.new_var();
    }
    info.emplace(node, std::move(node_info));

    const auto add_pass_clause = [&](const Node* child) {
        const auto& child_info = info.at(child).interval_vars;
        for (std::size_t child_idx = 0; child_idx < child->intervals.size(); ++child_idx) {
            const Interval child_interval = child->intervals[child_idx];
            const int child_var = child_info[child_idx];
            if (child_var == 0) {
                continue;
            }
            const auto parent_idx = interval_index(node->intervals, child_interval.lo);
            if (child_interval.hi > node->intervals[parent_idx].hi)
                throw std::logic_error("structuredpb: child interval crosses parent boundary");
            const int parent_var = parent_interval_var(node, parent_idx, cap, info);
            if (parent_var != 0)
                cnf.add_clause({-child_var, parent_var});
        }
    };
    add_pass_clause(node->left);
    add_pass_clause(node->right);

    const auto& left_vars = info.at(node->left).interval_vars;
    const auto& right_vars = info.at(node->right).interval_vars;
    std::size_t first_right = node->is_root ? node->right->intervals.size() : 0;
    for (std::size_t li = 0; li < node->left->intervals.size(); ++li) {
        const int lvar = left_vars[li];
        if (lvar == 0) {
            continue;
        }
        const Interval lint = node->left->intervals[li];
        if (node->is_root) {
            // Safe pairs emit no root clause. Skip that entire prefix;
            // the first overflowing interval moves monotonically left.
            while (first_right && node->right->intervals[first_right - 1].lo >= cap - lint.lo)
                --first_right;
        }
        for (std::size_t ri = first_right; ri < node->right->intervals.size(); ++ri) {
            const int rvar = right_vars[ri];
            if (rvar == 0) {
                continue;
            }
            const Interval rint = node->right->intervals[ri];
            const Weight sum_lo = clip_sum(lint.lo, rint.lo, cap);
            const Weight sum_hi = clip_sum(lint.hi, rint.hi, cap);
            const auto parent_idx = interval_index(node->intervals, sum_lo);
            if (sum_hi > node->intervals[parent_idx].hi)
                throw std::logic_error("structuredpb: sum interval crosses parent boundary");
            const int parent_var = parent_interval_var(node, parent_idx, cap, info);
            if (parent_var != 0)
                cnf.add_clause({-lvar, -rvar, parent_var});
        }
    }
}

} // namespace

EncodeResult RggtEncoder::encode(const GroupedLeqConstraint& constraint,
                                 const EncodeOptions& options) const {
    constraint.validate();
    if (constraint.bound == std::numeric_limits<Weight>::max())
        return MddEncoder().encode(constraint, options);
    const int top_id = options.effective_top_id(constraint);

    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    VariableManager vm(top_id);
    result.cnf.num_vars = top_id;
    add_amo_groups(constraint, result.cnf, vm);

    const auto prepared = detail::preprocess_leq(constraint, result.cnf);
    if (prepared.redundant) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }
    const Weight cap = prepared.constraint.bound + 1;
    const auto built = build_reduced_tree(prepared.constraint, cap);
    if (built.root == nullptr || built.groups.empty()) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    if (built.root->leaf) {
        for (const auto& term : built.root->terms) {
            if (term.weight > prepared.constraint.bound) {
                result.cnf.add_enforcement({-term.lit});
            }
        }
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    std::unordered_map<const Node*, EncodedNodeInfo> info;
    info.reserve(built.storage.size());
    encode_internal(built.root, cap, vm, result.cnf, info);

    const auto root_it = info.find(built.root);
    if (root_it != info.end()) {
        for (std::size_t idx = 0; idx < built.root->intervals.size(); ++idx) {
            if (built.root->intervals[idx].lo == cap) {
                const int overflow = root_it->second.interval_vars[idx];
                if (overflow != 0) {
                    result.cnf.add_enforcement({-overflow});
                }
            }
        }
    }

    result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

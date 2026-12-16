#include "amo.hpp"
#include "preprocess_leq.hpp"
#include "structuredpb/mdd.hpp"

#include <algorithm>
#include <functional>
#include <limits>
#include <map>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

constexpr int kTrueTerminal = -1;
constexpr int kFalseTerminal = -2;
#ifndef STRUCTUREDPB_MDD_RECURSIVE_LIMIT
#define STRUCTUREDPB_MDD_RECURSIVE_LIMIT 512
#endif
constexpr std::size_t kRecursiveLimit = STRUCTUREDPB_MDD_RECURSIVE_LIMIT;

using Arc = std::pair<int, int>; // first term index of a run, child

struct Node {
    int var = 0;
    int else_child = kTrueTerminal;
    std::vector<Arc> arcs;
    int layer = -1; // negative for a literal alias
    int end = 0;    // exclusive end of final run
};

// A closed interval of remaining capacities with the same reduced predicate.
struct State {
    int node = kTrueTerminal;
    Weight lo = 0;
    Weight hi = std::numeric_limits<Weight>::max();
};

// Exact budgets are still the cheapest cache for provably dense suffixes.
struct StateKey {
    std::size_t layer = 0;
    Weight remaining = 0;
    bool operator==(const StateKey& other) const {
        return layer == other.layer && remaining == other.remaining;
    }
};

struct StateKeyHash {
    std::size_t operator()(const StateKey& key) const noexcept {
        return std::hash<Weight>{}(key.remaining) ^
               (std::hash<std::size_t>{}(key.layer) * 0x9e3779b97f4a7c15ULL);
    }
};

struct Group {
    std::vector<WeightedLiteral> terms;
    Weight maximum = 0;
};

std::vector<Group> make_ordered_groups(const GroupedLeqConstraint& constraint) {
    std::unordered_map<int, Weight> weights;
    weights.reserve(constraint.terms.size());
    for (const auto& term : constraint.terms)
        weights.emplace(term.lit, term.weight);
    std::vector<Group> groups;
    groups.reserve(constraint.groups.size());
    for (const auto& literals : constraint.groups) {
        Group group;
        for (int lit : literals) {
            const Weight weight = weights.at(lit);
            group.terms.push_back({lit, weight});
            group.maximum = std::max(group.maximum, weight);
        }
        std::stable_sort(group.terms.begin(), group.terms.end(),
                         [](const auto& a, const auto& b) { return a.weight > b.weight; });
        groups.push_back(std::move(group));
    }
    // Heuristic: process the largest possible contributions first, matching
    // PBLib's descending-weight order when every group is a singleton.
    std::stable_sort(groups.begin(), groups.end(),
                     [](const Group& a, const Group& b) { return a.maximum > b.maximum; });
    return groups;
}

struct SuffixMaximum {
    Weight value = 0;
    bool overflow = false;
    bool dense = true;
};

class Diagram {
  public:
    Diagram(const std::vector<Group>& groups, VariableManager& variables)
        : groups_(groups), variables_(variables), suffix_(groups.size() + 1),
          layer_nodes_(groups.size()) {
        for (std::size_t i = groups.size(); i-- > 0;) {
            const auto next = suffix_[i + 1];
            if (next.overflow ||
                groups[i].maximum > std::numeric_limits<Weight>::max() - next.value) {
                suffix_[i] = {std::numeric_limits<Weight>::max(), true};
            } else {
                suffix_[i].value = next.value + groups[i].maximum;
            }
            // If the suffix already realizes every sum from zero to its
            // maximum, shifted copies cover the next domain without gaps
            // whenever consecutive group weights are at most maximum+1 apart.
            // A false result is conservative; later groups might fill gaps.
            auto& current = suffix_[i];
            current.dense = next.dense;
            if (current.dense && !next.overflow &&
                next.value != std::numeric_limits<Weight>::max()) {
                const Weight limit = next.value + 1;
                Weight previous = 0;
                for (auto term = groups[i].terms.rbegin(); term != groups[i].terms.rend(); ++term) {
                    if (term->weight - previous > limit) {
                        current.dense = false;
                        break;
                    }
                    previous = term->weight;
                }
            }
        }
    }

    void encode(Weight bound, CnfFormula& cnf) {
        prepare_dense_rows(bound);
        const int root = suffix_[0].dense ? build_exact(0, bound) : build(0, bound).node;
        // These caches are construction-only; the emitter reads node IDs.
        decltype(exact_states_)().swap(exact_states_);
        decltype(exact_rows_)().swap(exact_rows_);
        decltype(interval_states_)().swap(interval_states_);
        factor_ordered_nodes();
        assign_variables(root, cnf);
        factor_transition_runs(cnf);
        for (auto& node : nodes_) {
            emit_node(node, cnf);
            // Later nodes need only this node's variable ID.
            std::vector<Arc>().swap(node.arcs);
        }
    }

  private:
    // When the none-selected branch is true, weights <= remaining -
    // suffix maximum also lead to true. The sorted tail has no arcs.
    std::size_t relevant_count(std::size_t layer, Weight remaining) const {
        const auto& terms = groups_[layer].terms;
        const auto& suffix = suffix_[layer + 1];
        if (suffix.overflow || remaining < suffix.value)
            return terms.size();
        const Weight limit = remaining - suffix.value;
        if (terms.empty() || terms.back().weight > limit)
            return terms.size();
        return static_cast<std::size_t>(
            std::partition_point(terms.begin(), terms.end(),
                                 [limit](const auto& term) { return term.weight > limit; }) -
            terms.begin());
    }

    // The default child is constant on [lower, hi]. Selecting a weight
    // <= remaining - lower stays inside that same interval.
    std::size_t interval_relevant_count(std::size_t layer, Weight remaining, Weight lower) const {
        const auto& terms = groups_[layer].terms;
        const Weight limit = remaining - lower;
        if (terms.empty() || terms.back().weight > limit)
            return terms.size();
        return static_cast<std::size_t>(
            std::partition_point(terms.begin(), terms.end(),
                                 [limit](const auto& term) { return term.weight > limit; }) -
            terms.begin());
    }

    // All omitted branches stay within the none-selected child's interval.
    void include_skipped(State& state, std::size_t layer, std::size_t count, Weight lower) const {
        const auto& terms = groups_[layer].terms;
        if (count < terms.size())
            state.lo = std::max(state.lo, lower + terms[count].weight);
    }

    // Sorted weights map monotonically into suffix capacity intervals.
    // The entire run can be consumed with one child-state lookup.
    std::size_t block_end(std::size_t layer, std::size_t first, std::size_t limit,
                          Weight minimum) const {
        const auto& terms = groups_[layer].terms;
        if (first + 1 == limit || terms[first + 1].weight < minimum)
            return first + 1;
        return static_cast<std::size_t>(
            std::partition_point(terms.begin() + first + 1, terms.begin() + limit,
                                 [minimum](const auto& term) { return term.weight >= minimum; }) -
            terms.begin());
    }

    std::size_t exact_end(std::size_t layer, std::size_t first, std::size_t limit,
                          Weight remaining) const {
        const Weight w = groups_[layer].terms[first].weight;
        return block_end(layer, first, limit, w > remaining ? remaining + 1 : w);
    }

    std::size_t consume_interval(State& state, std::size_t layer, std::size_t first,
                                 std::size_t limit, Weight remaining, const State& selected) const {
        const auto& terms = groups_[layer].terms;
        const Weight w = terms[first].weight;
        if (w > remaining) {
            const auto end = block_end(layer, first, limit, remaining + 1);
            state.hi = std::min(state.hi, terms[end - 1].weight - 1);
            return end;
        }
        const Weight minimum = remaining > selected.hi ? remaining - selected.hi : 0;
        const auto end = block_end(layer, first, limit, minimum);
        // Translation of a common interval intersects at the two extreme
        // weights; all intermediate translations are redundant.
        intersect(state, selected, w);
        intersect(state, selected, terms[end - 1].weight);
        return end;
    }

    static constexpr int kMissingState = -3;
    struct ExactRow {
        Weight lower;
        std::size_t width;
        std::vector<int> nodes;
    };

    // If both the prefix and suffix realize every sum in their ranges,
    // every nonterminal budget in this row is reachable from the root.
    // Store it by offset rather than hashing the (layer, budget) pair.
    void prepare_dense_rows(Weight bound) {
        if (!suffix_[0].dense || groups_.size() < 32 || bound < 64)
            return;
        Weight prefix = 0;
        for (std::size_t i = 0; i < groups_.size(); ++i) {
            const Weight lower = bound - prefix;
            const Weight upper =
                suffix_[i].overflow ? bound : std::min(bound, suffix_[i].value - 1);
            // Keep the hash fallback for very wide numeric ranges.
            const auto width = upper >= lower && upper - lower < (Weight{1} << 20)
                                   ? static_cast<std::size_t>(upper - lower + 1)
                                   : 0;
            exact_rows_.push_back({lower, width, {}});
            if (prefix == bound)
                continue;
            const Weight gap_limit = prefix + 1;
            Weight previous = 0;
            bool dense = true;
            for (auto term = groups_[i].terms.rbegin(); term != groups_[i].terms.rend(); ++term) {
                if (term->weight - previous > gap_limit) {
                    dense = false;
                    break;
                }
                previous = term->weight;
            }
            if (!dense)
                break;
            prefix += std::min(bound - prefix, groups_[i].maximum);
        }
    }

    int find_exact(StateKey key) {
        if (key.layer < exact_rows_.size()) {
            const auto& row = exact_rows_[key.layer];
            if (row.width) {
                return row.nodes.empty()
                           ? kMissingState
                           : row.nodes[static_cast<std::size_t>(key.remaining - row.lower)];
            }
        }
        const auto it = exact_states_.find(key);
        return it == exact_states_.end() ? kMissingState : it->second;
    }

    void remember_exact(StateKey key, int node) {
        if (key.layer < exact_rows_.size()) {
            auto& row = exact_rows_[key.layer];
            if (row.width) {
                if (row.nodes.empty())
                    row.nodes.resize(row.width, kMissingState);
                row.nodes[static_cast<std::size_t>(key.remaining - row.lower)] = node;
                return;
            }
        }
        exact_states_.emplace(key, node);
    }

    // Dense suffixes have no nonterminal capacity gaps. Reuse the original
    // exact-state traversal without carrying or intersecting intervals.
    int build_exact(std::size_t layer, Weight remaining) {
        if (layer == groups_.size() ||
            (!suffix_[layer].overflow && remaining >= suffix_[layer].value)) {
            return kTrueTerminal;
        }
        const StateKey key{layer, remaining};
        const int known = find_exact(key);
        if (known != kMissingState)
            return known;

        if (layer >= kRecursiveLimit)
            return build_exact_iterative(layer, remaining);

        const int else_child = build_exact(layer + 1, remaining);
        std::vector<Arc> arcs;
        const auto count = relevant_count(layer, remaining);
        arcs.reserve(std::min<std::size_t>(count, 8));
        for (std::size_t i = 0; i < count;) {
            const auto& term = groups_[layer].terms[i];
            const int child = term.weight > remaining
                                  ? kFalseTerminal
                                  : build_exact(layer + 1, remaining - term.weight);
            if (child != else_child)
                arcs.emplace_back(static_cast<int>(i), child);
            i = exact_end(layer, i, count, remaining);
        }
        const int result = arcs.empty()
                               ? else_child
                               : intern(layer, remaining, count, else_child, std::move(arcs));
        remember_exact(key, result);
        return result;
    }

    // Continue the same depth-first traversal on a heap stack when the
    // native call stack approaches its conservative depth limit.
    int build_exact_iterative(std::size_t layer, Weight remaining) {
        struct Frame {
            std::size_t layer;
            Weight remaining;
            std::size_t next = 0;
            std::size_t limit = 0;
            int else_child = kTrueTerminal;
            bool have_else = false;
            std::vector<Arc> arcs;
        };
        std::vector<Frame> stack;
        stack.push_back(Frame{layer, remaining});
        int completed = kTrueTerminal;
        bool returning = false;
        while (!stack.empty()) {
            auto& frame = stack.back();
            if (returning) {
                if (!frame.have_else) {
                    frame.else_child = completed;
                    frame.limit = relevant_count(frame.layer, frame.remaining);
                    frame.arcs.reserve(std::min<std::size_t>(frame.limit, 8));
                    frame.have_else = true;
                } else {
                    if (completed != frame.else_child)
                        frame.arcs.emplace_back(static_cast<int>(frame.next), completed);
                    frame.next = exact_end(frame.layer, frame.next, frame.limit, frame.remaining);
                }
                returning = false;
                continue;
            }
            if (!frame.have_else) {
                if (frame.layer == groups_.size() ||
                    (!suffix_[frame.layer].overflow &&
                     frame.remaining >= suffix_[frame.layer].value)) {
                    completed = kTrueTerminal;
                    stack.pop_back();
                    returning = true;
                    continue;
                }
                const int known = find_exact({frame.layer, frame.remaining});
                if (known != kMissingState) {
                    completed = known;
                    stack.pop_back();
                    returning = true;
                    continue;
                }
                stack.push_back(Frame{frame.layer + 1, frame.remaining});
                continue;
            }
            if (frame.next < frame.limit) {
                const auto& term = groups_[frame.layer].terms[frame.next];
                if (term.weight > frame.remaining) {
                    completed = kFalseTerminal;
                    returning = true;
                } else {
                    stack.push_back(Frame{frame.layer + 1, frame.remaining - term.weight});
                }
                continue;
            }
            const StateKey key{frame.layer, frame.remaining};
            completed = frame.arcs.empty() ? frame.else_child
                                           : intern(frame.layer, frame.remaining, frame.limit,
                                                    frame.else_child, std::move(frame.arcs));
            remember_exact(key, completed);
            stack.pop_back();
            returning = true;
        }
        return completed;
    }

    bool lookup(std::size_t layer, Weight remaining, State& result) {
        if (layer == groups_.size() ||
            (!suffix_[layer].overflow && remaining >= suffix_[layer].value)) {
            result = {kTrueTerminal, suffix_[layer].value, std::numeric_limits<Weight>::max()};
            return true;
        }
        if (suffix_[layer].dense) {
            result = {build_exact(layer, remaining), remaining, remaining};
            return true;
        }
        auto it = interval_states_.upper_bound({layer, remaining});
        if (it != interval_states_.begin()) {
            --it;
            if (it->first.first == layer && remaining <= it->second.hi) {
                result = {it->second.node, it->first.second, it->second.hi};
                return true;
            }
        }
        return false;
    }

    // Translate the child's interval back into this layer's capacity space.
    // The lower endpoint cannot overflow: it is <= the current capacity.
    static void intersect(State& state, const State& child, Weight weight) {
        const auto maximum = std::numeric_limits<Weight>::max();
        state.lo = std::max(state.lo, child.lo + weight);
        state.hi = std::min(state.hi, child.hi > maximum - weight ? maximum : child.hi + weight);
    }

    State finish(std::size_t layer, std::size_t count, State state, int else_child,
                 std::vector<Arc> arcs) {
        state.node =
            arcs.empty() ? else_child : intern(layer, state.lo, count, else_child, std::move(arcs));
        // Every branch is constant across the intersection, including
        // branches omitted from the reduced signature.
        interval_states_.emplace(std::make_pair(layer, state.lo),
                                 CachedInterval{state.hi, state.node});
        return state;
    }

    State build(std::size_t layer, Weight remaining) {
        State state;
        if (lookup(layer, remaining, state))
            return state;
        if (layer >= kRecursiveLimit)
            return build_iterative(layer, remaining);

        const State otherwise = build(layer + 1, remaining);
        intersect(state, otherwise, 0);
        std::vector<Arc> arcs;
        const auto count = interval_relevant_count(layer, remaining, otherwise.lo);
        include_skipped(state, layer, count, otherwise.lo);
        arcs.reserve(std::min<std::size_t>(count, 8));
        for (std::size_t i = 0; i < count;) {
            const auto& term = groups_[layer].terms[i];
            const State selected = term.weight > remaining
                                       ? State{kFalseTerminal, 0, term.weight - 1}
                                       : build(layer + 1, remaining - term.weight);
            if (selected.node != otherwise.node)
                arcs.emplace_back(static_cast<int>(i), selected.node);
            i = consume_interval(state, layer, i, count, remaining, selected);
        }
        return finish(layer, count, state, otherwise.node, std::move(arcs));
    }

    // The same interval computation, using a heap stack past the recursion limit.
    State build_iterative(std::size_t layer, Weight remaining) {
        struct Frame {
            std::size_t layer;
            Weight remaining;
            std::size_t next = 0;
            std::size_t limit = 0;
            int else_child = kTrueTerminal;
            bool have_else = false;
            State state;
            std::vector<Arc> arcs;
        };
        std::vector<Frame> stack;
        stack.push_back(Frame{layer, remaining});
        State completed;
        bool returning = false;
        while (!stack.empty()) {
            auto& frame = stack.back();
            if (returning) {
                if (!frame.have_else) {
                    frame.else_child = completed.node;
                    intersect(frame.state, completed, 0);
                    frame.limit =
                        interval_relevant_count(frame.layer, frame.remaining, completed.lo);
                    include_skipped(frame.state, frame.layer, frame.limit, completed.lo);
                    frame.arcs.reserve(std::min<std::size_t>(frame.limit, 8));
                    frame.have_else = true;
                } else {
                    if (completed.node != frame.else_child)
                        frame.arcs.emplace_back(static_cast<int>(frame.next), completed.node);
                    frame.next = consume_interval(frame.state, frame.layer, frame.next, frame.limit,
                                                  frame.remaining, completed);
                }
                returning = false;
                continue;
            }
            if (!frame.have_else) {
                if (lookup(frame.layer, frame.remaining, completed)) {
                    stack.pop_back();
                    returning = true;
                    continue;
                }
                stack.push_back(Frame{frame.layer + 1, frame.remaining});
                continue;
            }
            if (frame.next < frame.limit) {
                const auto& term = groups_[frame.layer].terms[frame.next];
                if (term.weight > frame.remaining) {
                    completed = {kFalseTerminal, 0, term.weight - 1};
                    returning = true;
                } else {
                    stack.push_back(Frame{frame.layer + 1, frame.remaining - term.weight});
                }
                continue;
            }
            completed = finish(frame.layer, frame.limit, frame.state, frame.else_child,
                               std::move(frame.arcs));
            stack.pop_back();
            returning = true;
        }
        return completed;
    }

    // For independent AMO choices the interval intersection is maximal:
    // any capacity outside it changes at least one branch. Thus the
    // per-layer interval cache already interns every nonempty signature.
    int intern(std::size_t layer, Weight budget, std::size_t count, int else_child,
               std::vector<Arc> arcs) {
        Node node;
        node.else_child = else_child;
        const bool alias = else_child == kTrueTerminal && arcs.size() == 1 &&
                           count - arcs.front().first == 1 && arcs.front().second == kFalseTerminal;
        node.layer = alias ? -1 : static_cast<int>(layer);
        node.end = static_cast<int>(count);
        node.var = alias ? groups_[layer].terms[arcs.front().first].lit : 0;
        node.arcs = std::move(arcs);
        const int id = static_cast<int>(nodes_.size());
        nodes_.push_back(std::move(node));
        if (groups_[layer].terms.size() > 1 && !alias)
            layer_nodes_[layer].emplace_back(budget, id);
        return id;
    }

    // A node's nondefault branches form a prefix of the descending
    // coefficient order. Align two piecewise-constant transition maps,
    // visiting maximal ranges on which both outcomes remain constant.
    template <class Visit>
    static void align_runs(const Node& tight, const Node& loose, Visit visit) {
        std::size_t i = 0, j = 0;
        int pos = 0;
        while (pos < tight.end) {
            const int aend = i + 1 < tight.arcs.size() ? tight.arcs[i + 1].first : tight.end;
            const int bend = j + 1 < loose.arcs.size() ? loose.arcs[j + 1].first : loose.end;
            const bool inside = pos < loose.end;
            const int end = inside ? std::min(aend, bend) : aend;
            const int child = tight.arcs[i].second;
            const bool same = inside && child == loose.arcs[j].second;
            visit(pos, end, child, same);
            pos = end;
            if (pos == aend)
                ++i;
            if (inside && pos == bend && pos < loose.end)
                ++j;
        }
    }

    // Violations are nested by capacity. Replace shared clauses by
    // one implication from the looser node, with no additional variable.
    void factor_ordered_nodes() {
        for (auto& layer : layer_nodes_) {
            if (layer.size() < 2)
                continue;
            std::sort(layer.begin(), layer.end());
            for (std::size_t i = 0; i + 1 < layer.size(); ++i) {
                auto& tight = nodes_[layer[i].second];
                const auto& loose = nodes_[layer[i + 1].second];
                const bool share_else =
                    tight.else_child >= 0 && tight.else_child == loose.else_child;
                std::size_t common = share_else;
                align_runs(tight, loose, [&](int first, int end, int child, bool same) {
                    if (same && child != kTrueTerminal)
                        common += end - first;
                });
                if (common < 2)
                    continue;
                std::vector<Arc> retained;
                retained.reserve(tight.arcs.size());
                align_runs(tight, loose, [&](int first, int, int child, bool same) {
                    const int outcome = same ? kTrueTerminal : child;
                    if (retained.empty() || retained.back().second != outcome)
                        retained.emplace_back(first, outcome);
                });
                if (share_else)
                    tight.else_child = kTrueTerminal;
                // The final marker represents the inter-node implication,
                // not a transition on a group literal.
                retained.emplace_back(-1, layer[i + 1].second);
                tight.arcs = std::move(retained);
            }
        }
        decltype(layer_nodes_)().swap(layer_nodes_);
    }

    // The root violation is false. Every unconditional implication
    // into a false violation forces its antecedent false as well.
    // Substitute those auxiliary constants before allocating IDs. Literal
    // aliases belong to the caller and must remain actual literals.
    void assign_variables(int root, CnfFormula& cnf) {
        constexpr int fixed = std::numeric_limits<int>::min();
        std::vector<int> pending;
        const auto force_false = [&](int id) {
            if (id < 0)
                return;
            auto& node = nodes_[static_cast<std::size_t>(id)];
            if (node.layer >= 0 && node.var != fixed) {
                node.var = fixed;
                pending.push_back(id);
            }
        };
        if (root == kFalseTerminal)
            cnf.add_enforcement({});
        else if (root >= 0) {
            const auto& node = nodes_[static_cast<std::size_t>(root)];
            if (node.layer < 0)
                cnf.add_enforcement({-node.var});
            else
                force_false(root);
        }
        while (!pending.empty()) {
            const int id = pending.back();
            pending.pop_back();
            const auto& node = nodes_[static_cast<std::size_t>(id)];
            force_false(node.else_child);
            if (!node.arcs.empty() && node.arcs.back().first < 0)
                force_false(node.arcs.back().second);
        }
        for (auto& node : nodes_) {
            if (node.layer < 0)
                continue;
            node.var = node.var == fixed ? 0 : variables_.new_var();
        }
    }

    using RunKey = std::pair<int, int>;
    struct RunUse {
        std::size_t count = 0;
        int var = 0;
    };

    // Each run is a disjunction of input literals. Reuse it only when
    // the forward definition plus consumers strictly reduces total size.
    void factor_transition_runs(CnfFormula& cnf) {
        run_uses_.resize(groups_.size());
        for (const auto& node : nodes_) {
            if (node.layer < 0)
                continue;
            for (std::size_t i = 0; i < node.arcs.size(); ++i) {
                const auto [first, child] = node.arcs[i];
                if (first < 0 || child == kTrueTerminal || (child >= 0 && !nodes_[child].var))
                    continue;
                const int end = i + 1 < node.arcs.size() && node.arcs[i + 1].first >= 0
                                    ? node.arcs[i + 1].first
                                    : node.end;
                if (end - first > 1)
                    ++run_uses_[node.layer][{first, end}].count;
            }
        }
        for (std::size_t layer = 0; layer < groups_.size(); ++layer) {
            for (auto& [range, use] : run_uses_[layer]) {
                const auto [first, end] = range;
                const auto width = static_cast<std::size_t>(end - first);
                // width*count clauses -> width+count clauses and one var.
                // Avoid multiplication overflow by dividing the inequality.
                if (use.count < 2 || (width - 1) <= 2 / (use.count - 1))
                    continue;
                use.var = variables_.new_var();
                for (int j = first; j < end; ++j)
                    cnf.add_clause({-groups_[layer].terms[j].lit, use.var});
            }
        }
    }

    void emit_node(const Node& node, CnfFormula& cnf) const {
        if (node.layer < 0)
            return;
        // A zero head/antecedent denotes a substituted false auxiliary,
        // never a DIMACS literal. Emit the restricted original clauses.
        const auto implication = [&](int child) {
            const int v = nodes_[static_cast<std::size_t>(child)].var;
            if (!v)
                return;
            if (node.var)
                cnf.add_clause({-v, node.var});
            else
                cnf.add_enforcement({-v});
        };
        if (node.else_child >= 0)
            implication(node.else_child);
        else if (node.else_child == kFalseTerminal) {
            if (node.var)
                cnf.add_clause({node.var});
            else
                cnf.add_enforcement({});
        }
        const auto& terms = groups_[static_cast<std::size_t>(node.layer)].terms;
        for (std::size_t i = 0; i < node.arcs.size(); ++i) {
            const auto [first, child] = node.arcs[i];
            if (first < 0) {
                implication(child);
                continue;
            }
            const int end = i + 1 < node.arcs.size() && node.arcs[i + 1].first >= 0
                                ? node.arcs[i + 1].first
                                : node.end;
            if (child == kTrueTerminal)
                continue;
            const int v = child >= 0 ? nodes_[static_cast<std::size_t>(child)].var : 0;
            if (child >= 0 && !v)
                continue;
            const auto& runs = run_uses_[node.layer];
            const auto run = end - first > 1 ? runs.find({first, end}) : runs.end();
            const int shared = run == runs.end() ? 0 : run->second.var;
            for (int j = first; j < (shared ? first + 1 : end); ++j) {
                const int lit = shared ? shared : terms[j].lit;
                if (child == kFalseTerminal) {
                    if (node.var)
                        cnf.add_clause({-lit, node.var});
                    else
                        cnf.add_enforcement({-lit});
                } else {
                    if (node.var)
                        cnf.add_clause({-v, -lit, node.var});
                    else
                        cnf.add_enforcement({-v, -lit});
                }
            }
        }
    }

    const std::vector<Group>& groups_;
    VariableManager& variables_;
    std::vector<SuffixMaximum> suffix_;
    std::vector<Node> nodes_;
    std::vector<std::map<RunKey, RunUse>> run_uses_;
    std::vector<std::vector<std::pair<Weight, int>>> layer_nodes_;
    struct CachedInterval {
        Weight hi;
        int node;
    };
    std::unordered_map<StateKey, int, StateKeyHash> exact_states_;
    std::vector<ExactRow> exact_rows_;
    std::map<std::pair<std::size_t, Weight>, CachedInterval> interval_states_;
};

} // namespace

EncodeResult MddEncoder::encode(const GroupedLeqConstraint& constraint,
                                const EncodeOptions& options) const {
    constraint.validate();
    const int top_id = options.effective_top_id(constraint);
    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    result.cnf.num_vars = top_id;
    VariableManager variables(top_id);
    add_amo_groups(constraint, result.cnf, variables);
    const auto prepared = detail::preprocess_leq(constraint, result.cnf);
    if (!prepared.redundant) {
        const auto groups = make_ordered_groups(prepared.constraint);
        Diagram(groups, variables).encode(prepared.constraint.bound, result.cnf);
    }
    result.cnf.num_vars = std::max(result.cnf.num_vars, variables.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

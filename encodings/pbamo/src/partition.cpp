#include "structuredpb/partition.hpp"

#include <algorithm>
#include <functional>
#include <limits>
#include <numeric>
#include <queue>
#include <tuple>
#include <unordered_map>
#include <utility>

namespace structuredpb {
namespace {

using Index = std::size_t;
using Weight = std::uint64_t;
using Row = std::vector<Index>;
using Rows = std::vector<Row>;
constexpr Index missing = std::numeric_limits<Index>::max();

struct Facts {
    Rows rows;
    Index first_eo;
    std::vector<Index> degree, eo_degree;
    Rows memberships;
};

template <class T> void erase_sorted(std::vector<T>& row, T value) {
    auto it = std::lower_bound(row.begin(), row.end(), value);
    // Membership in the reverse index implies membership in this row.
    if (it != row.end() && *it == value)
        row.erase(it);
}

Index intersection_size(const Row& a, const Row& b) {
    Index result = 0;
    auto i = a.begin(), j = b.begin();
    while (i != a.end() && j != b.end()) {
        if (*i < *j)
            ++i;
        else if (*j < *i)
            ++j;
        else {
            ++result;
            ++i;
            ++j;
        }
    }
    return result;
}

struct Priority {
    Index eo, support, neighbors;
    Weight weight;
    int literal;

    bool operator<(const Priority& other) const {
        if (eo != other.eo)
            return eo > other.eo;
        if (support != other.support)
            return support > other.support;
        if (neighbors != other.neighbors)
            return neighbors > other.neighbors;
        if (weight != other.weight)
            return weight > other.weight;
        return literal < other.literal;
    }
};

// A disjoint union of maximal candidate cliques needs no edge graph.
// Processing the larger facts first handles both disjoint and nested cases.
// Fact multiplicity still contributes to the static priority.
std::optional<Rows> nested_cliques(const Facts& facts, const std::vector<int>& lits,
                                   const std::vector<Weight>& weights, bool baseline) {
    const Index n = lits.size();
    Row order(facts.rows.size());
    std::iota(order.begin(), order.end(), Index{0});
    std::stable_sort(order.begin(), order.end(),
                     [&](Index a, Index b) { return facts.rows[a].size() > facts.rows[b].size(); });
    Row owners(n, missing);
    Rows groups;
    for (Index id : order) {
        const auto& row = facts.rows[id];
        if (row.size() < 2)
            continue;
        const Index owner = owners[row.front()];
        for (Index v : row)
            if (owners[v] != owner)
                return std::nullopt;
        if (owner == missing) {
            for (Index v : row)
                owners[v] = groups.size();
            groups.push_back(row);
        }
    }
    for (Index v = 0; v < n; ++v)
        if (owners[v] == missing)
            groups.push_back(Row{v});

    if (baseline) {
        for (auto& row : groups)
            std::sort(row.begin(), row.end());
        std::sort(groups.begin(), groups.end(),
                  [](const Row& a, const Row& b) { return a.front() < b.front(); });
    } else {
        std::vector<std::pair<Priority, Row>> ranked;
        ranked.reserve(groups.size());
        for (auto& row : groups) {
            auto priority = [&](Index v) {
                return Priority{facts.eo_degree[v], facts.degree[v], row.size() - 1, weights[v],
                                lits[v]};
            };
            auto best = priority(row.front());
            for (Index v : row)
                best = std::min(best, priority(v));
            ranked.emplace_back(best, std::move(row));
        }
        std::sort(ranked.begin(), ranked.end(),
                  [](const auto& a, const auto& b) { return a.first < b.first; });
        groups.clear();
        for (auto& entry : ranked)
            groups.push_back(std::move(entry.second));
    }
    return groups;
}

// Build each adjacency row from the facts incident to that vertex. A single
// marking vector prevents duplicate edges even for repeated large facts.
Rows adjacency(const Facts& facts, Index n) {
    Rows result(n);
    Row marked(n, missing);
    for (Index v = 0; v < n; ++v) {
        marked[v] = v;
        for (Index id : facts.memberships[v]) {
            for (Index u : facts.rows[id]) {
                if (marked[u] == v)
                    continue;
                marked[u] = v;
                result[v].push_back(u);
            }
        }
        std::sort(result[v].begin(), result[v].end());
    }
    return result;
}

struct Group {
    Row members, candidates;
    Weight minimum, maximum, sum;
    int min_literal;

    void add(Index v, Weight w, int lit) {
        members.push_back(v);
        minimum = std::min(minimum, w);
        maximum = std::max(maximum, w);
        sum += w; // Bounded by the checked sum of all input weights.
        min_literal = std::min(min_literal, lit);
    }
};

// Lexicographic score of a candidate insertion. No pair support table;
// intersect sorted original fact IDs only when a choice actually exists.
using Score = std::tuple<Index, Index, Index, Index, Weight, Weight, std::int64_t>;
Score score(Index v, const Group& group, const Facts& facts, const Rows& graph,
            const std::vector<Weight>& weights) {
    Index eo = 0, pair = 0;
    for (Index u : group.members) {
        const auto& a = facts.memberships[v];
        const auto& b = facts.memberships[u];
        auto i = a.begin(), j = b.begin();
        while (i != a.end() && j != b.end()) {
            if (*i < *j)
                ++i;
            else if (*j < *i)
                ++j;
            else {
                ++pair;
                if (*i >= facts.first_eo)
                    ++eo;
                ++i;
                ++j;
            }
        }
    }
    const Weight w = weights[v];
    const Weight spread = std::max(group.maximum, w) - std::min(group.minimum, w);
    return {eo,
            pair,
            intersection_size(group.candidates, graph[v]),
            group.members.size(),
            std::numeric_limits<Weight>::max() - spread,
            group.sum + w,
            -static_cast<std::int64_t>(group.min_literal)};
}

Rows greedy(const Facts& facts, const std::vector<int>& lits, const std::vector<Weight>& weights,
            bool baseline) {
    const Index n = lits.size();
    const Rows graph = adjacency(facts, n);
    Row order(n), rank(n);
    std::iota(order.begin(), order.end(), Index{0});
    if (!baseline) {
        auto priority = [&](Index v) {
            return Priority{facts.eo_degree[v], facts.degree[v], graph[v].size(), weights[v],
                            lits[v]};
        };
        std::sort(order.begin(), order.end(),
                  [&](Index a, Index b) { return priority(a) < priority(b); });
    }
    for (Index i = 0; i < n; ++i)
        rank[order[i]] = i;

    using Entry = std::tuple<Index, Index, Index>;
    using Heap = std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>>;
    std::vector<Entry> initial;
    initial.reserve(n);
    if (!baseline)
        for (Index v : order)
            initial.emplace_back(0, rank[v], v);
    Heap queue(std::greater<Entry>{}, std::move(initial));
    std::vector<Group> groups;
    Rows compatible(n); // Sorted group IDs, maintained in both directions.
    std::vector<bool> alive(n, true);
    Index remaining = n;

    while (remaining) {
        Index v;
        if (baseline) {
            v = n - remaining;
        } else {
            const auto entry = queue.top();
            queue.pop();
            v = std::get<2>(entry);
            if (!alive[v] || std::get<0>(entry) != compatible[v].size())
                continue;
        }

        auto options = std::move(compatible[v]);
        Index selected = missing;
        if (!options.empty()) {
            selected = options.front();
            if (!baseline && options.size() > 1) {
                auto best = score(v, groups[selected], facts, graph, weights);
                for (Index i : options) {
                    if (i == selected)
                        continue;
                    auto candidate = score(v, groups[i], facts, graph, weights);
                    // Options are sorted by creation order; keep the first tie.
                    if (candidate > best) {
                        selected = i;
                        best = candidate;
                    }
                }
            }
        }

        alive[v] = false;
        --remaining;
        Row changed;
        if (selected != missing) {
            for (Index i : options)
                erase_sorted(groups[i].candidates, v);
            auto& g = groups[selected];
            g.add(v, weights[v], lits[v]);
            Row kept;
            kept.reserve(g.candidates.size());
            auto j = graph[v].begin();
            for (Index u : g.candidates) {
                while (j != graph[v].end() && *j < u)
                    ++j;
                if (j != graph[v].end() && *j == u)
                    kept.push_back(u);
                else {
                    erase_sorted(compatible[u], selected);
                    changed.push_back(u);
                }
            }
            g.candidates = std::move(kept);
        } else {
            Group g{Row{v}, {}, weights[v], weights[v], weights[v], lits[v]};
            for (Index u : graph[v]) {
                if (!alive[u])
                    continue;
                g.candidates.push_back(u);
                compatible[u].push_back(groups.size());
            }
            changed = g.candidates;
            groups.push_back(std::move(g));
        }

        if (!baseline) {
            // Periodic compaction bounds the number of stale heap entries.
            // Use an overflow-safe comparison for the size threshold.
            const Index limit = remaining > (missing - 32) / 2 ? missing : 2 * remaining + 32;
            if (queue.size() > limit || changed.size() > limit - queue.size()) {
                std::vector<Entry> entries;
                entries.reserve(remaining);
                for (Index u = 0; u < n; ++u)
                    if (alive[u])
                        entries.emplace_back(compatible[u].size(), rank[u], u);
                queue = Heap(std::greater<Entry>{}, std::move(entries));
            } else {
                for (Index u : changed)
                    queue.emplace(compatible[u].size(), rank[u], u);
            }
        }
    }
    Rows result;
    result.reserve(groups.size());
    for (auto& g : groups)
        result.push_back(std::move(g.members));
    return result;
}

} // namespace

std::optional<PartitionGroups> overlap_partition(const std::vector<int>& lits,
                                                 const std::vector<Weight>& weights,
                                                 const PartitionGroups& amo,
                                                 const PartitionGroups& eo, bool baseline) {
    const Index n = lits.size();
    if (weights.size() != n)
        return std::nullopt;
    std::unordered_map<int, Index> positions;
    positions.reserve(n);
    Weight total = 0;
    for (Index i = 0; i < n; ++i) {
        if (!lits[i] || !positions.emplace(lits[i], i).second ||
            weights[i] > std::numeric_limits<Weight>::max() - total)
            return std::nullopt;
        total += weights[i];
    }

    Facts facts{{}, amo.size(), Row(n, 0), Row(n, 0), Rows(n)};
    Row marks(n, missing);
    Index membership_count = 0;
    auto add = [&](const PartitionGroups& groups, bool is_eo) {
        for (const auto& group : groups) {
            if (group.size() > missing - membership_count)
                return false;
            membership_count += group.size();
            Row row;
            row.reserve(group.size());
            const Index id = facts.rows.size();
            for (int lit : group) {
                auto it = positions.find(lit);
                if (it == positions.end() || marks[it->second] == id)
                    return false;
                const Index v = it->second;
                marks[v] = id;
                row.push_back(v);
                facts.memberships[v].push_back(id);
                facts.degree[v] += group.size() - 1;
                if (is_eo)
                    facts.eo_degree[v] += group.size() - 1;
            }
            facts.rows.push_back(std::move(row));
        }
        return true;
    };
    if (!add(amo, false) || !add(eo, true))
        return std::nullopt;
    auto recognized = nested_cliques(facts, lits, weights, baseline);
    Rows groups = recognized ? std::move(*recognized) : greedy(facts, lits, weights, baseline);
    PartitionGroups result;
    result.reserve(groups.size());
    for (const auto& group : groups) {
        std::vector<int> row;
        row.reserve(group.size());
        for (Index v : group)
            row.push_back(lits[v]);
        std::sort(row.begin(), row.end());
        result.push_back(std::move(row));
    }
    return result;
}

} // namespace structuredpb

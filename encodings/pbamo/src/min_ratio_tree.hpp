#ifndef STRUCTUREDPB_MIN_RATIO_TREE_HPP
#define STRUCTUREDPB_MIN_RATIO_TREE_HPP

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <map>
#include <queue>
#include <stdexcept>
#include <type_traits>
#include <utility>
#include <vector>

namespace structuredpb::detail {

// Exact unsigned products, including on compilers without native 128-bit
// integers. Return high words first so ordinary lexicographic comparison works.
inline std::pair<std::uint64_t, std::uint64_t> ratio_wide_mul(std::uint64_t a, std::uint64_t b) {
#if defined(__SIZEOF_INT128__)
    const auto product = static_cast<__uint128_t>(a) * b;
    return {static_cast<std::uint64_t>(product >> 64), static_cast<std::uint64_t>(product)};
#else
    const std::uint64_t a0 = static_cast<std::uint32_t>(a), a1 = a >> 32;
    const std::uint64_t b0 = static_cast<std::uint32_t>(b), b1 = b >> 32;
    const auto p00 = a0 * b0, p01 = a0 * b1, p10 = a1 * b0, p11 = a1 * b1;
    const auto middle =
        (p00 >> 32) + static_cast<std::uint32_t>(p01) + static_cast<std::uint32_t>(p10);
    return {p11 + (p01 >> 32) + (p10 >> 32) + (middle >> 32),
            (middle << 32) | static_cast<std::uint32_t>(p00)};
#endif
}

inline std::array<std::uint64_t, 3> ratio_wide_mul3(std::uint64_t a, std::uint64_t b,
                                                    std::uint64_t c) {
    const auto ab = ratio_wide_mul(a, b);
    const auto low = ratio_wide_mul(ab.second, c);
    const auto high = ratio_wide_mul(ab.first, c);
    const auto middle = low.first + high.second;
    return {high.first + (middle < low.first), middle, low.second};
}

// Scores depend only on immutable value sets; encoding nodes remain distinct.
template <class Node, class Score, class Merge, class FinalMerge, class IsFull>
Node* merge_min_ratio_tree(std::vector<Node*> nodes, Score score, Merge merge,
                           FinalMerge final_merge, IsFull is_full) {
    if (nodes.empty())
        return nullptr;
    if (nodes.size() == 1)
        return nodes.front();
    // With only two nodes left there is no merge choice to score. The
    // encoders need much less information at the root than at other nodes.
    if (nodes.size() == 2)
        return final_merge(nodes[0], nodes[1]);
    using Values = std::decay_t<decltype(nodes.front()->vals)>;
    struct ValuesLess {
        bool operator()(const Values* a, const Values* b) const { return *a < *b; }
    };
    struct Domain {
        std::vector<std::size_t> members;
        std::size_t head = 0;
    };
    struct Entry {
        std::size_t size, product, left, right;
    };
    struct Worse {
        const std::vector<Node*>* nodes;
        bool operator()(const Entry& a, const Entry& b) const {
            if (a.product && b.product) {
                // Both denominators fit size_t, but their cross-products may not.
                const auto x = ratio_wide_mul(a.size, b.product);
                const auto y = ratio_wide_mul(b.size, a.product);
                if (x != y)
                    return x > y;
            } else {
                // Zero denotes an unrepresentable denominator. Recover its
                // factors from the immutable domains without enlarging entries.
                const auto x = ratio_wide_mul3(a.size, (*nodes)[b.left]->vals.size(),
                                               (*nodes)[b.right]->vals.size());
                const auto y = ratio_wide_mul3(b.size, (*nodes)[a.left]->vals.size(),
                                               (*nodes)[a.right]->vals.size());
                if (x != y)
                    return x > y;
            }
            if (a.size != b.size)
                return a.size > b.size;
            if (a.left != b.left)
                return a.left > b.left;
            return a.right > b.right;
        }
    };
    // Nodes outlive this planner, so intern value sets without copying vectors.
    std::map<const Values*, std::size_t, ValuesLess> index;
    std::vector<Domain> domains;
    std::vector<std::size_t> node_domain;
    const auto missing = std::numeric_limits<std::size_t>::max();
    std::size_t full = missing;
    auto register_node = [&](std::size_t node) {
        auto found = index.try_emplace(&nodes[node]->vals, domains.size());
        const auto id = found.first->second;
        if (found.second) {
            domains.push_back({});
            if (is_full(nodes[node]))
                full = id;
        }
        domains[id].members.push_back(node);
        node_domain.push_back(id);
        return id;
    };
    for (std::size_t i = 0; i < nodes.size(); ++i)
        register_node(i);
    // Full minRatio requires a quadratic candidate queue. For unusually many
    // distinct domains, use a balanced tree instead of exhausting memory;
    // all totalizer invariants hold for either binary tree shape.
#ifndef STRUCTUREDPB_RATIO_DOMAIN_LIMIT
#define STRUCTUREDPB_RATIO_DOMAIN_LIMIT 512
#endif
    constexpr std::size_t kMaxRatioDomains = STRUCTUREDPB_RATIO_DOMAIN_LIMIT;
    if (domains.size() > kMaxRatioDomains) {
        while (nodes.size() > 1) {
            if (nodes.size() == 2)
                return final_merge(nodes[0], nodes[1]);
            std::vector<Node*> next;
            next.reserve((nodes.size() + 1) / 2);
            for (std::size_t i = 0; i < nodes.size(); i += 2) {
                if (i + 1 == nodes.size())
                    next.push_back(nodes[i]);
                else
                    next.push_back(merge(nodes[i], nodes[i + 1]));
            }
            nodes = std::move(next);
        }
        return nodes.front();
    }
    auto count = [&](std::size_t id) { return domains[id].members.size() - domains[id].head; };
    auto representative = [&](std::size_t a, std::size_t b) {
        if (!count(a) || !count(b) || (a == b && count(a) < 2)) {
            return std::make_pair(missing, missing);
        }
        auto left = domains[a].members[domains[a].head];
        auto right = domains[b].members[domains[b].head + (a == b)];
        if (right < left)
            std::swap(left, right);
        return std::make_pair(left, right);
    };
    auto candidate = [&](std::size_t a, std::size_t b) {
        const auto pair = representative(a, b);
        const auto product =
            ratio_wide_mul(nodes[pair.first]->vals.size(), nodes[pair.second]->vals.size());
        const auto denominator =
            product.first || product.second > std::numeric_limits<std::size_t>::max()
                ? std::size_t{0}
                : static_cast<std::size_t>(product.second);
        const auto size = a == full || b == full
                              ? nodes[domains[full].members[domains[full].head]]->vals.size()
                              : score(nodes[pair.first], nodes[pair.second]);
        return Entry{size, denominator, pair.first, pair.second};
    };
    auto make_queue = [&]() {
        std::vector<Entry> initial;
        if (full == missing) {
            initial.reserve(domains.size() * (domains.size() + 1) / 2);
            for (std::size_t a = 0; a < domains.size(); ++a)
                for (std::size_t b = a; b < domains.size(); ++b)
                    if (representative(a, b).first != missing)
                        initial.push_back(candidate(a, b));
        } else {
            // A full domain F absorbs every other domain. F+A has ratio
            // 1/|A|; no cross-domain pair can beat the best such merge.
            // A closed self-pair can tie with a smaller numerator.
            for (std::size_t a = 0; a < domains.size(); ++a) {
                if (representative(a, full).first != missing)
                    initial.push_back(candidate(a, full));
                if (a != full && count(a) >= 2) {
                    auto entry = candidate(a, a);
                    if (entry.size == nodes[entry.left]->vals.size())
                        initial.push_back(entry);
                }
            }
        }
        return std::priority_queue<Entry, std::vector<Entry>, Worse>(Worse{&nodes},
                                                                     std::move(initial));
    };
    auto pending = make_queue();
    std::size_t remaining = nodes.size();
    while (remaining > 1) {
        auto best = pending.top();
        pending.pop();
        const auto a = node_domain[best.left], b = node_domain[best.right];
        const auto pair = representative(a, b);
        if (pair.first == missing)
            continue;
        if (pair.first != best.left || pair.second != best.right) {
            // Retiring members can only move this pair later in the tie order.
            best.left = pair.first;
            best.right = pair.second;
            pending.push(best);
            continue;
        }
        ++domains[a].head;
        ++domains[b].head;
        auto parent = merge(nodes[best.left], nodes[best.right]);
        if (remaining == 3) {
            // The one surviving older node precedes the newly merged node
            // in the original deterministic tie order.
            for (std::size_t id = 0; id < domains.size(); ++id) {
                if (count(id))
                    return final_merge(nodes[domains[id].members[domains[id].head]], parent);
            }
            throw std::logic_error("structuredpb: missing final merge operand");
        }
        nodes.push_back(parent);
        const bool had_full = full != missing;
        const auto id = register_node(nodes.size() - 1);
        if (!had_full && full != missing) {
            pending = make_queue();
            --remaining;
            continue;
        }
        const auto previous_count = count(id) - 1;
        const auto next = representative(a, b);
        if (next.first != missing)
            pending.push({best.size, best.product, next.first, next.second});
        // In the reduced queue every merge returns an existing domain,
        // either F or the closed self-pair. No new pair types can appear.
        if (full != missing) {
            --remaining;
            continue;
        }
        auto same_pair = [&](std::size_t x, std::size_t y) {
            return (x == a && y == b) || (x == b && y == a);
        };
        // A new first member enables cross-domain pairs; a second enables self-pairs.
        if (previous_count == 0) {
            for (std::size_t other = 0; other < domains.size(); ++other) {
                if (count(other) && other != id && !same_pair(id, other)) {
                    pending.push(candidate(id, other));
                }
            }
        } else if (previous_count == 1 && !same_pair(id, id)) {
            pending.push(candidate(id, id));
        }
        --remaining;
    }
    return nodes.back();
}
} // namespace structuredpb::detail

#endif

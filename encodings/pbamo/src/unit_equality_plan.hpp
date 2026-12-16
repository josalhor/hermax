#ifndef STRUCTUREDPB_UNIT_EQUALITY_PLAN_HPP
#define STRUCTUREDPB_UNIT_EQUALITY_PLAN_HPP

#include <algorithm>
#include <cstdint>
#include <deque>
#include <limits>
#include <stdexcept>
#include <utility>
#include <vector>

namespace structuredpb::detail {

// Clause-first lexicographic cost, with auxiliary count as the tie-break.
using EqualityCost = std::pair<std::int64_t, std::int64_t>;
struct UnitEqualityPlan {
    EqualityCost cost{};
    std::vector<std::size_t> splits;
};

inline UnitEqualityPlan plan_unit_equality(std::size_t count, std::size_t bound) {
    using I = std::int64_t;
    if (count > static_cast<std::size_t>(std::numeric_limits<int>::max()) || bound > count)
        throw std::invalid_argument("structuredpb: invalid unit equality size");
    const I n = static_cast<I>(count), k = std::min(bound, count - bound);
    UnitEqualityPlan plan;
    if (!k) {
        plan.cost = {n, 0};
        return plan;
    }

    // Support of s unit-choice groups, by complement symmetry.
    const auto low = [=](I s) { return std::max<I>(0, s - (n - k)); };
    const auto high = [=](I s) { return std::min(s, k); };
    const auto width = [&](I s) { return high(s) - low(s); };
    const auto merge_cost = [&](I a, I b) -> EqualityCost {
        const I s = a + b, x = width(a), y = width(b), z = width(s);
        if (!z)
            return {2 * x, 0};
        const I L = low(s) - low(a) - low(b), H = high(a) + high(b) - high(s);
        return {2 * x * y + 3 * z + L + H - L * L - H * H - 1, z};
    };
    std::vector<EqualityCost> best(count + 1);
    plan.splits.resize(count + 1);

    // An optimum exists with a<=k and a<=b at every nontrivial split.
    // For a<=k, the full-support cost is (a-1)^2+3E(a), E(a),
    // where E(a) is the minimal external path length. On each dyadic
    // band E(a)=(depth+1)*a-2^depth.
    //
    // For b in [k,n-k], adding merge cost cancels a^2, leaving
    // (2k-1)*a+3E(a) plus a term depending only on s.
    // For b>n-k, it leaves (n-b)^2+3E(a) plus a term depending on s.
    // Thus each band and region is a sliding minimum over b=s-a,
    // with an s-independent lexicographic key. Each b enters/leaves
    // its deque at most once. O(n log(k+1)) time, O(n) space.
    struct Window {
        I lo, hi, depth, first, last, next;
        bool tail;
        std::deque<std::pair<EqualityCost, I>> queue;
    };
    std::vector<Window> windows;
    for (I lo = 1, hi = 1, depth = 0; lo <= k; lo = hi + 1, hi *= 2, ++depth) {
        windows.push_back({lo, std::min(hi, k), depth, k, n - k, k, false, {}});
        if (n - k + 1 <= n - 1)
            windows.push_back({lo, std::min(hi, k), depth, n - k + 1, n - 1, n - k + 1, true, {}});
    }
    I power = 1, depth = 0;
    for (I s = 2; s <= n; ++s) {
        if (s <= k) {
            if (power < s) {
                power *= 2;
                ++depth;
            }
            const I e = s * (depth + 1) - power;
            best[s] = {(s - 1) * (s - 1) + 3 * e, e};
            plan.splits[s] = s / 2;
            continue;
        }
        best[s] = {std::numeric_limits<I>::max(), std::numeric_limits<I>::max()};
        const auto consider = [&](I a) {
            const I b = s - a;
            const auto c = merge_cost(a, b);
            const EqualityCost total{best[a].first + best[b].first + c.first,
                                     best[a].second + best[b].second + c.second};
            if (total < best[s] || (total == best[s] && a < static_cast<I>(plan.splits[s]))) {
                best[s] = total;
                plan.splits[s] = a;
            }
        };
        // If both children have full support, convexity of E makes
        // a balanced split optimal for both cost components.
        if (s <= 2 * k)
            consider(s / 2);
        for (auto& w : windows) {
            const I lower = std::max(w.first, s - w.hi), upper = std::min(w.last, s - w.lo);
            if (lower > upper)
                continue;
            const I slope = 3 * (w.depth + 1) + (w.tail ? 0 : 2 * k - 1);
            w.next = std::max(w.next, lower);
            for (; w.next <= upper; ++w.next) {
                const I b = w.next, remaining = n - b;
                const EqualityCost key{best[b].first + (w.tail ? remaining * remaining : 0) -
                                           slope * b,
                                       best[b].second - (w.depth + 1) * b};
                // On an equal key, prefer the larger b (smaller a).
                while (!w.queue.empty() && w.queue.back().first >= key)
                    w.queue.pop_back();
                w.queue.emplace_back(key, b);
            }
            while (!w.queue.empty() && w.queue.front().second < lower)
                w.queue.pop_front();
            consider(s - w.queue.front().second);
        }
    }
    plan.cost = best[n];
    return plan;
}

} // namespace structuredpb::detail
#endif

/*
 * Shared unary totalizer algorithms, independent of node ownership and
 * clause storage. Keep the two vendored copies byte-identical.
 *
 * Original totalizer: Antonio Morgado and Alexey S. Ignatiev (2015).
 */
#ifndef HERMAX_ITOT_COMMON_HH
#define HERMAX_ITOT_COMMON_HH

#include <algorithm>
#include <cstdint>
#include <deque>
#include <utility>
#include <vector>

namespace hermax::itot_common {

// Unit-weight FIFO merging is Huffman merging. The initial queue must
// contain leaves in input order (or their unit sizes for counting).
template <class T, class Merge> T fifo_reduce(std::deque<T>& queue, Merge merge) {
    while (queue.size() > 1) {
        T a = queue.front();
        queue.pop_front();
        T b = queue.front();
        queue.pop_front();
        queue.push_back(merge(a, b));
    }
    return queue.front(); // caller guarantees nonempty inputs
}

using U = uint64_t;

inline U tri(U x) { return x < 2 ? 0 : x * (x - 1) / 2; }
inline U sub(U x, U y) { return x > y ? x - y : 0; }
inline U pairs(U a, U b, U k) {
    return tri(k) + tri(sub(sub(k, a), b)) - tri(sub(k, a)) - tri(sub(k, b));
}

struct DeltaCount {
    U vars = 0, binary = 0, ternary = 0;
    void add(U a, U b, U old, U cap) {
        vars += cap - old;
        binary += std::min(a, cap) + std::min(b, cap) - std::min(a, old) - std::min(b, old);
        ternary += pairs(a, b, cap) - pairs(a, b, old);
    }
};

// Both consumers emit identical clauses in the same order, but use
// different accessors: staged IDs in pycard, materialized IDs in CoreTrail.
template <class Left, class Right, class Output, class Binary, class Ternary>
void emit_delta(U a, U b, U old, U cap, Left left, Right right, Output output, Binary bin,
                Ternary ter) {
    U ma = std::min(cap, a), mb = std::min(cap, b);
    for (U j = old; j < mb; ++j)
        bin(-right(j), output(j));
    for (U i = old; i < ma; ++i)
        bin(-left(i), output(i));
    U start = old >= mb ? old - mb + 1 : 1;
    for (U i = start; i <= ma && i < cap; ++i)
        for (U j = old >= i ? old - i + 1 : 1; j <= std::min(cap - i, mb); ++j)
            ter(-left(i - 1), -right(j - 1), output(i + j - 1));
}

} // namespace hermax::itot_common
#endif

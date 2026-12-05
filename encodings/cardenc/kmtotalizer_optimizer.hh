#ifndef HERMAX_KMTOTALIZER_OPTIMIZER_HH
#define HERMAX_KMTOTALIZER_OPTIMIZER_HH

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstddef>
#include <tuple>

namespace hermax::kmtotalizer {

// Supported domain: 3 <= n <= INT32_MAX, 1 <= k <= n-2.
// Counts fit uint64_t throughout this domain. At an internal node of
// child sizes a,b, lower pair clauses <= a*b, upper pair clauses <=
// 2*(a/2)*(b/2), and axis clauses <= 2*(a+b). Across the tree,
// sum(a*b)=n*(n-1)/2 and sum(a+b)<=31*n. Carry and comparator
// clauses add at most 2*n. Thus even four times the total clause
// count (the maximum literal count) fits uint64_t.
// The tree has at most two distinct internal node sizes per depth,
// so the fixed array holds all nodes without heap allocation.
using U = uint64_t;
struct Stats {
    U v = 0, c1 = 0, c2 = 0, c3 = 0, c4 = 0;
    U c() const { return c1 + c2 + c3 + c4; }
    U l() const { return c1 + 2 * c2 + 3 * c3 + 4 * c4; }
    auto key() const { return std::tuple(c(), v, l()); }
};
inline U tri(U x) { return x < 2 ? 0 : x * (x - 1) / 2; }
inline U sub(U x, U y) { return x > y ? x - y : 0; }
inline U pairs(U a, U b, U t) {
    return tri(t) + tri(sub(sub(t, a), b)) - tri(sub(t, a)) - tri(sub(t, b));
}
struct Node {
    U n, a, b, count;
};
struct Tree {
    U n, k;
    std::array<Node, 64> nodes{};
    size_t used = 0;
    Tree(U n, U k) : n(n), k(k) {
        // Each depth has at most two distinct subtree sizes.
        for (U q = 1; q < n; q *= 2) {
            U s = n / q, r = n % q;
            if (s > 1 && q > r)
                nodes[used++] = {s, (s + 1) / 2, s / 2, q - r};
            if (r && s + 1 > 1)
                nodes[used++] = {s + 1, (s + 2) / 2, (s + 1) / 2, r};
        }
    }
    Stats size(U p) const {
        Stats z;
        U cap = k / p, co = p - 1 - k % p;
        z.c1 = cap ? 0 : co;
        z.c2 = cap ? co : 0;
        for (size_t i = 0; i < used; ++i) {
            auto [s, a, b, m] = nodes[i];
            if (s < p) {
                z.v += m * s;
                z.c2 += m * s;
                z.c3 += m * a * b;
                continue;
            }
            U u = std::min(s / p, cap), x = std::min(a / p, cap), y = std::min(b / p, cap);
            U r = std::min(a, p - 1), t = std::min(b, p - 1);
            U under = pairs(r, t, p - 1), good = pairs(x, y, u), low = pairs(x, y, sub(u, 1));
            U axlow = std::min(x, sub(u, 1)) + std::min(y, sub(u, 1));
            z.v += m * (u + p);
            z.c1 += m * (u == 0);
            z.c2 += m * ((u > 0) + 2 * (x + y) - axlow + x * y - good);
            z.c3 += m * (r + t + r * t - under + axlow + good + (good - low));
            z.c4 += m * (under + low);
        }
        return z;
    }
    // End of maximal block that preserves all quotient counts and node modes.
    U end(U p) const {
        U hi = n;
        auto floor_end = [&](U s) {
            U q = s / p;
            if (q)
                hi = std::min(hi, s / q);
        };
        floor_end(k);
        for (size_t i = 0; i < used; ++i) {
            auto [s, a, b, m] = nodes[i];
            if (s < p)
                continue; // stays ordinary.
            hi = std::min(hi, s);
            floor_end(std::min(s, k));
            floor_end(std::min(a, k));
            floor_end(std::min(b, k));
        }
        return hi;
    }
    // Lower-only part of clause count, ignoring carry and upper terms.
    // It is nondecreasing even at a modulo-to-ordinary node transition.
    U lower(U p) const {
        U z = 0;
        for (size_t i = 0; i < used; ++i) {
            auto [s, a, b, m] = nodes[i];
            U r = std::min(a, p - 1), t = std::min(b, p - 1);
            z += m * (r + t + r * t);
        }
        return z;
    }
    // Upper/carry contribution is nonincreasing: each capped quotient
    // count and the number of modular nodes can only decrease.
    U upper(U p) const {
        U z = 0, cap = k / p;
        for (size_t i = 0; i < used; ++i) {
            auto [s, a, b, m] = nodes[i];
            if (s < p)
                continue;
            U u = std::min(s / p, cap), x = std::min(a / p, cap), y = std::min(b / p, cap);
            z += m * (1 + 2 * (x + y) + x * y + pairs(x, y, u));
        }
        return z;
    }

    // Lower bound on auxiliary count over [lo,hi], for a hard DIMACS
    // variable-ID budget only (not a Pareto optimization policy).
    U auxiliary_bound(U lo, U hi) const {
        U total = 0;
        for (size_t i = 0; i < used; ++i) {
            auto [s, a, b, m] = nodes[i];
            total += m * (std::min(s, lo) + std::min(s, k) / hi);
        }
        return total;
    }
};

struct Result {
    U p;
    Stats s;
};

inline Result optimum(const Tree& t, U max_aux = UINT64_MAX) {
    U original = std::max<U>(2, static_cast<U>(std::sqrt(static_cast<double>(t.k))));
    Result best{0, {}};
    if (t.auxiliary_bound(2, t.n) > max_aux)
        return best;
    auto test = [&](U p) {
        Stats s = t.size(p);
        if (s.v <= max_aux &&
            (!best.p || s.key() < best.s.key() || (s.key() == best.s.key() && p < best.p)))
            best = {p, s};
    };
    test(original);
    // Seed only affects running time, never the optimum.
    U seed = std::max<U>(2, static_cast<U>(1.35 * std::cbrt(static_cast<double>(t.k))));
    for (U p = seed > 2 ? seed - 2 : 2; p <= std::min(t.n, seed + 2); ++p)
        test(p);
    auto visit = [&](auto&& self, U lo, U hi, U ll, U uh) -> void {
        // The lower/remainder cost increases, upper/carry decreases.
        // The root comparator is nonnegative, or increases if k/p is fixed.
        U rem = t.k / lo == t.k / hi ? lo - 1 - t.k % lo : 0;
        if (best.p && ll + uh + rem > best.s.c())
            return;
        if (max_aux != UINT64_MAX && t.auxiliary_bound(lo, hi) > max_aux)
            return;
        // On a block of constant quotients and node modes all three
        // objective components are nondecreasing: lower clause counts,
        // lower literal counts (including width-four pairs), auxiliary
        // counts and comparator costs all increase or stay constant.
        // Upper widths and counts are fixed. Test its left end.
        if (t.end(lo) >= hi) {
            test(lo);
            return;
        }
        U mid = lo + (hi - lo) / 2;
        test(mid);
        if (mid > lo)
            self(self, lo, mid - 1, ll, t.upper(mid - 1));
        if (mid < hi)
            self(self, mid + 1, hi, t.lower(mid + 1), uh);
    };
    visit(visit, 2, t.n, t.lower(2), t.upper(t.n));
    return best;
}

} // namespace hermax::kmtotalizer
#endif

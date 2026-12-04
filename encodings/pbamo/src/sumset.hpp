#ifndef STRUCTUREDPB_SUMSET_HPP
#define STRUCTUREDPB_SUMSET_HPP

#include "structuredpb/types.hpp"
#include <algorithm>
#include <numeric>
#include <queue>

namespace structuredpb::detail {

// Inputs are sorted, unique, contain zero and do not exceed the limit
// (apart from the absorbing overflow value in the saturated variant).
struct SumDomain {
    const std::vector<Weight>& values;
    std::size_t size;
    Weight operator[](std::size_t i) const { return values[i]; }
    Weight back() const { return values[size - 1]; }
};

struct SumRun {
    Weight lo, hi;
};

// Merge ordered streams of disjoint or overlapping lattice intervals.
// Each stream supplies its next candidate through advance(). The union
// invariant also lets a stream skip candidates already covered.
template <class Queue, class Emit, class Advance>
void visit_interval_union(Queue& pending, Weight upper, Weight step, Emit emit, Advance advance) {
    SumRun current{0, 0};
    while (!pending.empty()) {
        auto item = pending.top();
        pending.pop();
        if (item.run.lo > current.hi && item.run.lo - current.hi > 1) {
            emit(current.lo * step, current.hi * step, step);
            current = item.run;
        } else
            current.hi = std::max(current.hi, item.run.hi);
        if (current.hi == upper)
            break;
        advance(item, current.hi);
    }
    emit(current.lo * step, current.hi * step, step);
}

// The common ordered union kernel serves both temporary and retained
// lattice representations. Only exact, nonoverflow values enter here.
template <class Emit>
void visit_run_sum(const std::vector<SumRun>& ar, const std::vector<SumRun>& br, Weight step,
                   Weight limit, Emit emit) {
    const auto& rows = ar.size() <= br.size() ? ar : br;
    const auto& cols = ar.size() <= br.size() ? br : ar;
    const Weight upper = limit / step;
    struct Entry {
        SumRun run;
        std::size_t row, col;
        bool operator>(const Entry& other) const { return run.lo > other.run.lo; }
    };
    std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>> pending;
    auto push = [&](std::size_t i, std::size_t j) {
        const auto x = rows[i], y = cols[j];
        if (x.lo > upper - y.lo)
            return;
        const Weight hi = x.hi > upper - y.hi ? upper : x.hi + y.hi;
        pending.push({{x.lo + y.lo, hi}, i, j});
    };
    for (std::size_t i = 0; i < rows.size(); ++i)
        push(i, 0);
    visit_interval_union(pending, upper, step, emit, [&](const Entry& item, Weight) {
        if (item.col + 1 < cols.size())
            push(item.row, item.col + 1);
    });
}

// A single common lattice permits exact interval addition. A singleton
// is just a run of length one. Endpoints here are in lattice coordinates.
template <class Emit> bool lattice_sum(SumDomain a, SumDomain b, Weight limit, Emit emit) {
    if (std::max(a.size, b.size) < 8)
        return false;
    Weight step = 0;
    for (auto v : {a, b}) {
        for (std::size_t i = 1; i < v.size && step != 1; ++i)
            step = std::gcd(step, v[i]);
    }
    if (!step)
        return false;
    // Sorted unique points on a lattice cannot have a gap that is
    // later cancelled. Locate the end of each run without visiting its
    // interior; singleton runs still take constant time.
    const auto run_end = [step](SumDomain v, std::size_t first) {
        if (first + 1 == v.size || v[first + 1] - v[first] != step)
            return first + 1;
        const auto contiguous = [&](std::size_t i) {
            return v[i] - v[first] == step * (i - first);
        };
        if (contiguous(v.size - 1))
            return v.size;
        std::size_t lo = first + 1, hi = v.size - 1;
        // Exponential search bounds short runs without repeatedly
        // binary-searching the entire remaining sparse domain.
        while (lo - first < (hi - first) / 2) {
            const auto probe = first + 2 * (lo - first);
            if (!contiguous(probe)) {
                hi = probe;
                break;
            }
            lo = probe;
        }
        while (hi - lo > 1) {
            const auto mid = lo + (hi - lo) / 2;
            if (contiguous(mid))
                lo = mid;
            else
                hi = mid;
        }
        return hi;
    };
    const auto run_count = [&](SumDomain v) {
        std::size_t n = 0;
        for (std::size_t i = 0; i < v.size; i = run_end(v, i))
            ++n;
        return n;
    };
    const auto na = run_count(a), nb = run_count(b);
    // Avoid allocating run metadata when compression saves little work.
    if (double(na) / a.size * (double(nb) / b.size) > 0.25)
        return false;
    const auto runs = [&](SumDomain v, std::size_t count) {
        std::vector<SumRun> out;
        out.reserve(count);
        for (std::size_t i = 0; i < v.size;) {
            const auto end = run_end(v, i);
            out.push_back({v[i] / step, v[end - 1] / step});
            i = end;
        }
        return out;
    };
    const auto ar = runs(a, na), br = runs(b, nb);
    visit_run_sum(ar, br, step, limit, emit);
    return true;
}

// The same sparse kernels serve exact equality (truncate) and inequality
// (append one overflow value). Emit sorted disjoint runs or singleton sums.
template <class Emit>
void visit_sumset(const std::vector<Weight>& left, const std::vector<Weight>& right, Weight bound,
                  bool saturated, Emit emit) {
    if (saturated && !bound) {
        emit(0, 0, 1);
        return;
    }
    const Weight limit = saturated ? bound - 1 : bound;
    const bool overflow = saturated && left.back() >= bound - right.back();
    SumDomain a{left, left.size() - (left.back() > limit)};
    SumDomain b{right, right.size() - (right.back() > limit)};
    const auto point = [&](Weight v) { emit(v, v, 1); };
    if (a.size == 1 || b.size == 1) {
        const auto v = a.size == 1 ? b : a;
        for (std::size_t i = 0; i < v.size; ++i)
            point(v[i]);
    } else if (!lattice_sum(a, b, limit, emit)) {
#ifndef STRUCTUREDPB_MERGE_PRODUCT_LIMIT
#define STRUCTUREDPB_MERGE_PRODUCT_LIMIT 262144
#endif
        if (a.size <= STRUCTUREDPB_MERGE_PRODUCT_LIMIT / b.size) {
            std::vector<Weight> sums;
            sums.reserve(a.size * b.size);
            for (std::size_t i = 0; i < a.size; ++i)
                for (std::size_t j = 0; j < b.size && b[j] <= limit - a[i]; ++j)
                    sums.push_back(a[i] + b[j]);
            std::sort(sums.begin(), sums.end());
            auto end = std::unique(sums.begin(), sums.end());
            for (auto it = sums.begin(); it != end; ++it)
                point(*it);
        } else {
#ifndef STRUCTUREDPB_MERGE_BITMAP_LIMIT
#define STRUCTUREDPB_MERGE_BITMAP_LIMIT 2000000
#endif
            const bool positive = a[1] <= limit - b[1];
            const Weight lo = positive ? a[1] + b[1] : 0;
            const Weight hi =
                positive ? (a.back() > limit - b.back() ? limit : a.back() + b.back()) : 0;
            if (hi - lo <= STRUCTUREDPB_MERGE_BITMAP_LIMIT) {
                // Use the narrowest bitmap that also covers zero-row
                // values when practical. Merge only the points below it.
                const Weight origin = hi <= STRUCTUREDPB_MERGE_BITMAP_LIMIT ? 0 : lo;
                std::vector<unsigned char> present(
                    positive ? static_cast<std::size_t>(hi - origin) + 1 : 0, 0);
                std::size_t i = 0, j = 0;
                while (i < a.size || j < b.size) {
                    const Weight v = j == b.size || (i < a.size && a[i] <= b[j]) ? a[i] : b[j];
                    if (positive && v >= origin)
                        present[static_cast<std::size_t>(v - origin)] = 1;
                    else
                        point(v);
                    if (i < a.size && a[i] == v)
                        ++i;
                    if (j < b.size && b[j] == v)
                        ++j;
                }
                if (positive)
                    for (std::size_t i = 1; i < a.size; ++i) {
                        const Weight x = a[i], room = limit - x;
                        for (std::size_t j = 1; j < b.size; ++j) {
                            const Weight y = b[j];
                            if (y > room)
                                break;
                            present[static_cast<std::size_t>(x + y - origin)] = 1;
                        }
                    }
                // Emit maximal dense runs, not individual occupied slots.
                // A sparse input can still have a densely populated sumset.
                for (std::size_t k = 0; k < present.size();) {
                    if (!present[k]) {
                        ++k;
                        continue;
                    }
                    const auto first = k++;
                    while (k < present.size() && present[k])
                        ++k;
                    emit(origin + first, origin + k - 1, 1);
                }
            } else {
                const auto rows = a.size <= b.size ? a : b;
                const auto cols = a.size <= b.size ? b : a;
                struct Entry {
                    Weight sum;
                    std::size_t row, col;
                    bool operator>(const Entry& other) const { return sum > other.sum; }
                };
                std::priority_queue<Entry, std::vector<Entry>, std::greater<Entry>> pending;
                for (std::size_t i = 0; i < rows.size; ++i)
                    pending.push({rows[i], i, 0});
                Weight previous = 0;
                point(0);
                while (!pending.empty()) {
                    auto item = pending.top();
                    pending.pop();
                    if (item.sum != previous) {
                        point(item.sum);
                        previous = item.sum;
                    }
                    const auto next = item.col + 1;
                    if (next < cols.size && cols[next] <= limit - rows[item.row])
                        pending.push({rows[item.row] + cols[next], item.row, next});
                }
            }
        }
    }
    if (overflow)
        point(bound);
}

inline std::vector<Weight> sumset(const std::vector<Weight>& a, const std::vector<Weight>& b,
                                  Weight bound, bool saturated) {
    if (a.size() == 1)
        return b;
    if (b.size() == 1)
        return a;
    std::vector<Weight> out;
    visit_sumset(a, b, bound, saturated, [&](Weight lo, Weight hi, Weight step) {
        if (lo == hi) {
            out.push_back(lo);
            return;
        }
        const Weight extra = (hi - lo) / step;
        if (extra >= out.max_size() - out.size())
            throw std::length_error("structuredpb: sumset too large");
        const auto count = static_cast<std::size_t>(extra) + 1;
        if (count > out.size() && out.size() + count > out.capacity())
            out.reserve(out.size() + count);
        for (Weight v = lo;; v += step) {
            out.push_back(v);
            if (v == hi)
                break;
        }
    });
    return out;
}

inline std::size_t sumset_size(const std::vector<Weight>& a, const std::vector<Weight>& b,
                               Weight bound, bool saturated) {
    if (a.size() == 1)
        return b.size();
    if (b.size() == 1)
        return a.size();
    std::size_t count = 0;
    visit_sumset(a, b, bound, saturated, [&](Weight lo, Weight hi, Weight step) {
        const Weight extra = (hi - lo) / step;
        if (extra >= std::numeric_limits<std::size_t>::max() - count)
            throw std::length_error("structuredpb: sumset too large");
        count += static_cast<std::size_t>(extra) + 1;
    });
    return count;
}
} // namespace structuredpb::detail
#endif

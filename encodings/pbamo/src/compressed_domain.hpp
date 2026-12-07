#ifndef STRUCTUREDPB_COMPRESSED_DOMAIN_HPP
#define STRUCTUREDPB_COMPRESSED_DOMAIN_HPP
#include "sumset.hpp"
#include <optional>
#include <bitset>

namespace structuredpb::detail {

// A hybrid exact ordered set. Keep sparse domains in the original flat
// vector; retain long lattice runs without materializing their members.
struct DomainRun {
    Weight lo, hi, step;
};

// Exact sorted set of nonnegative reachable sums. Planning inputs contain
// zero and share one bound and overflow policy throughout a tree. A
// saturated domain may have one final overflow sentinel; a truncated
// domain instead discards sums above its bound. Encoding clients do not
// depend on the chosen representation.
class ReachableDomain {
    static constexpr std::size_t kMinCompressedRun = 256;
    std::vector<Weight> points_;
    std::vector<DomainRun> runs_;
    std::size_t count_ = 0;
    Weight lattice_ = 0; // gcd of ordinary values when compressed
  public:
    bool compressed() const { return !runs_.empty(); }
    const auto& points() const { return points_; }
    const auto& runs() const { return runs_; }
    std::size_t size() const { return count_; }
    Weight lattice(Weight cap, bool saturated = true) const {
        if (compressed())
            return lattice_;
        Weight result = 0;
        for (auto v : points_) {
            if (!saturated || v != cap)
                result = std::gcd(result, v);
            if (result == 1)
                break;
        }
        return result;
    }
    Weight front() const { return compressed() ? runs_.front().lo : points_.front(); }
    Weight back() const { return compressed() ? runs_.back().hi : points_.back(); }

    // Append a sorted disjoint run. Keep sparse emissions in a flat
    // vector; switch representation only for a long emitted range.
    void append(Weight lo, Weight hi, Weight step, Weight cap, bool saturated = true) {
        if (!compressed() && lo == hi) {
            points_.push_back(lo);
            ++count_;
            return;
        }
        const Weight extra = (hi - lo) / step;
        if (extra >= std::numeric_limits<std::size_t>::max() - count_)
            throw std::length_error("structuredpb: sumset too large");
        count_ += static_cast<std::size_t>(extra) + 1;
        if (!compressed() && extra < kMinCompressedRun - 1) {
            for (Weight v = lo;; v += step) {
                points_.push_back(v);
                if (v == hi)
                    break;
            }
            return;
        }
        if (!compressed())
            lattice_ = lattice(cap, saturated);
        if (lattice_ != 1 && (!saturated || lo < cap)) {
            lattice_ = std::gcd(lattice_, lo);
            if (hi > lo)
                lattice_ = std::gcd(lattice_, step);
        }
        if (!points_.empty()) {
            for (auto v : points_)
                append_run(v, v, 1);
            std::vector<Weight>().swap(points_);
        }
        append_run(lo, hi, step);
    }

    void compact_storage() {
        if (!compressed() || runs_.size() <= count_ / 4)
            return;
        points_ = materialize();
        std::vector<DomainRun>().swap(runs_);
    }

    static ReachableDomain from_points(std::vector<Weight> points, Weight cap,
                                       bool saturated = true) {
        ReachableDomain out;
        out.count_ = points.size();
        if (points.size() >= kMinCompressedRun) {
            for (auto v : points) {
                if (!saturated || v != cap)
                    out.lattice_ = std::gcd(out.lattice_, v);
                if (out.lattice_ == 1)
                    break;
            }
            const Weight step = std::max<Weight>(1, out.lattice_);
            std::size_t count = 1;
            for (std::size_t i = 1; i < points.size(); ++i)
                count += points[i] - points[i - 1] != step;
            if (count <= points.size() / 4) {
                out.runs_.reserve(count);
                for (std::size_t i = 0; i < points.size();) {
                    std::size_t j = i + 1;
                    while (j < points.size() && points[j] - points[j - 1] == step)
                        ++j;
                    out.runs_.push_back({points[i], points[j - 1], step});
                    i = j;
                }
                return out;
            }
        }
        out.points_ = std::move(points);
        return out;
    }

  private:
    void append_run(Weight lo, Weight hi, Weight step) {
        if (!runs_.empty()) {
            auto& prev = runs_.back();
            const Weight gap = lo - prev.hi;
            const Weight stride = prev.lo == prev.hi ? (lo == hi ? gap : step) : prev.step;
            if (gap == stride && (lo == hi || stride == step)) {
                prev.hi = hi;
                prev.step = stride;
                return;
            }
        }
        runs_.push_back({lo, hi, step});
    }

  public:
    std::vector<Weight> materialize() const {
        if (!compressed())
            return points_;
        std::vector<Weight> out;
        out.reserve(count_);
        for (auto r : runs_)
            for (Weight v = r.lo;; v += r.step) {
                out.push_back(v);
                if (v == r.hi)
                    break;
            }
        return out;
    }

    // Move sparse values out after planning; expand compressed values only
    // when the consumer actually needs every individual supported sum.
    std::vector<Weight> take_points() && {
        return compressed() ? materialize() : std::move(points_);
    }
    bool contains(Weight v) const { return successor(v) == v; }

    // Both queries return real reachable values, never synthetic gaps.
    std::optional<Weight> successor(Weight v) const {
        if (!compressed()) {
            const auto it = std::lower_bound(points_.begin(), points_.end(), v);
            if (it == points_.end())
                return std::nullopt;
            return *it;
        }
        const auto it = std::lower_bound(runs_.begin(), runs_.end(), v,
                                         [](DomainRun r, Weight x) { return r.hi < x; });
        if (it == runs_.end())
            return std::nullopt;
        if (v <= it->lo)
            return it->lo;
        const Weight diff = v - it->lo;
        return it->lo + (diff / it->step + (diff % it->step != 0)) * it->step;
    }
    std::optional<Weight> predecessor(Weight v) const {
        if (!compressed()) {
            const auto it = std::upper_bound(points_.begin(), points_.end(), v);
            if (it == points_.begin())
                return std::nullopt;
            return *std::prev(it);
        }
        const auto it = std::upper_bound(runs_.begin(), runs_.end(), v,
                                         [](Weight x, DomainRun r) { return x < r.lo; });
        if (it == runs_.begin())
            return std::nullopt;
        const auto& r = *std::prev(it);
        return v >= r.hi ? r.hi : r.lo + ((v - r.lo) / r.step) * r.step;
    }

    // minRatio interns equal *sets*, not equal representations. Skip
    // coincident runs when lexicographically comparing compressed sets.
    bool operator<(const ReachableDomain& other) const {
        if (!compressed() && !other.compressed())
            return points_ < other.points_;
        struct Cursor {
            const ReachableDomain& d;
            std::size_t i = 0;
            Weight value;
            bool end() const { return i == (d.compressed() ? d.runs_.size() : d.points_.size()); }
            DomainRun run() const {
                return d.compressed() ? d.runs_[i] : DomainRun{value, value, 1};
            }
            void advance(Weight through) {
                auto r = run();
                if (through < r.hi)
                    value = through + r.step;
                else {
                    ++i;
                    if (!end())
                        value = d.compressed() ? d.runs_[i].lo : d.points_[i];
                }
            }
        };
        Cursor a{*this, 0, count_ ? front() : 0}, b{other, 0, other.size() ? other.front() : 0};
        while (!a.end() && !b.end()) {
            if (a.value != b.value)
                return a.value < b.value;
            const auto ar = a.run(), br = b.run();
            const Weight through = ar.step == br.step ? std::min(ar.hi, br.hi) : a.value;
            a.advance(through);
            b.advance(through);
        }
        return a.end() && !b.end();
    }
};

// Read an existing compressed domain on a common lattice. If a finer
// lattice is required, only expand runs whose stride actually differs.
inline std::vector<SumRun> lattice_runs(const ReachableDomain& d, Weight step, Weight limit) {
    std::vector<SumRun> out;
    auto append = [&](Weight lo, Weight hi) {
        lo /= step;
        hi /= step;
        if (!out.empty() && lo - out.back().hi == 1)
            out.back().hi = hi;
        else
            out.push_back({lo, hi});
    };
    if (!d.compressed()) {
        for (Weight v : d.points()) {
            if (v > limit)
                break;
            append(v, v);
        }
    } else {
        for (auto r : d.runs()) {
            if (r.lo > limit)
                break;
            const Weight hi = r.lo + ((std::min(r.hi, limit) - r.lo) / r.step) * r.step;
            if (r.step == step || r.lo == hi)
                append(r.lo, hi);
            else
                for (Weight v = r.lo;; v += r.step) {
                    append(v, v);
                    if (v == hi)
                        break;
                }
        }
    }
    return out;
}

// A pair of arithmetic runs is an ordered stream of translated
// intervals when at least one stride is the common lattice step.
// Merge such streams, skipping translations already covered by the union.
// Incompatible pairs fall back to the general sparse kernel.
template <class Emit>
bool visit_mixed_sum(const ReachableDomain& a, const ReachableDomain& b, Weight step, Weight limit,
                     Emit emit) {
    const auto normalize = [step, limit](const ReachableDomain& d) {
        std::vector<DomainRun> out;
        auto append = [&](Weight lo, Weight hi, Weight stride) {
            if (lo > limit)
                return;
            hi = lo + ((std::min(hi, limit) - lo) / stride) * stride;
            const Weight first = lo / step, last = hi / step;
            const Weight delta = first == last ? 1 : stride / step;
            if (!out.empty() && out.back().step == delta && first - out.back().hi == delta)
                out.back().hi = last;
            else
                out.push_back({first, last, delta});
        };
        if (d.compressed()) {
            for (auto r : d.runs())
                append(r.lo, r.hi, r.step);
        } else {
            for (auto v : d.points()) {
                if (v > limit)
                    break;
                append(v, v, step);
            }
        }
        return out;
    };
    const auto ar = normalize(a), br = normalize(b);
    // One heap entry per run pair: retain the bounded-memory sparse
    // kernel when the run product is too large to justify this method.
    constexpr std::size_t stream_budget = 4096;
    if (ar.size() > stream_budget / br.size())
        return false;
    const Weight upper = limit / step;
    struct Stream {
        SumRun run;
        Weight stride, last;
        bool operator>(const Stream& other) const {
            return run.lo != other.run.lo ? run.lo > other.run.lo : run.hi < other.run.hi;
        }
    };
    std::vector<Stream> streams;
    streams.reserve(ar.size() * br.size());
    const auto add_clipped = [upper](Weight x, Weight y) { return x > upper - y ? upper : x + y; };
    for (auto left : ar)
        for (auto right : br) {
            auto x = left, y = right;
            if (x.lo > upper - y.lo)
                continue;
            if (x.step != 1)
                std::swap(x, y);
            if (x.step != 1)
                return false;
            const Weight lo = x.lo + y.lo;
            const Weight hi = add_clipped(x.hi, y.lo);
            // All translations meet or touch when the fine interval is at
            // least as wide as the coarse stride. Collapse the entire stream.
            if (x.hi - x.lo >= y.step - 1)
                streams.push_back({{lo, add_clipped(x.hi, y.hi)}, 0, lo});
            else
                streams.push_back({{lo, hi}, y.step, add_clipped(x.lo, y.hi)});
        }
    std::priority_queue<Stream, std::vector<Stream>, std::greater<Stream>> pending(
        std::greater<Stream>{}, std::move(streams));
    visit_interval_union(pending, upper, step, emit, [&](Stream item, Weight covered) {
        if (!item.stride)
            return;
        const Weight skip = (covered - item.run.hi) / item.stride;
        // Advance directly to the first translation not already covered.
        if (skip < (item.last - item.run.lo) / item.stride) {
            const Weight delta = (skip + 1) * item.stride;
            item.run.lo += delta;
            item.run.hi = add_clipped(item.run.hi, delta);
            pending.push(item);
        }
    });
    return true;
}

template <class Emit>
void visit_domain_sum(const ReachableDomain& a, const ReachableDomain& b, Weight cap,
                      bool saturated, Emit emit) {
    if (!a.compressed() && !b.compressed()) {
        visit_sumset(a.points(), b.points(), cap, saturated, emit);
        return;
    }
    if (saturated && !cap) {
        emit(0, 0, 1);
        return;
    }
    const Weight limit = saturated ? cap - 1 : cap;
    const Weight al = a.lattice(cap, saturated), bl = b.lattice(cap, saturated);
    const Weight step = std::max<Weight>(1, std::gcd(al, bl));
    const auto incompatible = [step, limit](const ReachableDomain& d) {
        if (!d.compressed())
            return false;
        for (auto r : d.runs()) {
            if (r.lo > limit)
                break;
            if (r.hi != r.lo && r.step != step && std::min(r.hi, limit) - r.lo >= r.step)
                return true;
        }
        return false;
    };
    if (incompatible(a) || incompatible(b)) {
        if (visit_mixed_sum(a, b, step, limit, emit)) {
            if (saturated && a.back() >= cap - b.back())
                emit(cap, cap, 1);
            return;
        }
        const auto av = a.materialize(), bv = b.materialize();
        visit_sumset(av, bv, cap, saturated, emit);
        return;
    }
    const auto ar = lattice_runs(a, step, limit), br = lattice_runs(b, step, limit);
    visit_run_sum(ar, br, step, limit, emit);
    if (saturated && a.back() >= cap - b.back())
        emit(cap, cap, 1);
}

// Both domains are sorted, unique and nonnegative. Walk the two
// complementary frontiers without adding weights (which could overflow).
template <class Visit>
bool fixed_sum_pairs(const std::vector<Weight>& left, const std::vector<Weight>& right,
                     Weight total, Visit visit) {
    std::size_t i = 0, j = right.size();
    while (i < left.size() && j) {
        if (left[i] > total)
            break;
        const Weight target = total - left[i];
        if (right[j - 1] > target)
            --j;
        else if (right[j - 1] < target)
            ++i;
        else {
            if (visit(i, j - 1))
                return true;
            ++i;
            --j;
        }
    }
    return false;
}

// Enumerate a fixed-sum diagonal, in increasing left-value order.
// The callback may stop after the first witness. No unsupported domain
// member needs to be expanded merely to test root reachability.
template <class Visit>
bool visit_fixed_sum(const ReachableDomain& a, const ReachableDomain& b, Weight total,
                     Visit visit) {
    if (!a.size() || !b.size())
        return false;
    if (!a.compressed() && !b.compressed()) {
        const auto& left = a.points();
        const auto& right = b.points();
        return fixed_sum_pairs(left, right, total, [&](std::size_t i, std::size_t j) {
            return visit(left[i], right[j]);
        });
    }
    auto x = a.successor(0);
    while (x && *x <= total) {
        const auto y = b.predecessor(total - *x);
        if (!y)
            return false;
        const Weight target = total - *y;
        if (*x == target) {
            if (visit(*x, *y))
                return true;
            if (*x == total)
                return false;
            x = a.successor(*x + 1);
        } else
            x = a.successor(target);
    }
    return false;
}

inline ReachableDomain domain_sum(const ReachableDomain& a, const ReachableDomain& b, Weight cap,
                                  bool saturated = true) {
    if (a.size() == 1)
        return b;
    if (b.size() == 1)
        return a;
    ReachableDomain out;
    visit_domain_sum(a, b, cap, saturated, [&](Weight lo, Weight hi, Weight step) {
        out.append(lo, hi, step, cap, saturated);
    });
    out.compact_storage();
    return out;
}
inline std::size_t domain_sum_size(const ReachableDomain& a, const ReachableDomain& b, Weight cap,
                                   bool saturated = true) {
    if (a.size() == 1)
        return b.size();
    if (b.size() == 1)
        return a.size();
    // Small bounds have a bounded, exact bitset representation. Scoring
    // needs only the cardinality, not a sorted materialized sumset.
    constexpr std::size_t width = 128;
    if (cap < width && !a.compressed() && !b.compressed()) {
        std::bitset<width> right, sums;
        for (auto v : b.points())
            right.set(static_cast<std::size_t>(v));
        for (auto v : a.points())
            sums |= right << static_cast<std::size_t>(v);
        const auto limit = static_cast<std::size_t>(cap);
        const auto retained = sums << (width - 1 - limit);
        auto count = retained.count();
        if (saturated && a.back() >= cap - b.back() && !sums.test(limit))
            ++count;
        return count;
    }
    std::size_t count = 0;
    visit_domain_sum(a, b, cap, saturated, [&](Weight lo, Weight hi, Weight step) {
        const Weight extra = (hi - lo) / step;
        if (extra >= std::numeric_limits<std::size_t>::max() - count)
            throw std::length_error("structuredpb: sumset too large");
        count += static_cast<std::size_t>(extra) + 1;
    });
    return count;
}
// Partition the child domain by identical parent classifications for
// every reachable sibling value. Sparse sweeps and compressed jumps
// implement the same boundary-crossing invariant.
struct DomainInterval {
    Weight lo = 0, hi = 0;
};

inline void partition_by_sum(const std::vector<DomainInterval>& parent,
                             const ReachableDomain& child, const ReachableDomain& sibling,
                             Weight cap, std::vector<DomainInterval>& out) {
    const auto saturated_add = [cap](Weight x, Weight y) { return x >= cap - y ? cap : x + y; };
    const auto classify = [&](Weight value) {
        const auto it =
            std::lower_bound(parent.begin(), parent.end(), value,
                             [](const DomainInterval& i, Weight v) { return i.hi < v; });
        if (it == parent.end() || value < it->lo)
            throw std::logic_error("structuredpb: interval lookup failed");
        return it;
    };
    out.clear();
    if (parent.size() == 1) {
        out.push_back({child.front(), child.back()});
        return;
    }
    if (child.compressed() || sibling.compressed()) {
        Weight first = child.front();
        while (true) {
            // No crossing can precede the next reachable child value.
            if (first == child.back()) {
                out.push_back({first, first});
                return;
            }
            const auto earliest = child.successor(first + 1);
            std::optional<Weight> next;
            auto boundary_it = std::upper_bound(
                parent.begin() + 1, parent.end(), first,
                [](Weight value, const DomainInterval& i) { return value < i.lo; });
            for (; boundary_it != parent.end(); ++boundary_it) {
                const Weight boundary = boundary_it->lo;
                // The next sibling to cross this boundary is the largest
                // one still below it. Project its crossing onto the child's
                // next reachable value, which may be beyond a numeric gap.
                const auto below = sibling.predecessor(boundary - first - 1);
                if (!below)
                    continue;
                const auto crossing = child.successor(boundary - *below);
                if (crossing && (!next || *crossing < *next)) {
                    next = crossing;
                    if (next == earliest)
                        break;
                }
            }
            if (!next) {
                out.push_back({first, child.back()});
                return;
            }
            out.push_back({first, *child.predecessor(*next - 1)});
            first = *next;
        }
    }
    if (parent.size() == 2) {
        // With two parent intervals, the translated boundary partitions
        // the sorted sibling domain at one monotonically moving index.
        const Weight boundary = parent[1].lo;
        std::size_t first = sibling.points().size();
        for (Weight value : child.points()) {
            const auto previous = first;
            while (first && (value >= boundary || sibling.points()[first - 1] >= boundary - value))
                --first;
            if (!out.empty() && first == previous)
                out.back().hi = value;
            else
                out.push_back({value, value});
        }
        return;
    }
    // A change in the classification of any sibling is equivalent to a
    // change in the cut position of at least one parent boundary.
    // For few boundaries, maintain all cuts with monotone sweeps.
    const std::size_t boundaries = parent.size() - 1;
    if (boundaries <= 16 && boundaries <= sibling.points().size() / 4) {
        std::vector<std::size_t> cuts(boundaries, sibling.points().size());
        for (Weight value : child.points()) {
            bool split = out.empty();
            for (std::size_t j = 0; j < boundaries; ++j) {
                const Weight boundary = parent[j + 1].lo;
                auto& cut = cuts[j];
                const auto previous = cut;
                while (cut && (value >= boundary || sibling.points()[cut - 1] >= boundary - value))
                    --cut;
                split |= cut != previous;
            }
            if (split)
                out.push_back({value, value});
            else
                out.back().hi = value;
        }
        return;
    }
    for (Weight value : child.points()) {
        bool can_merge = !out.empty();
        if (can_merge) {
            for (Weight other : sibling.points()) {
                const Weight sum_first = saturated_add(out.back().hi, other);
                const Weight sum_second = saturated_add(value, other);
                if (classify(sum_first) != classify(sum_second)) {
                    can_merge = false;
                    break;
                }
            }
        }
        // Mergeability depends only on this boundary, the fixed sibling
        // values and the parent's fixed intervals. Earlier merges cannot
        // change a failed boundary, so no restart or vector erasure is needed.
        if (can_merge) {
            out.back().hi = value;
        } else {
            out.push_back(DomainInterval{value, value});
        }
    }
}

} // namespace structuredpb::detail
#endif

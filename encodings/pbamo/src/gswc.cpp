#include "amo.hpp"
#include "compressed_domain.hpp"
#include "preprocess_leq.hpp"
#include "structuredpb/gswc.hpp"

#include <algorithm>
#include <unordered_map>
#include <limits>
#include <cstdint>
#include <optional>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

using WeightMap = std::unordered_map<int, Weight>;

WeightMap make_weight_map(const GroupedLeqConstraint& constraint) {
    WeightMap out;
    out.reserve(constraint.terms.size());
    for (const auto& term : constraint.terms) {
        out.emplace(term.lit, term.weight);
    }
    return out;
}

// Backwards liveness of counter thresholds. Only overflow clauses can
// observe a row; every other use is an implication into a later row.
// Keep the original dense implementation for small or dense counters.
bool encode_sparse_rows(const GroupedLeqConstraint& constraint, const WeightMap& weights, int k,
                        VariableManager& vm, CnfFormula& cnf) {
    const auto n = constraint.groups.size();
    if (k <= 64 || n < 2)
        return false;
    // Unit-weight counters with a long suffix have dense live prefixes;
    // don't pay to rediscover the usual dense counter.
    if (static_cast<std::size_t>(k) <= n / 2 &&
        std::all_of(constraint.terms.begin(), constraint.terms.end(),
                    [](const auto& term) { return term.weight == 1; }))
        return false;
    std::vector<int> caps(n - 1);
    int prefix = 0;
    for (std::size_t i = 0; i + 1 < n; ++i) {
        int maximum = 0;
        for (int lit : constraint.groups[i]) {
            const auto w = weights.at(lit);
            if (w <= static_cast<Weight>(k))
                maximum = std::max(maximum, static_cast<int>(w));
        }
        prefix += std::min(k - prefix, maximum);
        caps[i] = prefix;
    }

    std::vector<std::vector<int>> demands(n);
    for (std::size_t gi = n - 1; gi > 0; --gi) {
        const int cap = caps[gi - 1];
        auto& current = demands[gi - 1];
        const auto& next = demands[gi];
        // Stop early when the candidate work approaches dense construction.
        // Small rows are cheap and need not trigger the fallback.
        const std::size_t budget = std::max<std::size_t>(64, static_cast<std::size_t>(cap) / 2);
        const auto end = std::upper_bound(next.begin(), next.end(), cap);
        if (static_cast<std::size_t>(end - next.begin()) > budget)
            return false;
        current.assign(next.begin(), end);
        std::vector<int> unique;
        for (int lit : constraint.groups[gi]) {
            const auto w = weights.at(lit);
            if (w <= static_cast<Weight>(k))
                unique.push_back(static_cast<int>(w));
        }
        std::sort(unique.begin(), unique.end());
        unique.erase(std::unique(unique.begin(), unique.end()), unique.end());
        for (int w : unique) {
            const int overflow = k - w + 1;
            if (overflow <= cap)
                current.push_back(overflow);
            const auto first = std::upper_bound(next.begin(), next.end(), w);
            const auto last = std::upper_bound(first, next.end(), w + std::min(cap, k - w));
            if (static_cast<std::size_t>(last - first) > budget ||
                current.size() > budget - static_cast<std::size_t>(last - first))
                return false;
            for (auto it = first; it != last; ++it)
                current.push_back(*it - w);
        }
        std::sort(current.begin(), current.end());
        current.erase(std::unique(current.begin(), current.end()), current.end());
    }

    std::vector<int> bases(n, 0);
    for (std::size_t i = 0; i + 1 < n; ++i) {
        if (!demands[i].empty()) {
            bases[i] = vm.new_var();
            for (std::size_t j = 1; j < demands[i].size(); ++j)
                vm.new_var();
        }
    }
    const auto var = [&](std::size_t row, int threshold) {
        const auto& d = demands[row];
        const auto it = std::lower_bound(d.begin(), d.end(), threshold);
        return it != d.end() && *it == threshold ? bases[row] + static_cast<int>(it - d.begin())
                                                 : 0;
    };
    for (std::size_t gi = 0; gi < n; ++gi) {
        const auto& out = demands[gi];
        if (gi > 0) {
            for (std::size_t j = 0; j < out.size(); ++j) {
                const int in = var(gi - 1, out[j]);
                if (in)
                    cnf.add_clause({-in, bases[gi] + static_cast<int>(j)});
            }
        }
        for (int lit : constraint.groups[gi]) {
            const auto weight = weights.at(lit);
            if (weight > static_cast<Weight>(k)) {
                cnf.add_enforcement({-lit});
                continue;
            }
            const int w = static_cast<int>(weight);
            for (std::size_t j = 0; j < out.size() && out[j] <= w; ++j)
                cnf.add_clause({-lit, bases[gi] + static_cast<int>(j)});
            if (gi > 0) {
                const auto first = std::upper_bound(out.begin(), out.end(), w);
                for (auto it = first; it != out.end(); ++it) {
                    const int in = var(gi - 1, *it - w);
                    if (in)
                        cnf.add_clause({-in, -lit, bases[gi] + static_cast<int>(it - out.begin())});
                }
                const int overflow = var(gi - 1, k - w + 1);
                if (overflow)
                    cnf.add_enforcement({-overflow, -lit});
            }
        }
    }
    return true;
}

// The domain planner uses the same exact sumset operation for any bound.
// A single machine word is sufficient for small counters; larger ones
// use the shared compressed-domain arithmetic.
class SmallDomain {
    std::uint64_t bits_ = 1;
    static unsigned first(std::uint64_t bits) {
        unsigned i = 0;
        while (!(bits & 1)) {
            bits >>= 1;
            ++i;
        }
        return i;
    }
    static unsigned last(std::uint64_t bits) {
        unsigned i = 0;
        while (bits >>= 1)
            ++i;
        return i;
    }

  public:
    std::size_t size() const {
        auto bits = bits_;
        std::size_t n = 0;
        while (bits) {
            bits &= bits - 1;
            ++n;
        }
        return n;
    }
    Weight back() const { return last(bits_); }
    std::optional<Weight> successor(Weight v) const {
        if (v > 63)
            return std::nullopt;
        const auto bits = bits_ & (~std::uint64_t{0} << v);
        return bits ? std::optional<Weight>{first(bits)} : std::nullopt;
    }
    std::optional<Weight> predecessor(Weight v) const {
        const auto bits = v >= 63 ? bits_ : bits_ & ((std::uint64_t{1} << (v + 1)) - 1);
        return bits ? std::optional<Weight>{last(bits)} : std::nullopt;
    }
    template <class Bucket, class Budget>
    std::optional<SmallDomain> add(const std::vector<Bucket>& weights, Weight cap,
                                   Budget budget) const {
        if (!budget(weights.size() + 1, 1))
            return std::nullopt;
        SmallDomain out = *this;
        const auto max = back();
        const auto mask = (std::uint64_t{1} << cap) - 1;
        for (const auto& bucket : weights) {
            if (!bucket.weight)
                continue;
            const auto w = static_cast<Weight>(bucket.weight);
            out.bits_ |= (bits_ << w) & mask;
            if (max >= cap - w)
                out.bits_ |= std::uint64_t{1} << cap;
        }
        return out;
    }
};

struct Bucket {
    int weight;
    std::size_t first, end;
    std::size_t size() const { return end - first; }
};

struct Choices {
    std::vector<int> literals;
    std::vector<Bucket> buckets;
};

struct LargeDomain : detail::ReachableDomain {
    LargeDomain() : detail::ReachableDomain(detail::ReachableDomain::from_points({0}, 0, false)) {}
    explicit LargeDomain(detail::ReachableDomain d) : detail::ReachableDomain(std::move(d)) {}
    template <class Budget>
    std::optional<LargeDomain> add(const std::vector<Bucket>& weights, Weight cap,
                                   Budget budget) const {
        std::vector<Weight> values{0};
        for (const auto& b : weights)
            if (b.weight)
                values.push_back(b.weight);
        const auto other = detail::ReachableDomain::from_points(std::move(values), cap);
        const auto physical = [](const detail::ReachableDomain& d) {
            return d.compressed() ? d.runs().size() : d.points().size();
        };
        if (!budget(physical(*this) + physical(other), 1))
            return std::nullopt;
        // The shared sumset kernel is already efficient on a common
        // lattice. Charge for its run pairs, not its expanded cardinality.
        const Weight step = std::max<Weight>(1, std::gcd(lattice(cap), other.lattice(cap)));
        const auto compatible = [step, cap](const detail::ReachableDomain& d) {
            if (!d.compressed())
                return true;
            for (const auto& r : d.runs())
                if (r.lo < cap && r.hi != r.lo && r.step != step &&
                    std::min(r.hi, cap - 1) - r.lo >= r.step)
                    return false;
            return true;
        };
        if (compatible(*this) && compatible(other)) {
            const auto ar = detail::lattice_runs(*this, step, cap - 1);
            const auto br = detail::lattice_runs(other, step, cap - 1);
            // Keep the existing fast flat kernels for mostly sparse
            // input; a heap is unnecessary when runs save little work.
            if (!compressed() && !other.compressed() &&
                double(ar.size()) / size() * (double(br.size()) / other.size()) > 0.25) {
                if (!budget(size(), other.size()))
                    return std::nullopt;
                return LargeDomain(detail::domain_sum(*this, other, cap));
            }
            if (!budget(ar.size(), br.size()))
                return std::nullopt;
            detail::ReachableDomain out;
            struct BudgetExhausted {};
            try {
                detail::visit_run_sum(
                    ar, br, step, cap - 1, [&](Weight lo, Weight hi, Weight stride) {
                        const auto count = (hi - lo) / stride + 1;
                        // Bound materialized points as well as run pairs.
                        // Long runs are retained in the shared representation.
                        const auto cost = out.compressed() || count >= 256 ? 1 : count;
                        if (!budget(static_cast<std::size_t>(cost), 1))
                            throw BudgetExhausted{};
                        out.append(lo, hi, stride, cap);
                    });
            } catch (const BudgetExhausted&) {
                return std::nullopt;
            }
            if (back() >= cap - other.back())
                out.append(cap, cap, 1, cap);
            // compact_storage expands only when the explicit vector
            // is smaller than the run records (at most four per run).
            out.compact_storage();
            return LargeDomain(std::move(out));
        }
        // Incommensurate strides can expand in the generic kernel.
        // Retain a conservative bound for that case.
        if (!budget(size(), other.size()))
            return std::nullopt;
        return LargeDomain(detail::domain_sum(*this, other, cap));
    }
};

// Group choices by coefficient once. Small domains have at most 63
// possible coefficients; counting offsets avoid sorting/allocating a
// separate container for each coefficient in that common case.
std::vector<Choices> group_choices(const GroupedLeqConstraint& c, const WeightMap& weights, int k) {
    std::vector<Choices> groups;
    groups.reserve(c.groups.size());
    std::vector<std::pair<int, int>> ordered;
    for (const auto& group : c.groups) {
        auto& out = groups.emplace_back();
        out.literals.resize(group.size());
        const auto weight_of = [&](int lit) {
            const auto w = weights.at(lit);
            return w <= static_cast<Weight>(k) ? static_cast<int>(w) : 0;
        };
        if (k <= 63) {
            std::size_t offsets[64] = {};
            for (int lit : group)
                ++offsets[weight_of(lit)];
            std::size_t pos = 0;
            for (int w = 0; w <= k; ++w) {
                const auto count = offsets[w];
                offsets[w] = pos;
                if (count)
                    out.buckets.push_back({w, pos, pos + count});
                pos += count;
            }
            for (int lit : group)
                out.literals[offsets[weight_of(lit)]++] = lit;
        } else {
            ordered.clear();
            ordered.reserve(group.size());
            for (int lit : group)
                ordered.emplace_back(weight_of(lit), lit);
            std::stable_sort(ordered.begin(), ordered.end(),
                             [](auto a, auto b) { return a.first < b.first; });
            for (std::size_t j = 0; j < ordered.size(); ++j) {
                const auto [w, lit] = ordered[j];
                if (out.buckets.empty() || out.buckets.back().weight != w)
                    out.buckets.push_back({w, j, j});
                out.buckets.back().end = j + 1;
                out.literals[j] = lit;
            }
        }
    }
    return groups;
}

template <class Domain>
bool encode_domain_rows(const GroupedLeqConstraint& constraint, const WeightMap& weights, int k,
                        VariableManager& vm, CnfFormula& cnf) {
    const auto n = constraint.groups.size();
    // This bounds optional planning work; emission itself is not capped.
    constexpr std::size_t work_limit = 2000000;
    const Weight cap = static_cast<Weight>(k) + 1;
    auto groups = group_choices(constraint, weights, k);
    std::vector<Domain> prefix;
    prefix.reserve(n);
    prefix.emplace_back();
    std::size_t work = 0;
    const auto budget = [&](std::size_t a, std::size_t b) {
        if (a > (work_limit - work) / b)
            return false;
        work += a * b;
        return true;
    };
    for (std::size_t i = 0; i + 1 < n; ++i) {
        auto next = prefix.back().add(groups[i].buckets, cap, budget);
        if (!next)
            return false;
        prefix.push_back(std::move(*next));
    }
    const auto canonical = [&](std::size_t row, int t) -> int {
        const auto& d = prefix[row];
        const auto v = d.successor(static_cast<Weight>(t));
        return v && *v < cap ? static_cast<int>(*v) : 0;
    };
    // Two prefix values are indistinguishable iff they overflow for
    // exactly the same reachable suffix sums.
    std::vector<std::vector<int>> demand(n + 1);
    Domain suffix;
    for (std::size_t i = n; i-- > 1;) {
        auto next = suffix.add(groups[i].buckets, cap, budget);
        if (!next)
            return false;
        suffix = std::move(*next);
        auto s = suffix.predecessor(k);
        while (s && *s) {
            const int t = canonical(i, k - static_cast<int>(*s) + 1);
            if (!t)
                break;
            if (!budget(1, 1))
                return false;
            demand[i].push_back(t);
            s = suffix.predecessor(k - t);
        }
    }
    // Preflight the compact transition plan before allocating variables.
    // For a fixed coefficient w and canonical predecessor p, all output
    // thresholds in (prev(p)+w,p+w] have the same antecedent. If t<=p,
    // the unconditional pass already reaches that output. Jump across
    // each such interval instead of enumerating all threshold pairs.
    struct EdgeRun {
        int source, first, end, bucket;
    };
    struct RowPlan {
        std::vector<EdgeRun> edges;
        std::vector<int> overflow;
    };
    std::vector<RowPlan> plans(n);
    const auto index = [&](std::size_t row, int c) {
        const auto& d = demand[row];
        const auto it = std::lower_bound(d.begin(), d.end(), c);
        if (it == d.end() || *it != c)
            throw std::logic_error("GSWC missing demand");
        return 1 + static_cast<int>(it - d.begin());
    };
    for (std::size_t i = 0; i < n; ++i) {
        auto& plan = plans[i];
        const auto& out = demand[i + 1];
        const auto& group = groups[i];
        const int width = static_cast<int>(out.size());
        if (!budget(group.buckets.size() + 1, 1))
            return false;
        plan.overflow.resize(group.buckets.size());
        const auto end_at = [&](int first, Weight value) {
            if (first == width || static_cast<Weight>(out[first]) > value)
                return first;
            if (first + 1 == width || static_cast<Weight>(out[first + 1]) > value)
                return first + 1;
            return static_cast<int>(std::upper_bound(out.begin() + first + 1, out.end(), value) -
                                    out.begin());
        };
        const auto collect = [&](int w, int bucket) {
            int j = 0;
            if (w && width && out[0] <= w) {
                const int end = end_at(0, w);
                if (!budget(1, 1))
                    return false;
                plan.edges.push_back({-1, 0, end, bucket});
                j = end;
            }
            while (j < width) {
                if (!budget(1, 1))
                    return false;
                const int p = canonical(i, out[j] - w);
                if (!p)
                    break;
                const int end = end_at(j, static_cast<Weight>(p) + w);
                const int first = w ? end_at(j, p) : j;
                if (first < end)
                    plan.edges.push_back({index(i, p), first, end, bucket});
                j = end;
            }
            return true;
        };
        if (!collect(0, -1))
            return false;
        for (std::size_t b = 0; b < group.buckets.size(); ++b) {
            const int w = group.buckets[b].weight;
            if (!w)
                continue;
            const int p = canonical(i, k - w + 1);
            if (p)
                plan.overflow[b] = index(i, p);
            if (!collect(w, static_cast<int>(b)))
                return false;
        }
    }

    // One workspace reused across all rows. Range additions count the
    // savings at each boundary; retained edges are visited directly.
    struct Incoming {
        int count = 0, literal = 0;
        bool chain = false;
        void add(int v, bool from_chain = false, bool multiple = false) {
            count = multiple ? 2 : std::min(2, count + 1);
            literal = v;
            chain = from_chain;
        }
    };
    std::vector<int> in_vars(1, 0), out_vars, next_retained;
    std::vector<std::int64_t> savings;
    std::vector<Incoming> incoming;
    std::vector<unsigned char> chain;
    for (std::size_t i = 0; i < n; ++i) {
        const auto& out = demand[i + 1];
        const auto& group = groups[i];
        const auto& plan = plans[i];
        const auto width = out.size();
        savings.assign(width, 0);
        for (const auto& e : plan.edges) {
            const auto multiplicity =
                static_cast<std::int64_t>(e.bucket < 0 ? 1 : group.buckets[e.bucket].size());
            savings[e.first] += multiplicity;
            savings[e.end - 1] -= multiplicity;
        }
        for (std::size_t j = 1; j < width; ++j)
            savings[j] += savings[j - 1];
        // Keep the entire previously profitable chain (including its
        // propagation links); otherwise use each profitable boundary
        // independently. Each removed edge is implied by the next
        // target's edge and the retained downward implication.
        std::size_t total_saved = 0;
        for (auto v : savings)
            total_saved += v;
        const bool full = width > 0 && total_saved > width - 1;
        chain.assign(width, 0);
        incoming.assign(width, {});
        for (std::size_t j = 0; j + 1 < width; ++j) {
            if (full || savings[j] > 1) {
                chain[j] = 1;
                incoming[j].add(0, true);
            }
        }
        next_retained.resize(width + 1);
        next_retained[width] = static_cast<int>(width);
        for (std::size_t j = width; j-- > 0;)
            next_retained[j] = chain[j] ? next_retained[j + 1] : static_cast<int>(j);
        const auto visit = [&](const EdgeRun& e, auto emit) {
            // The final target is always retained; other targets only
            // where the monotone implication was not chosen.
            for (int j = next_retained[e.first]; j < e.end - 1; j = next_retained[j + 1])
                emit(j);
            emit(e.end - 1);
        };
        for (const auto& e : plan.edges)
            visit(e, [&](int j) {
                if (e.bucket < 0)
                    incoming[j].add(in_vars[e.source]);
                else {
                    const auto& b = group.buckets[e.bucket];
                    incoming[j].add(group.literals[b.first], false, e.source != -1 || b.size() > 1);
                }
            });
        out_vars.assign(width + 1, 0);
        for (std::size_t j = width; j-- > 0;) {
            const auto& entry = incoming[j];
            out_vars[j + 1] =
                entry.count == 1 ? (entry.chain ? out_vars[j + 2] : entry.literal) : vm.new_var();
        }
        const auto imply = [&](int a, int b) {
            if (a != b)
                cnf.add_clause({-a, b});
        };
        for (std::size_t j = 0; j + 1 < width; ++j)
            if (chain[j])
                imply(out_vars[j + 2], out_vars[j + 1]);
        for (const auto& e : plan.edges)
            visit(e, [&](int target_index) {
                const int target = out_vars[target_index + 1];
                if (e.bucket < 0) {
                    imply(in_vars[e.source], target);
                    return;
                }
                const auto& b = group.buckets[e.bucket];
                for (std::size_t j = b.first; j < b.end; ++j) {
                    const int lit = group.literals[j];
                    if (e.source == -1)
                        imply(lit, target);
                    else {
                        const int input = in_vars[e.source];
                        if (input == target || lit == target || input == -lit)
                            continue;
                        if (input == lit)
                            imply(lit, target);
                        else
                            cnf.add_clause({-input, -lit, target});
                    }
                }
            });
        for (std::size_t b = 0; b < group.buckets.size(); ++b) {
            const auto& bucket = group.buckets[b];
            for (std::size_t j = bucket.first; j < bucket.end; ++j) {
                const int lit = group.literals[j];
                if (!bucket.weight)
                    cnf.add_enforcement({-lit});
                else if (plan.overflow[b]) {
                    const int input = in_vars[plan.overflow[b]];
                    if (input == lit)
                        cnf.add_enforcement({-lit});
                    else if (input != -lit)
                        cnf.add_enforcement({-input, -lit});
                }
            }
        }
        in_vars.swap(out_vars);
    }
    return true;
}

bool encode_quotient_rows(const GroupedLeqConstraint& constraint, const WeightMap& weights, int k,
                          VariableManager& vm, CnfFormula& cnf) {
    const auto n = constraint.groups.size();
    if (n < 2 || !k)
        return false;
    if (k > 64 && static_cast<std::size_t>(k) <= n / 2 &&
        std::all_of(constraint.terms.begin(), constraint.terms.end(),
                    [](const auto& t) { return t.weight == 1; }))
        return false;
    if (k <= 62)
        return encode_domain_rows<SmallDomain>(constraint, weights, k, vm, cnf);
    return encode_domain_rows<LargeDomain>(constraint, weights, k, vm, cnf);
}

} // namespace

EncodeResult GswcEncoder::encode(const GroupedLeqConstraint& input,
                                 const EncodeOptions& options) const {
    input.validate();
    const int top_id = options.effective_top_id(input);

    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    VariableManager vm(top_id);
    result.cnf.num_vars = top_id;
    add_amo_groups(input, result.cnf, vm);
    auto weights = make_weight_map(input);
    // Keep the existing fast path for independent signed literals.
    // Cancel common complementary weights using the same preprocessing
    // as MDD/RGGT, after emitting all original AMO facts.
    const bool complementary =
        std::any_of(input.terms.begin(), input.terms.end(),
                    [&](const auto& term) { return term.lit < 0 && weights.count(-term.lit); });
    detail::PreprocessedLeq prepared;
    bool redundant;
    if (complementary) {
        prepared = detail::preprocess_leq(input, result.cnf);
        redundant = prepared.redundant;
        if (!redundant)
            weights = make_weight_map(prepared.constraint);
    } else {
        redundant = detail::emit_if_capacity_redundant(input, weights, result.cnf);
    }
    if (redundant) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    const auto& constraint = complementary ? prepared.constraint : input;
    const std::size_t num_groups = constraint.groups.size();
    if (constraint.bound >= static_cast<Weight>(std::numeric_limits<int>::max())) {
        throw std::invalid_argument(
            "structuredpb: GSWC bound exceeds supported counter dimensions");
    }
    const int k = static_cast<int>(constraint.bound);
    if (num_groups == 0) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    if (encode_quotient_rows(constraint, weights, k, vm, result.cnf) ||
        encode_sparse_rows(constraint, weights, k, vm, result.cnf)) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    // Dense fallback still needs only thresholds that can participate
    // in overflow with the remaining suffix. A row is an integer
    // interval, so no threshold array or expensive reachability needed.
    struct Row {
        int base = 0, lo = 1, hi = 0;
        int var(int t) const { return base + (t - lo); }
    };
    std::vector<Row> rows(num_groups + 1);
    std::vector<int> maxima(num_groups, 0);
    for (std::size_t i = 0; i < num_groups; ++i)
        for (int lit : constraint.groups[i]) {
            const auto w = weights.at(lit);
            if (w <= static_cast<Weight>(k))
                maxima[i] = std::max(maxima[i], static_cast<int>(w));
        }
    int suffix = 0;
    for (std::size_t i = num_groups; i-- > 1;) {
        suffix += std::min(k - suffix, maxima[i]);
        rows[i].lo = k - suffix + 1;
    }
    int prefix = 0;
    for (std::size_t i = 1; i < num_groups; ++i) {
        prefix += std::min(k - prefix, maxima[i - 1]);
        auto& row = rows[i];
        row.hi = prefix;
        if (row.lo <= row.hi) {
            row.base = vm.new_var();
            for (int t = row.lo; t < row.hi; ++t)
                vm.new_var();
        }
    }
    for (std::size_t i = 0; i < num_groups; ++i) {
        const auto& in = rows[i];
        const auto& out = rows[i + 1];
        for (int t = std::max(in.lo, out.lo); t <= std::min(in.hi, out.hi); ++t)
            result.cnf.add_clause({-in.var(t), out.var(t)});
        for (int lit : constraint.groups[i]) {
            const auto weight = weights.at(lit);
            if (weight > static_cast<Weight>(k)) {
                result.cnf.add_enforcement({-lit});
                continue;
            }
            const int w = static_cast<int>(weight);
            for (int t = out.lo; t <= std::min(out.hi, w); ++t)
                result.cnf.add_clause({-lit, out.var(t)});
            for (int t = std::max(in.lo, out.lo - w); t <= std::min(in.hi, out.hi - w); ++t)
                result.cnf.add_clause({-in.var(t), -lit, out.var(t + w)});
            const int overflow = k - w + 1;
            if (overflow >= in.lo && overflow <= in.hi)
                result.cnf.add_enforcement({-in.var(overflow), -lit});
        }
    }

    result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

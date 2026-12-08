#include "structuredpb/glpw.hpp"

#include "amo.hpp"

#include <algorithm>
#include <cstdint>
#include <memory>
#include <map>
#include <limits>
#include <stdexcept>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

// A handle is either an original signed literal or a positive virtual node
// above base_. Virtual nodes acquire real DIMACS IDs only when demanded.
// This preserves shared subcircuits without emitting unused totalizer outputs.
class SharedWatchdogs {
  public:
    using Handle = std::int64_t;
    // A totalizer output is a consecutive virtual range. Carry lists are
    // strided subranges, possibly selected after a constant true prefix.
    struct List {
        Handle first = 0, step = 1;
        std::size_t count = 0;
        bool padded = false;

        List() = default;
        List(Handle start, Handle stride, std::size_t size)
            : first(start), step(stride), count(size) {}

        std::size_t size() const { return count + padded; }
        bool empty() const { return size() == 0; }
        Handle operator[](std::size_t i) const {
            if (padded) {
                if (!i)
                    return 0;
                --i;
            }
            return first + step * static_cast<Handle>(i);
        }
        bool operator<(const List& other) const {
            // Merges receive only unpadded bucket and carry lists.
            if (!count || !other.count)
                return count < other.count;
            if (first != other.first)
                return first < other.first;
            if (count == 1 || other.count == 1 || step == other.step)
                return count < other.count;
            return step < other.step;
        }
        List carries() const {
            const auto n = size() / 2;
            if (!n)
                return {};
            return List((*this)[1], n > 1 ? 2 * step : 1, n);
        }
    };

    SharedWatchdogs(VariableManager& variables, CnfFormula& cnf)
        : variables_(variables), cnf_(cnf), base_(variables.max_var()), last_(base_) {}

    Handle group_bit(std::vector<Handle> sources) {
        if (sources.empty())
            return 0;
        if (sources.size() == 1)
            return sources.front();
        std::sort(sources.begin(), sources.end());
        const auto it = group_bits_.find(sources);
        if (it != group_bits_.end())
            return it->second;
        const Handle output = allocate(1);
        // Map keys are stable for the lifetime of the watchdog graph.
        const auto inserted = group_bits_.emplace(std::move(sources), output);
        ranges_.push_back({output, {}, {}, &inserted.first->first});
        return output;
    }

    List merge(const List& lhs, const List& rhs) {
        if (lhs.empty())
            return rhs;
        if (rhs.empty())
            return lhs;
        auto key = lhs < rhs ? std::make_pair(lhs, rhs) : std::make_pair(rhs, lhs);
        const auto found = mergers_.find(key);
        if (found != mergers_.end())
            return found->second;
        const auto count = lhs.size() + rhs.size();
        const Handle first = allocate(count);
        List output(first, 1, count);
        ranges_.push_back({first, lhs, rhs, {}});
        mergers_.emplace(std::move(key), output);
        return output;
    }

    // Cache only upper subtrees, leaving small subtrees uncached. A
    // bucket's output is consecutive, so two words suffice for a memo.
    struct BucketMemo {
        Handle first = 0;
        std::size_t count = std::numeric_limits<std::size_t>::max();
    };
    using BucketCache = std::vector<BucketMemo>;

    static std::size_t bucket_cache_size(std::size_t groups) {
        if (groups < 32)
            return 0;
        std::size_t slots = 1;
        while (groups > 16) {
            groups = groups / 2 + groups % 2;
            slots = 2 * slots + 1;
        }
        return slots;
    }

    List bucket(const std::vector<Handle>& leaves, std::size_t begin, std::size_t end,
                std::size_t excluded, BucketCache& cache, std::size_t slot = 0) {
        if (end - begin == 1) {
            return begin == excluded || leaves[begin] == 0 ? List{} : List(leaves[begin], 1, 1);
        }
        const bool cacheable = slot < cache.size() && (excluded < begin || excluded >= end);
        if (cacheable && cache[slot].count != std::numeric_limits<std::size_t>::max())
            return List(cache[slot].first, 1, cache[slot].count);
        const auto middle = begin + (end - begin) / 2;
        const auto left_slot = slot < cache.size() ? 2 * slot + 1 : cache.size();
        auto left = bucket(leaves, begin, middle, excluded, cache, left_slot);
        auto right = bucket(leaves, middle, end, excluded, cache,
                            left_slot < cache.size() ? left_slot + 1 : cache.size());
        const auto output = merge(left, right);
        if (cacheable)
            cache[slot] = {output.first, output.count};
        return output;
    }

    int materialize(Handle handle) {
        if (handle <= base_)
            return static_cast<int>(handle);
        const auto found = literals_.find(handle);
        if (found != literals_.end())
            return found->second;
        const auto range =
            std::upper_bound(ranges_.begin(), ranges_.end(), handle,
                             [](Handle value, const Range& r) { return value < r.first; });
        if (range == ranges_.begin())
            throw std::logic_error("structuredpb: invalid watchdog handle");
        const auto& record = *std::prev(range);
        const int out = variables_.new_var();
        literals_.emplace(handle, out);
        if (record.sources) {
            for (Handle input : *record.sources)
                cnf_.add_clause({-materialize(input), out});
            return out;
        }
        const auto k = static_cast<std::size_t>(handle - record.first);
        const auto& left = record.left;
        const auto& right = record.right;
        if (k < left.size())
            cnf_.add_clause({-materialize(left[k]), out});
        if (k < right.size())
            cnf_.add_clause({-materialize(right[k]), out});
        // Only pairs whose counts imply this exact output are needed.
        const std::size_t first = k > right.size() ? k - right.size() : 0;
        for (std::size_t i = first; i < left.size() && i < k; ++i) {
            const std::size_t j = k - i - 1;
            if (j < right.size())
                cnf_.add_clause({-materialize(left[i]), -materialize(right[j]), out});
        }
        return out;
    }

  private:
    struct Range {
        Handle first;
        List left, right;
        const std::vector<Handle>* sources = nullptr;
    };

    Handle allocate(std::size_t count) {
        if (count > static_cast<std::uint64_t>(std::numeric_limits<Handle>::max() - last_))
            throw std::overflow_error("structuredpb: watchdog handle range exhausted");
        const Handle first = last_ + 1;
        last_ += static_cast<Handle>(count);
        return first;
    }

    VariableManager& variables_;
    CnfFormula& cnf_;
    const int base_;
    Handle last_;
    std::vector<Range> ranges_;
    std::unordered_map<Handle, int> literals_;
    std::map<std::vector<Handle>, Handle> group_bits_;
    std::map<std::pair<List, List>, List> mergers_;
};

} // namespace

EncodeResult GlpwEncoder::encode(const GroupedLeqConstraint& constraint,
                                 const EncodeOptions& options) const {
    constraint.validate();
    const int top_id = options.effective_top_id(constraint);
    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    result.cnf.num_vars = top_id;
    VariableManager variables(top_id);
    add_amo_groups(constraint, result.cnf, variables);

    std::unordered_map<int, Weight> weights;
    for (const auto& term : constraint.terms)
        weights.emplace(term.lit, term.weight);
    std::vector<std::vector<WeightedLiteral>> groups(constraint.groups.size());
    std::vector<Weight> maxima(groups.size(), 0);
    Weight qmax = 0;
    for (std::size_t i = 0; i < groups.size(); ++i) {
        for (int lit : constraint.groups[i]) {
            const Weight weight = weights.at(lit);
            if (weight > constraint.bound) {
                result.cnf.add_enforcement({-lit});
            } else {
                groups[i].push_back({lit, weight});
                maxima[i] = std::max(maxima[i], weight);
                qmax = std::max(qmax, weight);
            }
        }
    }

    // Two limbs are enough for every leave-one-out capacity: once the
    // total exceeds 2^65-1, removing any uint64_t group still exceeds UINT64_MAX.
    Weight total = 0;
    bool carry = false, exceeds_two_limbs = false;
    for (Weight maximum : maxima) {
        const Weight next = total + maximum;
        if (next < total) {
            if (carry) {
                exceeds_two_limbs = true;
                break;
            }
            carry = true;
        }
        total = next;
    }

    if (qmax != 0 && (exceeds_two_limbs || carry || total > constraint.bound)) {
        std::size_t p = 0;
        for (Weight q = qmax; q > 1; q >>= 1U)
            ++p;
        const Weight scale = Weight{1} << p;
        SharedWatchdogs shared(variables, result.cnf);
        std::vector<std::vector<SharedWatchdogs::Handle>> bits(
            p + 1, std::vector<SharedWatchdogs::Handle>(groups.size(), 0));
        std::vector<SharedWatchdogs::BucketCache> bucket_cache(p + 1);
        bool bits_ready = false;
        auto prepare_bits = [&]() {
            if (bits_ready)
                return;
            for (std::size_t r = 0; r <= p; ++r) {
                for (std::size_t i = 0; i < groups.size(); ++i) {
                    std::vector<SharedWatchdogs::Handle> sources;
                    for (const auto& term : groups[i])
                        if ((term.weight >> r) & Weight{1})
                            sources.push_back(term.lit);
                    bits[r][i] = shared.group_bit(std::move(sources));
                }
            }
            const auto cache_size = SharedWatchdogs::bucket_cache_size(groups.size());
            for (auto& cache : bucket_cache)
                cache.resize(cache_size);
            bits_ready = true;
        };

        for (std::size_t excluded = 0; excluded < groups.size(); ++excluded) {
            // One phi totalizer per bit and excluded group, shared by all
            // local watchdogs for literals in the same group.
            std::vector<SharedWatchdogs::List> buckets(p + 1);
            bool buckets_ready = false;
            const Weight excluded_max = maxima[excluded];
            const bool others_overflow = exceeds_two_limbs || (carry && total >= excluded_max);
            const Weight capacity = total - excluded_max;
            for (const auto& term : groups[excluded]) {
                const Weight remaining = constraint.bound - term.weight;
                // If all other groups fit, this local implication is tautological.
                const bool can_overflow = others_overflow || capacity > remaining;
                if (!can_overflow)
                    continue;
                if (!buckets_ready) {
                    prepare_bits();
                    for (std::size_t r = 0; r <= p; ++r)
                        buckets[r] =
                            shared.bucket(bits[r], 0, groups.size(), excluded, bucket_cache[r]);
                    buckets_ready = true;
                }

                // ceil((remaining + 1) / scale), without overflowing at
                // UINT64_MAX. Padding is scale - 1 - (remaining % scale).
                const Weight quotient = remaining / scale;
                const Weight padding = scale - 1 - (remaining % scale);
                SharedWatchdogs::List sum;
                for (std::size_t r = 0; r <= p; ++r) {
                    sum = shared.merge(buckets[r], sum.carries());
                    // A leading zero denotes a constant true threshold. Moving
                    // padding here shares phi and psi regardless of this bit.
                    if ((padding >> r) & Weight{1})
                        sum.padded = true;
                }
                // m = quotient + 1; compare before converting or incrementing.
                if (quotient < sum.size()) {
                    const auto overflow = sum[static_cast<std::size_t>(quotient)];
                    if (overflow == 0)
                        result.cnf.add_enforcement({-term.lit});
                    else
                        result.cnf.add_enforcement({-term.lit, -shared.materialize(overflow)});
                }
            }
        }
    }
    result.cnf.num_vars = std::max(result.cnf.num_vars, variables.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

#include "amo.hpp"
#include "preprocess_leq.hpp"
#include "structuredpb/mdd.hpp"
#include "structuredpb/ggpw.hpp"

#include <algorithm>
#include <array>
#include <map>
#include <tuple>
#include <cstdint>
#include <limits>
#include <unordered_map>
#include <utility>
#include <vector>

namespace structuredpb {
namespace {

std::unordered_map<int, Weight> make_weight_map(const GroupedLeqConstraint& constraint) {
    std::unordered_map<int, Weight> out;
    out.reserve(constraint.terms.size());
    for (const auto& term : constraint.terms) {
        out.emplace(term.lit, term.weight);
    }
    return out;
}

std::size_t bit_length(Weight value) {
    std::size_t bits = 0;
    do {
        ++bits;
        value >>= 1U;
    } while (value != 0);
    return bits;
}

int bit_at(Weight value, std::size_t r) {
    return static_cast<int>((value >> r) & static_cast<Weight>(1));
}

Weight pow2(std::size_t r) { return static_cast<Weight>(1) << r; }

// Intern equal totalizer subtrees across bit buckets. A list is a
// strided view of a node's threshold outputs (or one input literal).
// Merge independent bit inputs in a pairwise tree; merge unary carries
// directly. Materialize only diagonals demanded by the final comparator.
class Watchdog {
  public:
    struct List {
        int node = 0;
        int first = 0;
        std::size_t step = 1, count = 0;
        bool operator<(const List& b) const {
            return std::tie(node, first, step, count) < std::tie(b.node, b.first, b.step, b.count);
        }
        bool operator==(const List& b) const {
            return node == b.node && first == b.first && step == b.step && count == b.count;
        }
        List at(std::size_t i) const {
            return node ? List{node, first + static_cast<int>(i * step), 1, 1} : *this;
        }
        List carries(std::size_t limit, bool padding) const {
            const auto n = std::min(count + padding, limit) / 2;
            if (!n)
                return {};
            // Adding one constant to a unary count changes the parity
            // of the selected thresholds, not the underlying circuit.
            if (!node)
                return *this;
            return {node, first + static_cast<int>(padding ? 0 : step), n > 1 ? step * 2 : 1, n};
        }
    };
    Watchdog(VariableManager& vm, CnfFormula& cnf) : vm_(vm), cnf_(cnf) {}
    static List literal(int lit) { return {0, lit, 1, 1}; }

    List group_bit(std::vector<int> sources) {
        if (sources.empty())
            return {};
        if (sources.size() == 1)
            return literal(sources.front());
        Node n;
        n.sources = std::move(sources);
        nodes_.push_back(std::move(n));
        return {static_cast<int>(nodes_.size()), 0, 1, 1};
    }

    List merge(List a, List b) {
        if (!a.count)
            return b;
        if (!b.count)
            return a;
        if (b < a)
            std::swap(a, b);
        const auto key = std::make_pair(a, b);
        const auto found = merges_.find(key);
        if (found != merges_.end())
            return found->second;
        if (a.count + b.count > static_cast<std::size_t>(std::numeric_limits<int>::max()))
            throw std::length_error("structuredpb: watchdog list too large");
        Node n;
        n.left = a;
        n.right = b;
        nodes_.push_back(std::move(n));
        const List out{static_cast<int>(nodes_.size()), 0, 1, a.count + b.count};
        merges_.emplace(key, out);
        return out;
    }

    // L identical buckets with count x and incoming carry y have
    // last-bit count floor(((2^L-1)*x+y+padding)/2^(L-1)).
    // Keep this as one weighted merge, never form a wide product.
    List repeated(List a, List b, Weight scale, Weight padding) {
        Node n;
        n.left = a;
        n.right = b;
        n.scale = scale;
        n.padding = padding;
        constexpr Weight maximum = std::numeric_limits<int>::max();
        if (needed(n, maximum + 1, a.count) <= b.count)
            throw std::length_error("structuredpb: watchdog list too large");
        Weight lo = 0, hi = std::min(maximum + 1, 2 * static_cast<Weight>(a.count) + b.count + 1);
        while (hi - lo > 1) {
            const auto h = lo + (hi - lo) / 2;
            if (needed(n, h, a.count) <= b.count)
                lo = h;
            else
                hi = h;
        }
        if (!lo)
            return {};
        nodes_.push_back(std::move(n));
        return {static_cast<int>(nodes_.size()), 0, 1, static_cast<std::size_t>(lo)};
    }

    List totalizer(std::vector<List> leaves) {
        while (leaves.size() > 1) {
            std::size_t out = 0;
            for (std::size_t i = 0; i < leaves.size(); i += 2)
                leaves[out++] = i + 1 < leaves.size() ? merge(leaves[i], leaves[i + 1]) : leaves[i];
            leaves.resize(out);
        }
        return leaves.empty() ? List{} : leaves.front();
    }

    void forbid(List l) {
        if (!l.node) {
            cnf_.add_enforcement({-l.first});
            return;
        }
        request(l, 0, 1);
        // Every node refers only to earlier nodes. Union demanded ranges
        // once, then propagate their exact child diagonals backwards.
        for (std::size_t id = nodes_.size(); id > 0; --id) {
            auto& n = nodes_[id - 1];
            auto& ranges = n.demand;
            if (ranges.empty())
                continue;
            std::sort(ranges.begin(), ranges.end());
            std::size_t size = 0;
            for (auto r : ranges) {
                if (size && r.first <= ranges[size - 1].second)
                    ranges[size - 1].second = std::max(ranges[size - 1].second, r.second);
                else
                    ranges[size++] = r;
            }
            ranges.resize(size);
            if (!n.sources.empty())
                continue;
            const auto a = n.left, b = n.right;
            if (n.scale) {
                for (auto [lo, hi] : ranges)
                    for (auto k = lo; k < hi; ++k)
                        diagonal(n, k + 1, [&](std::size_t x, std::size_t y) {
                            if (x)
                                request(a, x - 1, x);
                            if (y)
                                request(b, y - 1, y);
                        });
                continue;
            }
            for (auto [lo, hi] : ranges) {
                request(a, lo > b.count ? lo - b.count : 0, std::min(hi, a.count));
                request(b, lo > a.count ? lo - a.count : 0, std::min(hi, b.count));
            }
        }
        // IDs and clauses are emitted in topological order. No hash
        // lookup or recursive call is needed for an individual clause.
        for (std::size_t id = 1; id <= nodes_.size(); ++id) {
            auto& n = nodes_[id - 1];
            if (n.demand.empty())
                continue;
            n.offset = n.demand.front().first;
            n.vars.resize(n.demand.back().second - n.offset);
            for (auto [lo, hi] : n.demand)
                for (auto k = lo; k < hi; ++k) {
                    const bool root = id == static_cast<std::size_t>(l.node) &&
                                      k == static_cast<std::size_t>(l.first);
                    // A weighted diagonal with just one unary predecessor
                    // is an alias, not a new predicate.
                    int alias = 0;
                    if (n.scale && !root) {
                        unsigned count = 0;
                        diagonal(n, k + 1, [&](std::size_t x, std::size_t y) {
                            if (count < 2)
                                ++count;
                            if (x && !y)
                                alias = value(n.left, x - 1);
                            else if (y && !x)
                                alias = value(n.right, y - 1);
                            else
                                alias = 0;
                        });
                        if (count != 1)
                            alias = 0;
                    }
                    const int out = root ? 0 : alias ? alias : vm_.new_var();
                    n.vars[k - n.offset] = out;
                    if (!alias)
                        emit({static_cast<int>(id), static_cast<int>(k), 1, 1}, out);
                }
            std::vector<std::pair<std::size_t, std::size_t>>().swap(n.demand);
        }
    }

  private:
    struct Node {
        List left, right;
        std::vector<int> sources;
        std::vector<int> vars;
        std::vector<std::pair<std::size_t, std::size_t>> demand;
        std::size_t offset = 0;
        Weight scale = 0, padding = 0;
    };
    static std::size_t needed(const Node& n, Weight h, std::size_t x) {
        const Weight limit = n.right.count;
        const Weight ceiling = n.padding + limit;
        const Weight twice = static_cast<Weight>(x) * 2;
        if (h >= twice) {
            const Weight delta = h - twice;
            if (x > ceiling || delta > (ceiling - x) / n.scale)
                return limit + 1;
            const Weight total = delta * n.scale + x;
            return total <= n.padding ? 0 : static_cast<std::size_t>(total - n.padding);
        }
        if (x <= n.padding)
            return 0;
        const Weight room = x - n.padding, delta = twice - h;
        if (delta > room / n.scale)
            return 0;
        const Weight y = room - delta * n.scale;
        return static_cast<std::size_t>(std::min(y, limit + 1));
    }
    template <class Visit> static void diagonal(const Node& n, std::size_t h, Visit visit) {
        // Find the first feasible left count. Each successive left
        // count reduces the required right count strictly until zero.
        std::size_t lo = 0, hi = n.left.count;
        while (lo < hi) {
            const auto x = lo + (hi - lo) / 2;
            if (needed(n, h, x) <= n.right.count)
                hi = x;
            else
                lo = x + 1;
        }
        for (auto x = lo; x <= n.left.count; ++x) {
            const auto y = needed(n, h, x);
            if (y > n.right.count)
                break;
            visit(x, y);
            if (!y)
                break;
        }
    }
    void request(List l, std::size_t lo, std::size_t hi) {
        if (!l.node)
            return;
        if (lo >= hi)
            return;
        auto& demand = nodes_[l.node - 1].demand;
        const auto first = static_cast<std::size_t>(l.first);
        const auto append = [&](std::size_t a, std::size_t b) {
            if (!demand.empty() && a <= demand.back().second && b >= demand.back().first) {
                demand.back().first = std::min(demand.back().first, a);
                demand.back().second = std::max(demand.back().second, b);
            } else
                demand.emplace_back(a, b);
        };
        if (l.step == 1)
            append(first + lo, first + hi);
        else
            for (auto i = lo; i < hi; ++i) {
                const auto k = first + i * l.step;
                append(k, k + 1);
            }
    }
    int value(List l, std::size_t i) const {
        if (!l.node)
            return l.first;
        const auto& n = nodes_[l.node - 1];
        const auto k = static_cast<std::size_t>(l.first) + i * l.step;
        return n.vars[k - n.offset];
    }
    void imply(int a, int out) {
        if (a == out)
            return;
        if (out)
            cnf_.add_clause({-a, out});
        else
            cnf_.add_enforcement({-a});
    }
    void imply(int a, int b, int out) {
        if (a == -b)
            return;
        if (a == b) {
            imply(a, out);
            return;
        }
        if (a == out || b == out)
            return;
        if (out)
            cnf_.add_clause({-a, -b, out});
        else
            cnf_.add_enforcement({-a, -b});
    }
    void emit(List l, int out) {
        const auto& n = nodes_[l.node - 1];
        if (!n.sources.empty()) {
            for (int lit : n.sources)
                imply(lit, out);
            return;
        }
        const auto k = static_cast<std::size_t>(l.first);
        const auto a = n.left, b = n.right;
        if (n.scale) {
            diagonal(n, k + 1, [&](std::size_t x, std::size_t y) {
                if (!x && !y) {
                    if (out)
                        cnf_.add_clause({out});
                    else
                        cnf_.add_enforcement({});
                } else if (!x)
                    imply(value(b, y - 1), out);
                else if (!y)
                    imply(value(a, x - 1), out);
                else
                    imply(value(a, x - 1), value(b, y - 1), out);
            });
            return;
        }
        if (k < a.count)
            imply(value(a, k), out);
        if (k < b.count)
            imply(value(b, k), out);
        const auto first = k > b.count ? k - b.count : 0;
        for (auto i = first; i < a.count && i < k; ++i)
            imply(value(a, i), value(b, k - i - 1), out);
    }
    VariableManager& vm_;
    CnfFormula& cnf_;
    std::vector<Node> nodes_;
    std::map<std::pair<List, List>, List> merges_;
};

} // namespace

EncodeResult GgpwEncoder::encode(const GroupedLeqConstraint& constraint,
                                 const EncodeOptions& options) const {
    constraint.validate();
    if (constraint.bound > std::numeric_limits<Weight>::max() - (Weight{1} << 63))
        return MddEncoder().encode(constraint, options);
    const int top_id = options.effective_top_id(constraint);

    EncodeResult result(options.clause_memory, options.conditions, options.track_enforcement);
    VariableManager vm(top_id);
    result.cnf.num_vars = top_id;
    add_amo_groups(constraint, result.cnf, vm);
    const auto weights = make_weight_map(constraint);
    if (detail::emit_if_capacity_redundant(constraint, weights, result.cnf)) {
        result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
        result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
        result.stats.clauses = result.cnf.clauses.size();
        return result;
    }

    Weight qmax = 0;
    for (const auto& term : constraint.terms) {
        qmax = std::max(qmax, term.weight);
    }
    const std::size_t bits = bit_length(qmax);
    const std::size_t p = bits - 1;
    const Weight bucket_scale = pow2(p);
    const Weight k1 = constraint.bound + 1;
    const Weight rem = k1 % bucket_scale;
    const Weight t = rem == 0 ? 0 : (bucket_scale - rem);
    const Weight target = k1 + t;
    const Weight m = target / bucket_scale;

    Watchdog graph(vm, result.cnf);
    using List = Watchdog::List;
    std::vector<std::vector<List>> bucket_vars(p + 1);
    for (std::size_t gi = 0; gi < constraint.groups.size(); ++gi) {
        const auto& group = constraint.groups[gi];
        // A bit is equivalent to r precisely when every group member
        // has the same value in both columns. Track those columns with
        // one machine word, so repeated disjunctions require no rescans,
        // fingerprints, or copies of their source lists.
        Weight known = 0;
        std::array<List, std::numeric_limits<Weight>::digits> signals{};
        for (std::size_t r = 0; r <= p; ++r) {
            if (!(known & pow2(r))) {
                Weight equal = std::numeric_limits<Weight>::max();
                std::vector<int> sources;
                for (int lit : group) {
                    const Weight weight = weights.at(lit);
                    if (bit_at(weight, r)) {
                        sources.push_back(lit);
                        equal &= weight;
                    } else {
                        equal &= ~weight;
                    }
                }
                const auto y = graph.group_bit(std::move(sources));
                known |= equal;
                for (std::size_t j = r; j <= p; ++j)
                    if (bit_at(equal, j))
                        signals[j] = y;
            }
            if (signals[r].count)
                bucket_vars[r].push_back(signals[r]);
        }
    }
    // A threshold of m needs carry thresholds up to 2*m in the preceding
    // bit. Propagate that bound backwards, saturating before doubling.
    std::vector<Weight> demand(p + 1, m);
    for (std::size_t r = p; r > 0; --r) {
        const Weight maximum = std::numeric_limits<Weight>::max();
        demand[r - 1] = demand[r] > maximum / 2 ? maximum : 2 * demand[r];
    }
    std::vector<List> buckets;
    buckets.reserve(p + 1);
    for (auto& vars : bucket_vars)
        buckets.push_back(graph.totalizer(std::move(vars)));
    List sum;
    for (std::size_t r = 0; r <= p;) {
        const bool padded = r && bit_at(t, r - 1);
        const auto carries =
            r ? sum.carries(
                    static_cast<std::size_t>(std::min<Weight>(demand[r - 1], sum.count + padded)),
                    padded)
              : List{};
        const auto bucket = buckets[r];
        auto end = r + 1;
        while (end <= p && bucket == buckets[end])
            ++end;
        const auto length = end - r;
        if (length == 1 || !bucket.count) {
            sum = graph.merge(bucket, carries);
            ++r;
            continue;
        }
        // Produce the last bit's count before its padding/carry step.
        // The next loop selects the appropriate parity of thresholds.
        const Weight last_scale = Weight{1} << (length - 1);
        const Weight last_padding = (t >> r) & (last_scale - 1);
        sum = graph.repeated(bucket, carries, last_scale, last_padding);
        r = end;
    }
    if (m > 0 && m <= sum.count)
        graph.forbid(sum.at(static_cast<std::size_t>(m - 1)));

    result.cnf.num_vars = std::max(result.cnf.num_vars, vm.max_var());
    result.stats.auxiliary_variables = static_cast<std::size_t>(result.cnf.num_vars - top_id);
    result.stats.clauses = result.cnf.clauses.size();
    return result;
}

} // namespace structuredpb

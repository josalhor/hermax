#ifndef DAG_HH_
#define DAG_HH_

#include <algorithm>
#include <functional>
#include <memory>
#include <sstream>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include "clset.hh"
#include "itot.hh"

namespace rc2 {

// Kept only for source compatibility with rc2_solver.cc.
// This replacement ignores overlap policy entirely.
enum DagOverlapPolicy { DAG_OVERLAP_NONE = 0, DAG_OVERLAP_EXPLOIT = 1 };

// Hash canonical signed literals directly. unordered_map still compares the
// entire vector, so a hash collision cannot cause incorrect counter reuse.
struct LiteralVectorHash {
    size_t operator()(const std::vector<int>& lits) const noexcept {
        size_t seed = lits.size();
        for (int lit : lits) {
            seed ^= std::hash<int>{}(lit) + size_t(0x9e3779b9U)
                    + (seed << 6) + (seed >> 2);
        }
        return seed;
    }
};

class ItotDag {
  public:
    using Key = std::vector<int>;
    // References to unordered_map keys survive rehash; keys are never erased
    // before clear(). Borrow this identity only for the lifetime of the DAG.
    using KeyId = const Key*;

    struct BuildResult {
        TotTree* root{nullptr};
        std::vector<int> rels_used;
        bool amk_cache_hit{false};
        KeyId key{nullptr};
    };

    BuildResult build_counter(const std::vector<int>& rels, unsigned rhs, int overlap_policy,
                              int& top, const std::vector<std::vector<int>>& hard_clauses,
                              ClauseSet& delta) {
        (void)overlap_policy;
        (void)hard_clauses;

        std::vector<int> inputs = canonicalize_rels(rels);
        if (inputs.empty()) {
            throw std::runtime_error("ItotDag::build_counter: empty input set");
        }

        for (int lit : inputs)
            if (lit == INT_MIN || lit > top || lit < -top)
                throw std::invalid_argument("Totalizer input outside allocated ID floor");
        auto it = exact_cache_.find(inputs);
        if (it != exact_cache_.end()) {
            TotTree* root = it->second;
            if (root == nullptr) {
                throw std::runtime_error("ItotDag::build_counter: cached null root");
            }

            itot_increase(root, delta, rhs, top);

            validate_counter(root, inputs.size(), rhs, "cached");
            return {root, std::move(inputs), true, &it->first};
        }

        // A failed new counter must not publish IDs, clauses, or ownership.
        const size_t old_owned = owned_.size(), old_delta = delta.size();
        int staged_top = top;
        try {
            TotTree* root = build_tree(rels, rhs, staged_top, delta);
            validate_counter(root, inputs.size(), rhs, "new");
            auto inserted = exact_cache_.emplace(inputs, root);
            top = staged_top;
            return {root, std::move(inputs), false, &inserted.first->first};
        } catch (...) {
            owned_.resize(old_owned);
            delta.truncate(old_delta);
            throw;
        }
    }

    std::unordered_set<int> expand_rel(int lit) const { return {lit}; }

    void add_mutex_pair(int a, int b) {
        (void)a;
        (void)b;
    }

    void add_mutex_clique(const std::vector<int>& clique) { (void)clique; }

    // Snapshot support. Nodes are identified by their position in owned_;
    // children always precede their parent. A cached counter's KeyId is
    // identified by the position of its root.
    static constexpr std::uint32_t no_node = UINT32_MAX;

    template <class Archive> void save(Archive& ar) const {
        const auto ids = node_ids();
        ar(static_cast<std::uint64_t>(owned_.size()));
        for (const auto& node : owned_)
            ar(node->vars, node->nof_input, node->left ? ids.at(node->left) : no_node,
               node->right ? ids.at(node->right) : no_node);
        std::unordered_map<Key, std::uint32_t, LiteralVectorHash> roots;
        for (const auto& [key, root] : exact_cache_)
            roots.emplace(key, ids.at(root));
        ar(roots);
    }

    template <class Archive> void load(Archive& ar) {
        clear();
        const auto child = [&](std::uint32_t id) -> TotTree* {
            if (id == no_node)
                return nullptr;
            ar.require(id < owned_.size());
            return owned_[id].get();
        };
        for (std::size_t n = ar.count(20); n > 0; --n) {
            auto node = std::make_unique<TotTree>();
            std::uint32_t left, right;
            ar(node->vars, node->nof_input, left, right);
            node->left = child(left);
            node->right = child(right);
            ar.require((node->left == nullptr) == (node->right == nullptr));
            ar.require(node->nof_input ==
                       (node->left ? node->left->nof_input + node->right->nof_input : 1U));
            ar.require(!node->vars.empty() && node->vars.size() <= node->nof_input);
            owned_.push_back(std::move(node));
        }
        std::unordered_map<Key, std::uint32_t, LiteralVectorHash> roots;
        ar(roots);
        for (auto& [key, id] : roots) {
            ar.require(id < owned_.size() && owned_[id]->nof_input == key.size());
            exact_cache_.emplace(key, owned_[id].get());
        }
    }

    std::unordered_map<const TotTree*, std::uint32_t> node_ids() const {
        if (owned_.size() >= no_node)
            throw std::length_error("Too many totalizer nodes");
        std::unordered_map<const TotTree*, std::uint32_t> ids;
        ids.reserve(owned_.size());
        for (std::size_t i = 0; i < owned_.size(); ++i)
            ids.emplace(owned_[i].get(), static_cast<std::uint32_t>(i));
        return ids;
    }

    std::unordered_map<KeyId, std::uint32_t> key_ids() const {
        const auto ids = node_ids();
        std::unordered_map<KeyId, std::uint32_t> out;
        for (const auto& [key, root] : exact_cache_)
            out.emplace(&key, ids.at(root));
        return out;
    }

    TotTree* node_at(std::uint32_t id) const { return owned_.at(id).get(); }

    void clear() {
        exact_cache_.clear();
        owned_.clear();
    }

  private:
    static std::vector<int> canonicalize_rels(const std::vector<int>& rels) {
        std::vector<int> out = rels;
        std::sort(out.begin(), out.end());

        auto dup = std::adjacent_find(out.begin(), out.end());
        if (dup != out.end()) {
            std::ostringstream oss;
            oss << "ItotDag::build_counter: duplicate input literal " << *dup;
            throw std::runtime_error(oss.str());
        }

        for (int l : out) {
            if (l == 0) {
                throw std::runtime_error("ItotDag::build_counter: literal 0 in input set");
            }
        }

        return out;
    }

    TotTree* make_node() {
        owned_.push_back(std::make_unique<TotTree>());
        return owned_.back().get();
    }

    TotTree* make_leaf(int lit) {
        TotTree* t = make_node();
        t->vars = {lit};
        t->nof_input = 1;
        t->left = nullptr;
        t->right = nullptr;
        return t;
    }

    TotTree* make_internal(TotTree* left, TotTree* right, unsigned rhs, int& top,
                           ClauseSet& delta) {
        if (left == nullptr || right == nullptr) {
            throw std::runtime_error("ItotDag::make_internal: null child");
        }

        TotTree* t = make_node();
        t->left = left;
        t->right = right;
        t->nof_input = left->nof_input + right->nof_input;

        const unsigned out_count =
            static_cast<unsigned>(std::min<uint64_t>(uint64_t(rhs) + 1, t->nof_input));
        if (out_count == 0) {
            throw std::runtime_error("ItotDag::make_internal: zero output count");
        }

        t->vars.resize(out_count);
        for (unsigned i = 0; i < out_count; ++i) {
            t->vars[i] = ++top;
        }

        itot_new_ua(top, delta, t->vars, out_count, left->vars, right->vars);

        return t;
    }

    TotTree* build_tree(const std::vector<int>& inputs, unsigned rhs, int& top, ClauseSet& delta) {
        // Count the same FIFO merge shape used by the library encoder.
        if (inputs.size() > INT_MAX)
            throw std::overflow_error("Too many totalizer inputs");
        ItotDeltaCount count;
        std::deque<uint64_t> sizes(inputs.size(), 1);
        hermax::itot_common::fifo_reduce(sizes, [&](uint64_t a, uint64_t b) {
            count.add(a, b, 0, std::min<uint64_t>(uint64_t(rhs) + 1, a + b));
            return a + b;
        });
        count.reserve(delta, top);
        if (2 * inputs.size() - 1 > owned_.max_size() - owned_.size())
            throw std::length_error("Too many totalizer nodes");
        // Preserve amortized growth of the owner arena.
        size_t needed = owned_.size() + 2 * inputs.size() - 1;
        if (needed > owned_.capacity())
            owned_.reserve(std::max(needed, std::min(owned_.max_size(), owned_.capacity() * 2)));

        std::deque<TotTree*> q;
        for (int lit : inputs)
            q.push_back(make_leaf(lit));
        return hermax::itot_common::fifo_reduce(
            q, [&](TotTree* a, TotTree* b) { return make_internal(a, b, rhs, top, delta); });
    }

    static void validate_counter(TotTree* root, size_t input_count, unsigned rhs,
                                 const char* origin) {
        if (root == nullptr) {
            std::ostringstream oss;
            oss << "ItotDag::validate_counter: null root from " << origin;
            throw std::runtime_error(oss.str());
        }

        if (root->nof_input != input_count) {
            std::ostringstream oss;
            oss << "ItotDag::validate_counter: input count mismatch from " << origin
                << " root_nof_input=" << root->nof_input << " expected=" << input_count;
            throw std::runtime_error(oss.str());
        }

        if (input_count > rhs && root->vars.size() <= rhs) {
            std::ostringstream oss;
            oss << "ItotDag::validate_counter: counter too small from " << origin
                << " vars_size=" << root->vars.size() << " rhs=" << rhs
                << " input_count=" << input_count;
            throw std::runtime_error(oss.str());
        }
    }

  private:
    std::vector<std::unique_ptr<TotTree>> owned_;
    std::unordered_map<Key, TotTree*, LiteralVectorHash> exact_cache_;
};

} // namespace rc2

#endif // DAG_HH_

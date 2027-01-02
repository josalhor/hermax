#pragma once

#include "coretrail/weight.hpp"
#include <algorithm>
#include <stdexcept>
#include <unordered_map>
#include <utility>
#include <vector>

namespace coretrail {

// Canonical user objective. Derived RC2 selectors never enter this store.
class ObjectiveStore {
public:
    void add_unit(int selector, int literal, Weight weight) {
        if (weight <= 0) throw std::invalid_argument("soft weight must be positive");
        auto [it, inserted] = terms_.try_emplace(selector, Term{{literal}, 0});
        if (!inserted && it->second.clause.size() != 1U) {
            throw std::logic_error("unit selector collides with a non-unit soft term");
        }
        it->second.weight += weight;
    }

    void add_clause(int selector, std::vector<int> clause, Weight weight) {
        if (weight <= 0) throw std::invalid_argument("soft weight must be positive");
        if (!terms_.emplace(selector, Term{std::move(clause), weight}).second) {
            throw std::invalid_argument("selector already exists");
        }
    }

    void set_unit(int selector, int literal, Weight weight) {
        if (weight < 0) throw std::invalid_argument("soft weight must be non-negative");
        auto [it, inserted] = terms_.try_emplace(selector, Term{{literal}, 0});
        if (!inserted && it->second.clause.size() != 1U) {
            throw std::logic_error("unit selector collides with a non-unit soft term");
        }
        it->second.weight = weight;
    }

    Weight unit_weight(int literal) const {
        const auto it = terms_.find(literal);
        return it == terms_.end() ? Weight(0) : it->second.weight;
    }

    // 'values' maps a variable to 1 (true), -1 (false) or 0 (unknown).
    Weight evaluate(const std::vector<signed char>& values) const {
        Weight cost = 0;
        for (const auto& [selector, term] : terms_) {
            (void)selector;
            if (term.weight == 0) continue;
            bool satisfied = false;
            for (int lit : term.clause) {
                const auto v = static_cast<std::size_t>(lit < 0 ? -lit : lit);
                if (v < values.size() && values[v] == (lit > 0 ? 1 : -1)) {
                    satisfied = true;
                    break;
                }
            }
            if (!satisfied) cost += term.weight;
        }
        return cost;
    }

    // Selectors of the soft clauses with a positive weight, in a fixed order.
    std::vector<int> active_selectors() const {
        std::vector<int> selectors;
        for (const auto& entry : terms_)
            if (entry.second.weight > 0) selectors.push_back(entry.first);
        std::sort(selectors.begin(), selectors.end());
        return selectors;
    }

    const std::vector<int>& clause(int selector) const { return terms_.at(selector).clause; }

    void clear() noexcept {
        terms_.clear();
    }

    // Snapshot support: one field list for both directions.
    template <class Archive> void transfer(Archive& ar) {
        std::vector<int> selectors;
        if constexpr (!Archive::loading) {
            selectors.reserve(terms_.size());
            for (const auto& entry : terms_)
                selectors.push_back(entry.first);
            std::sort(selectors.begin(), selectors.end());
        }
        ar(selectors);
        for (int selector : selectors) {
            if constexpr (Archive::loading) {
                Term term;
                ar(term.clause, term.weight);
                terms_.emplace(selector, std::move(term));
            } else {
                const auto& term = terms_.at(selector);
                ar(term.clause, term.weight);
            }
        }
    }

private:
    struct Term {
        std::vector<int> clause;
        Weight weight;
    };

    std::unordered_map<int, Term> terms_{};
};

}  // namespace coretrail



#ifndef STRUCTUREDPB_CNF_HPP
#define STRUCTUREDPB_CNF_HPP

#include <algorithm>
#include <cstdlib>
#include <initializer_list>
#include <stdexcept>
#include <vector>
#include <limits>
#include "native/packed_clauses.hpp"

namespace structuredpb {

using Clause = std::vector<int>;

struct CnfFormula {
    int num_vars = 0;
    hermax::clauses::PackedClauses clauses;

    explicit CnfFormula(hermax::clauses::Memory memory = {},
                        std::vector<int> conditions = {}, bool track_enforcement = false)
        : clauses(memory), conditions_(std::move(conditions)), track_enforcement_(track_enforcement) {}

    std::vector<std::size_t> enforcement_rows;

    // Definitions are emitted with add_clause; only enforcement is gated.
    void add_enforcement(Clause clause) {
        if (track_enforcement_) enforcement_rows.push_back(clauses.size());
        for (int lit : conditions_)
            clause.push_back(-lit);
        add_clause(std::move(clause));
    }

    void add_enforcement(std::initializer_list<int> clause) {
        if (conditions_.empty()) {
            if (track_enforcement_) enforcement_rows.push_back(clauses.size());
            add_clause(clause);
        }
        else
            add_enforcement(Clause(clause));
    }

    void add_clause(Clause clause) {
        for (int lit : clause) {
            if (lit == 0) {
                throw std::invalid_argument("structuredpb: clause contains literal 0");
            }
            num_vars = std::max(num_vars, std::abs(lit));
        }
        clauses.push_back(std::move(clause));
    }

    void add_clause(std::initializer_list<int> clause) {
        // Append directly: short clauses need no temporary heap vector.
        for (int lit : clause) {
            if (lit == 0) {
                throw std::invalid_argument("structuredpb: clause contains literal 0");
            }
            num_vars = std::max(num_vars, std::abs(lit));
        }
        clauses.append(clause.begin(), clause.size());
    }
private:
    std::vector<int> conditions_;
    bool track_enforcement_;
};

class VariableManager {
  public:
    explicit VariableManager(int top_id = 0) : max_var_(top_id) {
        if (top_id < 0) {
            throw std::invalid_argument("structuredpb: top_id must be non-negative");
        }
    }

    int new_var() {
        if (max_var_ == std::numeric_limits<int>::max()) {
            throw std::overflow_error("structuredpb: variable ID range exhausted");
        }
        return ++max_var_;
    }

    int max_var() const { return max_var_; }

  private:
    int max_var_;
};

} // namespace structuredpb

#endif

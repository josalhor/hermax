#ifndef STRUCTUREDPB_ENCODER_HPP
#define STRUCTUREDPB_ENCODER_HPP

#include <memory>
#include <string>
#include <string_view>
#include <vector>

#include "structuredpb/cnf.hpp"
#include "structuredpb/types.hpp"

namespace structuredpb {

struct EncodeOptions {
    int top_id = 0;
    hermax::clauses::Memory clause_memory;
    std::vector<int> conditions;
    bool track_enforcement = false;

    int effective_top_id(const GroupedLeqConstraint& constraint) const {
        if (!conditions.empty() && constraint.emit_amo)
            throw std::invalid_argument("conditional encoding requires caller-owned AMOs");
        int top = constraint.effective_top_id(top_id);
        for (int lit : conditions) {
            if (!lit || lit == std::numeric_limits<int>::min())
                throw std::invalid_argument("invalid conditional literal ID");
            top = std::max(top, std::abs(lit));
        }
        return top;
    }
};

struct EncodeStats {
    std::size_t auxiliary_variables = 0;
    std::size_t clauses = 0;
};

struct EncodeResult {
    CnfFormula cnf;
    EncodeStats stats;
    explicit EncodeResult(hermax::clauses::Memory memory = {},
                          const std::vector<int>& conditions = {}, bool track_enforcement = false)
        : cnf(memory, conditions, track_enforcement) {}
};

class Encoder {
  public:
    virtual ~Encoder() = default;
    virtual std::string_view name() const = 0;
    virtual EncodeResult encode(const GroupedLeqConstraint& constraint,
                                const EncodeOptions& options = {}) const = 0;
};

std::unique_ptr<Encoder> make_encoder(std::string_view name);
std::vector<std::string> available_encoders();

} // namespace structuredpb

#endif

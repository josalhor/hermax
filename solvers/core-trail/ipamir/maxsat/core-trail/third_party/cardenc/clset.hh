/* Compact clause batches for the CoreTrail incremental totalizer. */
#ifndef CLSET_HH_
#define CLSET_HH_
#include <array>
#include <vector>
#include <cstddef>
#include <cstdint>
#include <stdexcept>

class ClauseSet {
  public:
    struct Row {
        std::array<int, 3> literals;
        const int* data() const noexcept { return literals.data(); }
        size_t size() const noexcept { return literals[2] ? 3 : literals[1] ? 2 : 1; }
        const int* begin() const noexcept { return data(); }
        const int* end() const noexcept { return data() + size(); }
    };
    void reserve_additional(uint64_t count) {
        if (count > clauses.max_size() - clauses.size())
            throw std::length_error("Totalizer clause batch too large");
        clauses.reserve(clauses.size() + static_cast<size_t>(count));
    }
    void clear() noexcept { clauses.clear(); }
    void truncate(size_t count) noexcept { clauses.resize(count); }
    size_t size() const noexcept { return clauses.size(); }
    const std::vector<Row>& get_clauses() const noexcept { return clauses; }
    void create_unit_clause(int a) { clauses.push_back({{a, 0, 0}}); }
    void create_binary_clause(int a, int b) { clauses.push_back({{a, b, 0}}); }
    void create_ternary_clause(int a, int b, int c) { clauses.push_back({{a, b, c}}); }

  private:
    std::vector<Row> clauses;
};
#endif

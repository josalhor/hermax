#pragma once

#include <cstddef>
#include <cstdint>
#include <utility>
#include <vector>

namespace coretrail {

class StateWriter;
class StateReader;

enum class SatResult : int {
    SAT = 1,
    UNSAT = 0,
    UNKNOWN = -1,
};

class GlucoseBackend {
  public:
    using InterruptProbe = bool (*)() noexcept;

    GlucoseBackend();
    ~GlucoseBackend();

    void ensure_vars(int max_var);
    bool add_clause(const std::vector<int>& clause);
    bool add_clause(const int* literals, std::size_t count);
    bool solve(const std::vector<int>& assumptions);
    std::pair<bool, std::vector<int>> prop_check(const std::vector<int>& assumptions,
                                                 int phase_saving = 0);
    SatResult solve_limited(const std::vector<int>& assumptions);
    void set_time_limit(double seconds);
    void clear_time_limit();
    bool time_limit_expired() const;
    void set_conf_budget(std::int64_t conflicts);
    void budget_off();
    std::vector<int> get_model() const;
    std::vector<int> get_core() const;
    SatResult get_last_status() const;
    void interrupt();
    void clear_interrupt();
    void set_interrupt_probe(InterruptProbe probe);
    void set_termination_callback(void* state, int (*callback)(void*));
    void clear_termination_request();
    bool termination_requested() const;
    void reset();
    void save(StateWriter& ar) const;
    void load(StateReader& ar);

  private:
    struct Impl;
    Impl* p_;
};

} // namespace coretrail

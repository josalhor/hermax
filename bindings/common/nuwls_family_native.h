#pragma once
#include <memory>
#include <vector>

// Native part of the NuWLS-c-IBR and SPB-MaxSAT-c-FPS bindings. Both solvers
// extend TT-Open-WBO-Inc and differ only in their local search.
namespace nuwls_family {
class Solver {
  public:
    Solver();
    ~Solver();
    int new_var();
    void add_clause(const std::vector<int>& clause, bool soft, long long weight);
    // Ends the process with the solver's exit code.
    bool solve();
    bool value(int var) const;

  private:
    class Impl;
    std::unique_ptr<Impl> impl_;
};
} // namespace nuwls_family

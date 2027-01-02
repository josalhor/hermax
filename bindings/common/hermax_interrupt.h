#pragma once

// Cooperative Ctrl-C for solvers that can be asked to stop.
//
// While an InterruptScope is alive, SIGINT makes InterruptScope::pending()
// true for every solve in progress and is then passed on to the handler it
// replaced, normally Python's. The solver stops at its next check, and the
// binding calls PyErr_CheckSignals() to run the user's Python handler, which
// raises KeyboardInterrupt by default.
//
// Create and destroy scopes with the GIL held; it protects the shared state.
// The solver may run without it. pending() reports on the calling thread's
// scope, so the solver must poll from the thread that created the scope.

#include <Python.h>

#include <atomic>
#include <csignal>

namespace hermax {
namespace {

class InterruptScope {
  public:
    InterruptScope() : start_(signals_.load()), outer_(current_) {
        if (active_++ == 0) {
            PyOS_sighandler_t handler = PyOS_getsig(SIGINT);
            // An application that ignores SIGINT, or lets it end the process,
            // keeps that behavior.
            if (handler != SIG_DFL && handler != SIG_IGN && handler != SIG_ERR &&
                handler != on_sigint) {
                previous_ = handler;
                PyOS_setsig(SIGINT, on_sigint);
            }
        }
        current_ = this;
    }

    ~InterruptScope() {
        current_ = outer_;
        if (--active_ == 0 && PyOS_getsig(SIGINT) == on_sigint)
            PyOS_setsig(SIGINT, previous_);
    }

    InterruptScope(const InterruptScope&) = delete;
    InterruptScope& operator=(const InterruptScope&) = delete;

    static bool pending() noexcept {
        return current_ != nullptr && signals_.load(std::memory_order_relaxed) != current_->start_;
    }

  private:
    static void on_sigint(int signum) {
        signals_.fetch_add(1, std::memory_order_relaxed);
        previous_(signum);
#ifdef _WIN32
        // Windows resets the handler on delivery.
        std::signal(SIGINT, on_sigint);
#endif
    }

    const unsigned start_;
    const InterruptScope* const outer_;

    static std::atomic<unsigned> signals_;
    static PyOS_sighandler_t previous_;
    static int active_;
    static thread_local const InterruptScope* current_;
};

std::atomic<unsigned> InterruptScope::signals_{0};
PyOS_sighandler_t InterruptScope::previous_ = nullptr;
int InterruptScope::active_ = 0;
thread_local const InterruptScope* InterruptScope::current_ = nullptr;

} // namespace
} // namespace hermax

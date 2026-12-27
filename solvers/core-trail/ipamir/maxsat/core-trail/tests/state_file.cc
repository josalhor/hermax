// Saving and loading from C++, without Python.
#include <cstdio>
#include <fstream>
#include <iostream>
#include <iterator>
#include <string>
#include <system_error>

#include "coretrail/coretrail_solver.hpp"

using coretrail::CoreTrailSolver;
using coretrail::SolveStatus;
using coretrail::StatePath;

static int failures = 0;

static void expect(bool ok, const char* what) {
    std::cout << (ok ? "PASS " : "FAIL ") << what << '\n';
    failures += !ok;
}

static std::string bytes(const StatePath& path) {
#ifdef _WIN32
    std::FILE* f = _wfopen(path.c_str(), L"rb");
#else
    std::FILE* f = std::fopen(path.c_str(), "rb");
#endif
    std::string out;
    for (int c; f && (c = std::fgetc(f)) != EOF;)
        out.push_back(static_cast<char>(c));
    if (f)
        std::fclose(f);
    return out;
}

template <class Error, class F> static bool throws(F f) {
    try {
        f();
    } catch (const Error&) {
        return true;
    } catch (...) {
    }
    return false;
}

int main() {
#ifdef _WIN32
    const StatePath path = L"state_file_test.ctstate", missing = L"no/such/dir/state";
#else
    const StatePath path = "state_file_test.ctstate", missing = "no/such/dir/state";
#endif
    expect(coretrail::crc32(0, "123456789", 9) == 0xcbf43926U, "CRC-32 check value");

    CoreTrailSolver solver;
    solver.add_hard_clause({1, 2});
    solver.set_soft(-1, 3);
    solver.set_soft(-2, 2);
    expect(solver.new_var() == 3, "new_var follows the variables in use");
    expect(solver.solve() && solver.get_cost() == 2, "solve");
    solver.save(path);
    const std::string first = bytes(path);
    auto copy = CoreTrailSolver::load(path);
    expect(copy->get_status() == SolveStatus::OPTIMUM && copy->get_cost() == 2, "loaded result");
    expect(copy->num_vars() == 3 && copy->get_model() == solver.get_model(), "loaded model");
    copy->save(path);
    expect(!first.empty() && bytes(path) == first, "a second save gives identical bytes");
    copy->add_hard_clause({-2});
    expect(copy->solve() && copy->get_cost() == 3, "loaded solver is incremental");
    expect(solver.get_cost() == 2, "original solver is independent");

    expect(throws<std::system_error>([&] { solver.save(missing); }), "I/O error on save");
    expect(throws<std::system_error>([&] { CoreTrailSolver::load(missing); }), "I/O error on load");
    std::string damaged = first;
    damaged[damaged.size() / 2] ^= 1;
#ifndef _WIN32
    std::ofstream(path, std::ios::binary) << damaged;
    expect(throws<std::invalid_argument>([&] { CoreTrailSolver::load(path); }), "damaged file");
    std::remove(path.c_str());
#else
    _wremove(path.c_str());
#endif
    return failures != 0;
}

/*
 * itot.hh
 *
 *  Created on: May 29, 2015
 *      Author: Antonio Morgado, Alexey S. Ignatiev
 *      E-mail: {ajmorgado,aignatiev}@ciencias.ulisboa.pt
 */

#ifndef ITOT_HH_
#define ITOT_HH_

#include <algorithm>
#include <cmath>
#include <vector>
#include <deque>
#include <climits>
#include <cstdint>
#include <stdexcept>
#include "clset.hh"
#include "itot_common.hh"

using namespace std;

typedef struct TotTree {
    vector<int> vars;
    unsigned nof_input;
    TotTree* left;
    TotTree* right;
} TotTree;

//
//=============================================================================
inline void itot_new_ua(int& top, ClauseSet& dest, vector<int>& ov, unsigned rhs, vector<int>& av,
                        vector<int>& bv) {
    hermax::itot_common::emit_delta(
        av.size(), bv.size(), 0, rhs, [&](uint64_t i) { return av[i]; },
        [&](uint64_t i) { return bv[i]; }, [&](uint64_t i) { return ov[i]; },
        [&](int a, int b) { dest.create_binary_clause(a, b); },
        [&](int a, int b, int c) { dest.create_ternary_clause(a, b, c); });
}

static inline TotTree* itot_build_parent(TotTree* l, TotTree* r, ClauseSet& dest, unsigned rhs,
                                         int& top) {
    TotTree* node = new TotTree();
    node->nof_input = l->nof_input + r->nof_input;
    node->left = l;
    node->right = r;

    unsigned kmin = std::min(rhs + 1, node->nof_input);
    node->vars.resize(kmin);
    for (unsigned i = 0; i < kmin; ++i)
        node->vars[i] = ++top;

    itot_new_ua(top, dest, node->vars, kmin, l->vars, r->vars);
    return node;
}

//
//=============================================================================
inline TotTree* itot_new(ClauseSet& dest, vector<int>& lhs, unsigned rhs, int& top) {
    unsigned n = lhs.size();
    deque<TotTree*> nqueue;

    for (unsigned i = 0; i < n; ++i) {
        TotTree* tree = new TotTree();
        tree->vars.resize(1);
        tree->vars[0] = lhs[i];
        tree->nof_input = 1;
        tree->left = 0;
        tree->right = 0;
        nqueue.push_back(tree);
    }

    return hermax::itot_common::fifo_reduce(
        nqueue, [&](TotTree* l, TotTree* r) { return itot_build_parent(l, r, dest, rhs, top); });
}

//
//=============================================================================
inline void itot_increase_ua(int& top, ClauseSet& dest, vector<int>& ov, vector<int>& av,
                             vector<int>& bv, unsigned rhs) {
    unsigned last = ov.size();
    if (ov.capacity() < rhs)
        ov.reserve(std::max<size_t>(rhs, 2 * ov.capacity()));

    for (unsigned i = last; i < rhs; ++i)
        ov.push_back(++top);

    hermax::itot_common::emit_delta(
        av.size(), bv.size(), last, rhs, [&](uint64_t i) { return av[i]; },
        [&](uint64_t i) { return bv[i]; }, [&](uint64_t i) { return ov[i]; },
        [&](int a, int b) { dest.create_binary_clause(a, b); },
        [&](int a, int b, int c) { dest.create_ternary_clause(a, b, c); });
}

//
//=============================================================================
// Exact counting of newly materialized axis and pair implications.
struct ItotDeltaCount : hermax::itot_common::DeltaCount {
    void reserve(ClauseSet& dest, int top) const {
        if (top < 0 || vars > static_cast<uint64_t>(INT_MAX - top))
            throw std::overflow_error("Totalizer auxiliary variable ID overflow");
        dest.reserve_additional(binary + ternary);
    }
};

inline void itot_increase(TotTree* tree, ClauseSet& dest, unsigned rhs, int& top) {
    // CoreTrail counters are owned by ItotDag. Plan before modifying them;
    // preserve the original left-before-right postorder.
    const uint64_t cap = uint64_t(rhs) + 1;
    vector<pair<TotTree*, bool>> stack{{tree, false}};
    vector<pair<TotTree*, unsigned>> steps;
    ItotDeltaCount count;
    while (!stack.empty()) {
        auto [t, seen] = stack.back();
        stack.pop_back();
        unsigned k = static_cast<unsigned>(std::min<uint64_t>(cap, t->nof_input));
        if (k <= t->vars.size())
            continue;
        if (seen) {
            count.add(t->left->nof_input, t->right->nof_input, t->vars.size(), k);
            steps.emplace_back(t, k);
        } else {
            stack.emplace_back(t, true);
            stack.emplace_back(t->right, false);
            stack.emplace_back(t->left, false);
        }
    }
    count.reserve(dest, top);
    // All allocations finish before any new variable is published.
    for (auto [t, k] : steps)
        if (t->vars.capacity() < k)
            t->vars.reserve(
                std::min<size_t>(t->nof_input, std::max<size_t>(k, 2 * t->vars.capacity())));
    for (auto [t, k] : steps)
        itot_increase_ua(top, dest, t->vars, t->left->vars, t->right->vars, k);
}

//
//=============================================================================
inline TotTree* itot_merge(TotTree* ta, TotTree* tb, ClauseSet& dest, unsigned rhs, int& top) {
    itot_increase(ta, dest, rhs, top);
    itot_increase(tb, dest, rhs, top);

    unsigned n = ta->nof_input + tb->nof_input;
    unsigned kmin = std::min(rhs + 1, n);

    TotTree* tree = new TotTree();
    tree->nof_input = n;
    tree->left = ta;
    tree->right = tb;

    tree->vars.resize(kmin);
    for (unsigned i = 0; i < kmin; ++i)
        tree->vars[i] = ++top;

    itot_new_ua(top, dest, tree->vars, kmin, ta->vars, tb->vars);
    return tree;
}

//
//=============================================================================
inline TotTree* itot_extend(vector<int>& newin, TotTree* ta, ClauseSet& dest, unsigned rhs,
                            int& top) {
    TotTree* tb = itot_new(dest, newin, rhs, top);
    return itot_merge(ta, tb, dest, rhs, top);
}

// recursive destruction of the tree
//=============================================================================
static void itot_destroy(TotTree* tree) {
    if (tree->left)
        itot_destroy(tree->left);
    if (tree->right)
        itot_destroy(tree->right);

    tree->vars.clear();
    delete tree;
}

#endif // ITOT_HH_

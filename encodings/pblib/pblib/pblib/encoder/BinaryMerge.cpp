#include "BinaryMerge.h"
#include "../helper.h"
#include <math.h>
#include <algorithm>
#include <limits>
#include <stdexcept>
#include "../preencoder.h"

#include "adderencoding.h"
#include "sorting_merging.h"

using namespace std;
using namespace PBLib;

int64_t BinaryMerge::encodingValue(const SimplePBConstraint& constraint) {
    if (constraint.getComparator() == BOTH)
        return -1; // TODO implemnt BOTH encoding for BinaryMerge

    // just a approximation // TODO FIXME add calculation here
    int64_t num_of_bin_merge_clauses = (constraint.getComparator() == BOTH ? 2 : 1) *
                                       constraint.getN() * ceil(log2(constraint.getLeq())) *
                                       ceil(log2(constraint.getLeq())) *
                                       ceil(log2(constraint.getMaxWeight()));
    return valueFunction(num_of_bin_merge_clauses, num_of_bin_merge_clauses);
}

void BinaryMerge::binary_merge(const SimplePBConstraint& constraint, ClauseDatabase& formula,
                               AuxVarManager& auxvars, int32_t gac_lit) {
    const uint64_t less_then = static_cast<uint64_t>(constraint.getLeq()) + 1;
    int64_t p = 0;
    for (uint64_t weight = constraint.getMaxWeight(); weight > 1; weight >>= 1)
        ++p;
    const uint64_t power = uint64_t(1) << p;
    const uint64_t m = less_then / power + (less_then % power != 0);
    const uint64_t new_less_thean = m * power;
    const uint64_t T = new_less_thean - less_then;
    if (T != 0 && !true_lit) {
        if (config->use_watch_dog_encoding_in_binary_merger) {
            true_lit = tokens(1);
        } else {
            true_lit = auxvars.getVariable();
            formula.addClause(true_lit);
        }
    }

    vector<vector<int32_t>> buckets;

    uint64_t bit = 1;

    // fill the bit buckets
    for (int64_t i = 0; i <= p; ++i) {
        buckets.push_back(vector<int32_t>());
        if ((T & bit) != 0)
            buckets[i].push_back(true_lit);

        for (int64_t j = 0; j < constraint.getN(); ++j) {
            if ((constraint.getWeightedLiterals()[j].weight & bit) != 0) {
                if (gac_lit != 0 && constraint.getWeightedLiterals()[j].weight >= less_then) {
                    formula.addConditionals(constraint.getConditionals());
                    formula.addClause(gac_lit, -constraint.getWeightedLiterals()[j].lit);
                    for (int i = 0; i < constraint.getConditionals().size(); ++i)
                        formula.getConditionals().pop_back();
                } else
                    buckets[i].push_back(constraint.getWeightedLiterals()[j].lit);
            }
        }
        bit <<= 1;
    }

    vector<vector<int32_t>> bucket_card(p + 1);
    assert(bucket_card.size() == buckets.size());
    vector<vector<int32_t>> bucket_merge(p + 1);

    vector<int32_t> carries;
    for (int i = 0; i < buckets.size(); ++i) {
        const uint64_t divisor = uint64_t(1) << i;
        const uint64_t k = new_less_thean / divisor + (new_less_thean % divisor != 0);

        // TODO
        if (config->use_watch_dog_encoding_in_binary_merger)
            totalizer(buckets[i], bucket_card[i], formula, auxvars,
                      min<uint64_t>(k, buckets[i].size()));
        else
            Sorting::sort(static_cast<int>(min<uint64_t>(k, buckets[i].size())), buckets[i],
                          formula, auxvars, bucket_card[i]);

        if (k <= buckets[i].size()) {
            assert(k == bucket_card[i].size() || config->use_watch_dog_encoding_in_binary_merger);
            if (gac_lit != 0) {
                const auto overflow = realize(bucket_card[i][k - 1], formula, auxvars);
                formula.addConditionals(constraint.getConditionals());
                formula.addClause(gac_lit, -overflow);
                for (int i = 0; i < constraint.getConditionals().size(); ++i)
                    formula.getConditionals().pop_back();
            } else {
                const auto overflow = realize(bucket_card[i][k - 1], formula, auxvars);
                formula.addConditionals(constraint.getConditionals());
                formula.addClause(-overflow);
                for (int i = 0; i < constraint.getConditionals().size(); ++i)
                    formula.getConditionals().pop_back();
            }
        }

        if (i > 0) {
            if (carries.size() > 0) {
                if (bucket_card[i].size() == 0) {
                    bucket_merge[i] = carries;
                } else {
                    if (config->use_watch_dog_encoding_in_binary_merger)
                        unary_adder(bucket_card[i], carries, bucket_merge[i], formula, auxvars,
                                    min<uint64_t>(k, bucket_card[i].size() + carries.size()));
                    else
                        Sorting::merge(static_cast<int>(min<uint64_t>(k, bucket_card[i].size() +
                                                                             carries.size())),
                                       bucket_card[i], carries, formula, auxvars, bucket_merge[i]);

                    if (k == bucket_merge[i].size() ||
                        (config->use_watch_dog_encoding_in_binary_merger &&
                         k <= bucket_merge[i].size())) {
                        if (gac_lit != 0) {
                            const auto overflow = realize(bucket_merge[i][k - 1], formula, auxvars);
                            formula.addConditionals(constraint.getConditionals());
                            formula.addClause(gac_lit, -overflow);
                            for (int i = 0; i < constraint.getConditionals().size(); ++i)
                                formula.getConditionals().pop_back();
                        } else {
                            const auto overflow = realize(bucket_merge[i][k - 1], formula, auxvars);
                            formula.addConditionals(constraint.getConditionals());
                            formula.addClause(-overflow);
                            for (int i = 0; i < constraint.getConditionals().size(); ++i)
                                formula.getConditionals().pop_back();
                        }
                    }
                }
            } else {
                bucket_merge[i] = bucket_card[i];
            }
        }

        carries.clear();
        if (i == 0) {
            for (int j = 1; j < bucket_card[0].size(); j = j + 2)
                carries.push_back(bucket_card[0][j]);
        } else {
            for (int j = 1; j < bucket_merge[i].size(); j = j + 2)
                carries.push_back(bucket_merge[i][j]);
        }
    }
}

// Column i counts the weights with bit i plus the carries of column i - 1. With
// S == K, that count has the parity of bit i of K, and the last count is K >> p.
// The circuit is defined in both directions, so the parities round lower and
// upper bounds on the counts to K: propagation detects every partial assignment
// that already exceeds K or can no longer reach it.
void BinaryMerge::equality_merge(const SimplePBConstraint& constraint, ClauseDatabase& formula,
                                 AuxVarManager& auxvars) {
    const int64_t bound = constraint.getLeq();
    int p = 0;
    while ((constraint.getMaxWeight() >> p) > 1)
        ++p;

    const auto require = [&](const vector<int32_t>& clause) {
        formula.addConditionals(constraint.getConditionals());
        formula.addClause(clause);
        for (size_t i = 0; i < constraint.getConditionals().size(); ++i)
            formula.getConditionals().pop_back();
    };

    vector<int32_t> carries;
    for (int i = 0; i <= p; ++i) {
        vector<int32_t> bucket, card, count;
        int64_t higher = 0; // largest contribution of the higher bits, in units of 2^i
        for (const auto& input : constraint.getWeightedLiterals()) {
            if ((input.weight >> i) & 1)
                bucket.push_back(input.lit);
            higher += (input.weight >> i) & ~int64_t(1);
        }
        const int64_t upper = bound >> i;
        const int64_t lower = i == p ? upper : max<int64_t>(0, upper - higher);

        // One output past the upper bound is enough to refute larger counts.
        const auto outputs = [upper](size_t inputs) {
            return static_cast<int>(min<int64_t>(upper + 1, static_cast<int64_t>(inputs)));
        };
        Sorting::sort(outputs(bucket.size()), bucket, formula, auxvars, card, Sorting::BOTH);
        if (carries.empty())
            count = card;
        else if (card.empty())
            count = carries;
        else
            Sorting::merge(outputs(card.size() + carries.size()), card, carries, formula, auxvars,
                           count, Sorting::BOTH);

        const auto size = static_cast<int64_t>(count.size());
        if (lower > size) {
            require({});
            return;
        }
        if (lower > 0)
            require({count[lower - 1]});
        if (upper < size)
            require({-count[upper]});
        if (i == p)
            return;

        const int64_t odd = upper & 1;
        if (odd && lower == 0) {
            if (size == 0) {
                require({});
                return;
            }
            require({count[0]});
        }
        // Rule out counts j + 1 of the wrong parity between both bounds.
        for (int64_t j = odd; j < min(size, upper); j += 2) {
            if (j + 1 <= lower)
                continue;
            if (j + 1 < size)
                require({-count[j], count[j + 1]});
            else
                require({-count[j]});
        }

        carries.clear();
        for (int64_t j = 1; j < size; j += 2)
            carries.push_back(count[j]);
    }
}

void BinaryMerge::encode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                         AuxVarManager& auxvars) {
    if (config->print_used_encodings)
        cout << "c encode with binary merge encoding" << endl;

    if (pbconstraint.getComparator() == BOTH) {
        assert(pbconstraint.getLeq() == pbconstraint.getGeq());
        equality_merge(pbconstraint, formula, auxvars);
        return;
    }

    true_lit = 0;
    first_token = next_token = static_cast<int64_t>(auxvars.getBiggestReturnedAuxVar()) + 1;
    watchdog_nodes.clear();
    realized_tokens.clear();
    share_watchdogs =
        config->use_gac_binary_merge && config->use_watch_dog_encoding_in_binary_merger;
    totalizer_cache.clear();
    merge_cache.clear();

    if (!config->use_gac_binary_merge)
        binary_merge(pbconstraint, formula,
                     auxvars); // just check concistency with unit propagation
    else {
        // gac
        int32_t x;
        bool encode_complete_constrainte = false;
        vector<WeightedLit> lits(pbconstraint.getWeightedLiterals());
        for (int i = 0; i < lits.size(); ++i) {
            if (config->binary_merge_no_support_for_single_bits &&
                (lits[i].weight & (lits[i].weight - 1)) == 0) {
                encode_complete_constrainte = true;
                continue;
            }

            WeightedLit tmp(lits[i].lit, lits[i].weight); // copy
            lits[i] = lits.back();                        // and delete current lit
            lits.pop_back();                              //

            x = tmp.lit;

            if (pbconstraint.getMaxWeight() == tmp.weight) {
                int64_t maxWeight = 0;
                for (int j = 0; j < lits.size(); ++j) {
                    maxWeight = max(maxWeight, lits[j].weight);
                }
                SimplePBConstraint constraint(pbconstraint.getMaxSum() - tmp.weight, maxWeight, PB,
                                              lits, LEQ, pbconstraint.getLeq() - tmp.weight);
                constraint.addConditionals(pbconstraint.getConditionals());
                if (constraint.getLeq() <= 0) {
                    for (int j = 0; j < lits.size(); ++j) {
                        formula.addConditionals(constraint.getConditionals());
                        formula.addClause(-x, -lits[j].lit);
                        for (int i = 0; i < constraint.getConditionals().size(); ++i)
                            formula.getConditionals().pop_back();
                    }
                } else
                    binary_merge(constraint, formula, auxvars, -x);
            } else {
                SimplePBConstraint constraint(pbconstraint.getMaxSum() - tmp.weight,
                                              pbconstraint.getMaxWeight(), pbconstraint.getType(),
                                              lits, LEQ, pbconstraint.getLeq() - tmp.weight);
                constraint.addConditionals(pbconstraint.getConditionals());
                if (constraint.getLeq() <= 0) {
                    for (int j = 0; j < lits.size(); ++j) {
                        formula.addConditionals(constraint.getConditionals());
                        formula.addClause(-x, -lits[j].lit);
                        for (int i = 0; i < constraint.getConditionals().size(); ++i)
                            formula.getConditionals().pop_back();
                    }
                }
                binary_merge(constraint, formula, auxvars, -x);
            }

            if (i < lits.size()) {
                lits.push_back(lits[i]);
                lits[i] = tmp;
            }
        }

        if (config->binary_merge_no_support_for_single_bits && encode_complete_constrainte)
            binary_merge(pbconstraint, formula, auxvars);
    }
    totalizer_cache.clear();
    merge_cache.clear();
    watchdog_nodes.clear();
    realized_tokens.clear();
}

BinaryMerge::BinaryMerge(PBConfig& config) : Encoder(config), old_card_encoder(config) {}

void BinaryMerge::totalizer(vector<int32_t> const& x, vector<int32_t>& u_x, ClauseDatabase& formula,
                            AuxVarManager& auxvars, size_t limit) {
    u_x.clear();
    limit = min(limit, x.size());
    if (limit == 0)
        return;

    if (x.size() == 1) {
        u_x.push_back(x[0]);
    } else {
        if (share_watchdogs) {
            auto found = totalizer_cache.find({x, limit});
            if (found != totalizer_cache.end()) {
                u_x = found->second;
                return;
            }
        }

        vector<int32_t> x_1;
        vector<int32_t> x_2;
        int i = 0;
        for (; i < x.size() / 2; ++i)
            x_1.push_back(x[i]);
        for (; i < x.size(); ++i)
            x_2.push_back(x[i]);

        vector<int32_t> u_x_1;
        vector<int32_t> u_x_2;
        totalizer(x_1, u_x_1, formula, auxvars, limit);
        totalizer(x_2, u_x_2, formula, auxvars, limit);

        unary_adder(u_x_1, u_x_2, u_x, formula, auxvars, limit);
        if (share_watchdogs)
            totalizer_cache.emplace(make_pair(x, limit), u_x);
    }
}

void BinaryMerge::unary_adder(vector<int32_t> const& u, vector<int32_t> const& v,
                              vector<int32_t>& w, ClauseDatabase& formula, AuxVarManager& auxvars,
                              size_t limit) {
    w.clear();
    limit = min(limit, u.size() + v.size());
    if (u.size() == 0) {
        for (size_t i = 0; i < min(limit, v.size()); ++i)
            w.push_back(v[i]);
    } else if (v.size() == 0) {
        for (size_t i = 0; i < min(limit, u.size()); ++i)
            w.push_back(u[i]);
    } else {
        if (share_watchdogs) {
            auto found = merge_cache.find({u, v, limit});
            if (found != merge_cache.end()) {
                w = found->second;
                return;
            }
        }
        const int32_t first = tokens(limit);
        watchdog_nodes.push_back({first, u, v, limit});
        for (size_t i = 0; i < limit; ++i)
            w.push_back(first + static_cast<int32_t>(i));

        if (share_watchdogs)
            merge_cache.emplace(make_tuple(u, v, limit), w);
    }
}

int32_t BinaryMerge::tokens(size_t count) {
    if (next_token > numeric_limits<int32_t>::max() ||
        count > static_cast<uint64_t>(numeric_limits<int32_t>::max() - next_token + 1))
        throw overflow_error("BinaryMerge virtual threshold ID space exhausted");
    auto first = static_cast<int32_t>(next_token);
    next_token += count;
    realized_tokens.resize(next_token - first_token, 0);
    return first;
}

int32_t BinaryMerge::realize(int32_t token, ClauseDatabase& formula, AuxVarManager& auxvars) {
    if (!config->use_watch_dog_encoding_in_binary_merger || token < first_token)
        return token;
    auto& out = realized_tokens[token - first_token];
    if (out)
        return out;
    out = auxvars.getVariable();
    if (token == true_lit) {
        formula.addClause(out);
        return out;
    }
    auto it = upper_bound(watchdog_nodes.begin(), watchdog_nodes.end(), token,
                          [](int32_t id, const WatchdogMerge& node) { return id < node.first; });
    assert(it != watchdog_nodes.begin());
    auto& node = *--it;
    const size_t j = token - node.first;
    assert(j < node.count);
    if (j < node.left.size())
        formula.addClause(-realize(node.left[j], formula, auxvars), out);
    if (j < node.right.size())
        formula.addClause(-realize(node.right[j], formula, auxvars), out);
    if (j != 0) {
        const size_t lo = j > node.right.size() ? j - node.right.size() : 0;
        const size_t hi = min(j, node.left.size());
        for (size_t a = lo; a < hi; ++a) {
            const auto left = realize(node.left[a], formula, auxvars);
            const auto right = realize(node.right[j - a - 1], formula, auxvars);
            formula.addClause(-left, -right, out);
        }
    }
    return out;
}

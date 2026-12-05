#ifndef BDD_Encoder_H
#define BDD_Encoder_H

#include <iostream>
#include <fstream>
#include <map>
#include <cstdint>
#include <limits>
#include <stdexcept>
#include <unordered_map>
#include <vector>
#include <string>
#include <sstream>
#include <utility>
#include <stdlib.h>
#include <assert.h>
#include <algorithm>
#include "../SimplePBConstraint.h"
#include "../PBConfig.h"
#include "../clausedatabase.h"
#include "../auxvarmanager.h"
#include "../weightedlit.h"
#include "Encoder.h"

#include <tuple>

class BDD_Encoder : public Encoder {
  public:
    struct Trial;

  private:
    bool canceled = false;
    int64_t auxiliary_limit = -1;

    struct SumInterval {
        int64_t lo = 0;
        int64_t hi = 0;
        int32_t result = 0;
    };

    struct build_data {
        SumInterval interval;
        SumInterval high_interval;
        int64_t maxsum = 0;
        int64_t currentsum = 0;
        enum Phase : uint8_t { Enter, HighReturned, LowReturned } phase = Enter;
    };

    int32_t current_node_id = 3;

    std::vector<build_data> stack;
    // An indexed AVL tree keeps the interval key once, with contiguous
    // storage and no allocation for individual decision states.
    class IntervalMap {
        struct Entry {
            int64_t lo, hi;
            int32_t result;
            uint32_t left = 0, right = 0;
            uint8_t height = 1;
        };
        std::vector<Entry> entries;
        uint32_t root = 0;

        uint8_t height(uint32_t id) const { return id ? entries[id - 1].height : 0; }
        void update(uint32_t id) {
            auto& e = entries[id - 1];
            e.height = 1 + std::max(height(e.left), height(e.right));
        }
        int balance(uint32_t id) const {
            const auto& e = entries[id - 1];
            return int(height(e.left)) - int(height(e.right));
        }
        uint32_t rotate_left(uint32_t id) {
            auto child = entries[id - 1].right;
            entries[id - 1].right = entries[child - 1].left;
            entries[child - 1].left = id;
            update(id);
            update(child);
            return child;
        }
        uint32_t rotate_right(uint32_t id) {
            auto child = entries[id - 1].left;
            entries[id - 1].left = entries[child - 1].right;
            entries[child - 1].right = id;
            update(id);
            update(child);
            return child;
        }
        uint32_t insert(uint32_t id, const SumInterval& interval) {
            if (!id) {
                if (entries.size() == std::numeric_limits<uint32_t>::max())
                    throw std::length_error("BDD interval index space exhausted");
                entries.push_back({interval.lo, interval.hi, interval.result});
                return static_cast<uint32_t>(entries.size());
            }
            if (interval.lo == entries[id - 1].lo)
                return id;
            if (interval.lo < entries[id - 1].lo) {
                auto child = insert(entries[id - 1].left, interval);
                entries[id - 1].left = child;
            } else {
                auto child = insert(entries[id - 1].right, interval);
                entries[id - 1].right = child;
            }
            update(id);
            const auto b = balance(id);
            if (b > 1) {
                auto child = entries[id - 1].left;
                if (balance(child) < 0)
                    entries[id - 1].left = rotate_left(child);
                return rotate_right(id);
            }
            if (b < -1) {
                auto child = entries[id - 1].right;
                if (balance(child) > 0)
                    entries[id - 1].right = rotate_right(child);
                return rotate_left(id);
            }
            return id;
        }

      public:
        bool find(int64_t sum, SumInterval& interval) const {
            uint32_t id = root, floor = 0;
            while (id) {
                const auto& e = entries[id - 1];
                if (sum < e.lo)
                    id = e.left;
                else {
                    floor = id;
                    id = e.right;
                }
            }
            if (!floor || sum > entries[floor - 1].hi)
                return false;
            const auto& e = entries[floor - 1];
            interval = {e.lo, e.hi, e.result};
            return true;
        }
        void emplace(const SumInterval& interval) { root = insert(root, interval); }
    };
    std::vector<IntervalMap> intervalHistory;

    std::map<std::pair<int32_t, int64_t>, int32_t> sumHistory;
    std::map<std::tuple<int32_t, int32_t, int32_t>, int32_t> nodeHistory;

    int64_t k;
    int32_t true_lit;

    int32_t test_counter = 0;

    std::vector<PBLib::WeightedLit> inputVars;

    int32_t buildBDD(int index, int64_t currentsum, int64_t maxsum, ClauseDatabase& formula,
                     AuxVarManager& auxvars);
    void recusiveEncoding(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                          AuxVarManager& auxvars);
    void iterativeEncoding(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                           AuxVarManager& auxvars, bool noLimit, int64_t maxClauses, Trial* trial);
    void build(const SimplePBConstraint&, ClauseDatabase&, AuxVarManager&, bool, int64_t, int64_t,
               Trial*);

  public:
    // A bounded trial over dense private IDs. Store only allocated nodes,
    // not their clauses: emission reconstructs the original clauses in order.
    struct Trial {
        struct Node {
            int32_t selector, high, low;
        };
        std::vector<int32_t> input_ids;
        std::vector<Node> nodes;
        int32_t root = 0;
        Node root_definition{};
        bool folded_root = false;
        int32_t aux_count = 0;
        int64_t clause_count = 0;
        bool complete = false;
        int64_t score() const { return complete ? clause_count : -1; }
        void emit(const SimplePBConstraint&, ClauseDatabase&, AuxVarManager&) const;
    };
    Trial prepareTrial(const SimplePBConstraint&, int64_t clause_limit,
                       int64_t variable_limit = -1);
    bool wasToBig() const;
    void bddEncode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                   AuxVarManager& auxvars, bool noLimit = true, int64_t maxClauses = 0,
                   int64_t maxAuxiliaries = -1);
    void encode(const SimplePBConstraint& pbconstraint, ClauseDatabase& formula,
                AuxVarManager& auxvars);

    int64_t encodingValue(const SimplePBConstraint& pbconstraint);
    int64_t encodingValue(const SimplePBConstraint& pbconstraint, int64_t clause_limit);

    BDD_Encoder(PBConfig& config) : Encoder(config) {};

    virtual ~BDD_Encoder() {}
};

#endif // BDD_Encoder_H

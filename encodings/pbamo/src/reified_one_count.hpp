#pragma once

#include <array>
#include "structuredpb/cnf.hpp"

namespace structuredpb {

struct OneCountRanks {
    int first = 0;
    int second = 0;
};

struct ReifiedOneCount {
    OneCountRanks ranks;
    // Root children already defined by an AMO-only request.
    std::array<int, 3> root_support{};
};

class OneCountRegion {
    struct Node {
        int occupancy = 0;
        int leaf = -1;
        int size = 0;
        std::array<int, 3> children{};
    };

    CnfFormula& cnf;
    VariableManager& variables;
    const OneCountRanks* ranks;
    int second;
    std::array<Node, 17> nodes{};
    std::array<int, 4> cover{};
    int used = 0;

    int build(int begin, int end, bool need_occupancy) {
        const int id = used++;
        auto& node = nodes[id];
        const int length = end - begin;
        if (length == 1) {
            node.leaf = begin;
            node.occupancy = ranks[begin].first;
            return id;
        }
        node.size = std::min(length, 3);
        std::array<int, 4> support;
        for (int i = 0; i < node.size; ++i) {
            const int count = length / node.size + (i < length % node.size);
            node.children[i] = build(begin, begin + count, true);
            support[i + 1] = nodes[node.children[i]].occupancy;
            begin += count;
        }
        for (int i = 1; i <= node.size; ++i)
            for (int j = i + 1; j <= node.size; ++j)
                cnf.add_clause({-support[i], -support[j], second});
        if (need_occupancy) {
            node.occupancy = variables.new_var();
            support[0] = -node.occupancy;
            for (int i = 1; i <= node.size; ++i)
                cnf.add_clause({-support[i], node.occupancy});
            cnf.add_clause(support.data(), node.size + 1);
        }
        return id;
    }

    // Sibling occupancies along the path cover every other child exactly once.
    void reverse_support(int id, int length) {
        const auto& node = nodes[id];
        if (node.leaf >= 0) {
            std::array<int, 6> clause;
            int count = 0;
            clause[count++] = -second;
            if (ranks[node.leaf].second)
                clause[count++] = ranks[node.leaf].second;
            std::copy_n(cover.begin(), length, clause.begin() + count);
            cnf.add_clause(clause.data(), count + length);
            return;
        }
        for (int i = 0; i < node.size; ++i) {
            int count = length;
            for (int j = 0; j < node.size; ++j)
                if (i != j)
                    cover[count++] = nodes[node.children[j]].occupancy;
            reverse_support(node.children[i], count);
        }
    }

  public:
    OneCountRegion(CnfFormula& cnf, VariableManager& variables, const OneCountRanks* ranks)
        : cnf(cnf), variables(variables), ranks(ranks), second(variables.new_var()) {}

    OneCountRanks emit(int size, bool first, std::array<int, 3>& root_support) {
        for (int i = 0; i < size; ++i)
            if (ranks[i].second)
                cnf.add_clause({-ranks[i].second, second});
        const auto& root = nodes[build(0, size, first)];
        reverse_support(0, 0);
        if (first)
            cnf.add_clause({-second, root.occupancy});
        else
            for (int i = 0; i < root.size; ++i)
                root_support[i] = nodes[root.children[i]].occupancy;
        return {root.occupancy, second};
    }
};

// Fixed balanced ternary regions. Public rank literals are shared by the caller.
inline ReifiedOneCount add_reified_one_count(const std::vector<int>& inputs, CnfFormula& cnf,
                                             VariableManager& variables, bool first) {
    constexpr int width = 9;
    ReifiedOneCount result;
    const auto merge = [&](const OneCountRanks* ranks, int size, bool need_first) {
        return size == 1 ? ranks[0]
                         : OneCountRegion(cnf, variables, ranks)
                               .emit(size, need_first, result.root_support);
    };
    const int size = static_cast<int>(inputs.size());
    const int groups = 1 + (size - 1) / width;
    std::array<OneCountRanks, width> leaves;
    std::vector<OneCountRanks> ranks;
    ranks.reserve(groups);
    for (int i = 0, begin = 0; i < groups; ++i) {
        const int count = size / groups + (i < size % groups);
        for (int j = 0; j < count; ++j)
            leaves[j] = {inputs[begin + j], 0};
        ranks.push_back(merge(leaves.data(), count, groups > 1 || first));
        begin += count;
    }
    while (ranks.size() > 1) {
        const int size = static_cast<int>(ranks.size());
        const int groups = 1 + (size - 1) / width;
        for (int i = 0, begin = 0; i < groups; ++i) {
            const int count = size / groups + (i < size % groups);
            ranks[i] = merge(ranks.data() + begin, count, groups > 1 || first);
            begin += count;
        }
        ranks.resize(groups);
    }
    result.ranks = ranks.front();
    return result;
}

} // namespace structuredpb

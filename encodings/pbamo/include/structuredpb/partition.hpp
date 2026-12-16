#pragma once

#include <cstdint>
#include <optional>
#include <vector>

namespace structuredpb {

using PartitionGroups = std::vector<std::vector<int>>;

// Return nullopt for inputs outside the native partitioner's domain:
// duplicate literals, missing members, or weight sums exceeding uint64_t.
// The Python API retains its original arbitrary-precision behavior.
std::optional<PartitionGroups> overlap_partition(const std::vector<int>& literals,
                                                 const std::vector<std::uint64_t>& weights,
                                                 const PartitionGroups& amo,
                                                 const PartitionGroups& eo, bool baseline);

} // namespace structuredpb

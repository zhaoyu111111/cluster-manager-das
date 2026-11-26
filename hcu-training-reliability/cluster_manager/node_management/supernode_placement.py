# Copyright (c) 2026 Hygon Information Technology Co., Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Place persistent rank groups on Pods of one compatible physical card width."""

from collections import Counter


def _can_keep_whole(sizes, count, capacities):
    """Any count groups fit iff the count smallest fit. Capacities may be shared."""
    if count == 0:
        return True
    sizes = sorted(sizes)[:count]
    if len(sizes) < count:
        return False
    smallest = sizes[0]
    if smallest == sizes[-1]:
        return sum(cap // smallest for cap in capacities) >= count

    bins = sorted((cap for cap in capacities if cap >= smallest), reverse=True)
    if not bins or sizes[-1] > bins[0] or sum(sizes) > sum(bins):
        return False
    sizes.reverse()
    # Best-fit decreasing often proves feasibility immediately. A failed greedy
    # placement is inconclusive, so search all distinct residual capacity states.
    remaining = bins.copy()
    for size in sizes:
        choices = [i for i, cap in enumerate(remaining) if cap >= size]
        if not choices:
            break
        index = min(choices, key=remaining.__getitem__)
        remaining[index] -= size
    else:
        return True

    # For each group size, bound the number of remaining groups at least that
    # large by the number of whole blocks available across all Pods.
    end_by_size = {size: end for end, size in enumerate(sizes, start=1)}
    pending = [(0, tuple(bins))]
    visited = set()
    while pending:
        step, bins = pending.pop()
        if (step, bins) in visited:
            continue
        visited.add((step, bins))
        size = sizes[step]
        if size == smallest:
            if sum(cap // size for cap in bins) >= count - step:
                return True
            continue
        if any(end - step > sum(cap // width for cap in bins)
               for width, end in end_by_size.items() if end > step):
            continue
        last_capacity = None
        for index, cap in enumerate(bins):
            if cap < size:
                break
            if cap == last_capacity:
                continue
            last_capacity = cap
            residual = list(bins)
            residual[index] -= size
            pending.append((step + 1, tuple(sorted(residual, reverse=True))))
    return False


def _maximum_whole(sizes, capacities):
    if min(sizes) == max(sizes):
        return min(len(sizes), sum(cap // sizes[0] for cap in capacities))
    low, high = 0, len(sizes)
    while low < high:
        mid = (low + high + 1) // 2
        if _can_keep_whole(sizes, mid, capacities):
            low = mid
        else:
            high = mid - 1
    return low


def _split_group(size, capacities, preference):
    """Use as few of the remaining Pods as can hold this group."""
    by_capacity = sorted((cap for cap in capacities.values() if cap), reverse=True)
    needed = 0
    total = 0
    while total < size:
        total += by_capacity[needed]
        needed += 1
    ordered = sorted((pod for pod, cap in capacities.items() if cap), key=preference)
    shares = {}
    for index, pod in enumerate(ordered):
        take = min(size, capacities[pod])
        if size > take:
            rest = sorted((capacities[name] for name in ordered[index + 1:]), reverse=True)
            if size - take > sum(rest[:needed - 1]):
                continue
        shares[pod] = take
        capacities[pod] -= take
        needed -= 1
        size -= take
        if not size:
            return shares
    raise RuntimeError("Inconsistent capacity while splitting a communication group")


def allocate_pods(groups, previous, owners, candidates, healthy):
    """Return group -> {physical Pod: rank count}, or None for a real shortage."""
    capacity = {pod: len(hosts) for pod, hosts in candidates.items()}
    sizes = {group: len(indices) for group, indices in groups.items()}
    if sum(capacity.values()) < sum(sizes.values()):
        return None
    original = {
        group: Counter(owners[previous[i]] for i in indices)
        for group, indices in groups.items()
    }
    available_originals = {
        group: Counter(owners[previous[i]] for i in indices if previous[i] in healthy)
        for group, indices in groups.items()
    }
    healthy_counts = {pod: sum(host in healthy for host in hosts) for pod, hosts in candidates.items()}
    demand = Counter()
    local = {}
    for group, pods in original.items():
        if len(pods) == 1:
            pod = next(iter(pods))
            local[group] = {pod: sizes[group]}
            demand[pod] += sizes[group]
    if len(local) == len(groups) and all(size <= capacity.get(pod, 0) for pod, size in demand.items()):
        return local

    # Give groups with a still-usable single current Pod first choice. No
    # reservation is irrevocable until the residual exact packing check succeeds.
    def priority(group):
        current = original[group]
        if len(current) == 1:
            pod = next(iter(current))
            if capacity.get(pod, 0) >= sizes[group]:
                return (0, -available_originals[group][pod], -sizes[group])
        return (1, -sizes[group], -max(current.values()))

    order = sorted(groups, key=priority)
    whole = _maximum_whole(list(sizes.values()), capacity.values())
    shares = {}
    outstanding = sum(available_originals.values(), Counter())

    def preference(group, pod):
        size = sizes[group]
        # Protect reusable hosts of other unplaced groups when selecting donors.
        free = capacity[pod] - max(0, outstanding[pod] - available_originals[group][pod])
        return (-original[group][pod], -available_originals[group][pod],
                -min(size, free), -min(size, healthy_counts[pod]), -capacity[pod])

    for index, group in enumerate(order):
        if not whole:
            break
        size = sizes[group]
        choices = sorted((pod for pod, cap in capacity.items() if cap >= size),
                         key=lambda pod: preference(group, pod))
        remaining_sizes = [sizes[g] for g in order[index + 1:]]
        for pod in choices:
            capacity[pod] -= size
            if _can_keep_whole(remaining_sizes, whole - 1, capacity.values()):
                shares[group] = {pod: size}
                outstanding.subtract(available_originals[group])
                whole -= 1
                break
            capacity[pod] += size
    if whole:
        raise RuntimeError("Could not reconstruct feasible whole-group placement")

    for group in order:
        if group not in shares:
            shares[group] = _split_group(sizes[group], capacity, lambda pod: preference(group, pod))
            outstanding.subtract(available_originals[group])
    return shares


def assign_hosts(groups, previous, owners, candidates, healthy, shares):
    """Fill node ranks globally; a borrowed host can never displace a retained rank."""
    remaining = {group: counts.copy() for group, counts in shares.items()}
    demand = Counter()
    for counts in shares.values():
        demand.update(counts)
    eligible = {host for hosts in candidates.values() for host in hosts}
    healthy_count = {pod: sum(h in healthy for h in candidates[pod]) for pod in demand}
    degraded_needed = {pod: max(0, size - healthy_count[pod]) for pod, size in demand.items()}
    result = [None] * len(previous)
    used = set()
    for healthy_tier in (True, False):
        for group, indices in groups.items():
            for rank in indices:
                host = previous[rank]
                pod = owners[host]
                if remaining[group].get(pod, 0) == 0 or host not in eligible:
                    continue
                if (host in healthy) != healthy_tier:
                    continue
                if not healthy_tier:
                    if degraded_needed[pod] == 0:
                        continue
                    degraded_needed[pod] -= 1
                result[rank] = host
                used.add(host)
                remaining[group][pod] -= 1

    # Candidates are already in health-tier/configured-node order.
    spare = {pod: iter([host for host in candidates[pod] if host not in used]) for pod in demand}
    for group, indices in groups.items():
        counts = remaining[group]
        # Keep the physical Pod of as many unfilled rank positions as possible.
        for rank in indices:
            pod = owners[previous[rank]]
            if result[rank] is None and counts.get(pod, 0):
                result[rank] = next(spare[pod])
                counts[pod] -= 1
        destinations = (pod for pod, count in counts.items() for _ in range(count))
        for rank in indices:
            if result[rank] is None:
                result[rank] = next(spare[next(destinations)])
    return result

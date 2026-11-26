# Copyright (c) 2026 Hygon Information Technology Co., Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Physical supernode inventory and placement of persistent communication groups."""

import json
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from string import Formatter

from .supernode_placement import allocate_pods, assign_hosts


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Pod:
    name: str
    cards_per_node: int
    active: int
    hosts: tuple


def _numbers(expression):
    if not isinstance(expression, str):
        raise ValueError("pod_range must be a string, e.g. '1-4,7'")
    for item in expression.split(","):
        match = re.fullmatch(r"([0-9]+)(?:\s*-\s*([0-9]+))?", item.strip())
        if not match:
            raise ValueError(f"Invalid pod_range item: {item!r}")
        start = int(match[1])
        end = int(match[2] or match[1])
        if end < start:
            raise ValueError(f"Descending pod_range: {item}")
        yield from range(start, end + 1)


def _template(value, fields):
    if not isinstance(value, str):
        raise ValueError("Expected a name template")
    found = set()
    for _, field, spec, conversion in Formatter().parse(value):
        if field is None:
            continue
        if field not in fields or conversion or (spec and not re.fullmatch(r"0[1-9][0-9]?d", spec)):
            raise ValueError(f"Unexpected field or format in name template: {value!r}")
        found.add(field)
    if found != fields:
        raise ValueError(f"Template {value!r} must include {sorted(fields)}")
    return value


def _read_rule(rule):
    if not isinstance(rule, dict):
        raise ValueError("Expected a rule object")
    spec = rule.get("spec")
    size = re.fullmatch(r"([1-9][0-9]*)\*([1-9][0-9]*)", spec) if isinstance(spec, str) else None
    if not size:
        raise ValueError(f"Expected a positive M*N spec, got {spec!r}")
    count, cards = map(int, size.groups())
    active = rule.get("active_nodes_per_pod")
    if type(active) is not int or not 1 <= active <= count:
        raise ValueError(f"active_nodes_per_pod must be an integer in 1..{count}")
    standby = rule.get("local_standby_nodes_per_pod", count - active)
    if type(standby) is not int or standby != count - active:
        raise ValueError(f"local_standby_nodes_per_pod must equal {count - active} for this rule")
    start = rule.get("node_start", 0)
    if type(start) is not int or start < 0:
        raise ValueError("node_start must be a non-negative integer")
    pod_template = _template(rule.get("pod_name"), {"pod"})
    host_template = _template(rule.get("node_name"), {"pod", "node"})
    for number in _numbers(rule.get("pod_range")):
        name = pod_template.format(pod=number)
        hosts = tuple(host_template.format(pod=number, node=n) for n in range(start, start + count))
        for identifier in (name, *hosts):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", identifier):
                raise ValueError(f"Invalid generated name: {identifier!r}")
        yield _Pod(name, cards, active, hosts)


class SupernodeTopology:
    """Expand configured physical membership once; allocations only use supplied candidates."""

    def __init__(self, rules):
        if not isinstance(rules, list) or not rules:
            raise ValueError("supernodes.json requires a non-empty rules list")
        self._pods = {}
        self._owner = {}
        for index, rule in enumerate(rules):
            try:
                for pod in _read_rule(rule):
                    if pod.name in self._pods:
                        raise ValueError(f"Duplicate physical Pod: {pod.name}")
                    self._pods[pod.name] = pod
                    for host in pod.hosts:
                        if host in self._owner:
                            raise ValueError(f"Duplicate compute host: {host}")
                        self._owner[host] = pod.name
            except ValueError as exc:
                raise ValueError(f"supernodes.json rules[{index}]: {exc}") from exc

    @classmethod
    def from_file(cls, path):
        with Path(path).open(encoding="utf-8-sig") as stream:
            config = json.load(stream)
        if not isinstance(config, dict):
            raise ValueError("supernodes.json requires an object with a rules list")
        return cls(config.get("rules"))

    def compute_hosts(self):
        """List every compute host, in configured Pod and node order."""
        return list(self._owner)

    def validate_hosts(self, hosts):
        missing = set(hosts).difference(self._owner)
        if missing:
            raise ValueError(f"Compute hosts missing from supernode rules: {', '.join(sorted(missing))}")

    def pod_hosts_for(self, layout):
        """Expand selected Pods in first-appearance order, including all their standbys."""
        layout = list(layout)
        self.validate_hosts(layout)
        names = dict.fromkeys(self._owner[host] for host in layout)
        return [host for name in names for host in self._pods[name].hosts]

    def pod_name(self, host):
        """Return a compute host's configured physical Pod."""
        return self._owner[host]

    def cards_per_host(self, host):
        return self._pods[self._owner[host]].cards_per_node

    def initial_groups(self, hosts, slots, *, legacy=False):
        """Infer membership only for initial layouts or the old one-group-per-Pod format."""
        self.validate_hosts(hosts)
        positions = defaultdict(list)
        for index, host in enumerate(hosts):
            positions[self._owner[host]].append(index)
        self.validate_groups(hosts, slots, positions)
        for name, indices in positions.items():
            pod = self._pods[name]
            size = len(indices)
            if not legacy and size != pod.active:
                raise ValueError(f"Previous layout incompatible with {name}: "
                                 f"{size} positions, configured {pod.active} x {pod.cards_per_node}")
        return dict(positions)

    def validate_layout(self, hosts, slots, *, initial=False):
        return self.initial_groups(hosts, slots, legacy=not initial)

    def validate_groups(self, hosts, slots, groups):
        """Validate a complete logical rank partition independent of physical placement."""
        self.validate_hosts(hosts)
        if type(slots) is not int or slots <= 0 or len(hosts) != len(set(hosts)):
            raise ValueError("Supernode layout contains invalid slots or duplicate hosts")
        if not isinstance(groups, dict):
            raise ValueError("Communication groups must map group IDs to rank positions")
        seen = set()
        for group, ranks in groups.items():
            if not isinstance(group, str) or not group or not isinstance(ranks, (list, tuple)) or not ranks:
                raise ValueError("Invalid communication group ID or empty rank list")
            if any(type(i) is not int or not 0 <= i < len(hosts) for i in ranks):
                raise ValueError(f"Invalid rank in communication group {group!r}")
            if list(ranks) != sorted(set(ranks)) or seen.intersection(ranks):
                raise ValueError(f"Duplicate or unordered ranks in communication group {group!r}")
            widths = {self.cards_per_host(hosts[i]) for i in ranks}
            if len(widths) != 1 or slots > next(iter(widths)):
                raise ValueError(f"Incompatible card widths in communication group {group!r}")
            seen.update(ranks)
        if len(seen) != len(hosts):
            raise ValueError("Communication groups must cover every rank exactly once")

    @staticmethod
    def _choose_initial_pods(pods, count):
        """Choose whole training groups totaling exactly count; never truncate a Pod."""
        if not pods or count > sum(p.active for p in pods):
            return None
        if all(p.active == pods[0].active for p in pods):
            take, remainder = divmod(count, pods[0].active)
            return None if remainder else pods[:take]

        # Mixed group sizes need exact subset selection. Keep one predecessor
        # per reachable node count (bounded by the job size), not all layouts.
        parents = {0: None}
        for pod in pods:
            for previous in list(parents):
                total = previous + pod.active
                if total <= count and total not in parents:
                    parents[total] = (previous, pod)
            if count in parents:
                selected = []
                while count:
                    count, pod = parents[count]
                    selected.append(pod)
                return selected[::-1]
        return None

    def plan(self, count, slots, previous, healthy, degraded, *, initial=False, groups=None):
        """Plan without mutation. A confirmed layout retains its logical rank groups."""
        if count <= 0 or slots <= 0:
            raise ValueError("Node count and slots must be positive")
        healthy = set(healthy)
        degraded = set(degraded) - healthy
        previous = list(previous or ())
        self.validate_hosts(healthy | degraded)
        if previous and len(previous) != count:
            raise ValueError("Previous supernode layout must contain every position")
        if previous and not initial:
            if groups is None:
                raise ValueError("Recovery requires the confirmed logical communication groups")
            self.validate_groups(previous, slots, groups)
            candidates = self._candidates(slots, healthy, healthy | degraded)
            groups_by_width = defaultdict(dict)
            for group, indices in groups.items():
                width = self.cards_per_host(previous[indices[0]])
                groups_by_width[width][group] = indices
            shares = {}
            for width, members in groups_by_width.items():
                compatible = {pod: hosts for pod, hosts in candidates.items()
                              if self._pods[pod].cards_per_node == width}
                placement = allocate_pods(members, previous, self._owner, compatible, healthy)
                if placement is None:
                    need = sum(len(ranks) for ranks in members.values())
                    have = sum(len(hosts) for hosts in compatible.values())
                    logger.warning("Supernode recovery needs %d compatible %d-card nodes; %d eligible",
                                   need, width, have)
                    return None
                shares.update(placement)
            return assign_hosts(groups, previous, self._owner, candidates, healthy, shares)

        positions = self.initial_groups(previous, slots)

        tiers = [healthy]
        if degraded:
            tiers.append(healthy | degraded)
        for index, eligible in enumerate(tiers):
            candidates = self._candidates(slots, healthy, eligible, full=True)
            if previous:
                layout = self._initial_targets(previous, positions, candidates, healthy)
            else:
                full = [self._pods[name] for name in candidates]
                if index:
                    full.sort(key=lambda pod: sum(host not in healthy for host in pod.hosts))
                selected = self._choose_initial_pods(full, count)
                layout = None if selected is None else [
                    host for pod in selected for host in candidates[pod.name][:pod.active]
                ]
                if layout is None and index == len(tiers) - 1:
                    logger.warning("Cannot initially allocate %d nodes: %d compatible full Pods "
                                   "have all configured active and standby nodes available", count, len(full))
            if layout is not None:
                return layout
        return None

    def _candidates(self, slots, healthy, eligible, *, full=False):
        candidates = {}
        for name, pod in self._pods.items():
            if pod.cards_per_node < slots:
                continue
            hosts = [host for host in pod.hosts if host in eligible]
            if hosts and (not full or len(hosts) == len(pod.hosts)):
                candidates[name] = sorted(hosts, key=lambda host: host not in healthy)
        return candidates

    def _initial_targets(self, previous, groups, candidates, healthy):
        # Initial placement requires exactly one full initial quota and its
        # standbys on each selected Pod, including replacement initial targets.
        assignments = {name: {name: len(groups[name])} for name in groups if name in candidates}
        free = defaultdict(list)
        for name in candidates:
            if name not in assignments:
                pod = self._pods[name]
                free[pod.cards_per_node, pod.active].append(name)
        for choices in free.values():
            choices.sort(key=lambda pod: -sum(host in healthy for host in candidates[pod]))
        for name, indices in groups.items():
            if name not in assignments:
                source = self._pods[name]
                choices = free[source.cards_per_node, len(indices)]
                if not choices:
                    return None
                assignments[name] = {choices.pop(0): len(indices)}
        return assign_hosts(groups, previous, self._owner, candidates, healthy, assignments)

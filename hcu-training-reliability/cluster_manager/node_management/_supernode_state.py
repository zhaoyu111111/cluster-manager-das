# Copyright (c) 2026 Hygon Information Technology Co., Ltd.
# SPDX-License-Identifier: Apache-2.0
"""Persist rank order together with the logical groups that own those ranks."""

import json
from dataclasses import asdict, dataclass

from cluster_manager.utils.file_utils import atomic_text_file


@dataclass
class GroupPlacement:
    hosts: list[str]
    slots: int
    groups: dict[str, list[int]]

    def split_groups(self, topology):
        result = {}
        for group, positions in self.groups.items():
            by_pod = {}
            for position in positions:
                pod = topology.pod_name(self.hosts[position])
                by_pod.setdefault(pod, []).append(position)
            if len(by_pod) > 1:
                result[group] = by_pod
        return result


def read_placements(path, topology):
    """Validate saved groups and any outstanding warning against the confirmed ranks."""
    with path.open(encoding="utf-8") as stream:
        record = json.load(stream)
    if not isinstance(record, dict) or record.get("version") != 1:
        raise ValueError(f"Unsupported supernode placement format in {path}")

    def placement(key):
        value = record[key]
        if value is None:
            return None
        if (not isinstance(value, dict) or not isinstance(value.get("hosts"), list)
                or not value["hosts"] or not all(isinstance(h, str) and h for h in value["hosts"])
                or type(value.get("slots")) is not int or value["slots"] < 1
                or not isinstance(value.get("groups"), dict) or not value["groups"]):
            raise ValueError(f"Invalid {key} placement in {path}")
        layout = GroupPlacement(value["hosts"], value["slots"], value["groups"])
        topology.validate_groups(layout.hosts, layout.slots, layout.groups)
        return layout

    confirmed, candidate = placement("confirmed"), placement("candidate")
    if confirmed and candidate and (candidate.slots != confirmed.slots or candidate.groups != confirmed.groups):
        raise ValueError(f"Candidate changes confirmed communication groups or slot width in {path}")
    pending = record.get("pending_split_alerts")
    split = confirmed.split_groups(topology) if confirmed else {}
    if not isinstance(pending, dict) or any(group not in split or split[group] != pods
                                            for group, pods in pending.items()):
        raise ValueError(f"Invalid pending split warnings in {path}")
    return confirmed, candidate, pending


def write_placements(path, confirmed, candidate, pending_split_alerts):
    with atomic_text_file(path) as stream:
        json.dump({
            "version": 1,
            "confirmed": asdict(confirmed) if confirmed else None,
            "candidate": asdict(candidate) if candidate else None,
            "pending_split_alerts": pending_split_alerts,
        }, stream, ensure_ascii=False)
        stream.write("\n")

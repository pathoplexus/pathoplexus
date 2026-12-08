#!/usr/bin/env python3
"""Fail if staging gets more resources than production.

Compares two `helm template` outputs: for every container in both, staging's
memory/CPU requests and limits and the object's replicas must not exceed
production's. A missing limit counts as unlimited, a missing request as the limit.

Usage: check_staging_resources.py staging-rendered.yaml production-rendered.yaml
"""

import math
import sys

import yaml
from kubernetes.utils import parse_quantity


def containers(path):
    """{(kind, name, container): (resources, replicas)} for every pod template."""
    found = {}
    for doc in yaml.safe_load_all(open(path)):
        if not doc or "spec" not in doc:
            continue
        spec = doc["spec"]
        pod = (spec.get("jobTemplate", {}).get("spec", spec)).get("template", {}).get("spec")
        if not pod:
            continue
        for c in pod.get("initContainers", []) + pod.get("containers", []):
            key = (doc["kind"], doc["metadata"]["name"], c["name"])
            found[key] = (c.get("resources") or {}, spec.get("replicas", 1))
    return found


def amount(resources, kind, resource):
    """(numeric value, value as written)."""
    limit = resources.get("limits", {}).get(resource)
    value = resources.get(kind, {}).get(resource, limit if kind == "requests" else None)
    if value is None:
        return (math.inf if kind == "limits" else 0), "unset"
    return parse_quantity(value), value


def main(staging_path, prod_path):
    staging, prod = containers(staging_path), containers(prod_path)
    problems = []
    for key in sorted(staging.keys() & prod.keys()):
        (s_res, s_replicas), (p_res, p_replicas) = staging[key], prod[key]
        name = "/".join(key)
        for kind in ("requests", "limits"):
            for resource in ("memory", "cpu"):
                (s, s_raw), (p, p_raw) = amount(s_res, kind, resource), amount(p_res, kind, resource)
                if s > p:
                    problems.append(f"{name}: {kind}.{resource} staging {s_raw} > production {p_raw}")
        replicas = f"{key[0]}/{key[1]}: replicas staging {s_replicas} > production {p_replicas}"
        if s_replicas > p_replicas and replicas not in problems:
            problems.append(replicas)

    if problems:
        print("Staging gets more resources than production:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    print(f"OK: staging <= production for all {len(staging.keys() & prod.keys())} shared containers.")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

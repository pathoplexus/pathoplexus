#!/usr/bin/env python3
"""Fail if staging's resources drift from production's.

Compares two `helm template` outputs. For every container in both:
- memory requests and limits must equal production's, so staging is packed
  onto nodes the same way and memory problems show up on staging first;
- CPU requests and limits must not exceed production's;
- the object's replicas must equal production's.
A missing limit counts as unlimited, a missing request as the limit.

Usage: python .github/scripts/check_staging_resources.py staging-rendered.yaml production-rendered.yaml
(dependencies: pip install -r .github/scripts/requirements.txt)
"""

import math
import re
import sys

import yaml

# Kubernetes quantity suffixes used for memory and CPU
SUFFIXES = {"": 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
            "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}


def parse_quantity(value):
    match = re.fullmatch(r"([0-9.]+)([A-Za-z]*)", str(value))
    if not match or match.group(2) not in SUFFIXES:
        raise ValueError(f"Unsupported resource quantity: {value!r}")
    return float(match.group(1)) * SUFFIXES[match.group(2)]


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
    if not staging.keys() & prod.keys():
        print("No containers found in both renders: did helm template fail?")
        return 1
    problems = []
    for key in sorted(staging.keys() & prod.keys()):
        (s_res, s_replicas), (p_res, p_replicas) = staging[key], prod[key]
        name = "/".join(key)
        for kind in ("requests", "limits"):
            (s, s_raw), (p, p_raw) = amount(s_res, kind, "memory"), amount(p_res, kind, "memory")
            if s != p:
                problems.append(f"{name}: {kind}.memory staging {s_raw} != production {p_raw}")
            (s, s_raw), (p, p_raw) = amount(s_res, kind, "cpu"), amount(p_res, kind, "cpu")
            if s > p:
                problems.append(f"{name}: {kind}.cpu staging {s_raw} > production {p_raw}")
        replicas = f"{key[0]}/{key[1]}: replicas staging {s_replicas} != production {p_replicas}"
        if s_replicas != p_replicas and replicas not in problems:
            problems.append(replicas)

    if problems:
        print("Staging resources differ from production:\n" + "\n".join(f"  - {p}" for p in problems))
        return 1
    print(f"OK: staging memory and replicas == production, CPU <= production, "
          f"for all {len(staging.keys() & prod.keys())} shared containers.")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))

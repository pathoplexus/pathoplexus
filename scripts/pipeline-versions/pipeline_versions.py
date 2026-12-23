#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.14"
# dependencies = ["PyYAML>=6.0", "pydantic>=2",
#                 # for the configFile model check, which imports the preprocessing
#                 # config module; these are its transitive imports at the pinned version.
#                 "requests", "unidecode", "pyjwt", "python-dateutil", "pytz", "pandas",
#                 "biopython"]
# ///
"""Manage preprocessing pipeline versions in loculus_values/values.yaml.

Four subcommands:

  status  Show each organism's pipeline versions, replicas, dataset tags and
          lineage keys.
  bump    Add the next pipeline version for an organism (keeps the current one running).
  prune   Drop superseded pipeline versions, keeping only the highest.
  check   Assert the invariants that a hand edit can silently violate. Meant for CI.

Why this exists
---------------
On 2026-08-05 a hand-written mpox bump re-declared ``configFile:`` under a second
pipeline entry without repeating ``segments:``. YAML merge keys are shallow, so the
segment list was dropped rather than inherited; the pipeline then aligned nothing,
could not emit an alignment error, "successfully" processed every entry, and was
promoted to current -- destroying clade/lineage/mutation data for all 17k mpox
records and deadlocking any future version bump.

``check`` catches that class of bug with no domain knowledge: it compares the
*resolved* configFile key sets across an organism's pipeline entries.

Editing model
-------------
All mutations are line splices against the original text. The file is parsed only to
locate blocks and to compute the resolved (merge-key-expanded) view. Round-tripping
the whole document through a YAML dumper is deliberately avoided: it normalises
sequence indentation, strips ``[ "a", "b" ]`` inner spacing, displaces end-of-line
comments, and -- worst -- silently relocates an anchor definition when the node
carrying it is deleted, rewriting distant parts of the document.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_VALUES = "loculus_values/values.yaml"
PREPRO_SRC = "preprocessing/nextclade/src"
LOCULUS_URL = "https://github.com/loculus-project/loculus.git"
# Config.nextclade_dataset_server's default in the preprocessing model.
DEFAULT_DATASET_SERVER = "https://data.clades.nextstrain.org/v3"

# Indentation of the organisms.<org>.preprocessing list items is read per organism:
# most organisms indent the dash under `preprocessing:` (6 spaces), some use the compact
# form (4). _parse() asserts the textual scan against the parsed document, so any other
# layout change surfaces as a hard error rather than a silent mis-edit.


def _anchor_re(anchor: str) -> str:
    """Matches an anchor *definition* on a line whose position the scanner supplied."""
    return rf"(?<![\w*])&{re.escape(anchor)}(?=\s|$)"


class Problem(Exception):
    """A condition the tool refuses to guess its way through."""


# --------------------------------------------------------------------------- model


@dataclass
class Item:
    """One entry of an organism's ``preprocessing:`` list, located textually."""

    start: int  # 0-based, inclusive: the "- " line
    end: int  # 0-based, exclusive
    indent: int  # column of the "- "
    versions: list[int]
    version_key_line: int | None  # line of "version:"
    version_value_lines: list[int]  # lines of the "- N" entries, parallel to versions
    replicas: int | None
    replicas_line: int | None
    anchor: str | None  # "&name" defined on this item
    merge_alias: str | None  # "<<: *name" at the item's top level
    merge_alias_line: int | None  # line carrying it
    has_own_config_file: bool

    @property
    def key_indent(self) -> int:
        """Column of the entry's own keys (`version:`, `configFile:`, ...)."""
        return self.indent + 2

    @property
    def max_version(self) -> int:
        return max(self.versions)


@dataclass
class LineageField:
    """A metadata field carrying a lineageSystem, and how the pipeline fills it.

    The lineage values SILO must be able to resolve are whatever nextclade can assign,
    so the field's own preprocessing spec is what says which artifact to look at:
    `inputs.input` names the path into the nextclade output, and the segment the chart
    passes as `args.segment` decides which dataset produced it
    (`_preprocessingFromValues.tpl`: `$segment = .relatesToSegment`).
    """

    name: str
    system: str
    input: str | None  # preprocessing.inputs.input, e.g. "nextclade.clade"
    segments: list[str] | None  # None = whichever segments the entry declares
    reference: str | None  # preprocessing.args.reference, when it pins one


@dataclass
class Organism:
    name: str
    prepro_key_line: int  # line of "preprocessing:"
    prepro_end: int  # exclusive
    items: list[Item]
    lineage_fields: list[LineageField] = field(default_factory=list)

    @property
    def lineage_systems(self) -> list[str]:
        return sorted({f.system for f in self.lineage_fields})

    @property
    def versions(self) -> list[int]:
        return sorted(v for i in self.items for v in i.versions)

    @property
    def max_version(self) -> int:
        return max(self.versions)


@dataclass
class Anchors:
    """Every anchor and alias in the document, from PyYAML's own scanner.

    Taken from the token stream rather than matched with a regex: the scanner knows an
    `&` inside a quoted scalar is not an anchor, which matters here because the linkOut
    URLs are full of `&dataset-name=` query parameters.
    """

    defs: dict[str, int]  # name -> line it is defined on
    uses: dict[str, list[int]]  # name -> lines that alias it

    def unused(self) -> list[str]:
        return sorted(n for n in self.defs if not self.uses.get(n))


@dataclass
class Doc:
    path: Path
    lines: list[str]
    resolved: dict
    organisms: dict[str, Organism]
    # lineageSystemDefinitions: system -> version -> (line number, url)
    lineage: dict[str, dict[int, tuple[int, str]]]
    anchors: Anchors


# ------------------------------------------------------------------------ locating


def _anchors_in(doc: Doc, start: int, end: int) -> list[str]:
    """Anchor names defined between lines [start, end)."""
    return [n for n, line in doc.anchors.defs.items() if start <= line < end]


def _scan_anchors(text: str) -> Anchors:
    """Index anchor definitions and alias uses via PyYAML's scanner."""
    defs: dict[str, int] = {}
    uses: dict[str, list[int]] = {}
    for tok in yaml.scan(text):
        if isinstance(tok, yaml.tokens.AnchorToken):
            defs[tok.value] = tok.start_mark.line
        elif isinstance(tok, yaml.tokens.AliasToken):
            uses.setdefault(tok.value, []).append(tok.start_mark.line)
    return Anchors(defs=defs, uses=uses)


def _parse_item(lines: list[str], start: int, end: int, indent: int) -> Item:
    body = lines[start:end]
    key_indent = indent + 2

    versions: list[int] = []
    version_key_line: int | None = None
    version_value_lines: list[int] = []
    replicas: int | None = None
    replicas_line: int | None = None
    anchor: str | None = None
    merge_alias: str | None = None
    merge_alias_line: int | None = None
    has_own_config_file = False

    # An entry's anchor has to sit alone on the "- " line. `- &name key: value` is legal
    # YAML but binds the anchor to the *key scalar*, so the alias resolves to the string
    # "key" rather than the mapping -- usually with no error at all. check flags it.
    head = body[0][key_indent:]
    if m := re.match(r"^&(\w+)\s*$", head):
        anchor = m.group(1)
    elif m := re.match(r"^<<:\s*\*(\w+)\s*$", head):
        merge_alias, merge_alias_line = m.group(1), start

    for off, raw in enumerate(body):
        lineno = start + off
        # Normalise the "- " lead-in so the first line's key parses like the rest.
        text = raw
        if off == 0:
            text = " " * key_indent + head

        if (m2 := re.match(rf"^ {{{key_indent}}}<<:\s*\*(\w+)", text)) and merge_alias is None:
            merge_alias, merge_alias_line = m2.group(1), lineno
        if re.match(rf"^ {{{key_indent}}}configFile:", text):
            has_own_config_file = True
        if m := re.match(rf"^ {{{key_indent}}}replicas:\s*(\d+)\s*$", text):
            replicas, replicas_line = int(m.group(1)), lineno
        if m := re.match(rf"^ {{{key_indent}}}version:\s*(.*)$", text):
            version_key_line = lineno
            rest = m.group(1).strip()
            if m2 := re.match(r"^\[([^\]]*)\]$", rest):  # flow list
                versions = [int(x) for x in m2.group(1).replace(",", " ").split()]
                version_value_lines = [lineno] * len(versions)
            elif rest and rest.isdigit():  # scalar
                versions = [int(rest)]
                version_value_lines = [lineno]

    # Block-list versions: collect the "- N" lines that directly follow "version:".
    if version_key_line is not None and not versions:
        for off in range(version_key_line - start + 1, len(body)):
            text = body[off]
            if m := re.match(rf"^ {{{key_indent + 2}}}-\s*(\d+)\s*$", text):
                versions.append(int(m.group(1)))
                version_value_lines.append(start + off)
            else:
                break

    return Item(
        start=start,
        end=end,
        indent=indent,
        versions=versions,
        version_key_line=version_key_line,
        version_value_lines=version_value_lines,
        replicas=replicas,
        replicas_line=replicas_line,
        anchor=anchor,
        merge_alias=merge_alias,
        merge_alias_line=merge_alias_line,
        has_own_config_file=has_own_config_file,
    )


def _locate_organisms(lines: list[str], resolved: dict) -> dict[str, Organism]:
    organisms: dict[str, Organism] = {}
    in_organisms = False
    current: str | None = None

    for i, line in enumerate(lines):
        if re.match(r"^organisms:\s*$", line):
            in_organisms = True
            continue
        if not in_organisms:
            continue
        if line and not line[0].isspace() and not line.startswith("#"):
            break  # left the organisms block
        if m := re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line):
            current = m.group(1)
            continue
        if current and re.match(r"^    preprocessing:\s*$", line):
            organisms[current] = _locate_prepro(lines, current, i)

    for name, org in organisms.items():
        # Organisms declare their lineage system on a metadata field, and the field may
        # live in either the inherited `metadata` list or the per-organism `metadataAdd`.
        schema = resolved["organisms"][name].get("schema", {})
        fields: list[LineageField] = []
        for key in ("metadata", "metadataAdd"):
            for fld in schema.get(key) or []:
                if not isinstance(fld, dict) or not fld.get("lineageSystem"):
                    continue
                prepro = fld.get("preprocessing") or {}
                seg = fld.get("relatesToSegment")
                fields.append(
                    LineageField(
                        name=str(fld.get("name")),
                        system=fld["lineageSystem"],
                        input=(prepro.get("inputs") or {}).get("input"),
                        # `perSegment` fields are expanded to one field per segment, so
                        # like an unscoped field they cover all of them.
                        segments=[str(seg)] if seg and not fld.get("perSegment") else None,
                        reference=(prepro.get("args") or {}).get("reference"),
                    )
                )
        org.lineage_fields = fields
    return organisms


def _locate_prepro(lines: list[str], org: str, key_line: int) -> Organism:
    # The dash column comes from the first item: `preprocessing:` at 4, items at 6 or, in
    # the compact form YAML equally allows, at 4.
    key_col = _indent(lines[key_line])
    first = next(
        (
            j
            for j in range(key_line + 1, len(lines))
            if lines[j].strip() and not lines[j].lstrip().startswith("#")
        ),
        None,
    )
    m = re.match(r"^( *)- \S", lines[first]) if first is not None else None
    if m is None or len(m.group(1)) < key_col:
        raise Problem(
            f"{org}: expected the first line after 'preprocessing:' (line {key_line + 2}) to "
            f"start a list item ('- ' indented at least {key_col} spaces). The values.yaml "
            f"layout has changed; this tool needs updating before it is safe to use."
        )
    indent = len(m.group(1))

    # The list runs until a non-blank line left of the dash column, or a line at the dash
    # column that does not start a new item (the next key of a compact-form organism).
    end = len(lines)
    for j in range(key_line + 1, len(lines)):
        line = lines[j]
        if not line.strip():
            continue
        col = _indent(line)
        if col < indent or (col == indent and not line[col:].startswith(("- ", "#"))):
            end = j
            break

    starts = [j for j in range(key_line + 1, end) if re.match(rf"^ {{{indent}}}- \S", lines[j])]

    items: list[Item] = []
    for idx, start in enumerate(starts):
        stop = starts[idx + 1] if idx + 1 < len(starts) else end
        # Trim trailing blank lines out of the item's span.
        while stop > start + 1 and not lines[stop - 1].strip():
            stop -= 1
        items.append(_parse_item(lines, start, stop, indent))

    return Organism(name=org, prepro_key_line=key_line, prepro_end=end, items=items)


def _locate_lineage(lines: list[str]) -> dict[str, dict[int, tuple[int, str]]]:
    entries: dict[str, dict[int, tuple[int, str]]] = {}
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^lineageSystemDefinitions:\s*$", line):
            start = i
            break
    if start is None:
        return {}

    system: str | None = None
    for j in range(start + 1, len(lines)):
        line = lines[j]
        if not line.strip():
            continue
        if not line[0].isspace():
            break
        if m := re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line):
            system = m.group(1)
            entries[system] = {}
        elif system and (m := re.match(r"^    (\d+):\s*(\S+)\s*(?:#.*)?$", line)):
            entries[system][int(m.group(1))] = (j, m.group(2))
    return entries


def load(path: Path) -> Doc:
    return _parse(path, path.read_text())


def _reload(doc: Doc, lines: list[str]) -> Doc:
    """Re-derive a Doc from edited lines, without touching the filesystem."""
    return _parse(doc.path, "\n".join(lines))


def _parse(path: Path, text: str) -> Doc:
    lines = text.split("\n")
    resolved = yaml.safe_load(text)
    organisms = _locate_organisms(lines, resolved)

    # Cross-check the textual scan against the parsed document. If these disagree the
    # file's layout has drifted from what the line scanner assumes, and every edit
    # below would be unsafe.
    for name, org in organisms.items():
        parsed = resolved["organisms"][name].get("preprocessing", [])
        if len(parsed) != len(org.items):
            raise Problem(
                f"{name}: textual scan found {len(org.items)} pipeline "
                f"entries but the parser found {len(parsed)}. The values.yaml layout "
                f"has changed; this tool needs updating before it is safe to use."
            )
        for item, pitem in zip(org.items, parsed, strict=False):
            pv = pitem.get("version")
            pv = pv if isinstance(pv, list) else [pv]
            if not [v for v in pv if v is not None]:
                # Malformed config rather than a layout drift, so say that instead of
                # reporting a mismatch between two readings that both got it right.
                raise Problem(f"{name}: a pipeline entry declares no version.")
            if sorted(item.versions) != sorted(pv):
                raise Problem(
                    f"{name}: textual scan read versions {item.versions} but the "
                    f"parser read {pv}. Refusing to edit."
                )
    missing = set(resolved.get("organisms", {})) - set(organisms)
    if missing:
        raise Problem(f"organisms with no locatable preprocessing block: {sorted(missing)}")

    return Doc(
        path=path,
        lines=lines,
        resolved=resolved,
        organisms=organisms,
        lineage=_locate_lineage(lines),
        anchors=_scan_anchors(text),
    )


# ------------------------------------------------------------------------- editing


@dataclass
class Edit:
    """Replace lines [start, end) with `new`. Applied bottom-up."""

    start: int
    end: int
    new: list[str]
    note: str


def apply_edits(lines: list[str], edits: list[Edit]) -> list[str]:
    out = list(lines)
    for e in sorted(edits, key=lambda e: e.start, reverse=True):
        out[e.start : e.end] = e.new
    return out


def _camel(org: str) -> str:
    head, *rest = org.split("-")
    return head + "".join(p.capitalize() for p in rest)


def _resolved_entries(doc: Doc, org: str) -> list[dict]:
    return doc.resolved["organisms"][org].get("preprocessing", [])


def _config_signature(entry: dict) -> dict:
    """Everything about a pipeline entry that is not version or replicas."""
    return {k: v for k, v in entry.items() if k not in ("version", "replicas")}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _block_end(lines: list[str], key_line: int) -> int:
    """Exclusive end of the block owned by the key at `key_line`."""
    base = _indent(lines[key_line])
    for j in range(key_line + 1, len(lines)):
        if not lines[j].strip():
            continue
        if _indent(lines[j]) <= base:
            return j
    return len(lines)


@dataclass
class ScalarSeq:
    """A key whose value is a block sequence of scalars, e.g. a long `genes:` list."""

    key_line: int
    end: int  # exclusive
    key: str
    anchor: str | None

    @property
    def n_lines(self) -> int:
        return self.end - self.key_line


def _scalar_seqs(lines: list[str], start: int, end: int) -> list[ScalarSeq]:
    """Find every `key:` whose value is a flat block sequence of scalars in [start, end)."""
    found: list[ScalarSeq] = []
    for i in range(start, min(end, len(lines))):
        m = re.match(r"^(\s*)([\w-]+):\s*(?:&(\w+))?\s*$", lines[i])
        if not m:
            continue
        pad, key, anchor = m.group(1), m.group(2), m.group(3)
        stop = min(_block_end(lines, i), end)
        body = [l for l in lines[i + 1 : stop] if l.strip()]
        if not body:
            continue
        # Every line must be a scalar item at exactly one level in. Anything deeper
        # means nested maps, which we must never collapse behind an alias -- that is
        # where the per-version values (dataset tags) live.
        if all(re.match(rf"^{pad}  - \S", l) and not l.rstrip().endswith(":") for l in body):
            found.append(ScalarSeq(key_line=i, end=stop, key=key, anchor=anchor))
    return found


# ---------------------------------------------------------------------------- bump


DEFAULT_BUMP_REPLICAS = 3
# What bump writes as a lineage hierarchy URL when the one it would copy does not cover the
# new entry's datasets. It is a valid URI, which the chart's values schema requires, on the
# reserved .invalid domain that never resolves. helm template therefore still renders, and
# only check fails on it. bump prints the details and writes nothing else.
LINEAGE_TODO = "http://lineage-hierarchy-placeholder.invalid"


def _is_placeholder(url: str) -> bool:
    """True for bump's placeholder and any hand-edited variant of it: another scheme, a
    path, a trailing slash or different case. The host decides."""
    from urllib.parse import urlparse  # noqa: PLC0415  (only this helper needs it)

    return urlparse(url).hostname == urlparse(LINEAGE_TODO).hostname


# Duplicating a short list is clearer than an alias; only long ones earn an anchor.
DEFAULT_ANCHOR_THRESHOLD = 5


def plan_bump(
    doc: Doc,
    org_name: str,
    mode: str,
    replicas: int | None,
    threshold: int,
    update_datasets: bool = False,
    allow_triple_versions: bool = False,
) -> list[Edit]:
    org = doc.organisms[org_name]
    if not org.items:
        raise Problem(f"{org_name}: no active preprocessing entries")
    # The cycle is bump -> reprocess -> prune. A second bump before the prune stacks a
    # third version: three sets of pods, and a superseded version nobody meant to keep.
    if len(org.versions) > 1 and not allow_triple_versions:
        running = ", ".join(str(v) for v in org.versions)
        raise Problem(
            f"{org_name} runs {running}: prune first once {org.max_version} has finished "
            f"reprocessing (or pass --allow-triple-versions to stack another version on purpose)"
        )
    # A version stacked on purpose must be a self-contained expand entry. An inherit entry
    # merges the anchor of an entry that prune would remove. prune cannot re-point that
    # merge key and could never collapse the three versions again.
    if len(org.versions) > 1 and mode != "expand":
        raise Problem(
            f"{org_name}: stacking a third version needs --mode expand (or --expand-organisms "
            f"{org_name}), not --mode {mode}: prune could not collapse the result, because the "
            f"new {mode} entry would depend on an entry prune removes"
        )
    # Only expand writes the dataset references into the new entry, the one place a tag
    # can change without touching the entry being superseded.
    if update_datasets and mode != "expand":
        raise Problem(
            f"{org_name}: --update-datasets needs --mode expand (or --expand-organisms "
            f"{org_name}), not --mode {mode}"
        )

    new_version = org.max_version + 1
    target = max(org.items, key=lambda i: i.max_version)

    if mode == "append":
        edits = _bump_append(org_name, target, new_version)
    elif mode == "inherit":
        edits = _bump_inherit(doc, org_name, target, new_version, replicas)
    elif mode == "expand":
        edits = _bump_expand(doc, org_name, org, target, new_version, replicas, threshold, update_datasets)
    else:
        raise Problem(f"unknown bump mode {mode!r}")

    return edits + _plan_lineage_bump(doc, org, new_version)


def _bump_append(org_name: str, target: Item, new_version: int) -> list[Edit]:
    """Add the version to the existing entry's list.

    The chart expands a version list into one identical Deployment per version, so
    this is the right shape when nothing changes but the counter.
    """
    if target.version_key_line is None:
        raise Problem(f"{org_name}: the highest entry has no 'version:' key")
    if len(target.version_value_lines) != len(target.versions):
        raise Problem(f"{org_name}: 'version:' is not a block list")
    if target.version_value_lines and target.version_value_lines[0] != target.version_key_line:
        last = max(target.version_value_lines)
        return [
            Edit(
                last + 1,
                last + 1,
                [f"{' ' * (target.key_indent + 2)}- {new_version}"],
                f"{org_name}: version {new_version} appended to the existing entry",
            )
        ]
    return [
        Edit(
            target.version_key_line,
            target.version_key_line + 1,
            [f"{' ' * target.key_indent}version:"]
            + [f"{' ' * (target.key_indent + 2)}- {v}" for v in [*target.versions, new_version]],
            f"{org_name}: 'version:' rewritten as a block list, {new_version} added",
        )
    ]


def _ensure_anchor(doc: Doc, org_name: str, target: Item) -> tuple[str, list[Edit]]:
    """Give `target` an anchor if it has none, so a sibling entry can inherit from it."""
    if target.anchor:
        return target.anchor, []
    # An organism whose earlier entry already took the plain name (mpox mid-bump) needs a
    # distinct one, so qualify by version rather than fail.
    taken = _all_anchors(doc)
    anchor = f"{_camel(org_name)}Preprocessing"
    if anchor in taken:
        anchor = f"{anchor}V{target.max_version}"
    if anchor in taken:
        raise Problem(f"{org_name}: no free anchor name (tried '{anchor}')")
    head = doc.lines[target.start][target.key_indent :]
    return anchor, [
        Edit(
            target.start,
            target.start + 1,
            [f"{' ' * target.indent}- &{anchor}", f"{' ' * target.key_indent}{head}"],
            f"{org_name}: added anchor &{anchor} to the existing entry so the new one can inherit it",
        )
    ]


def _place(target: Item, block: list[str], org_name: str, new_version: int, n_replicas: int) -> list[Edit]:
    """Append the new entry after the current highest one.

    Only ever the tail: Deployment names embed the entry's index in the flattened version
    list, and that index is in the immutable matchLabels.
    """
    return [
        Edit(
            target.end,
            target.end,
            block,
            f"{org_name}: added entry for version {new_version}, replicas {n_replicas}",
        )
    ]


def _bump_inherit(
    doc: Doc, org_name: str, target: Item, new_version: int, replicas: int | None
) -> list[Edit]:
    """Second entry inheriting the current one's config wholesale. Minimal diff."""
    anchor, edits = _ensure_anchor(doc, org_name, target)
    n_replicas = replicas if replicas is not None else DEFAULT_BUMP_REPLICAS
    block = [
        f"{' ' * target.indent}- <<: *{anchor}",
        f"{' ' * target.key_indent}replicas: {n_replicas}",
        f"{' ' * target.key_indent}version:",
        f"{' ' * (target.key_indent + 2)}- {new_version}",
    ]
    return edits + _place(target, block, org_name, new_version, n_replicas)


def _bump_expand(
    doc: Doc,
    org_name: str,
    org: Organism,
    target: Item,
    new_version: int,
    replicas: int | None,
    threshold: int,
    update_datasets: bool = False,
) -> list[Edit]:
    """Second entry with a fully spelled-out configFile, ready to hand-edit.

    This is the shape a real bump needs: the reason to bump is usually a new nextclade
    dataset tag, and the old entry must keep the old tag. Re-declaring `configFile:`
    means it must repeat everything -- a merge key would replace, not deep-merge.

    Where possible the entry merges the *global* `*preprocessing` anchor rather than the
    organism's, so it does not depend on its sibling and prune can simply delete the old
    entry. Whether that substitution is safe is *computed*, not assumed -- a per-entry
    `image`, `args` or `dockerTag` would make the two differ -- and the caller separately
    asserts the resolved configs match.
    """
    lines = doc.lines
    merge_base, base_edits = _expand_merge_base(doc, org_name, org, target)
    cfg_line = None
    for item in reversed(org.items[: org.items.index(target) + 1]):
        for i in range(item.start, item.end):
            if re.match(rf"^ {{{item.key_indent}}}configFile:", lines[i]):
                cfg_line = i
                break
        if cfg_line is not None:
            break
    if cfg_line is None:
        raise Problem(f"{org_name}: no entry declares a 'configFile:' to copy")
    cfg_end = _block_end(lines, cfg_line)

    edits: list[Edit] = list(base_edits)
    taken = _all_anchors(doc)
    # Splice out long scalar lists (mpox's ~175 gene names) behind an alias. Short ones
    # are duplicated -- an alias saves nothing and costs a cross-entry dependency.
    replacements: list[tuple[int, int, str]] = []
    for seq in _scalar_seqs(lines, cfg_line, cfg_end):
        if seq.n_lines <= threshold:
            continue
        anchor = seq.anchor
        if anchor is None:
            anchor = f"{_camel(org_name)}{seq.key[:1].upper()}{seq.key[1:]}"
            if anchor in taken:
                anchor = f"{anchor}V{target.max_version}"
            if anchor in taken:
                raise Problem(f"{org_name}: no free anchor name (tried '{anchor}')")
            taken.add(anchor)
            pad = " " * _indent(lines[seq.key_line])
            edits.append(
                Edit(
                    seq.key_line,
                    seq.key_line + 1,
                    [f"{pad}{seq.key}: &{anchor}"],
                    f"{org_name}: anchored the {seq.n_lines - 1}-item '{seq.key}' list as "
                    f"&{anchor} instead of duplicating it",
                )
            )
        pad = " " * _indent(lines[seq.key_line])
        replacements.append((seq.key_line, seq.end, f"{pad}{seq.key}: *{anchor}"))

    cfg: list[str] = []
    i = cfg_line
    while i < cfg_end:
        hit = next((r for r in replacements if r[0] == i), None)
        if hit:
            cfg.append(hit[2])
            i = hit[1]
        else:
            # The copy must not redefine an anchor the source already defines. YAML
            # permits redefinition -- later aliases silently bind to the newer node --
            # so leaving one in would quietly change what any alias between the two
            # points at. Anything worth sharing was turned into an alias above.
            cfg.append(re.sub(r"\s*(?<![\w*])&\w+(?=\s|$)", "", lines[i]) or lines[i])
            i += 1

    notes: list[str] = []
    if update_datasets:
        server = (_resolved_entries(doc, org_name)[org.items.index(target)].get("configFile") or {}).get(
            "nextclade_dataset_server"
        ) or DEFAULT_DATASET_SERVER
        cfg, notes = _retag_to_newest(cfg, server, org_name)

    n_replicas = replicas if replicas is not None else DEFAULT_BUMP_REPLICAS
    block = [
        f"{' ' * target.indent}- <<: *{merge_base}",
        f"{' ' * target.key_indent}replicas: {n_replicas}",
        f"{' ' * target.key_indent}version:",
        f"{' ' * (target.key_indent + 2)}- {new_version}",
        *cfg,
    ]
    placed = _place(target, block, org_name, new_version, n_replicas)
    for note in notes:
        placed[0].note += f"\n    {note}"
    return edits + placed


def _retag_to_newest(cfg: list[str], server: str, org_name: str) -> tuple[list[str], list[str]]:
    """Point the new entry's dataset tags at the newest the server publishes.

    Only ever applied to the copy: the entry being superseded keeps the tag it has been
    processing with, which is the whole reason a bump makes a second entry. A reference
    that pinned nothing gets a tag added -- picking up the newest is the point, and
    leaving it unpinned would let the dataset move again straight away.
    """
    index_cache: dict[str, dict[str, set[str]]] = {}
    out: list[str] = []
    notes: list[str] = []
    dataset: str | None = None

    for line in cfg:
        if "nextclade_dataset_name" in line and not re.match(r"^\s*nextclade_dataset_name:\s*\S+\s*$", line):
            # A flow mapping (`- {name: r, nextclade_dataset_name: ...}`) or an inline
            # comment. Say so rather than leaving the tag quietly unchanged.
            notes.append(f"{org_name}: could not retag {line.strip()!r}; edit it by hand")
            out.append(line)
            continue
        if m := re.match(r"^\s*nextclade_dataset_name:\s*(\S+)\s*$", line):
            dataset = m.group(1).strip("\"'")
            out.append(line)
            continue
        if (m := re.match(r"^(\s*)nextclade_dataset_tag:\s*(\S+)\s*$", line)) and dataset:
            newest = _newest_tag(dataset, server, index_cache, notes, org_name)
            old = m.group(2).strip("\"'")
            if newest and newest != old:
                notes.append(f"{dataset}: {old} -> {newest}")
                out.append(f"{m.group(1)}nextclade_dataset_tag: {_plain_scalar(newest)}")
                continue
        out.append(line)

    # A reference that named a dataset but pinned no tag: add one, immediately after the
    # name so it reads the way every other entry does.
    final: list[str] = []
    for line in out:
        final.append(line)
        if m := re.match(r"^(\s*)nextclade_dataset_name:\s*(\S+)\s*$", line):
            idx = out.index(line)
            following = out[idx + 1] if idx + 1 < len(out) else ""
            if "nextclade_dataset_tag:" in following:
                continue
            ds = m.group(2).strip("\"'")
            newest = _newest_tag(ds, server, index_cache, notes, org_name)
            if newest:
                notes.append(f"{ds}: was unpinned -> {newest}")
                final.append(f"{m.group(1)}nextclade_dataset_tag: {_plain_scalar(newest)}")
    return final, notes


def _plain_scalar(value: str) -> str:
    """`value` unquoted, as every hand-written tag in values.yaml is -- unless YAML would
    then read it as something other than that string (a bare date, say)."""
    try:
        if yaml.safe_load(f"k: {value}") == {"k": value}:
            return value
    except yaml.YAMLError:
        pass
    return json.dumps(value)


def _newest_tag(
    dataset: str, server: str, cache: dict[str, dict[str, set[str]]], notes: list[str], org_name: str
) -> str | None:
    try:
        available = _dataset_index(server, cache)
    except Exception as exc:
        notes.append(f"could not read {server}/index.json ({exc}); tags left as they were")
        return None
    if dataset not in available:
        notes.append(f"{org_name}: {dataset} is not on {server}; tag left as it was")
        return None
    return max(available[dataset], default=None)


def _global_merge_gap(doc: Doc, org_name: str, org: Organism, item: Item, declared: set[str]) -> list[str]:
    """Keys `item` would lose by merging the global `*preprocessing` instead of a sibling.

    Empty means the two are interchangeable for this entry, so it can merge the global
    one and stop depending on its siblings -- which is what lets prune delete them.
    `declared` names the keys the entry supplies itself, where the merge base is moot.
    """
    resolved_item = _resolved_entries(doc, org_name)[org.items.index(item)]
    global_base = doc.resolved.get("defaultOrganismConfig", {}).get("preprocessing", [{}])[0]

    def residual(entry: dict) -> dict:
        return {k: v for k, v in entry.items() if k not in declared}

    mine, theirs = residual(resolved_item), residual(global_base)
    return sorted(k for k in set(mine) | set(theirs) if mine.get(k) != theirs.get(k))


def _expand_merge_base(doc: Doc, org_name: str, org: Organism, target: Item) -> tuple[str, list[Edit]]:
    """Choose what a flattened entry should merge from.

    Prefer the global `*preprocessing`: an entry merging that is independent of its
    siblings, so prune is a plain deletion. Only correct when the two agree on every key
    the new entry does not declare itself, so compare rather than assume and fall back to
    the sibling anchor when they differ.
    """
    # A flattened entry always writes its own version, replicas and configFile.
    differing = _global_merge_gap(doc, org_name, org, target, {"version", "replicas", "configFile"})
    if not differing:
        return "preprocessing", []

    anchor, edits = _ensure_anchor(doc, org_name, target)
    for e in edits:
        e.note += f" ({org_name} differs from the global *preprocessing in {differing})"
    return anchor, edits


def _plan_lineage_bump(doc: Doc, org: Organism, new_version: int) -> list[Edit]:
    """Add the new version key to lineageSystemDefinitions.

    SILO's import looks this up by exact pipeline version with no fallback, so a bump
    that forgets it takes the organism's lineage data down.
    """
    edits: list[Edit] = []
    for system in org.lineage_systems:
        block = doc.lineage.get(system)
        if block is None:
            raise Problem(
                f"{org.name}: schema declares lineageSystem '{system}' but "
                f"lineageSystemDefinitions has no such key"
            )
        if new_version in block:
            continue
        cur = max(block)
        line, url = block[cur]
        if _is_placeholder(url):
            raise Problem(
                f"{org.name}: lineageSystemDefinitions.{system}.{cur} is still the placeholder {url}; "
                f"put a covering hierarchy URL there before bumping again"
            )
        edits.append(
            Edit(
                line + 1,
                line + 1,
                [f"{' ' * _indent(doc.lines[line])}{new_version}: {url}"],
                f"{org.name}: lineageSystemDefinitions.{system}.{new_version} added (same URL as {cur})",
            )
        )
    return edits


def plan_lineage_todo(doc: Doc, organisms: list[str]) -> tuple[list[Edit], list[str], list[str]]:
    """After a bump: replace a copied hierarchy URL that does not cover the new entry.

    `doc` is the already-bumped document. For each organism, only its highest version is
    checked -- the entry the bump added, with whatever dataset tags it now carries. Where
    the copied hierarchy misses lineages those datasets can assign, the URL becomes the bare
    placeholder and the note says what is missing. check fails until someone publishes a
    hierarchy that covers them. Returns (edits, notes, errors). A coverage check that could
    not run keeps the URL, and its errors go back to the caller, which reports them even
    when the post-write check is skipped.
    """
    lineage_orgs = [o for o in organisms if doc.organisms[o].lineage_systems]
    newest = {o: doc.organisms[o].max_version for o in lineage_orgs}
    gaps, errors, _warnings = _coverage_gaps(doc, lineage_orgs, newest)
    edits: list[Edit] = []
    notes = [f"lineage coverage of the new version not checked, URL kept: {e}" for e in errors]
    done: set[tuple[str, int]] = set()
    for unit, missing in gaps:
        if (unit.system, unit.version) in done:
            continue
        if not missing:
            notes.append(
                f"{unit.organism}: lineageSystemDefinitions.{unit.system}.{unit.version} covers "
                f"the new entry's datasets; URL kept"
            )
            continue
        done.add((unit.system, unit.version))
        line, url = doc.lineage[unit.system][unit.version]
        edits.append(
            Edit(
                line,
                line + 1,
                [f"{' ' * _indent(doc.lines[line])}{unit.version}: {LINEAGE_TODO}"],
                f"{unit.system}.{unit.version}: lineage hierarchy URL not set. {url} misses "
                f"{len(missing)} lineage(s), e.g. {_examples(missing, 3)}",
            )
        )
    return edits, notes, errors


def _all_anchors(doc: Doc) -> set[str]:
    return set(doc.anchors.defs)


# --------------------------------------------------------------------------- prune


def plan_prune(doc: Doc, org_name: str) -> list[Edit]:
    """Drop every superseded pipeline version, keeping only the highest.

    Two collapses, chosen by whether the entries actually differ:

    * all entries share a config -- keep the first (it holds the anchors), renumber it
      to the surviving version, delete the rest. Its own `replicas` survives, which is
      the wanted "back down to steady state".
    * they differ -- the highest entry's config is the one that must survive, so the
      lower entries are deleted and any anchor they define that a survivor still
      aliases is relocated into the survivor.

    Either way the caller re-reads the file and asserts the surviving entry resolves to
    exactly what the highest entry resolved to before.
    """
    org = doc.organisms[org_name]
    if not org.items:
        raise Problem(f"{org_name}: no active preprocessing entries")

    keep_version = org.max_version
    edits: list[Edit] = []

    if len(org.versions) == 1:
        # Still fall through to the lineage sweep: a stale key can outlive the entry
        # that needed it (a prune that was skipped, or a hand edit), and nothing else
        # ever removes it.
        return _finish_prune(doc, org, edits, keep_version)

    if len(org.items) == 1:
        item = org.items[0]
        if len(set(item.version_value_lines)) != len(item.version_value_lines):
            raise Problem(f"{org_name}: 'version:' is not a block list")
        for version, ln in zip(item.versions, item.version_value_lines, strict=False):
            if version != keep_version:
                edits.append(Edit(ln, ln + 1, [], f"{org_name}: dropped version {version}"))
        return _finish_prune(doc, org, edits, keep_version)

    entries = _resolved_entries(doc, org_name)
    sigs = [_config_signature(e) for e in entries]
    uniform = all(yaml.safe_dump(s, sort_keys=True) == yaml.safe_dump(sigs[0], sort_keys=True) for s in sigs)

    if uniform:
        keep, doomed = org.items[0], org.items[1:]
        replicas_edit: list[Edit] = []
        note_extra = f", replicas stays {keep.replicas if keep.replicas is not None else 1}"
    else:
        keep, doomed = org.items[-1], org.items[:-1]
        # Reprocessing is over, so drop back to the steady-state replica count -- that of
        # the oldest entry, which is the one that was running before the bump raised it.
        # With the usual two entries this is the second-highest version. An oldest entry
        # with no `replicas:` line of its own inherits the count, so the survivor's line
        # goes rather than being rewritten; _verify asserts the resolved counts agree.
        steady = org.items[0]
        replicas_edit = []
        if keep.replicas_line is not None and keep.replicas != steady.replicas:
            steady_replicas = entries[0].get("replicas")
            replicas_edit = [
                Edit(
                    keep.replicas_line,
                    keep.replicas_line + 1,
                    [f"{' ' * keep.key_indent}replicas: {steady.replicas}"]
                    if steady.replicas is not None
                    else [],
                    f"{org_name}: replicas back to {steady_replicas} now reprocessing is done",
                )
            ]
        note_extra = ""
        rebase = _rebase_merge_key(doc, org_name, org, keep, doomed)
        edits += rebase
    edits += replicas_edit

    rewritten = {e.start for e in edits}
    for item in doomed:
        edits += _relocate_anchors(doc, org_name, item, keep, doomed, rewritten)
        edits.append(
            Edit(item.start, item.end, [], f"{org_name}: removed entry for version(s) {item.versions}")
        )

    if keep.max_version != keep_version or len(keep.versions) > 1:
        if keep.version_key_line is None:
            raise Problem(f"{org_name}: the surviving entry has no 'version:' key")
        first, last = min(keep.version_value_lines), max(keep.version_value_lines)
        edits.append(
            Edit(
                first,
                last + 1,
                [f"{' ' * (keep.key_indent + 2)}- {keep_version}"],
                f"{org_name}: surviving entry set to version {keep_version}{note_extra}",
            )
        )

    return _finish_prune(doc, org, edits, keep_version)


def _finish_prune(doc: Doc, org: Organism, edits: list[Edit], keep_version: int) -> list[Edit]:
    """Sweeps every prune path ends with, whichever collapse it took."""
    return edits + _plan_lineage_prune(doc, org, [keep_version])


def plan_strip_unused_anchors(doc: Doc, organisms: list[str]) -> list[Edit]:
    """Remove `&name` from an organism's entries when nothing aliases it.

    An anchor exists to be referenced. Prune removes the entries doing the referencing, so
    without this the file accumulates names with no referent -- and which ones survived was
    an accident of where the remaining text happened to sit, not a decision. `bump` adds an
    anchor back the moment one is needed, so keeping a spare buys nothing.

    Runs as a second pass over the already-edited file rather than alongside the other
    edits: whether an anchor is still aliased depends on what those edits did.
    """
    out: list[Edit] = []
    for name in organisms:
        org = doc.organisms[name]
        for item in org.items:
            for anchor in _anchors_in(doc, item.start, item.end):
                if doc.anchors.uses.get(anchor):
                    continue
                for i in range(item.start, item.end):
                    if not re.search(_anchor_re(anchor), doc.lines[i]):
                        continue
                    stripped = re.sub(_anchor_re(anchor) + r"\s*", "", doc.lines[i]).rstrip()
                    note = f"{name}: dropped unused anchor &{anchor}"
                    if stripped.endswith("-"):
                        # The anchor was alone on a `- ` line (`- &denguePreprocessing`).
                        # Deleting the line would orphan the mapping beneath it, so pull
                        # its first key up onto the dash -- the inverse of _ensure_anchor.
                        pad = stripped[: len(stripped) - len(stripped.lstrip())]
                        out.append(Edit(i, i + 2, [f"{pad}- {doc.lines[i + 1].lstrip()}"], note))
                    else:
                        out.append(Edit(i, i + 1, [stripped] if stripped else [], note))
    return out


def _rebase_merge_key(doc: Doc, org_name: str, org: Organism, keep: Item, doomed: list[Item]) -> list[Edit]:
    """Point the surviving entry's merge key at the global anchor instead of a sibling.

    An entry written `- <<: *mpoxPreprocessing` inherits from the *entry* prune is about
    to delete. Unlike a value alias, a merge key cannot be relocated -- there is nowhere
    to move a whole mapping to. But in practice all it is inheriting is what the global
    `*preprocessing` also provides (`image`, `args`), everything else being declared by
    the entry itself, so re-pointing it there makes the survivor self-contained.

    Only done when the two provably agree on every key the survivor does not declare;
    a per-entry `image`/`args`/`dockerTag` on the doomed entry would make them differ.
    """
    if keep.merge_alias is None:
        return []
    if not any(keep.merge_alias in _anchors_in(doc, d.start, d.end) for d in doomed):
        return []  # inherits from something that is not going away
    if keep.merge_alias_line is None:
        raise Problem(f"{org_name}: cannot locate the '<<: *{keep.merge_alias}' line")

    declared = {"version", "replicas"} | ({"configFile"} if keep.has_own_config_file else set())
    if differing := _global_merge_gap(doc, org_name, org, keep, declared):
        raise Problem(
            f"{org_name}: the surviving entry inherits {differing} from the entry being "
            f"removed via '<<: *{keep.merge_alias}', which the global *preprocessing does "
            f"not supply"
        )

    line = doc.lines[keep.merge_alias_line]
    return [
        Edit(
            keep.merge_alias_line,
            keep.merge_alias_line + 1,
            [line.replace(f"*{keep.merge_alias}", "*preprocessing")],
            f"{org_name}: surviving entry now inherits *preprocessing instead of "
            f"*{keep.merge_alias}, which is being removed",
        )
    ]


def _relocate_anchors(
    doc: Doc,
    org_name: str,
    doomed: Item,
    keep: Item,
    all_doomed: list[Item],
    rewritten: set[int] | None = None,
) -> list[Edit]:
    """Move anchor definitions out of a block being deleted into the surviving entry.

    A flattened entry aliases the long lists it did not duplicate (mpox's gene names),
    and those anchors are defined on the entry prune is about to remove. The definition
    is spliced into the first surviving alias site, re-indented to match it.

    Only aliases in text that will still exist afterwards count -- an alias inside
    another entry being removed in the same pass is not a reason to keep anything.
    """
    lines = doc.lines
    edits: list[Edit] = []
    # Lines whose alias another edit is already rewriting -- the merge-key rebase. They
    # are not uses that will survive, so they must not force a relocation.
    rewritten = rewritten or set()

    def doomed_line(i: int) -> bool:
        return any(d.start <= i < d.end for d in all_doomed)

    for anchor in _anchors_in(doc, doomed.start, doomed.end):
        users = [i for i in doc.anchors.uses.get(anchor, []) if not doomed_line(i) and i not in rewritten]
        if not users:
            continue

        src = next(
            (i for i in range(doomed.start, doomed.end) if re.search(_anchor_re(anchor), lines[i])),
            None,
        )
        if src is None:
            raise Problem(
                f"{org_name}: anchor &{anchor} is used outside the removed entry "
                f"but its definition could not be located"
            )

        dst = users[0]
        m = re.match(rf"^(\s*)([\w-]+):\s*\*{re.escape(anchor)}\s*$", lines[dst])
        if m is None or not (keep.start <= dst < keep.end):
            raise Problem(
                f"{org_name}: anchor &{anchor} is aliased at line {dst + 1} in a form this "
                f"tool cannot relocate ({lines[dst].strip()!r})"
            )
        # The value may be inline (`genes: &x [A, B]`), a block below, or both. Carry the
        # inline remainder verbatim; dropping it would silently null the key.
        inline_m = re.search(_anchor_re(anchor) + r"(.*)$", lines[src])
        inline = inline_m.group(1) if inline_m else ""
        src_end = _block_end(lines, src)
        shift = len(m.group(1)) - _indent(lines[src])
        body = [(" " * shift + l) if l.strip() else l for l in lines[src + 1 : src_end]]
        edits.append(
            Edit(
                dst,
                dst + 1,
                [f"{m.group(1)}{m.group(2)}: &{anchor}{inline}", *body],
                f"{org_name}: moved the &{anchor} definition into the surviving entry",
            )
        )
    return edits


def _plan_lineage_prune(doc: Doc, org: Organism, surviving: list[int]) -> list[Edit]:
    """Drop lineage keys for versions no pipeline entry will use after this prune.

    Keyed on the surviving version set rather than "below the highest": a stale key can
    sit above the current version, or be left behind by a prune that was skipped, and
    `< keep_version` misses both.
    """
    keep = set(surviving)
    edits: list[Edit] = []
    for system in org.lineage_systems:
        block = doc.lineage.get(system, {})
        for version, (line, _url) in block.items():
            if version not in keep:
                edits.append(
                    Edit(
                        line, line + 1, [], f"{org.name}: lineageSystemDefinitions.{system}.{version} removed"
                    )
                )
    return edits


# --------------------------------------------------------------------------- check


def run_check(
    doc: Doc,
    organisms: list[str],
    allow_empty_segments: bool,
    loculus: Path | None = None,
    skip_model_check: bool = False,
    skip_remote_checks: bool = False,
    verbosity: int = 1,
    allow_removed_keys: bool = False,
    allow_triple_versions: bool = False,
) -> int:
    errors: list[str] = []
    warnings: list[str] = []

    for name in organisms:
        org = doc.organisms[name]
        entries = _resolved_entries(doc, name)

        # 1. Duplicate versions. The chart's flattenPreprocessingVersions calls fail()
        #    on these, so this is a hard render error waiting to happen.
        seen: dict[int, int] = {}
        for idx, entry in enumerate(entries):
            vs = entry["version"] if isinstance(entry["version"], list) else [entry["version"]]
            for v in vs:
                if v in seen:
                    errors.append(f"{name}: version {v} declared by entries {seen[v]} and {idx}")
                seen[v] = idx

        # 2. The incident check. Merge keys are shallow, so re-declaring configFile
        #    under a newer entry silently drops any nested key you forget to repeat.
        #    Comparing resolved key sets catches that with no domain knowledge.
        #
        #    Deliberately asymmetric: only a *newer* entry missing a key an *older* one
        #    declares is an error. That is the incident's direction -- v27 lost the
        #    `segments` that v26 had. A newer entry *adding* a key is an ordinary config
        #    change (a new alignment_requirement, create_embl_file, ...) and is exactly
        #    what someone hand-editing a generated draft would do, so it must not fail CI.
        #    Entries are in ascending version order; check 4 enforces that.
        #
        #    Dropping a key on purpose -- reverting to the pipeline default is a real reason
        #    to bump -- needs --allow-removed-keys, which downgrades this to a warning. An
        #    entry without segments still fails check 3.
        # `or {}`, not a default: `configFile:` with nothing under it parses to None.
        keysets = [frozenset(e.get("configFile") or {}) for e in entries]
        for idx, (entry, ks) in enumerate(zip(entries, keysets, strict=False)):
            older = frozenset().union(*keysets[:idx]) if idx else frozenset()
            if lost := sorted(older - ks):
                (warnings if allow_removed_keys else errors).append(
                    f"{name}: entry {idx} (version {entry['version']}) is missing "
                    f"configFile key(s) {lost} that a lower-version entry declares. "
                    f"Pass --allow-removed-keys if that is intended."
                )

        # 3. An empty piece of the segment tree means the pipeline quietly does less,
        #    never that it fails. No segments sets alignment_requirement=NONE, so it
        #    aligns nothing, annotates nothing, and cannot emit an alignment error --
        #    that is the incident. A segment with no references names no dataset, so it
        #    is not aligned or annotated either. A reference with no genes produces no
        #    amino acid sequences. Each is silent data loss of the same kind.
        #
        #    The pipeline's own model cannot catch any of this: `references` and `genes`
        #    default to empty lists because loculus supports organisms that legitimately
        #    have none. Requiring them is PPX policy -- every PPX organism has both --
        #    so it has to be asserted here.
        if not allow_empty_segments:
            for idx, entry in enumerate(entries):
                where = f"{name}: entry {idx} (version {entry['version']})"
                segments = (entry.get("configFile") or {}).get("segments")
                if not segments:
                    errors.append(f"{where} has no segments.")
                    continue
                for segment in segments:
                    # Anything that is not a mapping is a shape error, which the model
                    # check reports with pydantic's own message and location.
                    if not isinstance(segment, dict):
                        continue
                    seg_name = segment.get("name", "?")
                    references = segment.get("references")
                    if not references:
                        errors.append(f"{where} segment {seg_name} has no references.")
                        continue
                    for reference in references:
                        if not isinstance(reference, dict):
                            continue
                        ref_name = reference.get("name", "?")
                        if not reference.get("nextclade_dataset_name"):
                            errors.append(
                                f"{where} segment {seg_name} reference {ref_name} names no "
                                f"nextclade_dataset_name."
                            )
                        if not reference.get("genes"):
                            errors.append(
                                f"{where} segment {seg_name} reference {ref_name} lists no genes, "
                                f"so it produces no amino acid sequences."
                            )

        # 4. Deployment and ConfigMap names embed the entry's index in the *flattened*
        #    version list (loculus-preprocessing-<org>-v<version>-<index>), and that
        #    index is also in the Deployment's matchLabels, which are immutable. If
        #    versions are not in ascending order, adding one lands mid-list and
        #    renumbers -- hence recreates -- every Deployment after it, including ones
        #    whose config did not change.
        flat = [v for e in entries for v in _vlist(e)]
        if flat != sorted(flat):
            errors.append(f"{name}: pipeline versions are declared out of order ({flat}).")

        # 4a. Steady state is one version, two while the newer reprocesses. A third means a
        #     prune was skipped: more pods, and a superseded version nobody meant to keep.
        if len(set(flat)) > 2:
            (warnings if allow_triple_versions else errors).append(
                f"{name}: declares {len(set(flat))} pipeline versions ({sorted(set(flat))}); at most "
                f"two are expected. Prune the superseded ones, or pass --allow-triple-versions."
            )

        # 5. SILO looks lineage definitions up by exact pipeline version, no fallback.
        #    This one fails at *import runtime*, not at helm template time -- the chart
        #    only fails if the lineage system name itself is absent, not a version key.
        #    So CI cannot catch it and this check is the only guard.
        for system in org.lineage_systems:
            if system not in doc.lineage:
                errors.append(
                    f"{name}: schema references lineageSystem '{system}' but "
                    f"lineageSystemDefinitions has no '{system}' key."
                )
                continue
            block = doc.lineage[system]
            for v in org.versions:
                if v not in block:
                    errors.append(
                        f"{name}: lineageSystemDefinitions.{system} has no entry for pipeline version {v}."
                    )
                elif _is_placeholder(block[v][1]):
                    # bump writes this when the copied hierarchy does not cover the new
                    # entry's datasets; SILO would fail to fetch it.
                    errors.append(f"{system}.{v}: lineage hierarchy URL not set ({block[v][1]})")
            # 6. A lineage key that no pipeline entry uses is a leftover.
            for v in sorted(block):
                if v not in org.versions:
                    warnings.append(
                        f"{name}: lineageSystemDefinitions.{system}.{v} is stale "
                        f"(no pipeline entry uses version {v})"
                    )

        # 8. An unpinned nextclade dataset. The pipeline version is meant to identify a
        #    config, but a reference with no `nextclade_dataset_tag` follows whatever
        #    nextclade currently serves, so the effective config can change underneath a
        #    version that never moved.
        for ref in _dataset_refs(entries):
            if not ref.get("nextclade_dataset_tag"):
                warnings.append(
                    f"{name}: version {ref.versions} segment {ref.segment} uses "
                    f"{ref.ref['nextclade_dataset_name']} with no nextclade_dataset_tag, "
                    f"so its dataset is not pinned to this pipeline version."
                )

        # 9. Anchors with no referent. An anchor exists to be aliased, so one that is not
        #    is either a leftover or a sign that the alias meant to use it went missing.
        for item in org.items:
            for anchor in _anchors_in(doc, item.start, item.end):
                if not doc.anchors.uses.get(anchor):
                    warnings.append(
                        f"{name}: anchor &{anchor} is defined but never aliased. "
                        f"Run `pipeline_versions.py prune` to remove it."
                    )
                # 10. `- &name key: value` binds the anchor to the key scalar, not the
                #    mapping, so the alias silently resolves to the string "key". The
                #    anchor has to be alone on the line.
                line = doc.lines[doc.anchors.defs[anchor]]
                if re.match(rf"^\s*- &{re.escape(anchor)}\s+\S", line):
                    errors.append(
                        f"{name}: anchor &{anchor} shares a line with a key "
                        f"({line.strip()!r}); it binds the key, not the entry. Put it on "
                        f"its own line."
                    )

    # 8a/8b. Validate each entry's own keys against the chart's values.schema.json, and
    #     its configFile against the preprocessing pipeline's own pydantic model. A key
    #     neither declares is dropped in silence -- pydantic ignores unknown fields, and
    #     values.schema.json sets additionalProperties: false on segments and references
    #     but not on configFile itself -- so it reads as configured while doing nothing.
    if not skip_model_check:
        try:
            note, model_errors = _validate_config_files(doc, organisms, loculus)
            if verbosity >= 1:
                print(note)
            errors += model_errors
        except Problem as exc:
            # Offline, most likely. The rest of check still runs and reports, but a check
            # that could not run is an error: not having checked must never read as a pass.
            errors.append(f"could not run the configFile model check: {exc}")

    # 8c-8e. Everything above is local. These two are not knowable from the file alone: a
    #     misspelled dataset name, or a tag that was never published, only shows up when
    #     preprocessing tries to fetch it.
    #
    # 11. And the only cross-artifact check: the lineage hierarchy SILO loads must define
    #     every lineage the nextclade dataset can assign. Both move on a bump and nothing
    #     forces them to move together.
    infos: list[str] = []
    if not skip_remote_checks:
        remote_errors, remote_warnings, remote_infos = _verify_remote(doc, organisms)
        errors += remote_errors
        warnings += remote_warnings
        infos += remote_infos

        coverage_errors, coverage_warnings = _verify_lineage_coverage(doc, organisms)
        errors += coverage_errors
        warnings += coverage_warnings

    errors = list(dict.fromkeys(errors))  # one dead server would otherwise repeat per reference
    if verbosity >= 2:
        for note in infos:
            print(f"info: {note}")
    if verbosity >= 1:
        for w in warnings:
            print(f"warning: {w}")
    for e in errors:
        print(f"ERROR: {e}", file=sys.stderr)

    tally = f"{len(errors)} error(s), {len(warnings)} warning(s), {len(infos)} info"
    skipped = _skipped(skip_model_check, skip_remote_checks)
    if errors:
        print(f"\nFAILED{skipped}: {tally}", file=sys.stderr)
        return 1
    if verbosity >= 1:
        print(f"\nOK{skipped}: {len(organisms)} organism(s) checked -- {tally}")
    return 0


def _skipped(skip_model_check: bool, skip_remote_checks: bool) -> str:
    """` (skipped: ...)` naming the checks a run left out, for its summary line; else ''.

    Names only what did not run. Describing what did ("structural checks only") would
    read as a complete result to anyone skimming for OK.
    """
    names = [n for n, s in (("remote checks", skip_remote_checks), ("model check", skip_model_check)) if s]
    return f" (skipped: {', '.join(names)})" if names else ""


# -------------------------------------------------------------------------- status


@dataclass
class Ref:
    """One nextclade dataset reference, with the entry and segment it belongs to."""

    versions: list[int]
    segment: str
    name: str
    config_file: dict
    ref: dict

    def get(self, key: str) -> str | None:
        """A reference's effective value, mirroring what the pipeline actually resolves.

        Only `nextclade_dataset_server` falls back to the configFile. The preprocessing
        Config model declares it and applies the fallback explicitly
        (`config.py: if ds.nextclade_dataset_server is None: ... = self.nextclade_dataset_server`),
        whereas the dataset is otherwise built from `reference.model_dump()` alone. Config
        has no `nextclade_dataset_tag` field, so one written at configFile level is
        silently dropped by pydantic. The configFile model check reports it.
        """
        if key in CONFIG_FALLBACK_KEYS:
            return self.ref.get(key) or self.config_file.get(key)
        return self.ref.get(key)


# configFile keys the preprocessing Config declares, which a reference inherits when it
# does not set its own.
CONFIG_FALLBACK_KEYS = frozenset({"nextclade_dataset_server"})


def pinned_loculus_version(repo: Path) -> str:
    """The loculus commit this pathoplexus checkout deploys."""
    m = re.search(r"^loculusVersion:\s*(\S+)", (repo / "pathoplexus_app" / "values.yaml").read_text(), re.M)
    if not m:
        raise Problem("could not read loculusVersion from pathoplexus_app/values.yaml")
    return m.group(1).strip('"')


def _fetch_loculus(ref: str) -> Path:
    """A local git dir containing `ref`, fetched on demand and cached between runs.

    Means `check` needs no setup and cannot be pointed at the wrong version: the commit
    comes from the pathoplexus checkout in hand. Only that one commit is fetched, into a
    bare repo -- `git archive` is all that is needed of it. Same approach as sync.sh.
    """
    cache = _cache_dir() / "loculus.git"
    if not (cache / "HEAD").exists():
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "--bare", "-q", str(cache)], check=True)

    have = subprocess.run(
        ["git", "-C", str(cache), "cat-file", "-e", f"{ref}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if have.returncode:
        fetched = subprocess.run(
            ["git", "-C", str(cache), "fetch", "--depth", "1", "-q", LOCULUS_URL, ref],
            capture_output=True,
            check=False,
        )
        if fetched.returncode:
            raise Problem(
                f"could not fetch loculus {ref[:9]} from {LOCULUS_URL}: "
                f"{fetched.stderr.decode().strip()}. Pass --loculus <checkout> to use a "
                f"local clone instead."
            )
    return cache


def _pipeline_config_model(loculus: Path | None, repo: Path):
    """Import the real pydantic Config from the loculus source PPX pins.

    PPX runs exactly one preprocessing pipeline, so the authority on what a configFile may
    contain is that pipeline's own model -- not a schema restated here, which would drift.
    Subclassing it with extra="forbid" turns pydantic's normal silence about unknown keys
    into the error we want: `Config` itself ignores them, which is how andv's misplaced
    `nextclade_dataset_tag` went unnoticed.

    The commit is extracted rather than read from the working tree, so validation is
    against the version actually pinned even if the checkout sits elsewhere.
    """
    ref = pinned_loculus_version(repo)
    loculus = loculus or _fetch_loculus(ref)

    tmp = tempfile.mkdtemp(prefix="prepro-model-")
    try:
        archive = subprocess.run(
            ["git", "-C", str(loculus), "archive", ref, PREPRO_SRC],
            capture_output=True,
            check=False,
        )
        if archive.returncode:
            raise Problem(
                f"could not read {PREPRO_SRC} at {ref} from {loculus}: {archive.stderr.decode().strip()}"
            )
        subprocess.run(["tar", "-x", "-C", tmp], input=archive.stdout, check=True)
        sys.path.insert(0, str(Path(tmp) / PREPRO_SRC))
        try:
            from loculus_preprocessing.config import Config, Reference, Segment  # noqa: PLC0415
        except ImportError as exc:
            raise Problem(
                f"could not import the preprocessing config model at {ref}: {exc}. "
                f"Its dependencies may have changed; add the missing one to this "
                f"script's PEP 723 header."
            ) from exc

        # Forbid extras on the nested models too, innermost first: a rebuilt outer model
        # bakes in the inner schema as it stood, so doing Config first would leave a
        # misspelled key inside `segments:` or `references:` silently ignored.
        for model in (Reference, Segment, Config):
            model.model_config["extra"] = "forbid"
            model.model_rebuild(force=True)
        return Config, ref
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _dataset_index(server: str, cache: dict[str, dict[str, set[str]]]) -> dict[str, set[str]]:
    """Dataset path -> available tags, from a nextclade dataset server's index.json."""
    import requests  # noqa: PLC0415  (only this code path needs it)

    if server not in cache:
        resp = requests.get(f"{server}/index.json", timeout=30)
        resp.raise_for_status()
        cache[server] = {
            ds["path"]: {v["tag"] for v in ds.get("versions", [])}
            for collection in resp.json().get("collections", [])
            for ds in collection.get("datasets", [])
        }
    return cache[server]


def _verify_remote(doc: Doc, organisms: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Check that every dataset and lineage definition the config names actually exists.

    A misspelled dataset name or a tag that was never published is a runtime failure the
    config cannot reveal on its own -- nothing local knows what the server holds.
    Returns (errors, warnings, infos): a missing dataset or tag is an error because
    preprocessing cannot run without it; anything that could not be fetched is an error
    too ("could not reach ..."), because not having checked must never read as a pass;
    and a pinned tag that is simply no longer the newest is information, not a
    problem -- staying on a known dataset is usually deliberate.
    """
    import requests  # noqa: PLC0415  (only this code path needs it)

    errors: list[str] = []
    warnings: list[str] = []
    infos: list[str] = []
    index_cache: dict[str, dict[str, set[str]]] = {}

    for name in organisms:
        declared = doc.organisms[name].versions
        latest = max(declared) if declared else None
        for ref in _dataset_refs(_resolved_entries(doc, name)):
            server = ref.get("nextclade_dataset_server") or DEFAULT_DATASET_SERVER
            dataset = ref.ref["nextclade_dataset_name"]
            where = f"{name}: version {ref.versions} segment {ref.segment}"
            try:
                available = _dataset_index(server, index_cache)
            except Exception as exc:
                errors.append(f"{where}: could not reach {server}/index.json ({exc})")
                continue
            if dataset not in available:
                errors.append(f"{where}: dataset {dataset} does not exist on {server}")
            elif tag := ref.get("nextclade_dataset_tag"):
                newest = max(available[dataset], default="none")
                if tag not in available[dataset]:
                    errors.append(
                        f"{where}: dataset {dataset} has no tag {tag} on {server} "
                        f"(newest available: {newest})"
                    )
                elif tag != newest and max(ref.versions) == latest:
                    # Only the latest version: a superseded entry pinning an older
                    # dataset is exactly what it is for. And not a problem even then --
                    # staying on a known dataset is usually deliberate.
                    infos.append(f"{where}: {dataset} is pinned to {tag}; {newest} is available")

    # One request per distinct URL, all at once: they are independent and there are as
    # many of them as there are organisms with a lineage system.
    where = {}
    for name in organisms:
        for system in doc.organisms[name].lineage_systems:
            for version, (_line, url) in sorted(doc.lineage.get(system, {}).items()):
                if not _is_placeholder(url):  # reported by check 5, nothing to fetch
                    where.setdefault(url, (name, system, version))

    def head(url: str) -> int:
        return requests.head(url, timeout=30, allow_redirects=True).status_code

    for url, status in _fetch_parallel(set(where), head).items():
        name, system, version = where[url]
        if isinstance(status, Exception):
            errors.append(
                f"{name}: could not reach lineageSystemDefinitions.{system}.{version} at {url} ({status})"
            )
        elif status >= 400:
            errors.append(f"{name}: lineageSystemDefinitions.{system}.{version} is {status} at {url}")
    return errors, warnings, infos


# --------------------------------------------------------- lineage/dataset coverage

# What a `nextclade.clade` input reads on the reference tree. Nextclade's clade call is
# the `clade_membership` node attribute; a custom node attribute is stored under its own
# name. Verified against the rsv-a and mpox datasets.
CLADE_ATTR = "clade_membership"
CUSTOM_ATTR_PREFIX = "nextclade.customNodeAttributes."


def _tree_attribute(input_path: str) -> str | None:
    """The reference-tree node attribute a metadata field's input reads, if any."""
    if input_path == "nextclade.clade":
        return CLADE_ATTR
    if input_path.startswith(CUSTOM_ATTR_PREFIX):
        return input_path[len(CUSTOM_ATTR_PREFIX) :]
    return None


def _cache_dir(*parts: str) -> Path:
    """A per-user cache directory, reused between runs.

    Per-user rather than under the shared temp dir: `check` imports Python from the
    loculus commit cached here, so nobody else may be able to plant it.
    """
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    path = base.joinpath("pathoplexus-pipeline-versions", *parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _tree_values(server: str, dataset: str, tag: str, attr: str) -> set[str]:
    """Every distinct value of `attr` on a nextclade dataset's reference tree.

    That is the set of assignments the dataset can produce: nextclade places a query on
    the tree and copies the attribute from the node it lands on, so nothing outside this
    set can ever come out.

    The tree file is named by `pathogen.json`'s `files.treeJson` -- it is not always
    `tree.json` (marburg's is `marburg_tree.json`).

    Only the extracted value set is cached, not the tree: a tag is immutable, so the
    result cannot go stale, and the trees themselves run to several MB. This helps
    repeated local runs only. The cache is under the user's home directory, which starts
    empty on every CI runner.
    """
    import requests  # noqa: PLC0415  (only this code path needs it)

    key = hashlib.sha256(f"{server}\n{dataset}\n{tag}\n{attr}".encode()).hexdigest()[:16]
    cached = _cache_dir("trees") / f"{key}.json"
    if cached.exists():
        return set(json.loads(cached.read_text()))

    base = f"{server}/{dataset}/{tag}"
    pathogen = requests.get(f"{base}/pathogen.json", timeout=60)
    pathogen.raise_for_status()
    tree_file = (pathogen.json().get("files") or {}).get("treeJson") or "tree.json"

    resp = requests.get(f"{base}/{tree_file}", timeout=120)
    resp.raise_for_status()

    values: set[str] = set()
    stack = [resp.json().get("tree") or {}]
    while stack:
        node = stack.pop()
        entry = node.get("node_attrs", {}).get(attr)
        if isinstance(entry, dict) and entry.get("value") is not None:
            values.add(str(entry["value"]))
        stack.extend(node.get("children") or [])

    cached.write_text(json.dumps(sorted(values)))
    return values


def _hierarchy_names(url: str) -> set[str]:
    """Every lineage name the SILO hierarchy defines, including aliases.

    Keys are stringified because YAML resolves some of them to other types -- mpox's
    hierarchy has a literal `None:` key, which parses to Python None.
    """
    import requests  # noqa: PLC0415  (only this code path needs it)

    resp = requests.get(url, timeout=60)
    resp.raise_for_status()
    hierarchy = yaml.safe_load(resp.text) or {}
    names = {str(k) for k in hierarchy}
    for value in hierarchy.values():
        names.update(str(a) for a in (value or {}).get("aliases") or [])
    return names


def _verify_lineage_coverage(doc: Doc, organisms: list[str]) -> tuple[list[str], list[str]]:
    """Assert the lineage hierarchy defines every lineage the dataset can assign.

    The only cross-artifact check here: everything else asks whether the config is
    internally coherent, this asks whether two independently maintained things agree.
    A bump moves both -- the nextclade dataset tag and the hierarchy URL -- and nothing
    forces them to move together.

    Direction matters. A hierarchy entry no dataset assigns is harmless; a lineage the
    dataset assigns but the hierarchy omits fails the SILO import, so it is an error.

    Checked for *every* declared version, not just the newest -- unlike the
    outdated-tag info, which is a preference. Each version pairs its own dataset tags
    with its own hierarchy URL, and a superseded-but-still-running version whose pairing
    is broken is a live failure, not a stale preference.
    """
    gaps, errors, warnings = _coverage_gaps(doc, organisms)
    for unit, missing in gaps:
        if missing:
            errors.append(
                f"{unit.organism}: version {unit.version} can assign {len(missing)} lineage(s) that "
                f"lineageSystemDefinitions.{unit.system}.{unit.version} does not define: "
                f"{_examples(missing)}. Its dataset and its hierarchy are out of step."
            )
    return errors, warnings


def _examples(names: list[str], n: int = 8) -> str:
    more = f" (+{len(names) - n} more)" if len(names) > n else ""
    return ", ".join(names[:n]) + more


def _coverage_gaps(
    doc: Doc, organisms: list[str], only_version: dict[str, int] | None = None
) -> tuple[list[tuple[_CoverageUnit, list[str]]], list[str], list[str]]:
    """Per (version, lineage system): the lineages the datasets can assign that the
    hierarchy does not define. Returns (gaps, errors, warnings).

    Only units whose trees and hierarchy could all be read appear in `gaps`; a fetch that
    failed is an error ("could not reach ..."), since coverage was then not checked.
    `only_version` restricts an organism to one version -- bump checks just the entry it
    adds.
    """
    units, errors, warnings = _coverage_units(doc, organisms)
    if only_version is not None:
        units = [u for u in units if only_version.get(u.organism) == u.version]
    trees = _fetch_parallel({t for unit in units for t in unit.trees}, lambda t: _tree_values(*t))
    hierarchies = _fetch_parallel({unit.url for unit in units}, _hierarchy_names)

    gaps: list[tuple[_CoverageUnit, list[str]]] = []
    for unit in units:
        assignable: set[str] = set()
        unresolved = False
        for tree in unit.trees:
            got = trees[tree]
            if isinstance(got, Exception):
                errors.append(
                    f"{unit.organism}: could not reach the reference tree for {tree[1]} at "
                    f"{tree[2]} ({got}); coverage not checked."
                )
                unresolved = True
            else:
                assignable |= got
        if unresolved:
            continue
        if not assignable:
            errors.append(
                f"{unit.organism}: no reference tree of version {unit.version} carries a value for "
                f"lineage system {unit.system}; coverage not checked."
            )
            continue

        defined = hierarchies[unit.url]
        if isinstance(defined, Exception):
            errors.append(f"{unit.organism}: could not reach {unit.url} ({defined}); coverage not checked.")
            continue
        gaps.append((unit, sorted(assignable - defined)))
    return gaps, errors, warnings


@dataclass(frozen=True)
class _CoverageUnit:
    """One (pipeline version, lineage system) pair and the trees it must be covered by."""

    organism: str
    system: str
    version: int
    url: str  # the hierarchy for this system at this version
    trees: tuple[tuple[str, str, str, str], ...]  # (server, dataset, tag, attribute)


def _coverage_units(doc: Doc, organisms: list[str]) -> tuple[list[_CoverageUnit], list[str], list[str]]:
    """Resolve what has to be compared, without fetching any of it.

    Kept separate so every tree and hierarchy can be fetched in one parallel batch: the
    trees are the slow part of `check` by an order of magnitude, and they are all
    independent. Returns (units, errors, warnings); a failed index fetch is an error.
    """
    units: list[_CoverageUnit] = []
    errors: list[str] = []
    warnings: list[str] = []
    index_cache: dict[str, dict[str, set[str]]] = {}

    for name in organisms:
        org = doc.organisms[name]
        if not org.lineage_fields:
            continue
        entries = _resolved_entries(doc, name)

        for fld in org.lineage_fields:
            attr = _tree_attribute(fld.input) if fld.input else None
            if attr is None:
                warnings.append(
                    f"{name}: metadata field {fld.name} carries lineageSystem {fld.system} "
                    f"but its preprocessing input is {fld.input!r}, which does not come "
                    f"from a nextclade reference tree; coverage not checked."
                )
                continue

            for entry in entries:
                config_file = entry.get("configFile") or {}
                segments = _mappings(config_file.get("segments"))
                if fld.segments is not None:
                    scoped = [s for s in segments if str(s.get("name")) in fld.segments]
                elif len(segments) <= 1:
                    scoped = segments
                else:
                    warnings.append(
                        f"{name}: metadata field {fld.name} names no relatesToSegment but "
                        f"the organism has {len(segments)} segments; coverage not checked."
                    )
                    continue

                trees = []
                for seg in scoped:
                    for ref in seg.get("references") or []:
                        dataset = ref.get("nextclade_dataset_name")
                        if not dataset or (fld.reference and ref.get("name") != fld.reference):
                            continue
                        server = (
                            ref.get("nextclade_dataset_server")
                            or config_file.get("nextclade_dataset_server")
                            or DEFAULT_DATASET_SERVER
                        )
                        tag = ref.get("nextclade_dataset_tag")
                        if not tag:
                            # Unpinned follows whatever the server currently serves,
                            # which is what the pipeline would pick up too.
                            try:
                                available = _dataset_index(server, index_cache).get(dataset)
                            except Exception as exc:
                                errors.append(f"{name}: could not reach {server}/index.json ({exc})")
                                continue
                            if not available:
                                continue  # missing dataset: already an error above
                            tag = max(available)
                        trees.append((server, dataset, tag, attr))

                for version in _vlist(entry):
                    located = doc.lineage.get(fld.system, {}).get(version)
                    # A missing key or a TODO placeholder is already an error (check 5).
                    if not located or _is_placeholder(located[1]):
                        continue
                    if trees:
                        units.append(_CoverageUnit(name, fld.system, version, located[1], tuple(trees)))
                    elif not errors:  # an unreachable index already explains the gap
                        errors.append(
                            f"{name}: metadata field {fld.name} (lineage system {fld.system}) matches no "
                            f"nextclade dataset in version {version} -- check relatesToSegment and the "
                            f"reference name; coverage not checked."
                        )
    return units, errors, warnings


def _fetch_parallel(keys, fetch):
    """Run `fetch` over distinct keys concurrently, returning results or the exception.

    Network-bound and independent, so threads are enough; a failure belongs to its own
    key rather than aborting the batch.
    """
    if not keys:
        return {}

    def attempt(key):
        try:
            return fetch(key)
        except Exception as exc:  # reported against the key that produced it
            return exc

    keys = sorted(keys)
    with ThreadPoolExecutor(max_workers=min(8, len(keys))) as pool:
        return dict(zip(keys, pool.map(attempt, keys), strict=True))


VALUES_SCHEMA = "kubernetes/loculus/values.schema.json"


def _entry_keys(loculus: Path | None, repo: Path) -> set[str]:
    """The keys a preprocessing entry may carry, from the chart's own values.schema.json.

    Read rather than restated so it cannot drift. `helm template` does enforce this --
    the schema sets `additionalProperties: false` -- but only in the per-environment
    render job, and its message does not say which organism. Checking it here names the
    organism and the key, and does not depend on that job running.
    """
    ref = pinned_loculus_version(repo)
    loculus = loculus or _fetch_loculus(ref)
    shown = subprocess.run(
        ["git", "-C", str(loculus), "show", f"{ref}:{VALUES_SCHEMA}"],
        capture_output=True,
        check=False,
    )
    if shown.returncode:
        raise Problem(f"could not read {VALUES_SCHEMA} at {ref}: {shown.stderr.decode().strip()}")
    try:
        schema = json.loads(shown.stdout)
        return set(schema["definitions"]["organism"]["properties"]["preprocessing"]["items"]["properties"])
    except (KeyError, ValueError) as exc:
        raise Problem(f"could not locate the preprocessing entry schema in {VALUES_SCHEMA}: {exc}") from exc


def _validate_config_files(doc: Doc, organisms: list[str], loculus: Path | None) -> tuple[str, list[str]]:
    """Run each organism's configFile through the pipeline's own model.

    Everything it reports is an error, unknown keys included. A key the model does not
    declare is not a style question: pydantic drops it, so the config reads as
    configured while doing nothing -- which is how andv came to run unpinned for six
    months. The sustainable version of this check lives upstream, as `extra="forbid"`
    on `Config`/`Segment`/`Reference` in loculus, where it would fail at pipeline
    startup for every instance instead of being forced on from here.
    """
    from pydantic import ValidationError  # noqa: PLC0415  (only this code path needs it)

    # The pinned loculusVersion belongs to the repo this script ships in, not to
    # whichever values file is being checked -- which may be a fixture in a tmpdir.
    repo = Path(__file__).parents[2]
    model, ref = _pipeline_config_model(loculus, repo)
    allowed = _entry_keys(loculus, repo)
    errors: list[str] = []
    for name in organisms:
        for idx, entry in enumerate(_resolved_entries(doc, name)):
            # A misspelled entry key is dropped in silence and the entry runs on the
            # inherited defaults -- `configFiles:` reads as a configured pipeline that
            # has no config.
            if unknown := sorted(set(entry) - allowed):
                errors.append(
                    f"{name}: entry {idx} (version {entry.get('version')}) has unknown "
                    f"preprocessing key(s) {unknown}; a preprocessing entry may carry "
                    f"{sorted(allowed)}."
                )
            try:
                model(**(entry.get("configFile") or {}))
            except ValidationError as exc:
                for err in exc.errors():
                    where = ".".join(str(p) for p in err["loc"])
                    errors.append(
                        f"{name}: entry {idx} (version {entry['version']}) configFile.{where}: {err['msg']}"
                    )
    return f"validated against the preprocessing config model at loculus {ref[:9]}", errors


def _mappings(value) -> list[dict]:
    """The mapping items of a YAML list, skipping anything of another shape.

    `segments:` and `references:` are lists of mappings, but a hand edit can leave a
    bare scalar in one. That is a shape error, reported once by the model check; every
    other reader must not crash on it before the diagnosis is printed.
    """
    return [item for item in (value or []) if isinstance(item, dict)]


def _dataset_refs(entries: list[dict]) -> list[Ref]:
    """Every reference that names a nextclade dataset, across an organism's entries."""
    out = []
    for entry in entries:
        cf = entry.get("configFile") or {}
        # Malformed shapes are reported by the model check; every other reader of the
        # tree just skips them, so a broken file still gets a diagnosis rather than a
        # traceback.
        for seg in _mappings(cf.get("segments")):
            for ref in _mappings(seg.get("references")):
                if ref.get("nextclade_dataset_name"):
                    out.append(Ref(_vlist(entry), str(seg.get("name")), str(ref.get("name")), cf, ref))
    return out


def _describe(refs: list[Ref], key: str, missing: str = "-") -> str:
    """One cell's worth of a per-reference value, labelled only by what actually varies.

    An organism can have several entries (versions) and several segments, each pinning its
    own dataset. Listing bare values would not say which is which; labelling everything
    when they all agree is noise. So: collapse when identical, otherwise prefix with
    whichever of version and segment distinguishes them.
    """
    if not refs:
        return missing
    values = [r.get(key) or missing for r in refs]
    if len(set(values)) == 1:
        return values[0]

    # Label by whichever of segment and reference name distinguishes them: cchf has three
    # segments each with one reference, dengue one segment with four references.
    many_segments = len({r.segment for r in refs}) > 1
    grouped: dict[str, list[tuple[Ref, str]]] = {}
    for r, value in zip(refs, values, strict=True):
        grouped.setdefault(r.segment if many_segments else r.name, []).append((r, value))

    cells = []
    for label, members in grouped.items():
        # Add the version only where it is what differs -- a dataset name that is the same
        # in every version does not need one prefix per version.
        if len({v for _, v in members}) == 1:
            cells.append(f"{label}:{members[0][1]}")
        else:
            cells += [f"v{','.join(map(str, r.versions))}/{label}:{v}" for r, v in members]
    return ",".join(cells)


def _lineage_urls(doc: Doc, org: Organism) -> str:
    """What SILO will actually load, which is the point of the entry -- not its key.

    Every version of a system points at the same URL today, so collapse them; if they
    ever diverge, show each. Shown in full: it is the thing you want to open or paste.
    """
    out = []
    for system in org.lineage_systems:
        urls = list(dict.fromkeys(url for _, url in doc.lineage.get(system, {}).values()))
        joined = ",".join(urls) or "MISSING"
        out.append(joined if len(org.lineage_systems) == 1 else f"{system}={joined}")
    return ",".join(out) or "-"


@dataclass
class StatusRow:
    """Everything a status column might need about one organism."""

    doc: Doc
    org: Organism
    entries: list[dict]  # resolved pipeline entries
    refs: list[Ref]  # every nextclade reference across those entries

    def config(self, key: str) -> str:
        """Distinct values of a configFile key across the entries."""
        seen = dict.fromkeys(
            str(e.get("configFile", {}).get(key)) for e in self.entries if e.get("configFile", {}).get(key)
        )
        return ",".join(seen) or "-"


# `entries` is the number of items in the organism's `preprocessing:` list -- what
# distinguishes one entry serving several versions (identical config) from several
# entries (possibly differing configs).
STATUS_COLUMNS: dict[str, Callable[[StatusRow], str]] = {
    "organism": lambda c: c.org.name,
    "versions": lambda c: ",".join(map(str, c.org.versions)),
    "replicas": lambda c: ",".join(str(i.replicas if i.replicas is not None else 1) for i in c.org.items),
    "entries": lambda c: str(len(c.org.items)),
    "nextcladeDatasetTag": lambda c: _describe(c.refs, "nextclade_dataset_tag", "unpinned"),
    "lineageDefinitions": lambda c: _lineage_urls(c.doc, c.org),
    # Not shown by default -- useful for spot-checking what a pipeline actually pulls.
    "datasetName": lambda c: _describe(c.refs, "nextclade_dataset_name"),
    "datasetServer": lambda c: _describe(c.refs, "nextclade_dataset_server", "(nextclade default)"),
    "segments": lambda c: ",".join(dict.fromkeys(r.segment for r in c.refs)) or "-",
    "minimizerUrl": lambda c: c.config("minimizer_url"),
    "batchSize": lambda c: c.config("batch_size"),
    "alignmentRequirement": lambda c: c.config("alignment_requirement"),
    "image": lambda c: ",".join(dict.fromkeys(str(e.get("image")) for e in c.entries)),
}

DEFAULT_STATUS_COLUMNS = (
    "organism",
    "versions",
    "replicas",
    "nextcladeDatasetTag",
    "lineageDefinitions",
)


def run_status(doc: Doc, organisms: list[str], extra: str | None = None) -> int:
    headers = list(DEFAULT_STATUS_COLUMNS)
    requested = [c.strip() for c in (extra or "").split(",") if c.strip()]
    if "all" in requested:
        requested = [c for c in STATUS_COLUMNS if c not in headers]
    for col in requested:
        if col not in STATUS_COLUMNS:
            raise Problem(f"unknown column {col!r}. Available: {sorted(STATUS_COLUMNS)}")
        if col not in headers:
            headers.append(col)

    rows = []
    for name in organisms:
        entries = _resolved_entries(doc, name)
        ctx = StatusRow(doc, doc.organisms[name], entries, _dataset_refs(entries))
        rows.append(tuple(STATUS_COLUMNS[c](ctx) for c in headers))

    widths = [max(len(str(r[i])) for r in [tuple(headers), *rows]) for i in range(len(headers))]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print(fmt.format(*("-" * w for w in widths)))
    for row in rows:
        print(fmt.format(*row))
    return 0


# ----------------------------------------------------------------------------- cli


def _selected(doc: Doc, arg: str | None) -> list[str]:
    if not arg:
        return sorted(doc.organisms)
    wanted = [o.strip() for o in arg.split(",") if o.strip()]
    if unknown := [o for o in wanted if o not in doc.organisms]:
        raise Problem(f"unknown organism(s): {unknown}. Known: {sorted(doc.organisms)}")
    return wanted


def _without_dataset_tags(value):
    """Strip nextclade_dataset_tag wherever it appears, for comparisons that allow it."""
    if isinstance(value, dict):
        return {k: _without_dataset_tags(v) for k, v in value.items() if k != "nextclade_dataset_tag"}
    if isinstance(value, list):
        return [_without_dataset_tags(v) for v in value]
    return value


def _verify(
    before: Doc, after: Doc, organisms: list[str], cmd: str, ignore_dataset_tags: bool = False
) -> list[str]:
    """Post-condition: the config that survives must be the one that was meant to.

    This is what makes the textual splices (and the anchor relocation in particular)
    trustworthy -- it compares fully resolved configs, so a mis-moved anchor or a
    dropped nested key shows up as a mismatch rather than shipping.
    """
    problems: list[str] = []
    for name in organisms:
        old = _resolved_entries(before, name)
        new_entries = _resolved_entries(after, name)
        if not old or not new_entries:
            continue
        if cmd == "prune":
            want = _config_signature(max(old, key=lambda e: max(_vlist(e))))
            got = _config_signature(new_entries[-1])
            if want != got:
                problems.append(
                    f"{name}: after prune the surviving entry does not resolve to the "
                    f"highest version's config"
                )
            # Steady state is what the oldest entry ran with before the bump raised it.
            if (want_replicas := old[0].get("replicas")) != (got_replicas := new_entries[-1].get("replicas")):
                problems.append(
                    f"{name}: after prune the surviving entry runs {got_replicas} replica(s), "
                    f"not the steady-state {want_replicas}"
                )
        elif len(new_entries) > len(old):
            want = _config_signature(max(old, key=lambda e: max(_vlist(e))))
            got = _config_signature(new_entries[-1])
            if ignore_dataset_tags:
                # --update-datasets changes them deliberately. Everything else must still
                # match, which is what this check is really guarding.
                want, got = _without_dataset_tags(want), _without_dataset_tags(got)
            if want != got:
                diff = sorted(k for k in set(want) | set(got) if want.get(k) != got.get(k))
                problems.append(
                    f"{name}: the new entry does not resolve to the same config as the "
                    f"entry it was generated from (differs in {diff})"
                )
    return problems


def _organism_view(doc: Doc, org: str) -> tuple:
    """What a bump or prune can change for one organism: its entries and lineage keys."""
    systems = doc.organisms[org].lineage_systems
    return (
        doc.resolved["organisms"][org].get("preprocessing"),
        {s: {v: u for v, (_line, u) in doc.lineage.get(s, {}).items()} for s in systems},
    )


def _vlist(entry: dict) -> list[int]:
    """`version` may be a scalar or a list; the chart flattens both."""
    v = entry["version"]
    return list(v) if isinstance(v, list) else [v]


def _emit(
    doc: Doc,
    new_lines: list[str],
    notes: list[str],
    dry_run: bool,
    organisms: list[str],
    cmd: str,
    ignore_dataset_tags: bool = False,
    allow_removed_keys: bool = False,
    skip_check: bool = False,
    skip_model_check: bool = False,
    skip_remote_checks: bool = False,
    loculus: Path | None = None,
    allow_triple_versions: bool = False,
    known_problems: list[str] | None = None,
) -> int:
    if not notes:
        print("nothing to do")
        return 0
    diff = difflib.unified_diff(
        doc.lines, new_lines, fromfile=str(doc.path), tofile=str(doc.path), lineterm="", n=2
    )
    print("\n".join(diff))
    print()
    for n in notes:
        print(f"  * {n}")

    text = "\n".join(new_lines)
    try:
        yaml.safe_load(text)
    except yaml.YAMLError as exc:
        print(f"\nrefusing to write: the result is not valid YAML: {exc}", file=sys.stderr)
        return 1

    # Verify before writing, so a bad transform never reaches the file.
    scratch = doc.path.with_name(doc.path.name + ".verify.tmp")
    try:
        scratch.write_text(text)
        after = load(scratch)
        problems = _verify(doc, after, organisms, cmd, ignore_dataset_tags)
    except Problem as exc:
        problems = [str(exc)]
    finally:
        scratch.unlink(missing_ok=True)

    if problems:
        for msg in problems:
            print(f"\nrefusing to write: {msg}", file=sys.stderr)
        return 1

    if dry_run:
        print("\n(dry run -- no changes written)")
    else:
        doc.path.write_text(text)
        print(f"\nwrote {doc.path}")

    # The full check runs by default over the organisms this run touched. "Copied verbatim"
    # is no guarantee because --update-datasets changes tags and a hand edit after an expand
    # bump can change anything. A dry run checks the result it would have written.
    if skip_check:
        print("not checked (--skip-check): run `check` before committing")
        for msg in known_problems or []:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1 if known_problems else 0
    # Only the organisms this run changed: an unrelated organism's unreachable server
    # should not make a prune of dengue report failure.
    touched = [o for o in organisms if _organism_view(doc, o) != _organism_view(after, o)]
    if not touched:
        return 0
    print()
    rc = run_check(
        after,
        touched,
        allow_empty_segments=False,
        loculus=loculus,
        skip_model_check=skip_model_check,
        skip_remote_checks=skip_remote_checks,
        allow_removed_keys=allow_removed_keys,
        allow_triple_versions=allow_triple_versions,
    )
    if rc:
        what = "the result would FAIL" if dry_run else "the written file FAILS"
        print(f"\n{what} check -- see the errors above", file=sys.stderr)
    return rc


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument(
        "--values",
        type=Path,
        default=Path(DEFAULT_VALUES),
        help=f"path to values.yaml (default: {DEFAULT_VALUES})",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--organisms", help="comma-separated; default: all")

    def skips(sp, post_write: bool):
        sp.add_argument(
            "--skip-model-check",
            action="store_true",
            help="do not validate configFile against the preprocessing pipeline's model",
        )
        sp.add_argument(
            "--skip-remote-checks",
            action="store_true",
            help="do not verify that nextclade datasets and lineage definition URLs exist, or "
            "that each lineage hierarchy covers its datasets"
            + (" (bump then keeps the copied lineage URL unchecked)" if post_write else ""),
        )
        if post_write:
            sp.add_argument(
                "--skip-check",
                action="store_true",
                help="do not run check over the result at all",
            )
            sp.add_argument(
                "--loculus",
                type=Path,
                help="path to an existing loculus checkout, for the model check",
            )

    def triple(sp):
        sp.add_argument(
            "--allow-triple-versions",
            action="store_true",
            help="allow an organism more than two pipeline versions: bump stacks another on "
            "one that already runs two, and check reports three or more as a warning",
        )

    def removed_keys(sp):
        sp.add_argument(
            "--allow-removed-keys",
            action="store_true",
            help="a newer entry dropping a configFile key an older one declares is a "
            "warning rather than an error -- for a bump that reverts a key to its default",
        )

    sp = sub.add_parser("status", help="show current pipeline versions")
    common(sp)
    sp.add_argument(
        "--columns",
        help="extra columns to append, comma-separated, or 'all'. Available: "
        + ", ".join(c for c in STATUS_COLUMNS if c not in DEFAULT_STATUS_COLUMNS),
    )

    sp = sub.add_parser("bump", help="add the next pipeline version, keeping the current one")
    common(sp)
    sp.add_argument(
        "--mode",
        choices=("inherit", "expand", "append"),
        default="inherit",
        help="inherit (default): a second entry that inherits the current "
        "config via a merge key -- minimal diff, for when only the version "
        "and replicas change. "
        "expand: a second entry with the configFile spelled out in full, "
        "ready to hand-edit (a new nextclade dataset tag, say). "
        "append: add the version to the existing entry's version list.",
    )
    sp.add_argument(
        "--expand-organisms",
        help="comma-separated organisms to bump with --mode expand, overriding "
        "--mode for those only. Must be within --organisms if that is given.",
    )
    sp.add_argument(
        "--replicas",
        type=int,
        default=None,
        help=f"replicas for the new entry (default: {DEFAULT_BUMP_REPLICAS})",
    )
    sp.add_argument(
        "--anchor-threshold",
        type=int,
        default=DEFAULT_ANCHOR_THRESHOLD,
        help="in expand mode, alias a scalar list rather than duplicating it "
        f"once it spans more than this many lines (default: {DEFAULT_ANCHOR_THRESHOLD})",
    )
    sp.add_argument(
        "--update-datasets",
        action="store_true",
        help="in expand mode, point the new entry's nextclade_dataset_tag at the newest "
        "the server publishes. The entry being superseded keeps its tag.",
    )
    sp.add_argument("--dry-run", action="store_true")
    removed_keys(sp)
    triple(sp)
    skips(sp, post_write=True)

    sp = sub.add_parser("prune", help="remove superseded pipeline versions")
    common(sp)
    sp.add_argument("--dry-run", action="store_true")
    removed_keys(sp)
    skips(sp, post_write=True)

    sp = sub.add_parser("check", help="assert config invariants (exit 1 on failure)")
    common(sp)
    sp.add_argument("--allow-empty-segments", action="store_true")
    removed_keys(sp)
    sp.add_argument("-q", "--quiet", action="store_true", help="errors only")
    sp.add_argument("-v", "--verbose", action="store_true", help="also show info, e.g. a newer dataset tag")
    sp.add_argument(
        "--loculus",
        type=Path,
        help="path to an existing loculus checkout. By default the pinned commit is "
        "fetched and cached automatically, so this is only needed offline.",
    )
    triple(sp)
    skips(sp, post_write=False)

    args = p.parse_args(argv)

    try:
        doc = load(args.values)
        organisms = _selected(doc, getattr(args, "organisms", None))

        if args.cmd == "status":
            return run_status(doc, organisms, args.columns)
        if args.cmd == "check":
            return run_check(
                doc,
                organisms,
                args.allow_empty_segments,
                args.loculus,
                args.skip_model_check,
                args.skip_remote_checks,
                verbosity=0 if args.quiet else 2 if args.verbose else 1,
                allow_removed_keys=args.allow_removed_keys,
                allow_triple_versions=args.allow_triple_versions,
            )

        expand_only: list[str] = []
        if args.cmd == "bump" and args.expand_organisms:
            expand_only = [o.strip() for o in args.expand_organisms.split(",") if o.strip()]
            if outside := [o for o in expand_only if o not in organisms]:
                raise Problem(f"--expand-organisms names {outside}, which --organisms does not include")

        # Collect every organism's problem before reporting, so one run tells you about
        # all of them -- but if there is any, write nothing at all. Applying the rest
        # would leave a half-done state that is easy not to notice, and a partial run is
        # what made stale lineage keys linger unexplained. Scope with --organisms to
        # proceed with the ones that do work.
        edits: list[Edit] = []
        problems: list[str] = []
        bump_problems: list[str] = []
        for name in organisms:
            try:
                if args.cmd == "bump":
                    mode = "expand" if name in expand_only else args.mode
                    edits += plan_bump(
                        doc,
                        name,
                        mode,
                        args.replicas,
                        args.anchor_threshold,
                        args.update_datasets,
                        args.allow_triple_versions,
                    )
                else:
                    edits += plan_prune(doc, name)
            except Problem as exc:
                problems.append(str(exc))

        if problems:
            for msg in problems:
                print(f"error: {msg}", file=sys.stderr)
            print(
                f"\nnothing was written. {len(problems)} of {len(organisms)} organism(s) "
                f"could not be handled; re-run with --organisms to exclude them.",
                file=sys.stderr,
            )
            return 1

        new_lines = apply_edits(doc.lines, edits)
        notes = [e.note for e in sorted(edits, key=lambda e: e.start)]

        if args.cmd == "prune":
            # Whether an anchor is still aliased depends on what the edits above did, so
            # this has to see the result rather than the original. Re-plan against the
            # edited text, then apply on top.
            after, extra_notes = _reload(doc, new_lines), []
            strip = plan_strip_unused_anchors(after, organisms)
            if strip:
                new_lines = apply_edits(after.lines, strip)
                extra_notes = [e.note for e in sorted(strip, key=lambda e: e.start)]
            notes += extra_notes

        if args.cmd == "bump" and edits:
            # Check the copied hierarchy against the new entry's datasets now, while the
            # placeholder can still go into the diff the user is about to read.
            if args.skip_remote_checks:
                notes.append("lineage coverage of the new versions not checked (--skip-remote-checks)")
            else:
                after = _reload(doc, new_lines)
                todo, todo_notes, todo_errors = plan_lineage_todo(after, organisms)
                if todo:
                    new_lines = apply_edits(after.lines, todo)
                notes += [e.note for e in todo] + todo_notes
                # Must fail even under --skip-check: the result is known to be unverified
                # or known to need a hierarchy that does not exist yet.
                bump_problems = todo_errors + [
                    f"{e.note.split(':', 1)[0]}: lineage hierarchy URL not set ({LINEAGE_TODO})" for e in todo
                ]

        if not edits and not notes:
            print("nothing to do")
            return 0

        return _emit(
            doc,
            new_lines,
            notes,
            args.dry_run,
            organisms,
            args.cmd,
            ignore_dataset_tags=getattr(args, "update_datasets", False),
            allow_removed_keys=args.allow_removed_keys,
            skip_check=args.skip_check,
            skip_model_check=args.skip_model_check,
            skip_remote_checks=args.skip_remote_checks,
            loculus=args.loculus,
            allow_triple_versions=getattr(args, "allow_triple_versions", False),
            known_problems=bump_problems,
        )

    except Problem as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

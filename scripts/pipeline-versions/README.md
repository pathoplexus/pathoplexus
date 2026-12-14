# pipeline-versions

Manage preprocessing pipeline versions in `loculus_values/values.yaml`.

`SPEC.md` is the specification — read that to review or reimplement the tool.
This file is how to use it.

No environment setup: the script carries PEP 723 inline metadata, so `uv run` installs its one
dependency on the fly. (`uvx` does **not** work for local scripts.)

Run from the repo root:

```bash
uv run scripts/pipeline-versions/pipeline_versions.py status
```

## Standard operating procedure

The cycle per organism: **prune (if needed) -> bump -> wait for reprocessing -> prune**.

**check** — after *every* change to `values.yaml`: a new organism or any edit, not just version
work. It is read-only and safe to run at any time. CI runs it on every PR and every push to
`main` that touches `loculus_values/**` (the `pipeline-versions` job in
`.github/workflows/helm-template-check.yml`). It catches what `helm template` and the chart's
schema let through:

- a newer pipeline entry missing a `configFile` key an older one declares — a merge-key
  override (`configFile: <<: *…`) that silently drops `segments:` (the 2026-08-05 mpox incident)
- an entry with no segments, a segment with no references, a reference with no dataset name or
  no genes — each makes preprocessing quietly do less
- a `lineageSystemDefinitions` system or version key missing for a declared version, which only
  fails inside the SILO importer at runtime, or still holding bump's `__LINEAGE_HIERARCHY_TODO__` placeholder
- `configFile` keys the preprocessing pipeline's own model rejects or would silently drop
  (unknown keys such as a stray `taxon_id`, misspellings, wrong types, bad enum values)
- a nextclade dataset or tag that does not exist on its server, and a lineage hierarchy URL that
  does not resolve
- a lineage hierarchy that does not define every lineage its nextclade dataset can assign
- versions out of ascending order (which recreates Deployments), more than two versions per
  organism, and an anchor sharing its line with a key (it binds the key, not the entry)
- as warnings: unpinned dataset tags, stale lineage keys, anchors nothing aliases

**bump** — start from one version per organism; if the previous bump has finished
reprocessing, prune first (bump refuses an organism that already runs two). bump reuses the
previous version's lineage hierarchy URL, checks it against the new datasets, and writes a
`__LINEAGE_HIERARCHY_TODO__` placeholder in its place if it no longer covers them. Then it runs `check`.

**prune** — once the new version has finished reprocessing (the backend has promoted it),
remove the superseded one. Then it runs `check`.

## Commands

| | |
|---|---|
| `status` | versions, replicas, entry count, nextclade dataset tags, lineage definition URLs |
| `bump`   | add the next version, leaving the current one running |
| `prune`  | drop superseded versions once reprocessing is done |
| `check`  | assert the invariants; exit 1 on failure. Runs in CI |

`--organisms mpox,rsv-a` scopes any command; omitted means all.
`--dry-run` on `bump`/`prune` runs every check and writes nothing.

Every `bump`/`prune` run prints a diff and a summary of what it did before writing, re-parses
the result, and then runs the full `check` over the organisms it changed -- network included.
They take the same `--skip-remote-checks` and `--skip-model-check` as `check`, plus
`--skip-check` to run no check at all (the output then says so).

`status` columns:

| column | meaning |
|---|---|
| `versions` | every pipeline version the organism currently declares |
| `replicas` | pod count per entry |
| `entries` | how many items are in the organism's `preprocessing:` YAML list. Two versions can come from **one** entry (same config deployed twice) or **two** entries (configs that may differ) — that is what this distinguishes, and it decides what `prune` has to do |
| `nextcladeDatasetTag` | the pinned dataset tag, labelled per segment when segments differ, or `unpinned` |
| `lineageDefinitions` | the URL SILO loads for the organism's lineage system |

`--columns` appends more: `datasetName`, `datasetServer`, `segments`, `minimizerUrl`,
`batchSize`, `alignmentRequirement`, `image` — or `all` for every one of them. Useful for spot-checking what a pipeline
actually pulls:

```bash
uv run scripts/pipeline-versions/pipeline_versions.py status --columns datasetName,datasetServer
```

## Bumping

The order is **bump -> wait for reprocessing -> prune**, one organism at a time from a single
version. bump refuses an organism that already declares two versions:

```
error: dengue runs 34, 35: prune first once 35 has finished reprocessing (or pass --allow-triple-versions to stack another version on purpose)
```

and `check` fails on any organism declaring more than two. `--allow-triple-versions` overrides
both (on `bump` and `check`; `check` then reports it as a warning). A stacked third version
must be an expand bump: bump refuses `--mode inherit` (and `append`) there, because prune could
not collapse the result.

Pick the shape by what is actually changing:

```bash
# Only the version and replicas change -- minimal diff.
uv run scripts/pipeline-versions/pipeline_versions.py bump --organisms dengue

# The config needs editing too (a new nextclade dataset tag is the usual reason).
# Writes the new entry with its configFile spelled out, ready to hand-edit.
uv run scripts/pipeline-versions/pipeline_versions.py bump --organisms mpox --mode expand

# Nothing changes but the counter -- adds to the existing entry's version list.
uv run scripts/pipeline-versions/pipeline_versions.py bump --organisms cchf --mode append
```

`--expand-organisms` overrides the mode for those organisms only, so one run can bump
everything while flattening just the ones you intend to edit.

After an expand bump, **edit the new entry** — that is what it is for. `check` will tell you if
the edit dropped something the old entry had. If dropping it is the point — reverting a key to
the pipeline default — pass `--allow-removed-keys` to `check` (and to `bump`/`prune`, which run
`check` over what they write); it is then a warning. An entry left with no `segments` still fails.

Replicas for the new entry default to 3 -- more pods clear the reprocessing backlog faster.
Override with `--replicas N`.

### Lineage definitions

Every bump gives the new version the previous version's lineage hierarchy URL, then checks it
straight away against the new entry's datasets -- the tags it carries after
`--update-datasets`. If the hierarchy still defines every lineage those datasets can assign, the
URL stays. If not, bump writes a placeholder instead, with a comment on the same line naming
what is missing:

```yaml
  dengue:
    34: https://pathoplexus.github.io/.../dengue/all/2025-09-09--12-13-13Z/lineages.yaml
    35: __LINEAGE_HIERARCHY_TODO__  # https://pathoplexus.github.io/.../2025-09-09--12-13-13Z/lineages.yaml does not define 23 lineage(s) that version 35 can assign with community/v-gen-lab/dengue/denv1, ... at 2026-10-06--17-37-18Z: 1V_A.1, 1V_A.2, ... (+15 more). Replace this value with a hierarchy that covers them.
```

`check` fails on the placeholder until the line is replaced by the URL of a hierarchy that covers
them. Replacing the line also removes the reason. With `--skip-remote-checks` bump keeps
the copied URL unchecked and says so. A placeholder written, or a coverage check that could not
reach its trees, fails the run even with `--skip-check`. bump refuses while the current version's
value is still the placeholder.

Long scalar lists — mpox's ~175 gene names — are aliased rather than duplicated once they
exceed `--anchor-threshold` lines (default 5). Short lists are duplicated.

`--update-datasets` (expand mode) points the new entry's `nextclade_dataset_tag` at the newest
the server publishes, and pins a reference that had none — usually the whole reason for the
bump. Opt-in, and only ever the new entry; the one being superseded keeps its tag.

```bash
uv run scripts/pipeline-versions/pipeline_versions.py bump --organisms mpox --mode expand --update-datasets
```

## Pruning

Only once the backend has actually promoted the new version. The tool cannot check that for
you; it edits YAML and nothing else.

```bash
uv run scripts/pipeline-versions/pipeline_versions.py prune --organisms dengue
```

Keeps the highest version, deletes the rest, drops stale lineage keys, and returns replicas to
the oldest entry's steady-state value — removing the survivor's `replicas:` line when the oldest
entry inherited its count rather than declaring one.

If the surviving entry inherits from the one being deleted via a merge key
(`<<: *mpoxPreprocessing`), prune re-points it at the global `*preprocessing` so it becomes
self-contained — but only after checking the two supply the same thing. If the doomed entry
provides something global does not, it refuses.

It also drops anchors nothing aliases any more. An anchor exists to be referenced, and `bump`
adds one back the moment it is needed — at a cost of about three diff lines on that bump.

**A refusal aborts the whole run and writes nothing**, listing every organism it could not
handle. Exclude them with `--organisms` to proceed with the rest.

## Checking

```bash
uv run scripts/pipeline-versions/pipeline_versions.py check
```

`-q` shows errors only, `-v` adds info such as a newer dataset tag being available.
`--skip-remote-checks` and `--skip-model-check` keep it offline; the summary line then names
what was left out, e.g. `OK (skipped: remote checks, model check)`. A check that could not run —
loculus, a dataset server or a lineage URL unreachable — is an **error** (`could not reach …`):
not having checked never reads as a pass.

It also confirms that every nextclade dataset named actually exists on its server and carries
the tag pinned, and that every lineage definition URL resolves — neither is knowable from the
file alone.

And it checks the one thing that spans two artifacts: **the lineage hierarchy SILO loads must
define every lineage the nextclade dataset can assign.** A bump moves the dataset tag and the
hierarchy URL, and nothing makes them move together, so they can drift apart silently until an
import fails.

The names come from the dataset's reference tree — nextclade places a query on it and copies an
attribute from the node it lands on, so nothing outside that set can come out. Which attribute
the metadata field's `preprocessing.inputs.input` says: `nextclade.clade` reads
`clade_membership`, `nextclade.customNodeAttributes.outbreakLineage` reads `outbreakLineage`.
Which dataset the field's `relatesToSegment` says — cchf's `lineage_S` is checked against the S
dataset only, never L or M.

Extra hierarchy entries are fine; a missing one is an error. It is checked for every declared
version, not just the newest, because each version pairs its own tags with its own hierarchy.
Anything it cannot resolve — an input that is not read from a tree, a multi-segment organism
whose lineage field names no segment — is a warning rather than a guess.

This is the expensive part of `check`: a reference tree per dataset per tag, several MB each.
They are all resolved first and then fetched concurrently, so the wait is the slowest single
tree rather than their sum. Extracted value sets are also cached in
`${XDG_CACHE_HOME:-~/.cache}/pathoplexus-pipeline-versions` (a tag is immutable, so they cannot
go stale), which helps repeated local runs but not CI.

Runs on every PR touching `loculus_values/**` via `helm-template-check.yml`. It catches what
`helm template` cannot: a pipeline entry that silently lost `segments:` to a shallow merge-key
override, and a `lineageSystemDefinitions` version key whose absence only surfaces inside the
SILO importer at runtime.

Against the 2026-08-05 incident config it fails with:

```
ERROR: mpox: entry 1 (version [27]) is missing configFile key(s) ['segments'] that a
       lower-version entry declares. Pass --allow-removed-keys if that is intended.
ERROR: mpox: entry 1 (version [27]) has no segments.
```

## Validating configFile

PPX runs exactly one preprocessing pipeline, so the authority on what `configFile` may
contain is that pipeline's own pydantic model. `check` fetches the loculus commit that
`pathoplexus_app/values.yaml` pins, imports `Config` from it, forbids extras on it and its
nested models, and runs every organism's `configFile` through it. No setup and no flags:

```bash
uv run scripts/pipeline-versions/pipeline_versions.py check
```

That catches unknown keys, misspellings (including inside `segments:` and `references:`),
wrong types, bad enum values and nested-model errors in one step, with pydantic's own
messages — and it cannot drift, because it *is* the model, at the version being deployed.

The commit is fetched shallow into `${XDG_CACHE_HOME:-~/.cache}/pathoplexus-pipeline-versions`
and reused, so only the first run touches the network. `--loculus <path>` uses an existing clone
instead; offline with no cache, the step fails with an error and the rest of `check` still
runs. `--skip-model-check` turns it off outright.

Everything it reports is an **error**, unknown keys included: pydantic drops them, so the config
reads as configured while doing nothing. It also checks the entry's own keys — `configFiles:` instead of
`configFile:` reads as a configured pipeline that has no config — against the chart's
`values.schema.json` at the same commit, so that list cannot drift. (`dockerTag` is legal there:
an entry may pin its own image tag.)

What the model *cannot* catch is emptiness. `references` and `genes` default to empty lists
because loculus supports organisms that have none, so `check` asserts separately that every
segment has references and every reference has a dataset name and genes — PPX policy, true of
every PPX organism. A missing `genes:` otherwise means no amino acid sequences, silently.

It matters because an unknown key is **silently dropped**: pydantic ignores extras, and
`values.schema.json` sets `additionalProperties: false` on `segments` and `references` but
not on `configFile` itself, so helm renders it happily. andv carried two until #1108 — a
`nextclade_dataset_tag` in the position it occupied before loculus `d3c43c019` moved it
onto the reference, and a stray `taxon_id` belonging to the ingest config.

If a future `loculusVersion` needs a dependency the model imports, the run fails with a
message naming it — add it to the script's PEP 723 header. The preprocessing package
declares its runtime deps only in a conda `environment.yml`, so they cannot be resolved
automatically.

## Tests

```bash
uv run scripts/pipeline-versions/test_pipeline_versions.py           # tests
uv run --with ruff==0.16.10 ruff check scripts/pipeline-versions     # lint
uv run --with ruff==0.16.10 ruff format scripts/pipeline-versions    # format
```

Config for both is in `pyproject.toml` next to the scripts; the ruff version matches CI's.

Parallel by default. Fixtures are real `values.yaml` files from this repo's history, vendored
under `fixtures/` — not the working tree, which the tool edits, and not `git show`, which needs
history a CI checkout or a squash-merge does not have. `base-24b71a8.yaml` is the behavioural
baseline; `incident-9764d15.yaml` is the config live during the mpox incident.

The configFile model tests need the pinned loculus commit and fetch it the way `check` does
(falling back to a sibling `../loculus` clone offline); in CI they fail rather than skip
without it.

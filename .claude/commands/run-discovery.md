---
description: Find and triage new citation candidates (generate, pre-fetch, analyze with cheap sub-agents)
argument-hint: "[--backlog | --since YYYY-MM-DD | --since-last-run | --continue]"
model: sonnet
---

Orchestrate the citation discovery pipeline. Mode: $ARGUMENTS

- Empty or `--backlog`: all citations of the seed papers.
- `--since YYYY-MM-DD`: weekly mode since that date.
- `--since-last-run`: use `last_discovery_run` from discovery_config.yaml.
- `--continue`: skip phases 1–2 and resume analyzing the existing candidates.

Run every command from the repository root. Your job is bookkeeping: you
dispatch the analysis and never judge papers yourself.

## Models

| Step | Model | Why |
|---|---|---|
| This orchestrator | Sonnet (set above) | shell bookkeeping and dispatch |
| First-pass analysis | `citation-analyzer` agent, Haiku | yes/no triage with quotes; most papers are clear-cut |
| Second opinion | `citation-analyzer` with `model: sonnet` | only for the borderline calls listed in phase 4c |
| Approval | a human | reviewed/ → approved/ stays a person's decision |

## Phase 1: Generate candidates

```bash
.venv/bin/python -m discovery.generate_candidates $ARGUMENTS
```

## Phase 2: Set aside duplicates, then pre-fetch

Run these in order; each rewrites candidate YAMLs, so never run two at once.

```bash
.venv/bin/python -m discovery.dedupe --check-biorxiv --apply   # duplicates, non-papers
.venv/bin/python -m discovery.fulltext --stage candidates       # .bib and .txt
.venv/bin/python -m discovery.abstracts                         # abstracts where OpenAlex had none
```

Dedupe moves preprints of tracked papers, extra versions and review material
to rejected/ with `analyzed_by: dedupe`, so no model sees them. The pre-fetch
writes companion `.bib` and `.txt` files next to each candidate YAML, so
sub-agents need no network access. Rerun `discovery.fulltext --repair` to
retry papers whose text is missing, a stub or a bot-check page.

## Phase 3: Check candidate count

```bash
ls pipeline/candidates/*.yaml 2>/dev/null | wc -l
```

If zero, report "No new candidates found" and stop. If more than 200, tell the
user how many there are and confirm before you go on.

## Phase 4: Analyze in batches of 10

### 4a. Move the next 10 candidates (with companions) to in-progress

```bash
mkdir -p pipeline/in-progress
for f in $(ls pipeline/candidates/*.yaml | head -10); do
  base=$(basename "$f" .yaml)
  mv "$f" pipeline/in-progress/
  for ext in txt bib; do
    [ -f "pipeline/candidates/$base.$ext" ] && mv "pipeline/candidates/$base.$ext" pipeline/in-progress/
  done
done
```

### 4b. Dispatch one `citation-analyzer` agent per file, all in one message

Use `subagent_type: citation-analyzer`, `run_in_background: true` and this prompt:

```
Analyze pipeline/in-progress/{filename}. Use --model haiku.
```

Each agent records its verdict with `discovery.record`, which moves the file
to `reviewed/` or `rejected/`, and replies with one `RESULT:` line.

### 4c. Second opinion on borderline calls

When the batch finishes, collect its RESULT lines. Re-dispatch a file to
`citation-analyzer` with `model: sonnet` and the prompt
`Analyze pipeline/{stage}/{filename}. Use --model sonnet. A first pass by a smaller model recorded: {RESULT line}. Decide independently.`
when the RESULT line has no `needs_human` (those go to the curator anyway, and
a second model sees the same title) and any of these holds:

- confidence is between 0.4 and 0.8;
- related=true with fulltext=no;
- type is tool_paper, methods, software or analysis_pipeline (these shape the
  wiki's project pages, so they are worth a closer look).

In the December 2026 pilot this was 1 paper in 50.

The Sonnet verdict replaces the first one, and the first is kept in `analysis.history`.

### 4d. Progress, then repeat

```bash
echo "candidates $(ls pipeline/candidates/*.yaml 2>/dev/null | wc -l)  reviewed $(ls pipeline/reviewed/*.yaml 2>/dev/null | wc -l)  rejected $(ls pipeline/rejected/*.yaml 2>/dev/null | wc -l)"
```

Repeat from 4a while candidates remain. Every 10 batches, commit the moved
pipeline files on a branch, so a crash loses little work.

## Phase 5: Stuck files

```bash
ls pipeline/in-progress/*.yaml 2>/dev/null
```

Move any leftovers, with their companions, back to `pipeline/candidates/` and
run them through phase 4 once more. If one fails twice, list it in the report
and leave it in candidates.

## Phase 6: Check and report

```bash
.venv/bin/pytest -q tests/test_wiki_sync.py -k pipeline_yaml
```

```
=== Discovery Run Complete ===
Processed: N (Haiku N, Sonnet second opinions N, verdicts changed by Sonnet N)
Related (reviewed): N    Unrelated (rejected): N    Remaining: N
Proposed keywords not in vocabulary: (list with counts, from analysis.proposed_keywords)
```

## Phase 7: Update last run date

In weekly or `--since` mode, update `last_discovery_run` in discovery_config.yaml.

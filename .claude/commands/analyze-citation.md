---
description: Analyze ONE citation candidate with the citation-analyzer agent
argument-hint: "<yaml filename or path> [sonnet]"
---

Analyze one citation candidate: $ARGUMENTS

1. Find the YAML file. If only a filename is given, look for it under
   `pipeline/*/`. If it is in `pipeline/candidates/`, move it and its
   companion `.txt`/`.bib` files to `pipeline/in-progress/` first. If it has
   no companion `.txt`, run
   `.venv/bin/python -m discovery.fulltext <path>` to fetch one.
2. Dispatch the `citation-analyzer` agent with the prompt
   `Analyze <path>. Use --model haiku.` If the arguments include `sonnet`, pass
   `model: sonnet` to the agent and say `--model sonnet` instead.
3. Report the agent's `RESULT:` line, and the evidence quotes recorded in the
   YAML.

The procedure and scope live in `.claude/agents/citation-analyzer.md`.

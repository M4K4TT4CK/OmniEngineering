# OmniEngineering Context Brief

Use this file as the first low-token orientation layer. Do not read the entire
workspace by default.

## Default Loading Rule

For most tasks, load only:

1. `.ai/context-brief.md`
2. `.ai/project-configuration.md`
3. `.ai/project-map.md`
4. Requirement lookups via `./omni requirement show <ID>` or
   `./omni requirement list --status pending` (never the raw registry file)
5. The one playbook or checklist that matches the task

Then inspect only the project files named by the active requirement or prompt.
Before editing a file, `./omni graph why <path>` lists the requirements,
tests, earlier failures and open Arbiter findings already attached to it;
`./omni graph why f:<id>` traces one finding to its rule, CWE, requirement
and introducing commit.

## Escalation Rule

Read more context only when the task needs it:

| Need | Read |
| --- | --- |
| Implementation work | `.ai/playbooks/implementation.md` |
| Review work | `.ai/playbooks/review.md` |
| Test planning or fixes | `.ai/playbooks/testing.md` |
| Refactoring | `.ai/playbooks/refactoring.md` |
| Release readiness | `.ai/playbooks/release.md` |
| Planning, debugging, migration, handoff | the matching file in `.ai/playbooks/` (index: `.ai/playbooks/README.md`) |
| Security-sensitive change | `.ai/checklists/security.md` |
| Completion gate | `.ai/checklists/pre-completion.md` |
| Requirements quality | `.ai/knowledge/swebok/requirements-quality-checklist.md` |
| Architecture or design | `.ai/knowledge/swebok/design-quality-checklist.md` |
| Full policy uncertainty | `.ai/rules/universal-engineering-ruleset.json` |

## Token Rules

- Read indexes before deep files.
- Prefer `.ai/project-map.md` over broad directory traversal.
- Before writing new code, check `.ai/component-map.md` (reuse catalog, duplication suspects) or run `omni components reuse <words>`; before changing a component, read its change impact there.
- Prefer one relevant playbook over all playbooks.
- Prefer one relevant checklist over all checklists.
- Prefer one SWEBOK checklist over full SWEBOK knowledge packs.
- Do not load templates unless creating that artifact.
- Do not load design docs unless changing the workspace design or architecture.
- Compact or restart the chat when switching tasks.

## Completion Minimum

Before claiming completion, confirm:

- Requirement ID is known or assigned.
- Minimum access scope was followed.
- Relevant validation was run or explicitly marked not applicable.
- `./omni gate` passes, or each failure is explicitly waived with
  `./omni waive <rule-id> --reason "..."`.
- Docs or changelog impact was handled according to project policy.
- Final response includes remaining risk or follow-up, if any.

## When The Task Touches Arbiter

Read the integration handbook once: `docs/arbiter-integration.md` in the OmniEngineering
repository (https://github.com/M4K4TT4CK/OmniEngineering/blob/main/docs/arbiter-integration.md;
an adopted workspace carries no copy). It says how `omni gate` runs `arbiter gate`, how
findings reach the ledger and the graph, and which switches turn each piece off.

Arbiter's code lives only in its own repository (https://github.com/paukennick/arbiter):
fix Arbiter there, never in this workspace. Here, the Arbiter version is one pinned commit
(`ARBITER_PINNED_COMMIT` in the template's `make_ai.py`, or `arbiter.source` in
`.ai/omni-version.json`). Move it only with `omni arbiter update --ref <commit>` on a
branch, and merge only after CI passes with that commit installed.

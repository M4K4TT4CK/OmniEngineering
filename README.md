# OmniEngineering Workspace

![omni repository banner](assets/brand/omni-banner.svg)

[![Python](https://img.shields.io/badge/Python-3.10%2B-2F6DB3?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-Apache--2.0-3C7D5A)](LICENSE)
[![Codex](https://img.shields.io/badge/Codex-AGENTS.md-111827)](AGENTS.md)
[![Claude Code](https://img.shields.io/badge/Claude%20Code-CLAUDE.md-D97706)](CLAUDE.md)
[![Cursor](https://img.shields.io/badge/Cursor-.cursorrules-2563EB)](.cursorrules)
[![Copilot](https://img.shields.io/badge/GitHub%20Copilot-instructions-24292F?logo=github&logoColor=white)](.github/copilot-instructions.md)
[![Kiro](https://img.shields.io/badge/Kiro-steering-6D28D9)](.kiro/steering/omnicontext.md)
[![No MCP Required](https://img.shields.io/badge/MCP-not%20required-0F766E)](.ai/)

| Runtime | Assistants | Model Routes | Governance |
| --- | --- | --- | --- |
| Python 3.10+ | Codex, Claude Code, Cursor, GitHub Copilot, Kiro | Local models, DeepSeek workflows, OpenRouter-style gateways | Requirements, rulepacks, playbooks, checklists, SWEBOK knowledge |

OmniEngineering is a repo-local software engineering workspace for human and AI
engineering teams. Its goal is bigger than prompt sharing: it gives a project a
durable way to carry requirements, engineering rules, delivery workflows,
quality gates, design knowledge, and assistant context together.

OmniContext is the context-governance layer inside this workspace. Its job is to
prevent AI context drift when a team uses more than one assistant or model in
the same repository. Codex, Claude Code, Cursor, GitHub Copilot, Kiro-style
tools, local models, DeepSeek-based workflows, model routers, and future tools
can all read different entry files or prompts, but OmniContext routes them to
one shared `.ai/` source of truth.

The result is one practical engineering operating model: project rules,
architecture guidelines, security boundaries, requirement IDs, validation
expectations, SWEBOK-aligned knowledge, playbooks, checklists, handoff rules,
and completion workflows across every assistant.

![OmniEngineering architecture](assets/omni-context.svg)

## Quick Start

In short: a `.ai/` folder of rules, playbooks and checklists that every AI
coding assistant in your repository reads instead of its own config file, a
small CLI (`omni`, Python 3.10+, standard library only) that keeps it healthy,
and a completion gate that blocks "done" until the change carries a
requirement, a changelog entry and passing checks.

These steps take a git repository from nothing to a first passing
`omni gate`. They were run as written against a fresh repository.

**1. Get a checkout of this repository.** You adopt *from* it, so keep it.

```bash
git clone https://github.com/M4K4TT4CK/OmniEngineering.git ../OmniEngineering
```

**2. Prepare your project.** It must be a git repository with at least one
commit, a `README.md` and a `CHANGELOG.md` (doctor fails without the README,
and the gate checks the changelog):

```bash
cd ../your-project
test -f README.md || echo "# your-project" > README.md
test -f CHANGELOG.md || echo "# Changelog" > CHANGELOG.md
git add README.md CHANGELOG.md
git diff --cached --quiet || git commit -m "Add README and changelog"
```

**3. Adopt** (from the OmniEngineering checkout). Preview first; nothing is
overwritten without `--force`:

```bash
cd ../OmniEngineering
./omni adopt --target ../your-project --tools all --include-cli --include-legal --dry-run
./omni adopt --target ../your-project --tools all --include-cli --include-legal --with-arbiter
```

- `--tools all` copies every assistant shim. Doctor expects all of them
  (`.ai/context-manifest.json` names them); if you pick fewer, run
  `./omni sync` in the project afterwards to write the rest.
- `--include-cli` copies `omni`, `make_ai.py`, `omni_graph.py`,
  `omni_mcp.py` and the graph viewer. Without it the project has no `./omni`.
- `--include-legal` copies `LICENSE`, `NOTICE`, `TRADEMARKS.md`,
  `CONTRIBUTING.md` and `LICENSES/`. Doctor fails without the first three.
- `--with-arbiter` installs [Arbiter](https://github.com/paukennick/arbiter)
  with pip (add `--skip-pip` when `arbiter` is already on PATH), wires it in
  and cuts a baseline with a full offline scan (minutes on a large repository).
  Without `--with-arbiter`, adopt leaves the required rule
  `completion.arbiter_gate` out of `.ai/rules/completion-workflow.json`, so
  `omni gate` does not need Arbiter; `./omni arbiter install` adds it later.

**4. Check health and commit the adoption** (from your project):

```bash
cd ../your-project
./omni doctor          # expect 0 errors; placeholder and file-placement warnings are normal
git add -A && git commit -m "Adopt OmniEngineering"
```

**5. Make a governed change and pass the gate.** The adopted registry is
empty, so your first requirement is `REQ-001`; `add` prints the id it chose.

```bash
./omni requirement add --title "Say hello" --description "app.py prints hello"
#   Added requirement REQ-001: Say hello
echo 'print("hello")' >> app.py
printf '\n## %s\n\n- REQ-001: app.py prints hello\n' "$(date +%F)" >> CHANGELOG.md
./omni gate
#   ran     completion.tests 0.2s PASS
#   ran     completion.arbiter_gate 0.7s PASS
#   omni gate: PASS (3 changed path(s) checked)
```

The gate failed before the requirement and the changelog line existed, and
said which rule wanted what. Then fill in `.ai/project-configuration.md` and
the placeholders in `.ai/rules/universal-engineering-ruleset.json` (see
[Configure a Project](#configure-a-project)), and install a hook so the gate
runs without anyone remembering it:

```bash
./omni hook install-git    # git pre-commit hook: any assistant, or none
./omni hook install        # Claude Code Stop hook in .claude/settings.json
```

**Later, pull in template improvements** without losing your edits:

```bash
./omni update --source ../OmniEngineering --dry-run   # preview
./omni update --source ../OmniEngineering              # apply
```

See [Updating an adopted workspace](#updating-an-adopted-workspace) for what
`update` merges and what it never touches.

## Arbiter: the evaluator this workspace runs with

OmniEngineering governs a change (requirement, changelog, ledger, rules).
[Arbiter](https://github.com/paukennick/arbiter) evaluates the code (probes,
analyzers, a scorecard that refuses to grade what it did not inspect). Since
2026-10-09 the two run as one loop:

- **`omni gate` runs `arbiter gate`.** A required rule, `completion.arbiter_gate`,
  runs Arbiter on the change set with the committed baseline, so a commit is
  blocked by a new high finding exactly as it is blocked by a missing changelog
  entry. The pre-commit hook, the Claude Stop hook and CI all go through it.
- **Arbiter reads the workspace.** Its `governance` probe reads the failure
  ledger (a changed file named by an open failure, without its regression test,
  is a finding) and tags every finding with the requirement the commits cite,
  so reports group by `REQ-###`.
- **Doctor and completion see the result.** `omni doctor` ends with a
  `Posture:` line (Arbiter score, coverage, new highs, gate result, fresh or
  stale; open failures; open requirements), and `omni requirement complete`
  refuses while the branch's Arbiter report is missing, stale or red.
- **Findings become ledger entries and graph nodes.** `arbiter review --ledger`
  turns adjudicated findings into `FAIL-###` entries; `omni graph build` adds
  every finding as a node linked to its file, symbol, requirement and failure;
  `omni graph findings`, `omni graph why f:<id>` and the viewer's Findings tab
  trace one by id, category, severity, depth and directory, down to `path:line`.
- **Pull requests see it too.** Inline annotations, the PR comment in the job
  summary and SARIF in code scanning, with the gate's exit code as the verdict.

Three ways to have it: installed as a pinned package beside an adopted
workspace (`./omni adopt --with-arbiter` or `./omni arbiter install`, at the
Arbiter commit this workspace pins; this repository does this, and keeps no
copy of Arbiter's code), vendored as a subtree under `arbiter/` in an adopter's
own tree, recognised by the gate and doctor, or Arbiter governing itself with
this workspace at its own root. Keep the two level with `./omni arbiter sync`
(reinstall at the recorded commit, or a subtree pull; version record, baseline
refresh, doctor, stopping at the first failing step)
and `./omni update` for the workspace template; `./omni arbiter baseline
--refresh` alone re-cuts the baseline on a green gate.

The full mechanics, the CI jobs and what each proves, the off switches and a
finding-tracing walkthrough are in
[docs/arbiter-integration.md](docs/arbiter-integration.md); the dated list of
every change on both sides, and the table of every path it added, is in
[docs/release-notes-2026-10-09.md](docs/release-notes-2026-10-09.md).

## Design Documents

The project design source lives in `design/`. It includes product design,
system architecture, data model, assistant workflow, CLI behavior, validation
and operations, decision records, and supporting diagrams.

Start with:

- [Arbiter and OmniEngineering: how the two run as one loop](docs/arbiter-integration.md)
  -- the integration handbook: the wiring, the edit-to-adjudication loop, tracing a
  finding through the graph, CI, keeping both level, the off switches
- [Release notes, 2026-10-09](docs/release-notes-2026-10-09.md)
- [Design overview](design/README.md)
- [System architecture](design/system-architecture.md)
- [Context routing diagram](design/diagrams/context-routing.svg)
- [Assistant lifecycle diagram](design/diagrams/assistant-lifecycle.svg)
- [Data model diagram](design/diagrams/data-model.svg)
- [Code graph](design/diagrams/omni-code-graph.svg) -- a real force-directed
  node-link graph of every symbol and resolved call/containment edge in
  this repo, laid out from `omni graph build`'s own output against itself,
  not hand-drawn

## The Problem

Modern software teams rarely use only one AI assistant.

Codex may read `AGENTS.md`, Cursor may read `.cursorrules`, Claude Code may
read `CLAUDE.md`, and GitHub Copilot may read
`.github/copilot-instructions.md`. If each file contains a different version of
the project instructions, assistant behavior drifts.

Local models, hosted chat models, model-router gateways, and model APIs may not
read any repository entrypoint automatically. For those tools, OmniContext
provides `LLM_CONTEXT.md`, `.ai/context-manifest.json`, and copy-paste adapter
prompts in `.ai/adapters/`.

OmniContext solves that drift by making the root assistant files lightweight
routing shims. They point to `.ai/entrypoints/`, which points back to the
shared `.ai/` engineering workspace.

The unique case this solves is not prompt storage. It is governance for
AI-assisted development across multiple tools:

- One assistant should not skip requirement IDs while another uses them.
- One assistant should not update code without the changelog rule another tool
  follows.
- One assistant should not ignore security boundaries because it reads a
  different config file.
- One assistant should not claim completion without the validation workflow the
  rest of the team expects.

OmniEngineering gives the repository a shared engineering operating model
without locking the team into one vendor or editor.

## The Pattern

```text
[project-root]/
├── .ai/
│   ├── context-brief.md            # read first: what to load for which task
│   ├── core-context.md
│   ├── project-configuration.md    # yours: commands, paths, id prefix
│   ├── project-map.md              # generated by `omni map`
│   ├── context-manifest.json       # machine-readable loading order and profiles
│   ├── .ignore                     # paths assistants must not read
│   ├── entrypoints/                # full per-tool instructions (generated by `omni sync`)
│   │   └── universal.md, codex.md, claude.md, cursor.md, copilot.md, kiro.md, fallback-contract.md
│   ├── adapters/                   # copy-paste prompts for tools with no native entry file
│   ├── playbooks/                  # planning, implementation, review, testing, debugging, ...
│   ├── checklists/                 # pre-implementation, pre-completion, public-release, security
│   ├── knowledge/swebok/           # 15 knowledge areas, 15 checklists, 8 templates
│   ├── rules/                      # the universal ruleset and six JSON rulepacks
│   ├── requirements/requirements.json   # managed with `omni requirement`
│   ├── failures/failure-ledger.json     # managed with `omni failure`
│   ├── test-suites.json                 # managed with `omni test`
│   ├── graph-config.json           # optional; drafted by `omni graph sources --write`
│   ├── graph-viewer/               # assets for `omni graph view`
│   └── schemas/                    # JSON schemas for the files above
├── LLM_CONTEXT.md, AGENTS.md, CLAUDE.md, .cursorrules, .cursorignore
├── .github/copilot-instructions.md
├── .kiro/steering/omnicontext.md
├── .claude/skills/clarify/SKILL.md # Claude Code skill, copied with `--tools claude`
├── CHANGELOG.md
└── omni, make_ai.py, omni_graph.py, omni_mcp.py   # the CLI (`--include-cli`)
```

Generated at run time and git-ignored: `.ai/project-graph.json`,
`.ai/project-graph.html`, `.ai/project-graph.svg`, `arbiter-out/`.

The `.ai/` directory is the master context directory. Root files are thin
compatibility shims for tools that require fixed filenames; the full
tool-specific instructions live in `.ai/entrypoints/`.

| Tool | Required shim | Full source |
| --- | --- | --- |
| Universal LLMs | `LLM_CONTEXT.md` | `.ai/entrypoints/universal.md` |
| Codex | `AGENTS.md` | `.ai/entrypoints/codex.md` |
| Claude Code | `CLAUDE.md` | `.ai/entrypoints/claude.md` |
| Cursor | `.cursorrules` | `.ai/entrypoints/cursor.md` |
| GitHub Copilot | `.github/copilot-instructions.md` | `.ai/entrypoints/copilot.md` |
| Kiro-style workflows | `.kiro/steering/omnicontext.md` | `.ai/entrypoints/kiro.md` |
| DeepSeek or local model wrappers | none | `.ai/adapters/deepseek.md`, `.ai/adapters/local-model.md` |
| OpenRouter or model gateways | none | `.ai/adapters/openrouter.md`, `.ai/adapters/model-router.md` |

## What This Workspace Enforces

This implementation goes beyond prompt sharing and context drift prevention. It
includes a strict file-based engineering workflow that can be reused across
projects without an MCP server:

- Targeted file access before any implementation work.
- Requirement IDs for every task and code change.
- Planning, implementation, review, testing, debugging, refactoring, migration,
  release, and handoff playbooks.
- Pre-implementation, pre-completion, public release, and security checklists.
- SWEBOK-aligned software requirements, design, construction, testing,
  maintenance, configuration management, engineering management, process,
  models and methods, quality, professional practice, economics, computing
  foundations, mathematical foundations, and engineering foundations guidance
  with quality checklists and lightweight templates.
- Small, isolated changes instead of broad rewrites.
- Modular, maintainable design standards.
- Security guardrails for secrets and sensitive files.
- Documentation and changelog updates as completion gates.
- Test, lint, typecheck, and build validation before claiming completion.
- Required final reporting with commit and pull request information.
- A requirement registry for tracking `REQ-###` work across assistants.
- A dependency-free doctor command for detecting workspace drift.
- A centralized fallback contract in `.ai/entrypoints/fallback-contract.md` in
  case an LLM skips the primary `.ai/` configuration.

The controlling global ruleset is:

```text
.ai/rules/universal-engineering-ruleset.json
```

Enforceable companion rules live beside it as structured JSON rulepacks in
`.ai/rules/`. The JSON format gives each rule a stable ID, severity, scope, and
validation hints so tools can inspect more than file existence.

## Context And Model Discipline

OmniEngineering is designed to reduce token waste and context drift.

- **Load the brief first:** `.ai/context-brief.md` is the low-token starting
  layer. It tells assistants which small profile to load for the current task
  instead of reading every rule, playbook, checklist, and knowledge pack.
- **Use context profiles:** `.ai/context-manifest.json` defines minimum,
  implementation, review, and deep-policy loading profiles. Start with the
  smallest profile and escalate only when the task needs it.
- **Control the context window:** Keep `.ai/.ignore`, `.cursorignore`,
  `.gitignore`, and equivalent tool ignore files aggressive. Exclude logs,
  compiled artifacts, local environment files, dependency folders, generated
  output, caches, and large binaries.
- **Use the generated project map:** Run `./omni map` after adopting the
  workspace or changing project structure. Assistants should read
  `.ai/project-map.md` before broad traversal, then inspect only the smallest
  relevant path set.
- **Attach context manually:** Prefer attaching or naming the exact files and
  folders needed for the current requirement instead of allowing automatic
  whole-workspace scans.
- **Reset stale history:** Start a new session or compact the current one when
  switching tasks so old conversation history does not consume tokens or steer
  unrelated work.
- **Prompt specifically:** Include the requirement ID, framework, language,
  relevant patterns, constraints, and desired outcome in the first prompt when
  known.
- **Ask for outlines first:** For broad or risky work, ask for a plan or
  pseudo-code outline before generating or applying a large patch.
- **Cascade models:** Use cheaper or lower-effort models for boilerplate,
  formatting, simple docs, and mechanical edits. Save flagship or high-effort
  models for architecture, complex debugging, migrations, security-sensitive
  work, and high-risk design decisions.

The goal is not to make every prompt larger. The default path should be:

```text
context brief -> project map -> active requirement -> one relevant playbook/checklist -> target files
```

Load full rulepacks, SWEBOK knowledge packs, templates, and design docs only
when the task specifically needs that depth.

## If You Clone a Repo That Already Uses This Workspace

You do not need to run `make_ai.py` just to benefit from the workspace.

If the repository already contains `.ai/`, `AGENTS.md`, `CLAUDE.md`,
`.cursorrules`, `.github/copilot-instructions.md`, `LLM_CONTEXT.md`, and
`.ai/context-manifest.json`, the workspace is already usable. Open the repo in
your assistant of choice and the shim files should route that assistant to the
matching source file in `.ai/entrypoints/`.

For a local model, DeepSeek chat/API wrapper, OpenRouter-style model gateway, or
any tool that does not read repository files automatically, paste the relevant
prompt from `.ai/adapters/` into the model's system, developer, or project
instruction field.

For model routers, include the adapter prompt in each new routed session. The
router can switch model slugs or providers, so context should be treated as part
of the request payload.

Use `make_ai.py` or `./omni` when you want to verify, sync, or adapt the
engineering workspace inside that repository:

- Run `./omni doctor` to check whether the workspace is healthy.
- Run `./omni sync` after editing entrypoint routing, fallback behavior, or
  assistant source content.
- Run `./omni validate` as an alias for `doctor`.

In other words: `.ai/` is the delivery workspace. `make_ai.py` and `omni` are
maintenance tools for checking and synchronizing it.

## Add The Workspace To A Project

Use `omni adopt` rather than copying files by hand. It copies `.ai/` and the
selected files, skips anything that already exists in the target (`--force`
replaces, after you have reviewed the conflicts), and on a real run writes
`.ai/omni-version.json` (source path and commit) so `omni update` can merge
later template changes.

| Option | Copies |
| --- | --- |
| (always) | `.ai/`, with an empty requirements registry, failure ledger and suite registry, and without this repository's requirements archive, gate waivers, `graph-config.json` or generated graph output |
| `--tools LIST` | one shim per tool: `universal` `LLM_CONTEXT.md`, `codex` `AGENTS.md`, `claude` `CLAUDE.md` and `.claude/skills/clarify/`, `cursor` `.cursorrules` and `.cursorignore`, `copilot` `.github/copilot-instructions.md`, `kiro` `.kiro/steering/omnicontext.md`; `all` or `none`. Default `codex,cursor,universal` |
| `--include-cli` | `omni`, `make_ai.py`, `omni_graph.py`, `omni_mcp.py` and `.ai/graph-viewer/` |
| `--include-legal` | `LICENSE`, `NOTICE`, `TRADEMARKS.md`, `CONTRIBUTING.md`, `LICENSES/` |
| `--include-presentation` | `assets/brand/`, `assets/omni-context.svg`, `design/` |
| `--with-arbiter [SOURCE]` | installs and wires Arbiter (next section); `--skip-pip` writes the wiring only |
| `--dry-run` | prints what would be copied, writes nothing |

Worth knowing about what is adopted:

- `.ai/requirements/requirements.json` starts empty (`requirements: []`),
  keeping this repository's `version` and `requirement_id_prefix`, so the
  first `./omni requirement add` is `REQ-001`. OmniEngineering's own
  requirements, its `requirements-archive.json` and `gate-waivers.jsonl`
  (which cite those ids) and the generated `.ai/project-graph.{json,html,svg}`
  are not copied.
- `.ai/rules/completion-workflow.json` contains the required rule
  `completion.tests`, plus `completion.arbiter_gate` (which needs `arbiter` on
  PATH) only when you adopt with `--with-arbiter`. Without it the rule is left
  out and `./omni arbiter install` adds it.

Doctor checks for every shim named in `.ai/context-manifest.json` and for
`LICENSE`, `NOTICE` and `TRADEMARKS.md`, so either adopt with `--tools all
--include-legal` or run `./omni sync` afterwards (it writes the missing
shims). `./omni sync` skips an existing file that omni did not write;
`--force` replaces it. Do not copy this repository's `pyproject.toml` over
yours: the installable `omni` console script is optional, and `./omni` is
enough.

Keep the OmniEngineering license files when you distribute copied or modified
workspace files, and keep your project's own license for its code.

### Arbiter alongside the workspace

[Arbiter](https://github.com/paukennick/arbiter) is the repository evaluator
this workspace pairs with: it scans the code and refuses to grade what it did
not inspect, and its gate is the product-side half of `omni gate`. The whole
loop is written up in [docs/arbiter-integration.md](docs/arbiter-integration.md).
Bring it in with the adoption, or add it to a repository adopted earlier:

```bash
./omni adopt --target ../your-project --include-cli --with-arbiter ../arbiter   # a checkout
./omni adopt --target ../your-project --include-cli --with-arbiter             # the GitHub URL
cd ../your-project && ./omni arbiter install --source ../arbiter               # already adopted
```

It installs the `arbiter-eval[mcp,ast]` package (editable from a checkout, or
from the git URL, by default at the pinned commit below; `ast` is the parser
most of Arbiter's rule packs need) and writes the wiring, each piece skipped when it already
exists: an `arbiter` server in `.mcp.json`, the `completion.arbiter_gate`
command rule, a starter `arbiter.yaml` (fail on critical, fail on new high),
`arbiter-out/` and `.arbiter/cache.json` in `.gitignore` (a committed report
would be scanned as source, FAIL-012), and `.arbiter/baseline.json`. The table
of what each file holds is in
[docs/arbiter-integration.md section 3](docs/arbiter-integration.md#3-what-the-wiring-writes).
`--skip-pip` writes the wiring only; `--dry-run` shows it. Arbiter is a
separate Apache-2.0 product, not on PyPI: this installs and wires it, it does
not vendor it.

Installation also cuts the **baseline**: a full offline scan of the project
(`arbiter scan . --profile offline --config arbiter.yaml`), written by `arbiter baseline` to
`.arbiter/baseline.json` as the list of finding ids the project accepts as
known, stamped with the commit it was cut at and a sha256 of `arbiter.yaml`.
The gate rule runs `arbiter gate . --changed <base> --config arbiter.yaml
--baseline .arbiter/baseline.json --format json,sarif,pr-comment` (json is what omni
reads back, sarif feeds code-scanning upload, pr-comment is the markdown a CI
job posts), so a finding in the baseline is `existing` and only what is new
since it can fail the gate. Without the file the gate treats every finding as
new. Commit `.arbiter/baseline.json`; only `arbiter-out/` and
`.arbiter/cache.json` are ignored. When `arbiter` was not on PATH at install
time, or to re-cut the baseline later:

```bash
./omni arbiter baseline              # first cut; a no-op when the file exists
./omni arbiter baseline --refresh    # re-cut on a green gate; --force overrides
```

A refresh is only allowed once the newest gate report under
`arbiter-out/omni-gate/` passed, because it absorbs every open finding as
known. It prunes: the new file holds only ids the fresh full scan still
reports, so a baseline never carries fixed findings forward. A `--changed`
(partial) report is refused as a baseline. `omni doctor` warns when the gate
rule is wired but the baseline is missing, when the baseline predates the
newest `fixed` failure-ledger entry (it may list findings that no longer
exist), and when `arbiter.yaml` changed since it was cut (`config_hash`); all
three clear with `omni arbiter baseline --refresh`.

### Arbiter as a pinned package

**Where Arbiter comes from.** Arbiter's own repository,
https://github.com/paukennick/arbiter, is the source of truth: its code is
changed and merged there, under its own CI. This repository holds no Arbiter
code. It holds the integration (the `omni arbiter` commands, the gate rule,
the MCP entry, doctor checks, the graph's findings layer) and a pin: one line
in `make_ai.py`, `ARBITER_PINNED_COMMIT`, naming the Arbiter commit to install.
`omni arbiter install`, `sync` and `update` install that commit by default, and
CI reads the same constant (REQ-066, REQ-067). An adopted project follows the
pin: when `omni update` brings a newer one, it reinstalls Arbiter at it
(REQ-068, below). This repository vendored a copy
under `arbiter/` from 2026-10-09 to 2026-12-17.

**Moving to a newer Arbiter** is one command on a branch, then a pull request:

```bash
./omni arbiter update --ref <commit>   # on a branch: reinstall at <commit>, record it, move the pin
./omni gate                            # then commit the pin change, push, open a PR
./omni doctor                          # warns if the installed Arbiter differs from the record or lacks its parser
```

The steps, the commands and the CI jobs that test the pinned commit are in
[docs/arbiter-integration.md](docs/arbiter-integration.md) ("Where Arbiter
comes from", sections 8 and 9). Subtree mode (`arbiter/pyproject.toml`
present) is still supported for adopters who want a copy in their own tree.

Arbiter is a separate Apache-2.0 work (since 2026-10-21) with its own
`LICENSE`, `NOTICE` and `NOTICE.md` in its repository; `NOTICE` and
`LICENSES/README.md` at the root say so.

### Updating an adopted workspace

Once a project has adopted OmniEngineering and customized its rules,
playbooks, or checklists, pulling in later template improvements is a single
command rather than a manual re-copy:

```bash
./omni update --source ../OmniEngineering --dry-run
./omni update --source ../OmniEngineering
```

`update` 3-way-merges every template-managed file (rulepacks, playbooks,
checklists, adapters, SWEBOK knowledge, schemas, the context files, and the CLI
files `omni`, `make_ai.py`, `omni_graph.py`, `omni_mcp.py` and
`.ai/graph-viewer/`) using `git merge-file` against the ref recorded in
`.ai/omni-version.json`. The entrypoints in `.ai/entrypoints/` are not merged:
they are regenerated from `make_ai.py` by `omni sync`.

- Untouched-by-you files that changed upstream are updated automatically.
- Files you customized that the template didn't touch are left alone.
- Files both sides changed are merged; a genuine conflict is left with
  `<<<<<<<`/`>>>>>>>` markers for you to resolve by hand, same as a git merge.
- `.ai/project-configuration.md`, `.ai/project-map.md`,
  `.ai/requirements/requirements.json`, `.ai/failures/failure-ledger.json`,
  `.ai/test-suites.json` and `CHANGELOG.md` are never touched: they are
  yours, not the template's.

`--source` must point to a git checkout of OmniEngineering (not a plain
folder copy) since reconstructing the merge base requires its commit
history. It may also be a git URL (`https://`, `ssh://`, `git://`, `file://`
or `user@host:path`): the repository is cloned in full to a temporary
directory, used, and removed afterwards, and the URL is what
`.ai/omni-version.json` records. The list of files to merge comes from the
source itself (its `make_ai.py` answers a hidden `_manifest` command), so a
file the template added since your copy was written is picked up on the first
update; a source too old to answer falls back to your copy's own list, with a
note. Pass `--include-legal` or `--include-presentation` to also merge
those optional bundles.

**Already adopted OmniEngineering before `omni update` existed?** There's no
`.ai/omni-version.json` yet, so a plain `omni update` will refuse (it has
nothing to compare against). Fix that once, from the adopted project:

```bash
./omni update --source ../OmniEngineering --bootstrap
```

This merges nothing -- it just records today as the starting point. Every
`omni update` after that works normally.

**Keeping Arbiter level.** `omni arbiter install` records the installed Arbiter
version and its source under `arbiter` in `.ai/omni-version.json`, next to the
template ref (`omni update` keeps that key). `omni doctor` warns when the
installed `arbiter` no longer matches the record, and `omni update` warns when
your `completion.arbiter_gate` rule runs a different command than the current
template; the rule is yours, so update never rewrites it.

**Taking a newer Arbiter (REQ-068).** "Latest" means the newest Arbiter commit
OmniEngineering's CI has checked: the pin in the template. When Arbiter was
installed from its own repository, `./omni update` reinstalls it at the pin the
updated template carries, by running the new `make_ai.py`'s
`arbiter update --keep-rule` (your gate rule is left alone). `--skip-arbiter`
turns that off and `--dry-run` only prints it. A fork, a local checkout, a
vendored `arbiter/` subtree or a conflicted `make_ai.py` is left alone, and a
failed reinstall (on Windows, a running `arbiter mcp` server locks
`arbiter.exe`) prints the command to rerun without failing the update.
`omni arbiter update` and `sync` with no `--source` also move to the pin, and
`omni doctor` warns while the recorded commit lags it, which is how the
`omni update` that first delivers this change, still running the old code, is
followed up. Arbiter `main` before Omni's CI has checked it is
`./omni arbiter update --ref main`.

One command brings all of it level, and a narrower one does the
package-and-rule part:

```bash
./omni arbiter sync --dry-run       # prints the steps and their commands, runs nothing
./omni arbiter sync                 # reinstall at the recorded commit (or subtree pull + pip install -e), the record, baseline, doctor
./omni arbiter update --dry-run     # prints every command, writes nothing
./omni arbiter update               # reinstall at the recorded commit, the rule, a vendored subtree, the record
./omni arbiter update --ref <commit> # move to another Arbiter commit (and, in this repository, move the pin)
```

`arbiter sync` runs the steps in order, prints each before it runs and stops
at the first non-zero exit naming the step and what to do (a subtree conflict:
resolve it in `arbiter/`, commit, rerun); `--source`, `--branch`,
`--skip-baseline` and `--dry-run` are its switches.

It reinstalls the package from the recorded source (or `--source`, with
`--skip-pip` to leave pip alone; `--ref <commit>` pins a `git+` source to that
commit). When the source names a commit the installed copy was not built from,
that is two pip runs, `--force-reinstall --no-deps` then a normal install,
because pip keeps an installed copy whose version number matches even when its
commit differs (REQ-067). It rewrites the rule's `validation` to the
template unless `--keep-rule`, and, when `arbiter/` is a vendored subtree (it
carries `pyproject.toml` and `.ai/omni-version.json`), runs
`git subtree pull --prefix arbiter <source> main` in the mode the subtree was
added with: it reads the newest commit carrying `git-subtree-dir: arbiter`,
treats a `git-subtree-mainline` trailer as unsquashed history and its absence
(a "Squashed 'arbiter/' ..." commit) as squashed, and refuses to mix the two
unless `--force` (`--squash` asks for a squashed pull). It re-records the
version last. Afterwards run `omni arbiter baseline --refresh` once the gate is
green, so the baseline matches what the upgraded Arbiter reports.

After adopting or updating, run `./omni doctor`, and `./omni map` when the
project's structure changed.

The entrypoints in `.ai/entrypoints/` and the root shims are generated from
`make_ai.py` by `./omni sync`; an edit to them is reported as drift by doctor
and overwritten by the next sync. Put project-specific instructions in
`.ai/core-context.md`, `.ai/project-configuration.md` or a rulepack instead.

## Configure a Project

Before using the workspace on a real project, fill in:

```text
.ai/project-configuration.md
```

At minimum, define:

- Project name.
- Repository type.
- Primary language or stack.
- Package manager.
- Build command.
- Test command.
- Lint command.
- Typecheck command.
- Changelog location.
- Documentation locations.
- Branching or pull request standard.
- Comment style.

Then customize:

```text
.ai/rules/universal-engineering-ruleset.json
```

Replace the angle-bracket placeholders with project-specific values (doctor
warns while any remain) and add project requirements with `./omni requirement
add`. In Claude Code, the `clarify` skill turns a request into requirements:
see [Assistant skills](#assistant-skills).

## Daily Use

Once the workspace is initialized, keep the root assistant files boring. Most
changes should happen inside `.ai/`.

| Need | Edit or run |
| --- | --- |
| Low-token loading contract | `.ai/context-brief.md` |
| Global assistant behavior | `.ai/core-context.md` |
| Project commands and placeholders | `.ai/project-configuration.md` |
| Portable model loading order | `.ai/context-manifest.json` |
| Generated project structure map | `./omni map` (writes `.ai/project-map.md`) |
| Tool-specific entrypoint text | `make_ai.py` (`ENTRYPOINT_SOURCES`), then `./omni sync` |
| Local, DeepSeek, or generic model prompts | `.ai/adapters/` |
| OpenRouter or model-gateway prompts | `.ai/adapters/openrouter.md`, `.ai/adapters/model-router.md` |
| Task execution guidance | `.ai/playbooks/` |
| Completion gates | `.ai/checklists/` |
| Body-of-knowledge guidance | `.ai/knowledge/` |
| Strict operating rules | `.ai/rules/universal-engineering-ruleset.json` |
| Requirement registry | `./omni requirement add / update / complete` (never by hand) |
| Machine-readable contracts | `.ai/schemas/` |
| Implementation workflow | `.ai/rules/controlled-implementation.json` |
| Completion and reporting workflow | `.ai/rules/completion-workflow.json` |
| Data contracts and transformations | `.ai/rules/data-governance.json` |
| Fallback assistant behavior | `.ai/rules/fallback-llm-rules.json` (the contract text is generated: `FALLBACK_CONTRACT` in `make_ai.py`) |
| Security exclusions | `.ai/.ignore` |
| Change history | `CHANGELOG.md` |
| Failure ledger | `./omni failure add / update` |
| Test suites | `./omni test detect --write`, `./omni test add` |

Example prompt:

```text
Implement REQ-014. Use the minimum access scope from the requirement and follow
the completion workflow in .ai/rules/completion-workflow.json.
```

Where Arbiter is wired in (the `completion.arbiter_gate` rule exists), the order
at the end of a task is fixed: `./omni gate` first, which runs Arbiter and leaves
its report under the rule's `--out` directory, then `./omni requirement complete
<ID>`. Completion reads that report and refuses when `arbiter` is not installed,
when there is no report, when the report is stale (it names another commit, or a
changed file is newer than the scan) or when its gate failed, and each refusal
ends with the command to run (`./omni gate`). The escape hatch is
`--no-arbiter-check "<why, 10+ chars>"`, which completes anyway and records the
reason as a risk note on the requirement -- so a skipped check is visible in the
registry, never silent.

## Assistant Skills

`.claude/skills/clarify/SKILL.md` is a Claude Code skill for the start of a
task: it reads the code and `omni graph why` before asking anything, asks at
most four ranked questions per round, states its assumptions, drafts
requirements with measurable acceptance criteria, orders them into slices, and
registers them with `./omni requirement add` once the plan is approved. It is
written for plan mode and also covers the default, accept-edits and auto
modes. A time-boxed form handles one-line prompts.

`omni adopt --tools claude` (or `--tools all`) copies it. Claude Code lists it
as `clarify`; invoke it with `/clarify` or let it trigger on a new feature
request. Other assistants can read the file as a playbook.

`.claude/skills/swe-docs/SKILL.md` tells an assistant when to run
`./omni docs build` (before a design review, after clarifying requirements,
before calling a slice done, before a release) and which generated document
answers which question. `omni adopt --tools claude` copies it beside
`clarify`. `omni update` merges it into earlier adopted workspaces that have
`CLAUDE.md` or `.claude/`. It leaves `clarify` alone, because adopters often
keep their own version of that skill.

## Command Reference

`omni` needs Python 3.10 or newer and nothing outside the standard library,
except `omni graph build` (tree-sitter, see [Code Graph](#code-graph-omni-graph))
and `omni arbiter` (Arbiter). Run it as `./omni` from the project root, or
install the `omni` console script once from a checkout of this repository with
`python3 -m pip install -e .`. Every command has `--help`; this table is the
map.

`omni` and Arbiter run on Linux, macOS and Windows. CI runs on all three
(`ubuntu-latest`, `macos-15-intel`, `windows-latest`): the test suite on
Python 3.10 and 3.12, and doctor and the gate against the pinned Arbiter commit
on 3.12 only, since Arbiter's gate needs Python 3.11 or newer. The macOS jobs use
GitHub's Intel runner because its Apple Silicon queue was not handing out
machines on 2026-12-18 (REQ-067).

| Command | What it does |
| --- | --- |
| `omni doctor [--json] [--probe]` | Check workspace health; ends with a `Posture:` line. `validate` is an alias. |
| `omni sync [--force]` | Regenerate `.ai/entrypoints/`, the root shims and `.cursorignore`. |
| `omni map` | Write `.ai/project-map.md` (`--max-depth`, `--max-entries`, `--include-ai`). |
| `omni context [profile] [--extra FILE] [--json]` | Print the file set of a context profile: `minimum`, `implementation`, `review`, `deep_policy`. |
| `omni adopt --target DIR` | Copy the workspace into another project (see [Add The Workspace To A Project](#add-the-workspace-to-a-project)). |
| `omni update --source DIR\|URL` | 3-way-merge template changes (`--dry-run`, `--bootstrap`). |
| `omni requirement add / draft / show / list / search / update / complete / archive / renumber` | The requirements registry ([Low-Friction Editing](#low-friction-editing)). |
| `omni failure add / update / show / list / search / check` | The failure ledger ([Failure Ledger](#failure-ledger)). |
| `omni test detect / add / remove / list / check / run` | The test-suite registry ([Using it in your own project](#using-it-in-your-own-project)). |
| `omni gate [--no-memo]` | Run the completion rulepack against the change set; exit 1 on a failed required rule. `--hook` is the Claude Code Stop-hook mode. |
| `omni waive RULE --reason TEXT [--requirement ID]` | Record an auditable waiver for one gate rule (appended to `.ai/gate-waivers.jsonl`). |
| `omni hook install [--settings FILE]` | Add the Claude Code Stop hook that runs `omni gate --hook` (default `.claude/settings.json`). |
| `omni hook install-git [--force] [--with-graph-rebuild]` | Write `.githooks/pre-commit` (runs `omni gate`) and set `core.hooksPath`; commit `.githooks/` so other clones can opt in. Optionally a post-commit graph rebuild. |
| `omni rule add --rulepack ALIAS --statement TEXT` | Add a rule to a rulepack. |
| `omni graph build / show / trace / why / lineage / timeline / impact / findings / sources / schema / benchmark / render / view` | The project graph ([Code Graph](#code-graph-omni-graph)). |
| `omni components build / show / trace / reuse / dupes / view` | The component map: applications, components and files with reusability, maintainability, dependencies, change impact and duplication suspects; `view` writes a browsable HTML page. See [Component map](#component-map). |
| `omni docs build [--root DIR] [--output DIR] [--graph FILE] [--no-graph-rebuild] [--check] [--detail summary\|full]` | Generate the engineering documents and Mermaid diagrams ([Generated Docs](#generated-docs-omni-docs)). |
| `omni mcp serve / tools` | The MCP server ([MCP server](#mcp-server-the-graph-as-tools-for-any-assistant)). |
| `omni arbiter install / baseline / update / sync` | Install, baseline and upgrade Arbiter ([Arbiter alongside the workspace](#arbiter-alongside-the-workspace)). |

`sync` checks that the required `.ai/` files exist, then rewrites only the
generated files. It never touches `.ai/rules/`, and it skips an existing root
file omni did not write unless `--force`.

`map` lists the project's files and directories (no contents) for LLM
navigation, filtering `.ai/.ignore`, `.gitignore` and common dependency,
build, cache and VCS directories. Re-run it after moving files or adding
top-level modules.

The doctor checks:

- Required `.ai/` source-of-truth files.
- JSON parse validity.
- Universal ruleset structure.
- Structured rulepack IDs, required keys, rule IDs, severities, and statements.
- Requirement registry structure and duplicate IDs, including an id that the root
  registry (or its archive) shares with a vendored workspace's registry: that is an
  error naming both files, since one id must name one requirement.
- Assistant pointer drift.
- Assistant entrypoint source drift.
- Synced ignore file drift.
- Workspace file placement.
- Fallback rule availability.
- License, notice, and trademark policy presence.
- Vendored workspaces: a directory carrying its own `.ai/omni-version.json` (a
  subtree such as an adopter's `arbiter/`) must run the same CLI files as
  this checkout; drift names the directory and the `omni update` command that
  brings it level.
- Registered MCP servers: every stdio server in `.mcp.json` is launched for real,
  taken through `initialize` and `tools/list`, and must answer with at least one
  tool (a registration that no longer starts would otherwise fail silently). A
  successful probe is remembered for 24 hours in the git directory, keyed on
  `.mcp.json`, `PATH` and the server's executable (path, mtime, size), so a
  repeat `omni doctor` or `omni gate` reads the memo and says when the server was
  probed; `omni doctor --probe` launches the servers again, a failed probe is never
  remembered, and `OMNI_DOCTOR_NO_MEMO=1` turns the memo off.
- Arbiter baseline: once `completion.arbiter_gate` is wired, `.arbiter/baseline.json`
  must exist, be no older than the newest fixed failure-ledger entry, and match
  the current `arbiter.yaml` (`config_hash`); each gap names
  `omni arbiter baseline`.
- Arbiter version: the installed `arbiter` must match the version recorded in
  `.ai/omni-version.json`; drift names `omni arbiter sync`.
- Commit identity: every commit since the gate base (the last 20 when there is
  none) must carry `git config user.email` as author and committer, and never a
  `.local` or `localhost` domain; a mismatch is a warning naming the commit,
  the email and the fix (`git commit --amend --reset-author`, or a rebase).
  Skipped when no email is configured.
- Failure ledger completeness (`omni failure check`), the test-suite registry
  and `.ai/graph-config.json` (unknown keys and wrong types).
- Generated project map availability, and that it covers the current
  top-level directories.
- README architecture references.
- Changelog presence, and that no commit since the last `CHANGELOG.md` update
  is missing from it.

After the `Result:` line the doctor prints one `Posture:` line, the state of the
workspace in a glance:

```text
Posture: arbiter score 96.7 (coverage 97%, full scan 2026-10-09 09:06) · gate passed (new high+ 0, fresh) · failures open 1 · requirements open 3 (pending 2, proposed 1)
```

The Arbiter part reads two reports under the parent of the `completion.arbiter_gate`
rule's `--out` directory (and one level below it: `arbiter-out/baseline/`,
`arbiter-out/omni-gate/`), because the gate's `--changed` run is a partial scan
whose grade is withheld by design. The first part is the newest *full* report
(`scan_scope.mode: full`, written by `omni arbiter baseline` or a plain `arbiter
scan`): its score (or `grade withheld`), coverage and when it ran, or `arbiter no
full scan (run ./omni arbiter baseline)`. The second is the newest *partial* report,
the gate's own: `gate passed` or `gate failed` with the unsuppressed new
high-or-critical findings and `fresh` when it still describes HEAD, `gate stale:
<reason>` when it names another commit or a changed file in the rule's scope is
newer than the scan (an unreadable report counts as stale, with the reason), or
`gate no report (run ./omni gate)`. `arbiter not wired` replaces both when no such
rule exists. Then the open (or mitigated) failure-ledger entries and the open
requirements by status.

`omni doctor --json` (and `validate --json`) print the same report as JSON instead:
`{"schema_version": 2, "ok", "passed", "warnings", "errors", "posture"}`.
`posture.arbiter` carries `wired`, `full` and `gate`; the `schema_version` 1 keys at
its top level (`present`, `fresh`, `grade`, `coverage`, `gate_passed`, ...) are kept
for one release, filled from the `gate` block. Keys are only ever added, never renamed
or removed within a schema version, so a script or a CI step can read `ok`, `errors`
and `posture.arbiter` without parsing the text.

## Code Graph (omni graph)

`omni map` tells an assistant where files live. `omni graph` tells it how the
code inside those files actually connects -- which function calls which,
which class inherits from which, which module imports which -- as a real,
traversable graph, not a vector index. There are no embeddings and no
similarity scores: every node is a code entity read straight out of a
tree-sitter syntax tree, and every edge is tagged with exactly where it came
from:

- **EXTRACTED** -- a fact read directly from one source site: this import
  statement names this module; this call site names this function; this
  class statement names this base class. Nothing was resolved.
- **INFERRED** -- resolved by traversing the graph itself (following imports
  and scopes across files to find the actual definition a name refers to),
  or, if you configure a semantic API, by that API. An INFERRED edge always
  sits on top of an EXTRACTED edge that justifies it; an unresolved
  reference is left EXTRACTED-only rather than guessed.

Build the graph:

```bash
omni graph build               # every language found (--languages auto)
omni graph build --if-stale    # only when HEAD, a registry, the ledger or an Arbiter report moved
```

Python, JavaScript and TypeScript have dedicated extractors. Java, Go, Rust,
C#, C, C++, Ruby, PHP, Kotlin, Swift, Scala, Bash, Lua, Dart, Elixir, Haskell,
OCaml, Perl and Zig go through one grammar-driven extractor. A language whose
grammar is not installed still appears as file nodes, with a note in the build
summary naming the package to install. SQL migrations need no grammar: they
are replayed into tables, columns and foreign keys, which `omni graph schema
[--table T] [--format text|mermaid|json]` prints. `omni gate` runs the
`--if-stale` check itself after every gate when a graph file exists.

This needs tree-sitter and its per-language grammars, which are an optional
extra so the workspace stays dependency-free by default. If you cloned this
repo (its `pyproject.toml` is present):

```bash
python3 -m pip install -e ".[graph]"
```

If you adopted `omni`/`make_ai.py`/`omni_graph.py` into another project via
`omni adopt --include-cli` (no `pyproject.toml` from this repo there), install
the same packages directly instead:

```bash
python3 -m pip install "tree-sitter>=0.23,<1.0" "tree-sitter-python>=0.23,<1.0" \
  "tree-sitter-javascript>=0.23,<1.0" "tree-sitter-typescript>=0.23,<1.0"
```

On Debian/Ubuntu (and other PEP 668 "externally managed" Pythons) `pip`
refuses system-wide installs. Use a virtualenv and run `build` with its
interpreter, rather than `--break-system-packages`:

```bash
python3 -m venv ~/.venvs/omni-graph
~/.venvs/omni-graph/bin/pip install "tree-sitter>=0.23,<1.0" "tree-sitter-python>=0.23,<1.0" \
  "tree-sitter-javascript>=0.23,<1.0" "tree-sitter-typescript>=0.23,<1.0"
~/.venvs/omni-graph/bin/pip install tree-sitter-java tree-sitter-go   # one per further language you use
~/.venvs/omni-graph/bin/python ./omni graph build
```

The per-language packages are named `tree-sitter-<language>` (`tree-sitter-c-sharp`
for C#). If `tree-sitter-language-pack` is installed instead, its grammars are
used for any language whose own package is missing.

You do not have to remember the long form: if `omni graph build` finds tree-sitter
missing, it re-runs itself under `~/.venvs/omni-graph/bin/python` (or the
interpreter named by `OMNI_GRAPH_PYTHON`) when that venv has the packages, so a
plain `./omni graph build` works. If no such venv exists it prints the setup
commands above instead of a `pip install` that would be refused.

Without tree-sitter, `omni graph build` stops with an install message
instead of a traceback. Every other `omni graph` command only reads the JSON
`build` wrote, so it needs only the standard library.

Ask how two symbols are connected -- this is the point of the feature. A
plain name resolves if it's unique; use `Class::method` or the full
`file::path` id to disambiguate, the same identifiers the graph's own JSON
uses:

```bash
omni graph trace run_doctor "DoctorReport::error"
```

```
make_ai.py::run_doctor
  --[calls, INFERRED]--> make_ai.py::DoctorReport
  --[defines, EXTRACTED]--> make_ai.py::DoctorReport::error
```

Inspect one symbol's direct connections:

```bash
omni graph show "make_ai.py::DoctorReport"
```

See the whole thing as an actual graph -- a force-directed node-link SVG,
not a chart -- rendered by a small pure-Python layout (no numpy/networkx;
`render`, like `trace`/`show`, only needs the standard library):

```bash
omni graph render
```

This writes `.ai/project-graph.svg`: circles are symbols (sized by
module/class/function, colored by language), lines are resolved edges
(`calls`/`imports`/`inherits` in color, `defines` faint). It updates every
time you run it, so it always reflects the current state of your project --
regenerate it after significant changes the same way you'd re-run `omni
map`. Large graphs are capped to the highest-degree `--max-nodes` (default
300); use `--focus <symbol> --depth 2` to render just one area's
neighborhood instead of the whole codebase, and `--include-external` to
also show unresolved references (stdlib calls, third-party imports).

List everything the graph knows, not just one symbol:

```bash
omni graph show --all                       # every symbol, grouped by file, with in/out edge counts
omni graph show --all --kind class --sort degree --limit 20
omni graph show --all --file 'frontend/*' --language typescript
omni graph show --all --edges --include-external   # also print edges and unresolved references
```

Explore it interactively in 3D -- rotate, pan, zoom, click a node to read
it, double-click to pull its neighbours into the view:

```bash
omni graph view --open
```

This writes `.ai/project-graph.html`, one self-contained file (about 1.5 MB
plus your graph) that works offline: nothing is fetched at view time. It
starts with the 500 best-connected symbols (`--max-initial`, or `--all`,
or `--focus <symbol> --depth 2` for one neighbourhood) and grows as you
expand. The page has search, language and edge-type filters, colouring
by layer, kind, language, top-level directory, role, finding category or
finding severity, an INFERRED-edge toggle, an edge-strength slider, and a
detail panel that lists each symbol's callers and callees: click any of them
to jump there. Nodes and edges are scaled by distance so outliers far from the core cluster
and far-away edges stay readable; the styling follows the OmniEngineering brand
(`#e0475c` on `#0f0f12`). It needs a WebGL-capable browser; the SVG from `omni
graph render` and `show --all` remain for everything else. The output is
git-ignored like the JSON and SVG.

Under WSL, `omni graph view` prints the `file:///C:/...` URL (and the plain Windows
path) that a Windows browser can open, not the Linux `/mnt/c/...` path it cannot,
and `--open` launches your default Windows browser through `cmd.exe`.

The 3D engine is the unmodified [3d-force-graph](https://github.com/vasturiano/3d-force-graph)
bundle (MIT, (c) Vasco Asturiano), which renders with [three.js](https://threejs.org)
(MIT) and contains 33 other permissively licensed packages. Their notices
live in `.ai/graph-viewer/THIRD_PARTY_NOTICES.md` and are embedded in every
generated page. The assets in `.ai/graph-viewer/` are excluded from
`.ai/.ignore` so assistants do not read the 1.3 MB minified bundle.

Every query command (`show`, `trace`, `why`, `lineage`, `timeline`, `impact`,
`findings`, `sources`, `benchmark`) takes `--json` for one machine-readable
document; `build --json` and `render --json` print a summary. The read-only
ones are also MCP tools ([MCP server](#mcp-server-the-graph-as-tools-for-any-assistant)).

Add `--semantic` to `build` to also run an opt-in enrichment pass tagged
`INFERRED` via a configured API. Nothing leaves this machine unless you set:

```bash
export OMNI_GRAPH_SEMANTIC_API_URL=https://your-endpoint
export OMNI_GRAPH_SEMANTIC_API_KEY=...   # optional
export OMNI_GRAPH_SEMANTIC_MODEL=...     # optional
omni graph build --semantic
```

Every relation the API suggests is checked against known graph symbol names
before being added as an edge, so a hallucinated relation can't be written
into the graph silently.

### Six layers: code, governance, history, assurance, workspace, components

`omni graph build` builds six layers in one graph, each with its own nodes and
edge types, so a single traversal can go from a line of code to why it exists,
when it changed, how it is proven, and which rule stops it breaking again. This
is what keeps long histories manageable: instead of rereading a changelog or a
git log, ask the graph what is tied to the thing you are about to touch.

| Layer | Nodes | Edges | Source |
| --- | --- | --- | --- |
| **code** | modules, classes, functions, tables | `calls`, `imports`, `defines`, `inherits`, ... | your source (tree-sitter, SQL migrations) |
| **governance** | `requirement`, `changelog` | `touches`, `records`, `mentions` | requirement files, changelog |
| **history** | `commit` | `delivers`, `modifies`, `logged_in`, `follows` | the git log |
| **assurance** | test files, `suite`, `failure`, `finding`, `arbiter_rule`, `cwe` | `verifies`, `contains`, `covers`, `affects`, `arose_in`, `guards`, `fixed_by`, `recurs`, `flags`, `cites`, `recorded_as`, `introduced_by`, `violates`, `classified_as`, `specified_by`, `mentions_rule` | tests, the suite registry, the failure ledger, the newest Arbiter reports |
| **workspace** | `rulepack`, `rule`, `playbook`, `checklist`, and OmniEngineering's own code | `defines`, `prevented_by` | `.ai/rules`, `.ai/playbooks`, `.ai/checklists`, the `tooling_paths` files |
| **components** | `application`, `component` | `groups`, `composes`, `depends_on` | derived from the other layers (see [Component map](#component-map)) |

- A requirement `touches` the files in its declared scope (EXTRACTED) and the
  files changed by commits that deliver it (INFERRED). Changelog entries `record`
  the requirements they name and `mention` the files they cite.
- Every commit is a node, chained in order (`follows`). A commit `delivers` the
  requirement named in its subject line (a body that cites another project's id is
  ignored), `modifies` the files it changed, and is `logged_in` the changelog entry
  whose heading it added. A squash commit with no id in its message is tied to the
  requirement its changelog entry records (INFERRED).
- The assurance layer is about **your project's tests**. Test files (`test_*.py`,
  `*.test.ts`, `*Test.java`, `tests/`, ...) and anything a registered suite claims
  move to it, and `verifies` edges connect each test file to the code it calls.
  OmniEngineering's own files are tooling: they sit in the workspace layer and are
  never counted as tests, suites, or coverage. A suite groups its test files, says
  how to run them, and `covers` the code it is meant to cover.
- The failure ledger adds a `failure` node per entry with its symptom and root
  cause, linked to the code it affected, the requirement, the tests or suite that
  `guard` it, the rule or playbook that prevents a repeat (`prevented_by`, into the
  workspace layer), and any earlier failure it repeats.
- Every unsuppressed Arbiter finding is a `finding` node named by its id
  (`f:17a59c37fc20`). It `flags` the file and the smallest function, class or
  method around its line, `violates` an `arbiter_rule` node, is
  `classified_as` each `cwe` node, `cites` the requirement in its `req:<ID>`
  tag, is `introduced_by` the commit `git blame` gives for its line, and is
  `recorded_as` the ledger entry whose `how_detected` quotes its id. A rule is
  `specified_by` the requirement a report, changelog bullet, rule pack or
  registry entry names beside it, so a finding traces to an `ARB-###` or
  `REQ-###` id even on a full scan with no `req:` tags. The rule's
  description and fix are copied; the evidence never is. Directory nodes
  `contain` their files, so root > directory > file > symbol > finding is a
  path. The edge-by-edge detail is in
  [docs/arbiter-integration.md section 5](docs/arbiter-integration.md#5-findings-in-the-graph-and-how-to-trace-one).
- Markdown docs (README, `docs/`, skills) `mention` the project files they name
  in backticks or link to; `omni graph why <file>` lists them under docs.

### Component map

`omni components build` turns the graph into a map an engineering team (or an
LLM) can use to find what already exists before building it again. It groups
the code into **applications** (top-level directories) and **components**
(directories under each source root, split one level deeper when large), whose
**sub-components** are the files. Every entry carries annotations computed from
the graph, each with the facts behind it:

- **Reusability**: who consumes it (files, other components, other
  applications), as a category (`cross-app`, `shared`, `reused`, `single-use`,
  `entry-point`, `framework-wired`, `test-only`, `unreferenced`; components are
  `cross-app`, `library`, `feature`, `top-level` or `unreferenced`) and a
  0-100 score.
- **Maintainability**: an A-E grade with its reasons: file size, test reach,
  churn in the last 90 days, recorded failures, coupling, dependency cycles,
  duplication.
- **Dependencies**: what it uses and what uses it, the transitive
  **downtrace** (everything it pulls in) and **change impact** (everything that
  depends on it), the requirements that touched it and its external packages.
- **Duplication suspects**: same-named definitions or near-identical files in
  different components, scored by token similarity. Across applications this is
  usually the same logic written twice.

```bash
omni components build                 # writes .ai/component-map.md and .ai/component-map.json
omni components reuse unit search     # what already exists? search the reuse catalog
omni components show frontend/src/hooks   # one component (or file) with every annotation
omni components trace backend/.../service --up   # change impact: what depends on it
omni components dupes --cross-app     # the same logic written in two applications
omni components view --open           # a browsable HTML page: search, filters, one card per component
```

The graph viewer's **Components** view draws applications and components,
coloured by reusability or maintainability grade; double-click a component to
open its files. Imports the code graph left unresolved (relative paths,
directory index files, dotted Java/Python names) are resolved here, and calls
resolved only by name never create a dependency across languages or
applications. Files headed `GENERATED from <source>` (output of a sync script)
count as their source, so a library copied into two apps shows as `cross-app`.

Optional `.ai/component-config.json` sets explicit components (`components:
[{"id", "name", "paths", "role", "description"}]`), `applications`,
`split_threshold`, `exclude`, `entry_points`, `shared_paths`,
`duplicate_ignore_names` and `similarity_threshold`. Knowledge the graph cannot
see (owner, "platform-specific by design", deprecated) goes in
`.ai/component-annotations.json` as `{"components": {"<id>": {"owner": "...",
"status": "...", "notes": ["..."], "reuse": "<override>"}}, "modules": {...}}`
and is merged into both outputs.

Traverse across the layers:

```bash
omni graph why omni_graph.py        # requirements, changelog, commits, tests, suites, failures, rules
omni graph why REQ-021              # files touched, changelog entries, commits, failures
omni graph why FAIL-003             # affected code, regression tests, prevention, fix commits
omni graph why a1b2c3d              # a commit: requirements, changelog entry, files, previous/next commit
omni graph why backend-junit        # a suite: its test files, what it covers
omni graph why f:17a59c37fc20       # an Arbiter finding: rule, severity, category, flagged code, requirement, ledger entry
omni graph findings --tree --severity high   # findings by directory, with what each is tied to (--under, --dimension, --json, --view)
omni graph findings --cwe CWE-89 --rule 'arbiter/python.*'   # by weakness class or rule id (glob or substring)
omni graph why CWE-89               # every finding of one weakness class, the rules that carry it, the files
omni graph impact src/db.py CWE-89  # start from given paths, CWE ids, rule ids or finding ids instead of the change set
omni graph lineage REQ-021          # everything upstream and downstream of it, no second endpoint needed
omni graph lineage a1b2c3d --up     # a commit: the requirement and previous commit that led to it
omni graph lineage FAIL-003 --depth 3 --json   # a failure: cause above it, tests, rules and fixes below it
omni graph timeline REQ-021         # everything dated that is tied to it, oldest first
omni graph impact                   # what the pending change set reaches: requirements, failures, suites, tests, rules, commits
omni graph impact --changed main --depth 3 --json   # a different base commit, a wider walk, machine-readable
omni graph show --all --layer history --kind commit
omni graph build --layers code,governance      # skip layers; --max-commits N bounds the git scan
```

`omni graph impact` starts from the files `omni gate` would check (the working tree
plus the commits since the merge-base, or since `--changed BASE`), resolves each the
way `why` does, and walks the cross-layer edges in both directions, two hops by
default, never a code edge: the result is bucketed by kind, each entry carrying the
hop count and the edge it was reached by, with the paths the graph does not know
listed as `unresolved`. When `.ai/project-graph.json` exists, `omni gate` prints the
same walk as one line beside the changed set (`impact: 2 requirement(s), 1 failure(s),
1 suite(s), 3 test file(s), 2 rule(s); 1 path unresolved`) -- advice, never a verdict:
a stale or broken graph prints nothing and changes nothing. `omni test run --impacted`
uses the same walk to pick the suites worth running.

Measure the token-savings claim instead of just asserting it, on your own project's own graph, right now:

```bash
omni graph benchmark          # a targeted query vs. grep-and-read-whole (git show for a commit), for real
omni graph benchmark --json
```

For one real requirement, commit, failure and file this project's own graph already has (never invented,
never hardcoded to a specific project), it runs the graph query and the naive alternative -- a plain-text
grep for the name, then every matching file read in full; a commit compares against `git show`, the diff a
person would actually read -- and reports both sizes. "Tokens" are `chars / 4`, a labelled rough estimate,
not a real tokenizer. Two safeguards keep the file case honest: it only ever picks an already-parsed
source module (never a generic file node, so a `.pptx` or an image can't win) and only a git-tracked one
(so a gitignored multi-hundred-megabyte build log that merely happens to have a graph node can't either --
both were real results the first time this ran).

### The viewer

`omni graph view` writes one self-contained, offline HTML page (nothing is fetched when it opens).

- **2D or 3D, one big switch.** The 2D view is a flat Canvas 2D drawing you pan (drag) and zoom
  (scroll or pinch); it never tilts and needs no WebGL or video memory, so it suits low-power
  machines. It is the default. The 3D view orbits in space and needs WebGL; it is created only when
  chosen and destroyed when you switch back, so 2D never holds a GPU context. `--mode 2d|3d|auto`
  sets the start (`auto` remembers your last choice).
- **Views, not layer switches.** Tabs across the top (Everything, Code, Requirements, History, Tests &
  failures, Rules & playbooks, Database, and Findings when the graph has any) each set the layers, colours and layout for one purpose. A strip
  under them names the current view in large type, explains it in a sentence, and shows a colour key
  with counts for what is on screen. Each layer has one strong hue; kinds also have distinct shapes in 2D
  (diamond requirement, triangle commit, hexagon failure or table, page change-log entry or playbook).
- **2D layouts.** *Network* (connected things sit together), *Layers* (one labelled band per layer, parents
  kept beside their children, so links between layers stay short), and *Tree* (files, classes and methods
  as a tree, parent to child; everything without a parent is listed below, grouped by kind).
- **Select a node and its whole chain lights up.** Everything upstream of it (what led to it) is drawn in
  cyan and everything downstream (what came from it) in gold, with bold links; the rest recedes, and the
  view zooms to that chain. The panel chooses Up, Both or Down and how many links deep. The detail panel
  shows a breadcrumb (`file > class > method`) and buttons that bring in what it connects to, grouped by
  layer. A node with no parent or child highlights what it connects to instead.
- **Trace a path between any two things.** Set a From and a To (in the *Trace a path* menu, from search
  results, or with *Trace from here / to here*) and the shortest chain of links is drawn in pink, every
  node on it labelled, with the steps written out.
- **Search.** Every word must match; `kind:commit`, `layer:assurance`, `lang:java` and `file:...`
  narrow it; results show kind, date and summary, and go to / trace from / trace to buttons; arrow keys and
  Enter work; a miss suggests the closest things. With nothing typed, a kind lists everything of that kind.
- **Comfort.** Every menu section collapses (remembered), every option has a tooltip, filter groups have
  All / None, and there is a soft-grey light theme (not pure white) as well as the dark one.
- **Mouse and keys.** 2D: drag (or Ctrl+drag) pans, scroll or pinch zooms. 3D: drag orbits, Ctrl+drag
  (Cmd+drag on macOS) or right-drag pans, scroll zooms. Click selects, double-click (or `E`) brings in a
  node's neighbours, `T` sets the selected node as the trace start, `F` fits the view, `/` jumps to
  search, `?` opens the help card, `Esc` clears the selection and the trace.

- **Findings.** When the graph holds Arbiter findings, a *Findings* tab lays them out as a tree under the
  directory, file and symbol they were raised on (`root › dir › file › Class › method › finding`), with the
  requirements they cite and the failures they were recorded as. Two more colour modes, *finding category*
  (Arbiter dimension) and *finding severity*, colour the findings and leave everything else in its layer
  colour; a *Filter: findings* section has severity and category rows; the search accepts `severity:high`,
  `dim:security` and `rule:secrets`, and matches finding ids and rule ids. A finding's panel shows
  `path:line` with a Copy button and an editor link, the rule, severity, category and status, *Trace to
  requirement* / *Trace to failure* buttons, and a copyable `arbiter review <report> --rule <rule_id>`
  line. `omni graph findings --view` opens the viewer on that tab.

`omni graph render` draws the code layer only unless you pass `--all-layers`; findings are coloured by
category, sized by severity, and a `new` finding wears a ring (see the "findings by category" legend).

### Trace an Arbiter finding

The gate produces findings; the graph makes each one a node you can walk from the line of code to
the requirement it belongs to and the ledger entry that closes it:

```bash
omni gate                                     # runs `arbiter gate` through completion.arbiter_gate; writes arbiter-out/omni-gate/report.json
omni graph build --if-stale                   # the reports' unsuppressed findings become `finding` nodes (omni gate also does this)
omni graph why f:17a59c37fc20                 # finding text and fix, rule, CWE, flagged file and symbol, introducing commit, traced-to requirement, failure
omni graph findings --tree --severity high    # every high finding by directory, with the requirements, failures and suites it reaches
omni graph view --focus f:17a59c37fc20 --open # the same finding in the viewer, its chain lit up: dir > file > symbol > finding
arbiter review arbiter-out/omni-gate/report.json --rule arbiter/secrets.aws-access-key   # adjudicate it
omni failure add --requirement REQ-012 --title "..." --symptom "..." --detected "arbiter finding f:17a59c37fc20"
omni graph build                              # the finding is now `recorded_as` that ledger entry
```

`omni graph sources` names the reports the build would read: by default the newest full report under
`arbiter-out/` (from `omni arbiter baseline` or `arbiter scan`) as the base and the newest gate report
on top of it. Set `findings_report` in `.ai/graph-config.json` to read one specific report, or to
`null` to leave the findings out.

### Using it in your own project

Nothing is hard-wired to OmniEngineering's layout. Ask what the build would read
from your project, and what it is missing:

```bash
omni graph sources             # per layer: files found, counts, what is missing, how to fix it
omni graph sources --write     # draft .ai/graph-config.json from what it found
```

Only the settings that differ from the defaults belong in `.ai/graph-config.json`:

| Key | Default | Use it when |
| --- | --- | --- |
| `requirements_files` | `.ai/requirements/requirements.json`, `.ai/requirements/requirements-archive.json` | your requirements or issues live elsewhere (a JSON list, or an object with `requirements`, of `{id/key, title/summary, status, scope/files}`) |
| `requirement_id_pattern` | derived from your ids | your ids are unusual (`#42`); by default the exact ids in your registry are matched, so `PROJ-12`, `FEAT_7` and `REQ-001` all work |
| `changelog_files` | `CHANGELOG.md`, `HISTORY.md`, `docs/CHANGELOG.md`, ... | your changelog is named or placed differently (dated `## 2026-01-31`, versioned `## [1.2.0] - 2026-01-31` and `## v1.2.0 (2026-01-31)` headings all work, as do dated `###` sections kept under one `## [Unreleased]` heading) |
| `test_globs` / `exclude_test_globs` | `[]` (naming conventions apply) | your tests do not follow them |
| `exclude_code_globs` | `[]` | directories the code layer must never parse although they are tracked and readable: test corpora with planted defects, vendored examples, generated output (`fixtures/`, `examples/**`) |
| `test_suites_file`, `failure_ledger` | `.ai/test-suites.json`, `.ai/failures/failure-ledger.json` | you keep them elsewhere |
| `ci_files` | `[]` (GitHub, GitLab, Cloud Build, Azure, Jenkins and Makefile are always read) | extra CI files hold your test commands |
| `rules_dir`, `playbook_dirs`, `checklist_dirs` | `.ai/...` | your rules and playbooks live elsewhere |
| `max_commits` | 400 | you want more or less history |
| `findings_report` | `"auto"`: the newest full report under `arbiter-out/` plus the newest report under the `completion.arbiter_gate` rule's `--out` | you want the finding nodes read from one specific Arbiter report, or `null` to leave them out |
| `tooling_paths` | `make_ai.py`, `omni_graph.py`, `omni`, `.ai/*` | set to `[]` if OmniEngineering itself is your project |

A project with no `.ai/`, no git, no requirements, or no tests still builds: each
missing source becomes a note that says what was looked for and how to point at it.
Malformed JSON is reported by file and line instead of silently ignored, and `omni
doctor` validates the config. The suite registry is managed with `omni test`:

```bash
omni test detect [--write]   # find suites from file contents and CI commands; register them
omni test add --name "Backend JUnit" --paths backend/src/test --framework junit --command "cd backend && mvn test" --covers backend/src/main
omni test list | check | remove <id>
omni test run                # run every registered suite's command, one line per suite, exit 1 on any failure
omni test run backend-junit  # by id or name
omni test run --impacted     # only the suites `omni graph impact` ties to the pending change set
```

`omni test run` runs each suite's registered command through the shell from the
project root and reports `PASS`, `FAIL`, `SKIP` (no command registered) or `TIMEOUT`
(`--timeout`, default 900 s) with the last five lines of output for anything that did
not pass; `--json` gives the same as data. `--impacted` resolves the change set
(`--changed BASE`, else the merge-base `omni gate` uses) through the graph and picks
the suites whose files, paths or declared coverage meet a changed file or a test
file the walk reached, directory prefixes included; without a graph it says so and
runs every suite. The completion rulepack ships `completion.tests` as a required
rule, so `omni gate` runs it:

```json
{
  "id": "completion.tests",
  "severity": "required",
  "validation": {"type": "command", "run": "omni test run --impacted", "when_changed": ["**"],
                 "ignore": [".ai/**", "*.md", "docs/**"], "timeout": 900}
}
```

Every commit then runs the suites its change reaches; with no suite registered
there is nothing to run, which passes. The gate keeps the hook fast another way:
a `command` rule that passed is memoised in the gate state file
(`.git/omni-gate-last.json`) on the changed paths its own globs select, their
mtimes and sizes, and its run text, and the next `omni gate` reports it as
`passed (memo)` instead of re-running it until a scoped file changes. A failed
rule is never memoised; `omni gate --no-memo` forces every rule; the non-hook
output prints each command rule's duration (`ran     completion.tests 41.2s PASS`).
Skip the rule for one change with `omni waive completion.tests --reason "..."`,
or set its severity to `recommended` to switch it off.

### MCP server: the graph as tools for any assistant

`omni mcp serve` exposes the graph, the registries and the gate as MCP (Model
Context Protocol) tools over stdio, so any MCP client can query them without a
shell tool. It is written against the wire protocol (JSON-RPC 2.0, one JSON
object per line) with the standard library only.

```bash
omni mcp tools          # list the tools without starting the server
omni mcp tools --json   # with full input schemas
omni mcp serve          # serve over stdio until stdin closes
```

Register it in the project's `.mcp.json` (this repository's entry; `omni
arbiter install` adds only the `arbiter` server, so an adopter adds this one by
hand):

```json
{"mcpServers": {"omni": {"command": "python", "args": ["omni", "mcp", "serve"]}}}
```

The client must start it from the project root. The 14 tools:

| Tool | Same as |
| --- | --- |
| `graph_why`, `graph_lineage`, `graph_trace`, `graph_timeline`, `graph_show`, `graph_impact`, `graph_sources`, `graph_findings` | the `omni graph` command of the same name |
| `graph_cwe` | everything classified as one CWE or raised by one Arbiter rule id |
| `requirement_show`, `requirement_list`, `requirement_search` | `omni requirement show / list / search` |
| `failure_show` | `omni failure show` |
| `gate_status` | `omni gate`, reporting only: it blocks nothing and records nothing, but it does run the gate's `command` rules |

None of them writes a requirement, changelog entry, ledger entry or waiver;
that stays with the CLI. `omni doctor` launches every stdio server in
`.mcp.json` and fails one that does not answer.

## Generated Docs (omni docs)

`omni docs build` writes standard engineering documents with Mermaid diagrams
to `docs/generated/`. No model writes any of it. Every line comes from the code
graph, the requirement registry, the failure ledger, `.ai/test-suites.json`,
git history (through the graph's history layer), Python docstrings and
signatures, and deployment files on disk. A section with no data behind it
says *Not derived* and gives the reason.

| File | Contents |
| --- | --- |
| `index.md` | Links to every document, the commit the docs were generated from, and the inputs they used. |
| `architecture.md` | Software Architecture Document (arc42 / ISO/IEC/IEEE 42010): goals, constraints, system context, containers and components, runtime view, deployment view, cross-cutting concepts, decisions, quality requirements, risks, glossary. |
| `design.md` | Software Design Document (IEEE 1016 style): a table of packages, then one line per module with its purpose, the public types it defines, how many modules import it, and the design reason its docstring gives. Full detail adds every public signature, the classes and methods, and a class diagram per package. |
| `requirements.md` | Software Requirements Specification built from the registry: one row per requirement by area (status, priority, linked-test count, first sentence of the description), then the acceptance criteria of the open ones. Full detail writes every requirement in full. |
| `requirements-traceability.md` | Requirement, then files in scope, then linked tests, then status and failures. |
| `test-plan.md` | Registered suites, test modules, the validation each requirement asks for, requirements with no linked test, and regression-test coverage of the ledger. |
| `modules.md`, `class-diagram.md` | A one-table module reference (what each module imports and is imported by) and a cross-package class diagram. |
| `CHANGES-SUMMARY.md` | Recently completed, in-progress, blocked and proposed requirements, open failures, and files listed in `documentation_required` that none of the requirement's commits changed. |

**Detail level.** By default (`--detail summary`) each fact is stated in one
document and the others link to it: a module's purpose in the SDD, its import
lists in `modules.md`, a requirement's tests and open failures in the
traceability matrix, its validation commands in the test plan. Module,
requirement and risk entries are one line each. `--detail full` writes the
long form instead: every public signature and method, every requirement with
its acceptance criteria and validation, every risk note. The level is recorded
in `index.md`, so later rebuilds, the regeneration after requirement commands
and `--check` keep it until you pass `--detail` again.

**Long text is never cut mid-sentence.** A description, docstring, risk-note
list or README intro that runs past its length limit keeps the whole sentences
(or whole notes) that fit and ends with a pointer to the full text, such as
`(more: `omni requirement show ARB-062`; 10 more notes)` or
`(more: [src/app.py](...) docstring)`. A first sentence longer than the limit
is kept whole; only one longer than three times the limit is cut, at its last
`;` or `,`. Text that fits carries no pointer.

Keeping the docs current:

- **Rebuilt when requirements change.** Once `docs/generated/index.md`
  exists, `omni requirement add`, `update --status` and `complete` regenerate
  the docs after they succeed. This reuses the code graph already on disk and
  never rebuilds it, and it writes only files whose bytes changed. Pass
  `--no-docs` to skip it once. Set `configuration.docs_auto_regenerate` to
  `false` in `.ai/rules/universal-engineering-ruleset.json` to turn it off.
  A failure here never changes the requirement command's exit code.
- **Graph refresh.** `omni docs build` rebuilds a missing or stale code graph
  first (`--no-graph-rebuild` skips that).
- **Stable output.** The output is deterministic: sorted, written as LF
  bytes, and free of timestamps. The same inputs produce byte-identical
  files, so a pull request shows only real changes. The one volatile line is
  `Generated from commit` in `index.md`, which also names the commit the code
  graph was built at. Lists are sorted by path or id and each module,
  requirement or failure has its own line, so changing one requirement changes
  that requirement's lines and the status counts, nothing else.
- **Gate check is opt-in.** The gate never fails because the docs are stale
  unless you set `configuration.docs_gate_freshness` to `true`. With it set,
  `omni gate` adds a `completion.docs_fresh` failure. `omni docs build --check`
  runs the same comparison by hand and ignores the commit line.
- **Output location.** `configuration.docs_output_dir` moves the output, and
  `--output` overrides it for one run. The changelog and registry gates ignore
  `docs/generated/**`, so regenerated docs never require a CHANGELOG entry. If
  you move the output, add the new directory to those rules' `ignore` lists in
  `.ai/rules/completion-workflow.json`.

Diagrams are capped so they stay readable: 24 components, 40 edges, 25 classes
overall and 15 per package (summary detail: 16 components, 24 edges, 14 nodes
in a runtime flow, and the declared dependencies in one context node). Each diagram carries a note saying what was
collapsed or left out. Past the component cap, the most connected modules stay
and the rest of each package becomes one node. The runtime view follows only
call edges the graph resolved with confidence (same module, enclosing class,
or import). When an entry point reaches fewer than three functions that way,
the view is marked not derived instead of guessed.

Embedded OmniEngineering tooling (`make_ai.py`, `omni_graph.py`, `omni_mcp.py`,
`omni_docs.py`) gets its own container in the diagrams and stays out of the SDD
of a project that embeds it. When a documented repository has the
assistant-workflow skills installed (`clarify`, `run-plan`, `review-ai-code`,
`test-debug`, `sre-readiness`, `swe-docs`), each document links the one that
fits: the SRS links `clarify`, the SAD and SDD link `run-plan` and
`review-ai-code`, the test plan links `test-debug`, and the deployment view
and risks link `sre-readiness`. A skill that is not installed is never named.

To document another checkout without writing into it:

```bash
./omni docs build --root ../other --graph /tmp/other-graph.json --output /tmp/other-docs
```

## Failure Ledger

Errors are only useful if they are not made twice. The failure ledger
(`.ai/failures/failure-ledger.json`, schema `.ai/schemas/failure-ledger.schema.json`)
records what went wrong, why, the test that now catches it, and the rule or
playbook that prevents a repeat. Manage it with the CLI, not by hand:

```bash
omni failure add --requirement REQ-042 --title "Rounding drops cents" \
  --symptom "total is 10.00, expected 10.05"
omni failure update FAIL-001 --status fixed \
  --root-cause "float used for money" --fix "use Decimal" \
  --tests tests/test_totals.py::test_keeps_cents \
  --affected src/totals.py --prevention-rules money.no_floats
omni failure list --status open
omni failure search "rounding"
omni failure check       # complete, and every file/test/rule it names exists
```

`omni doctor` fails a `fixed` entry that lacks a root cause, a fix, a regression
test (or an honest `no_test_reason`), or a prevention. `omni requirement complete`
refuses a defect/bug/fix/regression requirement that has no ledger entry unless
`--no-failure-entry "<reason>"` is given (the reason is recorded as a risk note).
The rules `completion.failure_ledger`, `completion.regression_test`,
`completion.failure_becomes_rule` and `controlled.consult_failure_history`, and
steps in the debugging, testing, implementation, review, planning, handoff and
release playbooks, make consulting and recording failures part of the standard
workflow. `omni adopt` ships an empty requirements registry, an empty ledger, an empty suite registry
and no graph config, never this repository's own (see
[Add The Workspace To A Project](#add-the-workspace-to-a-project)).

## Low-Friction Editing

Most people should not need to hand-edit large JSON files for routine updates.
Use the CLI for small, safe additions.

Add a requirement:

```bash
omni requirement add \
  --title "Add release checklist" \
  --description "Create a repeatable release checklist for AI-assisted changes." \
  --category "Workflow" \
  --priority medium \
  --scope "README.md,.ai/rules/completion-workflow.json" \
  --acceptance "Checklist exists,Doctor passes"
```

If `--id` is omitted, the CLI assigns the next `REQ-###` ID. Unless given, the
status is `proposed`, the priority `medium` and the category `General`.

Writing that by hand for every commit is exactly the manual overhead this workspace exists to cut down
on. Draft it instead, then edit the draft rather than starting from nothing:

```bash
omni requirement draft                 # from the current (uncommitted) change set
omni requirement draft --commit HEAD   # from one already-made commit: its subject becomes the title
```

The category is guessed from the changed paths (tests, `.github/workflows`, all-Markdown, "fix" in a
path, or a plain default), the scope is the changed files, and the requirement is always written with
status `proposed` -- never `completed` -- so nothing is trusted until a person reviews it. A matching
`### Proposed` stub is appended to `CHANGELOG.md` under today's date. If the commit's message already
cites a requirement ID, nothing is drafted (a duplicate would just be noise); `--force` overrides that.

Query and update the registry without opening the file (it grows large):

```bash
omni requirement list --status pending
omni requirement show REQ-042
omni requirement search "login"
omni requirement update REQ-042 --status blocked --note "waiting on API key"
omni requirement complete REQ-042
omni requirement update REQ-043 --status withdrawn --note "superseded by REQ-050"
omni requirement archive --keep-recent 25   # move old completed and all withdrawn entries aside
omni requirement archive --id REQ-041,REQ-043  # or name them; live (pending, blocked) work is refused
```

**Renaming the prefix.** A project that vendors several workspaces, or that adopted the
template under the default `REQ` and later wants ids that say which registry they belong
to, can change the prefix in one step:

```bash
omni requirement renumber --prefix ARB --dry-run   # per-file change counts, nothing written
omni requirement renumber --prefix ARB             # REQ-012 -> ARB-012, keeping the number
```

It rewrites every id in the registry and the archive, sets `requirement_id_prefix`,
rewrites the `requirement` fields of the failure ledger and the gate waivers, and
replaces `REQ-###` with `ARB-###` in governance text only: `.ai/**/*.md`,
`.ai/**/*.json`, the root `*.md` files (`CHANGELOG.md`, `README.md`), `docs/**/*.md`,
`.claude/**/*.md` and `.claude/skills/**` (`--paths GLOB ...` replaces that list). Code,
tests, `.git`, vendored workspaces and `arbiter-out` are never touched, so git history
keeps citing the old ids. That history stays valid because the command records
`id_aliases` (`{"REQ-012": "ARB-012"}`) in the registry: the gate, `omni requirement
show|update|complete|archive` and `omni failure check` resolve an old id to its current
one, and `omni doctor` fails on an alias that points at nothing or that is still a live
id. Running the command again with the same prefix is a no-op.

Enforce the completion rulepack instead of trusting the assistant to remember it:

```bash
omni gate            # fail if changed files lack changelog/registry updates
omni waive completion.changelog_gate --reason "docs-only typo fix" --requirement REQ-042
omni hook install         # Claude Code Stop hook: blocks the assistant from finishing while the gate fails
omni hook install-git     # portable git pre-commit hook: blocks `git commit` too, any assistant, no assistant, any OS
omni hook install-git --with-graph-rebuild   # ...and rebuild the graph in the background after every commit
```

Most of the 60-odd rules across the rulepacks are judgment calls -- "reduce
cognitive load," "prefer composition," "use clear names" -- and stay that way
on purpose: mechanizing them would mean checking a shallow proxy and letting
the real judgment slide, which is worse than an honest "not machine-checked."
A rule earns a `validation` block only when there is a real, non-fake check
for it. Four types exist today:

| `validation.type` | What it actually checks |
| --- | --- |
| `co_changed` | When any changed path matches `when_changed` (and not `ignore`), at least one changed path must also match `must_also_change` -- e.g. touching anything requires touching `CHANGELOG.md`. |
| `requirement_registry_entry` | Every `REQ-###`-shaped ID cited in a commit message since the base, or newly added to `CHANGELOG.md`, must actually exist in the requirements registry, or in the registry of a vendored workspace below the root (a subtree's commits cite its own ids) -- catches a typo'd or invented ID that `omni doctor`'s registry-schema check cannot see, since that only validates the registry's own shape, never what other files claim about it. |
| `content_forbidden` | Changed files are scanned for a short list of regex patterns (a private-key header, an AWS-shaped access key, an obviously hardcoded credential). A bounded, honest safety net for the most common accidental leaks, not a claim of exhaustive secret scanning. |
| `command` | Runs the project's own check as the gate -- a scanner, a test suite, a linter -- when a changed path matches `when_changed` (minus `ignore`). `run` is split like a shell line, `{base}` becomes the gate's base commit, and `timeout` (seconds, default 600) bounds it. A non-zero exit, a timeout, or an executable missing from `PATH` fails the rule with the last lines of output attached: an unrunnable check is not a pass. `gate_status` over MCP runs it too, so keep it to checks that only read. |

Add a rule to a rulepack:

```bash
omni rule add \
  --rulepack completion \
  --name release_checklist \
  --statement "Use the release checklist before publishing a completed change." \
  --severity recommended \
  --scope "release,completion"
```

Rulepack aliases:

| Alias | Rulepack |
| --- | --- |
| `controlled` | `.ai/rules/controlled-implementation.json` |
| `completion` | `.ai/rules/completion-workflow.json` |
| `data` | `.ai/rules/data-governance.json` |
| `fallback` | `.ai/rules/fallback-llm-rules.json` |
| `hci` or `ui` | `.ai/rules/hci-ui-rules.json` |
| `oop` | `.ai/rules/oop-design.json` |

After edits, run:

```bash
omni doctor
```

## Fallback Rules for LLMs

The root assistant files stay tiny and point to `.ai/entrypoints/`. The compact
fallback operating contract lives in one central file so it does not bloat every
root shim. This protects the workspace when an LLM does not fully follow the
original configuration instruction.

The fallback contract tells every assistant to:

- Confirm or assign a `REQ-###` ID before work begins.
- State the minimum access scope before inspecting files.
- Avoid unrelated repository scans and unrelated file changes.
- Respect `.ai/.ignore` and avoid secrets, credentials, logs, caches, and local
  environment files.
- Preserve existing behavior unless it conflicts with the active requirement.
- Avoid new dependencies, schema changes, destructive data changes, and public
  interface changes unless explicitly required.
- Update docs, changelog, and requirements when work changes behavior or status.
- Run `omni doctor` for workspace changes.
- Run `omni sync` when assistant entrypoint files change.
- Report validation, risks, commit sentence, and pull request information.

The shared source for this behavior is:

```text
.ai/entrypoints/fallback-contract.md
.ai/rules/fallback-llm-rules.json
```

## Security Guardrails

Use `.ai/.ignore` to document files and paths the assistant must not read.
Common examples include:

```text
.env
.env.*
*.pem
*.key
node_modules/
vendor/
.venv/
dist/
build/
*.log
*.sqlite
*.db
```

This is a prompt-level guardrail, not a substitute for repository permissions,
secret scanning, or platform security controls.

## Why It Works

OmniEngineering treats AI-assisted delivery as engineering architecture, not
scattered editor settings. Every assistant receives the same project context,
but each tool still gets its native entrypoint.

The result is a workspace where AI behavior is:

- Consistent across tools.
- Traceable to requirements.
- Safer around secrets and destructive changes.
- Easier to update.
- Easier to review.
- Less dependent on one assistant vendor or IDE.

## License

OmniEngineering is licensed under the Apache License, Version 2.0. The
OmniEngineering names, marks, and project identity are governed by the
repository trademark policy. User projects built with this workspace remain
owned and licensed by their project owners.

Arbiter, which this workspace installs but does not contain, is a separate
work: also Apache-2.0, under its own `LICENSE` and `NOTICE` (copyright Nicholas
J Pauken), not the grant above. `NOTICE` and the license guide say so; see
[Arbiter as a pinned package](#arbiter-as-a-pinned-package).

See:

- [LICENSE](LICENSE)
- [NOTICE](NOTICE)
- [Trademark policy](TRADEMARKS.md)
- [License guide](LICENSES/README.md)
- [User project license template](LICENSES/USER-PROJECT-LICENSE-TEMPLATE.md)

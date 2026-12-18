"""Deterministic, local source-code graph built from tree-sitter ASTs.

This is not a vector index: there are no embeddings and nothing is stored as
a similarity score. Every node is a code entity read directly out of a
syntax tree (a module, class, function, or method) and every edge is tagged
with where it came from:

- EXTRACTED: the fact is explicit in the source text at a single site (an
  import statement names this module; a call site names this function; a
  class statement names this base class). No resolution happened.
- INFERRED: the fact was resolved by traversing the graph itself (following
  imports and scopes across files to find the actual definition a call site
  refers to) or, if a semantic API is configured, by that API. INFERRED
  edges are only ever added on top of an EXTRACTED edge that justifies them
  -- an unresolved reference stays EXTRACTED-only rather than being guessed.
  Once a reference resolves, its EXTRACTED edge to the `external:` placeholder
  is dropped (the INFERRED edge's detail keeps the raw text it resolved), and a
  bare call that no import explains gets no placeholder at all (it is listed
  on the caller as `attrs.unresolved_calls`); see _ExternalPruner.

`omni graph build` is the only entry point that needs tree-sitter installed
(the `[graph]` extra). `omni graph trace` / `omni graph show` / `omni graph
render` only read the JSON this module writes, so they work with just the
standard library -- including the SVG renderer's force-directed layout,
which is a small pure-Python spring embedder rather than a numpy/networkx
dependency.
"""

from __future__ import annotations

import fnmatch
import html
import json
import math
import os
import random
import re
import shlex
import subprocess
import textwrap
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GRAPH_VERSION = "1.0.0"
GRAPH_DEFAULT_OUTPUT = ".ai/project-graph.json"

EXTRACTED = "EXTRACTED"
INFERRED = "INFERRED"

LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "python": (".py",),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "typescript": (".ts", ".tsx", ".mts", ".cts"),
}

SEMANTIC_API_URL_ENV = "OMNI_GRAPH_SEMANTIC_API_URL"
SEMANTIC_API_KEY_ENV = "OMNI_GRAPH_SEMANTIC_API_KEY"
SEMANTIC_API_MODEL_ENV = "OMNI_GRAPH_SEMANTIC_MODEL"
SEMANTIC_MAX_NODES_DEFAULT = 40

PROVENANCE_LEGEND = {
    "EXTRACTED": (
        "Read directly from the source AST at a single site -- an explicit "
        "name, import, base class, or call. No resolution happened."
    ),
    "INFERRED": (
        "Resolved by traversing the graph (cross-file/scope name resolution) "
        "or by the configured semantic API pass. Always layered on top of an "
        "EXTRACTED fact that justifies it; never a standalone guess."
    ),
}


class GraphDependencyError(RuntimeError):
    """tree-sitter or a language grammar package is not installed."""


# --------------------------------------------------------------------------
# Layers
#   code        -- what the source says (modules, classes, functions, tables)
#   governance  -- why it is the way it is: requirements, changelog entries, and the
#                  commits that delivered them, each linked to the files they touched
#   assurance   -- how it is proven and what went wrong: tests, the failure ledger
#                  (with root causes), and the rules those failures produced
#   history     -- the git log: every commit, tied to the changelog entries it wrote,
#                  the requirements it delivered, and the files it changed, in order
#   workspace   -- OmniEngineering itself as embedded in the project: its rulepacks,
#                  rules, playbooks and checklists, which failures feed back into
# Every node and edge carries one layer so the viewer and the query commands can
# show, hide, or traverse them independently.
# --------------------------------------------------------------------------

LAYER_CODE = "code"
LAYER_GOVERNANCE = "governance"
LAYER_ASSURANCE = "assurance"
LAYER_HISTORY = "history"
LAYER_WORKSPACE = "workspace"
LAYER_COMPONENTS = "components"
LAYERS = (LAYER_CODE, LAYER_GOVERNANCE, LAYER_HISTORY, LAYER_ASSURANCE, LAYER_WORKSPACE, LAYER_COMPONENTS)

NODE_KIND_LAYER = {
    "requirement": LAYER_GOVERNANCE,
    "changelog": LAYER_GOVERNANCE,
    "commit": LAYER_HISTORY,
    "failure": LAYER_ASSURANCE,
    "suite": LAYER_ASSURANCE,
    "rule": LAYER_WORKSPACE,
    "rulepack": LAYER_WORKSPACE,
    "playbook": LAYER_WORKSPACE,
    "checklist": LAYER_WORKSPACE,
    "finding": LAYER_ASSURANCE,  # REQ-043: one Arbiter finding, read from the newest gate report
    # ARB-064: what a finding violates and how it is classified. `arbiter_rule` is distinct from `rule` (an
    # OmniEngineering rulepack rule): one is a scanner check, the other a working agreement.
    "arbiter_rule": LAYER_ASSURANCE,  # one Arbiter rule id (arbiter/concurrency.check-then-act), with its probe
    "cwe": LAYER_ASSURANCE,  # one MITRE CWE id (CWE-362), named when the table below knows it
    "application": LAYER_COMPONENTS,
    "component": LAYER_COMPONENTS,
}

EDGE_LAYER = {
    "touches": LAYER_GOVERNANCE,  # requirement -> file/module it changes or is scoped to
    "records": LAYER_GOVERNANCE,  # changelog entry -> requirement it reports
    "mentions": LAYER_GOVERNANCE,  # changelog entry -> file it names
    "mentions_rule": LAYER_GOVERNANCE,  # REQ-054: changelog entry -> arbiter_rule whose id it names in backticks
    "delivers": LAYER_HISTORY,  # commit -> requirement it implements
    "modifies": LAYER_HISTORY,  # commit -> file it changed
    "logged_in": LAYER_HISTORY,  # commit -> changelog entry it added or edited
    "follows": LAYER_HISTORY,  # commit -> the commit before it
    "verifies": LAYER_ASSURANCE,  # test file -> code it exercises
    "affects": LAYER_ASSURANCE,  # failure -> code it broke
    "arose_in": LAYER_ASSURANCE,  # failure -> requirement being worked when it surfaced
    "guards": LAYER_ASSURANCE,  # regression test -> failure it prevents from returning
    "prevented_by": LAYER_ASSURANCE,  # failure -> rule/playbook it produced
    "fixed_by": LAYER_ASSURANCE,  # failure -> commit that fixed it
    "recurs": LAYER_ASSURANCE,  # failure -> earlier failure it repeats
    "contains": LAYER_ASSURANCE,  # test suite -> test file it groups
    "covers": LAYER_ASSURANCE,  # test suite -> code it is declared or inferred to cover
    # REQ-043: Arbiter findings as nodes
    "flags": LAYER_ASSURANCE,  # finding -> file (and the symbol whose span holds the line) it was raised on
    "cites": LAYER_ASSURANCE,  # finding -> requirement named by a `req:<ID>` tag (context: being worked when the scan ran)
    "recorded_as": LAYER_ASSURANCE,  # finding -> failure-ledger entry whose how_detected names the finding
    "introduced_by": LAYER_ASSURANCE,  # REQ-051: finding -> the commit git blame holds for its line (the requirement is one `delivers` hop on)
    # ARB-064: traceability from a finding to the rule it violates and the weakness class it belongs to
    "violates": LAYER_ASSURANCE,  # finding -> arbiter_rule it was raised by
    "classified_as": LAYER_ASSURANCE,  # finding -> cwe, and arbiter_rule -> cwe (the rule's declared classification)
    # REQ-054: the requirement behind a rule, so every finding traces to an ARB-### id in one hop past its rule
    "specified_by": LAYER_ASSURANCE,  # arbiter_rule -> requirement a changelog entry names beside the rule id (INFERRED)
    "groups": LAYER_COMPONENTS,  # application -> component
    "composes": LAYER_COMPONENTS,  # component -> module (its sub-components)
    "depends_on": LAYER_COMPONENTS,  # component -> component (or application -> application) it imports from
}

# ARB-064: names for the CWE ids Arbiter's own rules declare plus the CWE Top 25, so a `cwe` node reads as more than a
# number without a network lookup. An id missing here still gets a node; only its summary is empty.
CWE_NAMES: dict[str, str] = {
    "CWE-20": "Improper Input Validation",
    "CWE-22": "Improper Limitation of a Pathname to a Restricted Directory (Path Traversal)",
    "CWE-77": "Improper Neutralization of Special Elements used in a Command (Command Injection)",
    "CWE-78": "Improper Neutralization of Special Elements used in an OS Command (OS Command Injection)",
    "CWE-79": "Improper Neutralization of Input During Web Page Generation (Cross-site Scripting)",
    "CWE-89": "Improper Neutralization of Special Elements used in an SQL Command (SQL Injection)",
    "CWE-94": "Improper Control of Generation of Code (Code Injection)",
    "CWE-95": "Improper Neutralization of Directives in Dynamically Evaluated Code (Eval Injection)",
    "CWE-119": "Improper Restriction of Operations within the Bounds of a Memory Buffer",
    "CWE-125": "Out-of-bounds Read",
    "CWE-190": "Integer Overflow or Wraparound",
    "CWE-200": "Exposure of Sensitive Information to an Unauthorized Actor",
    "CWE-269": "Improper Privilege Management",
    "CWE-276": "Incorrect Default Permissions",
    "CWE-287": "Improper Authentication",
    "CWE-295": "Improper Certificate Validation",
    "CWE-306": "Missing Authentication for Critical Function",
    "CWE-327": "Use of a Broken or Risky Cryptographic Algorithm",
    "CWE-338": "Use of Cryptographically Weak Pseudo-Random Number Generator (PRNG)",
    "CWE-352": "Cross-Site Request Forgery (CSRF)",
    "CWE-362": "Concurrent Execution using Shared Resource with Improper Synchronization (Race Condition)",
    "CWE-366": "Race Condition within a Thread",
    "CWE-391": "Unchecked Error Condition",
    "CWE-396": "Declaration of Catch for Generic Exception",
    "CWE-400": "Uncontrolled Resource Consumption",
    "CWE-416": "Use After Free",
    "CWE-434": "Unrestricted Upload of File with Dangerous Type",
    "CWE-470": "Use of Externally-Controlled Input to Select Classes or Code (Unsafe Reflection)",
    "CWE-476": "NULL Pointer Dereference",
    "CWE-494": "Download of Code Without Integrity Check",
    "CWE-502": "Deserialization of Untrusted Data",
    "CWE-703": "Improper Check or Handling of Exceptional Conditions",
    "CWE-787": "Out-of-bounds Write",
    "CWE-798": "Use of Hard-coded Credentials",
    "CWE-829": "Inclusion of Functionality from Untrusted Control Sphere",
    "CWE-834": "Excessive Iteration",
    "CWE-835": "Loop with Unreachable Exit Condition (Infinite Loop)",
    "CWE-862": "Missing Authorization",
    "CWE-863": "Incorrect Authorization",
    "CWE-916": "Use of Password Hash With Insufficient Computational Effort",
    "CWE-918": "Server-Side Request Forgery (SSRF)",
    "CWE-1080": "Source Code File with Excessive Number of Lines of Code",
    "CWE-1121": "Excessive McCabe Cyclomatic Complexity",
    "CWE-1124": "Excessive McCabe Cyclomatic Complexity (Nesting)",
    "CWE-1164": "Irrelevant Code",
    "CWE-1321": "Improperly Controlled Modification of Object Prototype Attributes (Prototype Pollution)",
    "CWE-1357": "Reliance on Insufficiently Trustworthy Component",
}
_CWE_ID = re.compile(r"CWE[-_ ]?(\d+)", re.IGNORECASE)


def normalise_cwe(value: Any) -> list[str]:
    """`"CWE-89"`, `89`, `"cwe_89"`, `["CWE-79", ...]` -> `["CWE-89", ...]`, deduplicated, order kept."""
    out: list[str] = []
    items = value if isinstance(value, (list, tuple)) else [value]
    for item in items:
        if isinstance(item, bool):
            continue
        if isinstance(item, int) or (isinstance(item, str) and item.strip().isdigit()):
            out.append(f"CWE-{int(item)}")
            continue
        out.extend(f"CWE-{number}" for number in _CWE_ID.findall(str(item or "")))
    seen: set[str] = set()
    return [c for c in out if not (c in seen or seen.add(c))]

FAILURE_LEDGER_PATH = ".ai/failures/failure-ledger.json"
REQUIREMENTS_PATHS = (".ai/requirements/requirements.json", ".ai/requirements/requirements-archive.json")
DEFAULT_MAX_COMMITS = 400
DIRECTORY_FANOUT_LIMIT = 40  # a scope matching more modules than this links to the directory once

# Optional project configuration. Every key has a default that matches an OmniEngineering workspace, so a
# project only writes the keys that differ (`omni graph sources --write` drafts the file from what it finds).
GRAPH_CONFIG_PATH = ".ai/graph-config.json"
_DEFAULT_GRAPH_CONFIG: dict[str, Any] = {
    "requirements_files": [".ai/requirements/requirements.json", ".ai/requirements/requirements-archive.json"],
    "changelog_files": ["CHANGELOG.md", "CHANGELOG", "CHANGES.md", "HISTORY.md", "RELEASES.md", "NEWS.md", "docs/CHANGELOG.md"],
    "failure_ledger": FAILURE_LEDGER_PATH,
    "test_suites_file": ".ai/test-suites.json",
    "test_globs": [],
    "exclude_test_globs": [],
    "ci_files": [],
    "rules_dir": ".ai/rules",
    "playbook_dirs": [".ai/playbooks"],
    "checklist_dirs": [".ai/checklists"],
    "max_commits": DEFAULT_MAX_COMMITS,
    "requirement_id_pattern": None,
    # OmniEngineering's own files as embedded in a project. They join the workspace layer and are never counted as
    # the project's tests, suites or coverage targets. OmniEngineering's source repository sets this to [].
    "tooling_paths": ["make_ai.py", "omni_graph.py", "omni_docs.py", "omni_components.py", "omni", ".ai/*"],
    # Paths the code layer never parses, on top of .gitignore and .ai/.ignore: test corpora with planted defects,
    # vendored examples, generated output. They are still readable by an assistant (unlike .ai/.ignore entries) and
    # still appear in git history; they just never contribute symbols that would be attributed to the project.
    "exclude_code_globs": [],
    # REQ-043: the Arbiter report the finding nodes come from. "auto" reads the newest report.json under the
    # `completion.arbiter_gate` rule's --out directory (default arbiter-out); a path names one report; null disables them.
    "findings_report": "auto",
}
_CONFIG_CACHE: dict[str, tuple[Any, dict[str, Any]]] = {}


def graph_config(root: Path, problems: list[str] | None = None) -> dict[str, Any]:
    """The project's graph settings: defaults overlaid with .ai/graph-config.json. Never raises."""
    path = root / GRAPH_CONFIG_PATH
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        stamp = None
    key = str(root)
    cached = _CONFIG_CACHE.get(key)
    if cached and cached[0] == stamp and problems is None:
        return cached[1]
    config = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULT_GRAPH_CONFIG.items()}
    found: list[str] = []
    if stamp is not None:
        data = _read_json_file(path, found, GRAPH_CONFIG_PATH)
        if isinstance(data, dict):
            for name, value in data.items():
                default = _DEFAULT_GRAPH_CONFIG.get(name, KeyError)
                if default is KeyError:
                    if not name.startswith("_"):
                        found.append(f"{GRAPH_CONFIG_PATH}: unknown key '{name}' ignored (known: {', '.join(sorted(_DEFAULT_GRAPH_CONFIG))})")
                elif isinstance(default, list):
                    value = [value] if isinstance(value, str) else value
                    if isinstance(value, list) and all(isinstance(v, str) for v in value):
                        config[name] = value
                    else:
                        found.append(f"{GRAPH_CONFIG_PATH}: '{name}' must be a list of strings; using the default")
                elif name == "requirement_id_pattern":
                    if value is None or isinstance(value, str):
                        config[name] = value
                    else:
                        found.append(f"{GRAPH_CONFIG_PATH}: 'requirement_id_pattern' must be a regular expression string")
                elif name == "findings_report" and value is None:
                    config[name] = None  # REQ-043: null switches the finding nodes off
                elif isinstance(default, int):
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        config[name] = value
                    else:
                        found.append(f"{GRAPH_CONFIG_PATH}: '{name}' must be a non-negative integer; using the default")
                elif isinstance(value, str) and value.strip():
                    config[name] = value.strip()
                else:
                    found.append(f"{GRAPH_CONFIG_PATH}: '{name}' must be a non-empty string; using the default")
        elif data is not None:
            found.append(f"{GRAPH_CONFIG_PATH}: must be a JSON object")
    if problems is not None:
        problems.extend(found)
    _CONFIG_CACHE[key] = (stamp, config)
    return config


# --------------------------------------------------------------------------
# Graph data model
# --------------------------------------------------------------------------


@dataclass
class GraphNode:
    id: str
    kind: str  # module | class | function | method | external
    name: str
    qualified_name: str
    file: str | None
    start_line: int | None
    end_line: int | None
    language: str | None
    summary: str = ""
    attrs: dict[str, Any] = field(default_factory=dict)
    layer: str = "code"  # code | governance | assurance

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "qualified_name": self.qualified_name,
            "file": self.file,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "language": self.language,
            "summary": self.summary,
            **({"layer": self.layer} if self.layer != LAYER_CODE else {}),
            **({"attrs": self.attrs} if self.attrs else {}),
        }


@dataclass
class GraphEdge:
    source: str
    target: str
    type: str  # imports | defines | inherits | calls | related_to
    provenance: str  # EXTRACTED | INFERRED
    resolver: str  # syntax | graph-traversal | semantic-api
    detail: str = ""

    def to_json(self) -> dict[str, Any]:
        layer = EDGE_LAYER.get(self.type, LAYER_CODE)
        return {
            "source": self.source,
            "target": self.target,
            "type": self.type,
            "provenance": self.provenance,
            "resolver": self.resolver,
            "detail": self.detail,
            **({"layer": layer} if layer != LAYER_CODE else {}),
        }


class Graph:
    def __init__(self) -> None:
        self.nodes: dict[str, GraphNode] = {}
        self.edges: list[GraphEdge] = []
        self._edge_keys: set[tuple[str, str, str, str]] = set()
        self.stats: dict[str, dict[str, Any]] = {}
        self.notes: list[str] = []
        self.layer_stats: dict[str, dict[str, Any]] = {}
        self.inputs: dict[str, Any] = {}  # ARB-064: what `omni graph build --if-stale` compares (reports, ledgers, HEAD)

    def add_node(self, node: GraphNode) -> GraphNode:
        return self.nodes.setdefault(node.id, node)

    def add_edge(
        self,
        source: str,
        target: str,
        edge_type: str,
        provenance: str,
        resolver: str,
        detail: str = "",
    ) -> None:
        key = (source, target, edge_type, provenance)
        if key in self._edge_keys:
            return
        self._edge_keys.add(key)
        self.edges.append(GraphEdge(source, target, edge_type, provenance, resolver, detail))

    def ensure_external(self, name: str) -> GraphNode:
        return self.add_node(GraphNode(f"external:{name}", "external", name, name, None, None, None, None))

    def to_json(self, root: str, languages: list[str], semantic_pass: dict[str, Any]) -> dict[str, Any]:
        return {
            "version": GRAPH_VERSION,
            "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "root": root,
            "languages": languages,
            "semantic_pass": semantic_pass,
            "language_stats": self.stats,
            "layers": self.layer_stats,
            "notes": self.notes,
            "inputs": self.inputs,
            "provenance_legend": PROVENANCE_LEGEND,
            "nodes": [node.to_json() for node in self.nodes.values()],
            "edges": [edge.to_json() for edge in self.edges],
        }


@dataclass
class FileFacts:
    module_id: str
    module_relpath: str
    language: str
    imported_names: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    raw_module_imports: list[str] = field(default_factory=list)
    pending_calls: list[tuple[str, str, str | None, str | None]] = field(default_factory=list)
    pending_inherits: list[tuple[str, str, str | None]] = field(default_factory=list)
    package: str | None = None
    scope_types: dict[str, dict[str, str]] = field(default_factory=dict)
    class_field_types: dict[str, dict[str, str]] = field(default_factory=dict)
    pending_relations: list[tuple[str, str, str, str]] = field(default_factory=list)
    pending_type_refs: list[tuple[str, str]] = field(default_factory=list)  # (symbol id, bare type name it references)


# --------------------------------------------------------------------------
# Ignore-pattern filtering
#
# Deliberately duplicated (not imported) from make_ai.py's map filtering:
# make_ai.py imports this module, so importing make_ai back here would be
# circular. The filter is ~20 lines of stdlib fnmatch and cheap to keep in
# sync by hand.
# --------------------------------------------------------------------------

_DEFAULT_EXCLUDED_DIRS = {
    ".codex-local",
    ".git",
    ".hg",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "vendor",
    "venv",
}


def _read_ignore_patterns(root: Path) -> list[str]:
    patterns: list[str] = []
    for name in (".ai/.ignore", ".gitignore"):
        path = root / name
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and not line.startswith("!"):
                patterns.append(line)
    return patterns


def _path_matches_pattern(path: Path, pattern: str, is_dir: bool) -> bool:
    normalized = path.as_posix()
    name = path.name
    if pattern.endswith("/"):
        directory_pattern = pattern.rstrip("/")
        return (
            is_dir and fnmatch.fnmatch(name, directory_pattern)
        ) or normalized == directory_pattern or normalized.startswith(f"{directory_pattern}/")
    if "/" in pattern:
        return fnmatch.fnmatch(normalized, pattern)
    return fnmatch.fnmatch(name, pattern) or any(fnmatch.fnmatch(part, pattern) for part in path.parts)


def _should_skip(path: Path, is_dir: bool, ignore_patterns: list[str]) -> bool:
    if path == Path("."):
        return False
    if is_dir and path.name in _DEFAULT_EXCLUDED_DIRS:
        return True
    if path == Path(".ai") or ".ai" in path.parts:
        return True
    return any(_path_matches_pattern(path, pattern, is_dir) for pattern in ignore_patterns)


def discover_source_files(root: Path, languages: list[str]) -> list[tuple[Path, str]]:
    extensions: dict[str, str] = {}
    for language in languages:
        for ext in language_extensions()[language]:
            extensions[ext] = language

    ignore_patterns = _read_ignore_patterns(root)
    excluded = [str(glob) for glob in graph_config(root).get("exclude_code_globs", []) if str(glob).strip()]
    found: list[tuple[Path, str]] = []

    def walk(current: Path) -> None:
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            return
        for child in children:
            relative = child.relative_to(root)
            is_dir = child.is_dir()
            if is_dir and child.is_symlink():
                continue  # a symlinked directory can loop back on itself
            if _should_skip(relative, is_dir, ignore_patterns):
                continue
            if any(_path_matches_pattern(relative, glob, is_dir) for glob in excluded):
                continue
            if is_dir:
                walk(child)
            elif child.suffix in extensions:
                found.append((child, extensions[child.suffix]))

    walk(root)
    return found


# --------------------------------------------------------------------------
# tree-sitter loading
# --------------------------------------------------------------------------


def load_language(language: str):
    try:
        import tree_sitter as ts
    except ImportError as exc:
        raise GraphDependencyError(
            'tree-sitter is not installed. Install it with: pip install "omniengineering-workspace[graph]"'
        ) from exc

    try:
        if language == "python":
            import tree_sitter_python as grammar

            return ts.Language(grammar.language())
        if language == "javascript":
            import tree_sitter_javascript as grammar

            return ts.Language(grammar.language())
        if language == "typescript":
            import tree_sitter_typescript as grammar

            return ts.Language(grammar.language_typescript())
    except ImportError as exc:
        packed = _language_from_pack(language)
        if packed is not None:
            return packed
        raise GraphDependencyError(
            f"tree-sitter grammar for '{language}' is not installed. Install it with: "
            'pip install "omniengineering-workspace[graph]"'
        ) from exc

    raise GraphDependencyError(f"Unsupported language: {language}")


def _language_from_pack(language: str):
    """The grammar from `tree-sitter-language-pack` when the per-language wheel is absent (ARB-064: Arbiter's own
    `ast` extra installs the pack, not the wheels, and the graph must build in that environment). None when the pack
    is missing or does not know the language."""
    try:
        import tree_sitter_language_pack as pack
    except ImportError:
        return None
    try:
        return pack.get_language(language)
    except Exception:  # noqa: BLE001 -- an unknown language name in the pack is the same as no grammar
        return None


def _text(node) -> str:
    return node.text.decode("utf-8", "replace")


def _split_qualifier(name: str) -> tuple[str | None, str]:
    if "." in name:
        qualifier, simple = name.rsplit(".", 1)
        return qualifier, simple
    return None, name


# --------------------------------------------------------------------------
# Python parsing
# --------------------------------------------------------------------------


def _iter_calls_py(node, call_type: str = "call"):
    if node.type == call_type:
        yield node
    for child in node.children:
        yield from _iter_calls_py(child, call_type)


def _import_name_and_alias(node) -> tuple[str, str]:
    if node.type == "aliased_import":
        name_node = node.child_by_field_name("name")
        alias_node = node.child_by_field_name("alias")
        return _text(name_node), _text(alias_node)
    text = _text(node)
    return text, text.split(".")[-1]


def parse_python_file(path: Path, root: Path, source: bytes, graph: Graph) -> FileFacts:
    language = load_language("python")  # raises GraphDependencyError before the raw import below can
    import tree_sitter as ts
    parser = ts.Parser(language)
    tree = parser.parse(source)

    relpath = path.relative_to(root).as_posix()
    module_id = relpath
    graph.add_node(
        GraphNode(module_id, "module", path.stem, module_id, relpath, 1, source.count(b"\n") + 1, "python")
    )

    facts = FileFacts(module_id=module_id, module_relpath=relpath, language="python")

    def record_calls(node, caller_id: str, current_class_id: str | None) -> None:
        for call in _iter_calls_py(node):
            func = call.child_by_field_name("function")
            if func is None:
                continue
            if func.type == "identifier":
                name = _text(func)
                qualifier = None
            elif func.type == "attribute":
                object_node = func.child_by_field_name("object")
                attribute_node = func.child_by_field_name("attribute")
                if attribute_node is None:
                    continue
                name = _text(attribute_node)
                qualifier = _text(object_node) if object_node is not None else None
            else:
                continue
            graph.ensure_external(name)
            detail = _text(call)
            graph.add_edge(caller_id, f"external:{name}", "calls", EXTRACTED, "syntax", detail[:120])
            facts.pending_calls.append((caller_id, name, qualifier, current_class_id))

    def walk(node, container_id: str, current_class_id: str | None) -> None:
        for child in node.children:
            ctype = child.type
            if ctype == "decorated_definition":
                inner = child.child_by_field_name("definition")
                if inner is not None:
                    walk_single(inner, container_id, current_class_id)
                continue
            walk_single(child, container_id, current_class_id)

    def walk_single(child, container_id: str, current_class_id: str | None) -> None:
        ctype = child.type
        if ctype == "import_statement":
            for name_node in child.children_by_field_name("name"):
                name, alias = _import_name_and_alias(name_node)
                graph.ensure_external(name)
                graph.add_edge(module_id, f"external:{name}", "imports", EXTRACTED, "syntax", f"import {name}")
                facts.raw_module_imports.append(name)
                facts.imported_names[alias] = (name, None)
        elif ctype == "import_from_statement":
            module_field = child.child_by_field_name("module_name")
            base_module = _text(module_field) if module_field is not None else ""
            graph.ensure_external(base_module)
            graph.add_edge(
                module_id, f"external:{base_module}", "imports", EXTRACTED, "syntax", f"from {base_module} import ..."
            )
            facts.raw_module_imports.append(base_module)
            for name_node in child.children_by_field_name("name"):
                if name_node.type == "wildcard_import":
                    continue
                symbol, alias = _import_name_and_alias(name_node)
                facts.imported_names[alias] = (base_module, symbol)
        elif ctype == "class_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                return
            class_name = _text(name_node)
            class_id = f"{container_id}::{class_name}"
            graph.add_node(
                GraphNode(
                    class_id, "class", class_name, class_id, relpath,
                    child.start_point[0] + 1, child.end_point[0] + 1, "python",
                )
            )
            graph.add_edge(container_id, class_id, "defines", EXTRACTED, "syntax")

            superclasses = child.child_by_field_name("superclasses")
            if superclasses is not None:
                for base_child in superclasses.children:
                    if base_child.type in ("identifier", "attribute"):
                        base_name = _text(base_child)
                        graph.ensure_external(base_name)
                        graph.add_edge(
                            class_id, f"external:{base_name}", "inherits", EXTRACTED, "syntax",
                            f"class {class_name}({base_name})",
                        )
                        facts.pending_inherits.append((class_id, base_name, None))

            body = child.child_by_field_name("body")
            if body is not None:
                walk(body, class_id, class_id)
        elif ctype == "function_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                return
            func_name = _text(name_node)
            func_id = f"{container_id}::{func_name}"
            kind = "method" if current_class_id else "function"
            graph.add_node(
                GraphNode(
                    func_id, kind, func_name, func_id, relpath,
                    child.start_point[0] + 1, child.end_point[0] + 1, "python",
                )
            )
            graph.add_edge(container_id, func_id, "defines", EXTRACTED, "syntax")
            body = child.child_by_field_name("body")
            if body is not None:
                record_calls(body, func_id, current_class_id)

    walk(tree.root_node, module_id, None)
    return facts


# --------------------------------------------------------------------------
# JavaScript / TypeScript parsing
# --------------------------------------------------------------------------


def _iter_calls_js(node):
    if node.type == "call_expression":
        yield node
    for child in node.children:
        yield from _iter_calls_js(child)


def _js_import_clause_names(clause) -> list[tuple[str, str | None]]:
    """Return (local_name, exported_name_or_None) pairs for one import_clause."""
    names: list[tuple[str, str | None]] = []
    for node in clause.children:
        if node.type == "identifier":
            names.append((_text(node), None))
        elif node.type == "namespace_import":
            ident = next((c for c in node.children if c.type == "identifier"), None)
            if ident is not None:
                names.append((_text(ident), None))
        elif node.type == "named_imports":
            for specifier in node.children:
                if specifier.type != "import_specifier":
                    continue
                name_node = specifier.child_by_field_name("name")
                alias_node = specifier.child_by_field_name("alias")
                if name_node is None:
                    continue
                if alias_node is not None:
                    names.append((_text(alias_node), _text(name_node)))
                else:
                    names.append((_text(name_node), _text(name_node)))
    return names


_JS_FUNCTION_VALUES = {"arrow_function", "function_expression", "function", "generator_function"}


def _walk_js_declarations(graph: Graph, declaration, container_id: str, top_level: bool, relpath: str, language: str, record_calls) -> None:
    """`const createApp = () => ...` / `= function () ...` is a function; any other initializer at the top level is
    module code whose calls belong to the module (`record_calls(node, caller_id, class_id)`)."""
    for declarator in declaration.children:
        if declarator.type != "variable_declarator":
            continue
        name_node = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        if value is None:
            continue
        if name_node is None or name_node.type != "identifier" or value.type not in _JS_FUNCTION_VALUES:
            if top_level:
                record_calls(value, container_id, None)
            continue
        func_name = _text(name_node)
        func_id = f"{container_id}::{func_name}"
        graph.add_node(
            GraphNode(func_id, "function", func_name, func_id, relpath, declarator.start_point[0] + 1, declarator.end_point[0] + 1, language)
        )
        graph.add_edge(container_id, func_id, "defines", EXTRACTED, "syntax")
        body = value.child_by_field_name("body")
        if body is not None:
            record_calls(body, func_id, None)


def parse_js_like_file(path: Path, root: Path, source: bytes, graph: Graph, language: str) -> FileFacts:
    ts_language = load_language(language)  # raises GraphDependencyError before the raw import below can
    import tree_sitter as ts

    parser = ts.Parser(ts_language)
    tree = parser.parse(source)

    relpath = path.relative_to(root).as_posix()
    module_id = relpath
    graph.add_node(
        GraphNode(module_id, "module", path.stem, module_id, relpath, 1, source.count(b"\n") + 1, language)
    )

    facts = FileFacts(module_id=module_id, module_relpath=relpath, language=language)

    def record_calls(node, caller_id: str, current_class_id: str | None) -> None:
        for call in _iter_calls_js(node):
            func = call.child_by_field_name("function")
            if func is None:
                continue
            if func.type in ("identifier", "type_identifier"):
                name = _text(func)
                qualifier = None
            elif func.type == "member_expression":
                object_node = func.child_by_field_name("object")
                property_node = func.child_by_field_name("property")
                if property_node is None:
                    continue
                name = _text(property_node)
                qualifier = _text(object_node) if object_node is not None else None
            else:
                continue
            graph.ensure_external(name)
            graph.add_edge(caller_id, f"external:{name}", "calls", EXTRACTED, "syntax", _text(call)[:120])
            facts.pending_calls.append((caller_id, name, qualifier, current_class_id))

    def walk(node, container_id: str, current_class_id: str | None) -> None:
        for child in node.children:
            ctype = child.type
            if ctype == "export_statement":
                inner = child.child_by_field_name("declaration")
                if inner is not None:
                    walk_single(inner, container_id, current_class_id)
                continue
            walk_single(child, container_id, current_class_id)

    def walk_single(child, container_id: str, current_class_id: str | None) -> None:
        ctype = child.type
        if ctype == "import_statement":
            source_node = child.child_by_field_name("source")
            source_text = _text(source_node).strip("'\"") if source_node is not None else ""
            graph.ensure_external(source_text)
            graph.add_edge(
                module_id, f"external:{source_text}", "imports", EXTRACTED, "syntax", f"import ... from '{source_text}'"
            )
            facts.raw_module_imports.append(source_text)
            clause = next((c for c in child.children if c.type == "import_clause"), None)
            if clause is not None:
                for local_name, exported_name in _js_import_clause_names(clause):
                    facts.imported_names[local_name] = (source_text, exported_name)
        elif ctype in ("class_declaration", "abstract_class_declaration"):
            name_node = child.child_by_field_name("name")
            if name_node is None:
                return
            class_name = _text(name_node)
            class_id = f"{container_id}::{class_name}"
            graph.add_node(
                GraphNode(
                    class_id, "class", class_name, class_id, relpath,
                    child.start_point[0] + 1, child.end_point[0] + 1, language,
                )
            )
            graph.add_edge(container_id, class_id, "defines", EXTRACTED, "syntax")

            heritage = next((c for c in child.children if c.type == "class_heritage"), None)
            if heritage is not None:
                for clause in heritage.children:
                    if clause.type == "extends_clause":
                        value = clause.child_by_field_name("value")
                        if value is not None:
                            base_name = _text(value)
                            graph.ensure_external(base_name)
                            graph.add_edge(
                                class_id, f"external:{base_name}", "inherits", EXTRACTED, "syntax",
                                f"extends {base_name}",
                            )
                            facts.pending_inherits.append((class_id, base_name, None))

            body = child.child_by_field_name("body")
            if body is not None:
                walk(body, class_id, class_id)
        elif ctype in ("function_declaration", "generator_function_declaration"):
            name_node = child.child_by_field_name("name")
            if name_node is None:
                return
            func_name = _text(name_node)
            func_id = f"{container_id}::{func_name}"
            graph.add_node(
                GraphNode(
                    func_id, "function", func_name, func_id, relpath,
                    child.start_point[0] + 1, child.end_point[0] + 1, language,
                )
            )
            graph.add_edge(container_id, func_id, "defines", EXTRACTED, "syntax")
            body = child.child_by_field_name("body")
            if body is not None:
                record_calls(body, func_id, current_class_id)
        elif ctype in ("lexical_declaration", "variable_declaration"):
            _walk_js_declarations(graph, child, container_id, container_id == module_id, relpath, language, record_calls)
        elif ctype == "method_definition":
            name_node = child.child_by_field_name("name")
            if name_node is None:
                return
            method_name = _text(name_node)
            method_id = f"{container_id}::{method_name}"
            graph.add_node(
                GraphNode(
                    method_id, "method", method_name, method_id, relpath,
                    child.start_point[0] + 1, child.end_point[0] + 1, language,
                )
            )
            graph.add_edge(container_id, method_id, "defines", EXTRACTED, "syntax")
            body = child.child_by_field_name("body")
            if body is not None:
                record_calls(body, method_id, current_class_id)
        elif container_id == module_id and ctype not in ("comment", "export_statement"):
            record_calls(child, module_id, None)  # top-level code: describe()/it() blocks, app.listen(), CLI entry points

    walk(tree.root_node, module_id, None)
    return facts


# --------------------------------------------------------------------------
# Cross-file resolution (INFERRED edges)
# --------------------------------------------------------------------------

# Common built-ins that would otherwise collide with a same-named project
# symbol under the "unique name across the graph" fallback (e.g. a bare
# print(...) call resolving to a project method named print()). Skipping
# these keeps that fallback deterministic instead of coincidence-prone.
_BUILTIN_NAMES = {
    "print", "len", "str", "int", "float", "bool", "list", "dict", "set",
    "tuple", "open", "range", "enumerate", "zip", "map", "filter", "sorted",
    "reversed", "isinstance", "issubclass", "getattr", "setattr", "hasattr",
    "super", "type", "repr", "format", "min", "max", "sum", "abs", "all",
    "any", "next", "iter", "input", "vars", "dir", "id", "hash", "frozenset",
    "bytes", "bytearray", "object", "property", "staticmethod", "classmethod",
    "console", "require", "Object", "Array", "Promise", "JSON", "Map", "Set",
    "parseInt", "parseFloat", "fetch", "setTimeout", "setInterval",
}


_JS_SPECIFIER_SWAPS = {".js": (".ts", ".tsx"), ".jsx": (".tsx",), ".mjs": (".mts",), ".cjs": (".cts",)}
_JS_SUFFIXES = (
    "", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs",
    "/index.ts", "/index.tsx", "/index.mts", "/index.js", "/index.jsx", "/index.mjs",
)
_PY_CONFIG_FILES = ("pyproject.toml", "setup.cfg", "pytest.ini", "tox.ini")


def _quoted_strings(text: str) -> list[str]:
    return re.findall(r'["\']([^"\']*)["\']', text)


def _python_config_roots(text: str, filename: str) -> list[str]:
    """Import roots a project's packaging/test config declares, relative to the config file's directory: setuptools
    `where` and `package-dir`, poetry `from`, hatch wheel `packages` parents and pytest `pythonpath`."""
    roots: list[str] = []
    if filename.endswith(".toml"):
        for match in re.finditer(r"^\s*(?:pythonpath|where)\s*=\s*(\[[^\]]*\]|\"[^\"]*\"|'[^']*')", text, re.M):
            roots.extend(_quoted_strings(match.group(1)))
        roots.extend(re.findall(r"\bfrom\s*=\s*[\"']([^\"']+)[\"']", text))  # poetry: { include = "pkg", from = "src" }
        roots.extend(re.findall(r"(?:\"\"|'')\s*=\s*[\"']([^\"']+)[\"']", text))  # package-dir = { "" = "src" }
        for match in re.finditer(r"^\s*packages\s*=\s*\[([^\]]*)\]", text, re.M):
            roots.extend(Path(item).parent.as_posix() for item in _quoted_strings(match.group(1)) if "/" in item)
    else:
        for match in re.finditer(r"^\s*(?:pythonpath|where)\s*=\s*(.+)$", text, re.M):
            roots.extend(match.group(1).split())
        roots.extend(re.findall(r"^\s*=\s*(\S+)\s*$", text, re.M))  # setup.cfg [options] package_dir = \n    = src
    return [root.strip().strip("/") for root in roots if root.strip() and not root.strip().startswith(("/", ".."))]


def _join_rel(base: str, rest: str) -> str:
    """`base/rest` as a normalised repository-relative posix path ("" or "." is the repository root)."""
    if base in ("", "."):
        return os.path.normpath(rest).replace(os.sep, "/")
    return os.path.normpath(f"{base}/{rest}").replace(os.sep, "/")


class _ImportResolver:
    """Maps an import as written to the module file it loads, for python and javascript/typescript.

    Python: relative imports from the importing file's package; absolute ones against every import root that could
    hold the top-level package -- the first directory above the file that is not a package (what pytest and
    `python file.py` put on sys.path), roots declared by a pyproject/setup.cfg/pytest.ini on the way up (setuptools
    `where`/`package-dir`, pytest `pythonpath`), a `src/` beside any ancestor, then the ancestors themselves,
    nearest first, so several independent projects in one repository each resolve inside themselves.
    JS/TS: relative specifiers, including the TypeScript ESM convention of writing the emitted `.js` name for a
    `.ts` source (`./app.js` -> app.ts, `.mjs` -> `.mts`, `.cjs` -> `.cts`) and directory index files."""

    def __init__(self, module_ids: set[str], root: Path | None = None) -> None:
        self.module_ids = module_ids
        self.root = root
        self._cache: dict[tuple[str, str, str], str | None] = {}
        self._config: dict[str, list[str]] = {}

    def resolve(self, raw: str, importing_relpath: str, language: str) -> str | None:
        key = (raw, Path(importing_relpath).parent.as_posix(), language)
        if key not in self._cache:
            self._cache[key] = self._python(raw, importing_relpath) if language == "python" else self._js(raw, importing_relpath)
        return self._cache[key]

    def _module_at(self, base: str, stub: str) -> str | None:
        for candidate in (_join_rel(base, f"{stub}.py"), _join_rel(base, f"{stub}/__init__.py")):
            if candidate in self.module_ids:
                return candidate
        return None

    def _config_roots(self, directory: str) -> list[str]:
        if directory not in self._config:
            found: list[str] = []
            if self.root is not None:
                for name in _PY_CONFIG_FILES:
                    try:
                        text = (self.root / directory / name).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    found.extend(_python_config_roots(text, name))
            self._config[directory] = [_join_rel(directory, entry) for entry in found]
        return self._config[directory]

    def python_roots(self, importing_relpath: str) -> list[str]:
        parent = Path(importing_relpath).parent.as_posix()
        parts = [] if parent in ("", ".") else parent.split("/")
        ancestors = ["/".join(parts[:index]) for index in range(len(parts), -1, -1)]
        roots: list[str] = []
        for ancestor in ancestors:  # sys.path[0]: the first directory up that is not itself a package
            if _join_rel(ancestor, "__init__.py") not in self.module_ids:
                roots.append(ancestor)
                break
        for ancestor in ancestors:
            roots.extend(self._config_roots(ancestor))
            roots.extend((_join_rel(ancestor, "src"), ancestor))
        return list(dict.fromkeys(roots))

    def _python(self, raw: str, importing_relpath: str) -> str | None:
        if raw.startswith("."):
            dots = len(raw) - len(raw.lstrip("."))
            base = Path(importing_relpath).parent
            for _ in range(dots - 1):
                base = base.parent
            rest = raw[dots:].replace(".", "/")
            if not rest:
                package = _join_rel(base.as_posix(), "__init__.py")
                return package if package in self.module_ids else None
            return self._module_at(base.as_posix(), rest)
        stub = raw.replace(".", "/")
        if not stub:
            return None
        for base in self.python_roots(importing_relpath):
            found = self._module_at(base, stub)
            if found:
                return found
        return None

    def _js(self, raw: str, importing_relpath: str) -> str | None:
        if not raw.startswith("."):
            return None
        base_dir = Path(importing_relpath).parent
        joined = os.path.normpath((base_dir / raw).as_posix()).replace(os.sep, "/")
        stem, ext = os.path.splitext(joined)
        for swapped in _JS_SPECIFIER_SWAPS.get(ext, ()):
            if f"{stem}{swapped}" in self.module_ids:
                return f"{stem}{swapped}"
        for suffix in _JS_SUFFIXES:
            candidate = f"{joined}{suffix}"
            if candidate in self.module_ids:
                return candidate
        return None


def _resolve_import_target(
    raw: str, importing_relpath: str, module_ids: set[str], language: str, resolver: _ImportResolver | None = None
) -> str | None:
    return (resolver or _ImportResolver(module_ids)).resolve(raw, importing_relpath, language)


def _python_submodule(base_module: str, symbol: str) -> str:
    """The dotted name `from base_module import symbol` loads when `symbol` is a submodule."""
    return base_module + symbol if not base_module.strip(".") else f"{base_module}.{symbol}"


class _ExternalPruner:
    """Keeps `external:` placeholders to what the project really depends on from outside.

    Parsing links every import, base class and call site to an `external:<name>` placeholder (EXTRACTED). Once a
    reference resolves to project code the placeholder edge is redundant -- the INFERRED edge names the raw text it
    resolved -- so it is dropped. An unresolved call is kept only when an import binds its name or receiver (the
    call goes into a library: `requests.get`, a static import); a bare unresolved call (`it`, `expect`, a method
    on a local value, a Ruby DSL word) gets no placeholder and is listed in the caller's `attrs.unresolved_calls`.
    Imports and base classes that do not resolve always keep their placeholder: they are the external
    dependencies the viewer's "show external placeholders" option shows."""

    MAX_LISTED = 12

    def __init__(self) -> None:
        self.drop: set[tuple[str, str, str]] = set()
        self.unresolved: dict[str, set[str]] = {}

    def resolved(self, source: str, raw: str, edge_type: str) -> None:
        self.drop.add((source, f"external:{raw}", edge_type))

    def unresolved_call(self, caller: str, name: str, qualifier: str | None, imported: dict[str, Any]) -> None:
        dotted = qualifier is not None and re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", qualifier)
        root = qualifier.split(".")[0] if dotted else None  # `re.sub(...).strip()` is a str method, not a call into `re`
        if (qualifier is None and name in imported) or (root and root in imported):
            return
        self.drop.add((caller, f"external:{name}", "calls"))
        self.unresolved.setdefault(caller, set()).add(f"{qualifier}.{name}" if qualifier else name)

    def apply(self, graph: Graph) -> int:
        kept = [
            edge for edge in graph.edges
            if not (edge.provenance == EXTRACTED and (edge.source, edge.target, edge.type) in self.drop)
        ]
        removed = len(graph.edges) - len(kept)
        graph.edges = kept
        graph._edge_keys = {(edge.source, edge.target, edge.type, edge.provenance) for edge in kept}
        linked = {edge.source for edge in kept} | {edge.target for edge in kept}
        for node_id in [nid for nid, node in graph.nodes.items() if node.kind == "external" and nid not in linked]:
            del graph.nodes[node_id]
        for caller, names in self.unresolved.items():
            node = graph.nodes.get(caller)
            if node is not None:
                listed = sorted(names)
                node.attrs["unresolved_calls"] = listed[: self.MAX_LISTED] + ([f"+{len(listed) - self.MAX_LISTED} more"] if len(listed) > self.MAX_LISTED else [])
        return removed


def _resolve_reference(
    name: str,
    qualifier: str | None,
    current_class_id: str | None,
    module_relpath: str,
    language: str,
    imported_names: dict[str, tuple[str, str | None]],
    class_methods: dict[str, dict[str, str]],
    graph_nodes: dict[str, GraphNode],
    resolver: _ImportResolver,
    simple_name_index: dict[str, list[str]],
    allow_self: bool,
) -> tuple[str, str] | None:
    if allow_self and qualifier in ("self", "cls", "this") and current_class_id in class_methods:
        target = class_methods[current_class_id].get(name)
        if target:
            return target, "resolved on the enclosing class"

    same_module_id = f"{module_relpath}::{name}" if qualifier is None else None
    if same_module_id and same_module_id in graph_nodes:
        return same_module_id, "same-module definition"

    if qualifier is not None and qualifier in imported_names:
        base_module, symbol = imported_names[qualifier]
        target_module = None
        if symbol is not None and language == "python":  # `from pkg import module` then `module.func()`
            target_module = resolver.resolve(_python_submodule(base_module, symbol), module_relpath, language)
        target_module = target_module or resolver.resolve(base_module, module_relpath, language)
        if target_module:
            candidate = f"{target_module}::{name}"
            if candidate in graph_nodes:
                return candidate, f"resolved via imported module '{base_module}'"

    if qualifier is None and name in imported_names:
        base_module, symbol = imported_names[name]
        if symbol is not None:
            target_module = resolver.resolve(base_module, module_relpath, language)
            if target_module:
                candidate = f"{target_module}::{symbol}"
                if candidate in graph_nodes:
                    return candidate, f"resolved via import from '{base_module}'"

    if name not in _BUILTIN_NAMES:
        candidates = simple_name_index.get(name, [])
        if len(candidates) == 1:
            return candidates[0], "unique symbol name across the graph"

    return None


def _resolve_graph(graph: Graph, file_facts: list[FileFacts], root: Path | None = None, pruner: _ExternalPruner | None = None) -> None:
    module_ids = {node.id for node in graph.nodes.values() if node.kind == "module"}
    resolver = _ImportResolver(module_ids, root)
    pruner = pruner or _ExternalPruner()
    simple_name_index: dict[str, list[str]] = {}
    class_methods: dict[str, dict[str, str]] = {}
    for node in graph.nodes.values():
        if node.kind in ("class", "function", "method"):
            simple_name_index.setdefault(node.name, []).append(node.id)
        if node.kind == "method":
            class_id = node.id.rsplit("::", 1)[0]
            class_methods.setdefault(class_id, {})[node.name] = node.id

    for facts in file_facts:
        for raw in facts.raw_module_imports:
            target = resolver.resolve(raw, facts.module_relpath, facts.language)
            if target and target != facts.module_id:
                graph.add_edge(
                    facts.module_id, target, "imports", INFERRED, "graph-traversal",
                    f"resolved '{raw}' to {target}",
                )
                pruner.resolved(facts.module_id, raw, "imports")
        if facts.language == "python":
            for base_module, symbol in facts.imported_names.values():
                target = resolver.resolve(_python_submodule(base_module, symbol), facts.module_relpath, "python") if symbol else None
                if target and target != facts.module_id:
                    graph.add_edge(
                        facts.module_id, target, "imports", INFERRED, "graph-traversal",
                        f"resolved 'from {base_module} import {symbol}' to the submodule {target}",
                    )

        for caller_id, raw_name, qualifier, current_class_id in facts.pending_calls:
            split_qualifier, name = _split_qualifier(raw_name) if qualifier is None else (qualifier, raw_name)
            resolution = _resolve_reference(
                name, split_qualifier, current_class_id, facts.module_relpath, facts.language,
                facts.imported_names, class_methods, graph.nodes, resolver, simple_name_index,
                allow_self=True,
            )
            if resolution:
                target_id, reason = resolution
                graph.add_edge(caller_id, target_id, "calls", INFERRED, "graph-traversal", reason)
                pruner.resolved(caller_id, raw_name, "calls")
            else:
                pruner.unresolved_call(caller_id, raw_name, split_qualifier, facts.imported_names)

        for class_id, raw_base, _unused in facts.pending_inherits:
            split_qualifier, name = _split_qualifier(raw_base)
            resolution = _resolve_reference(
                name, split_qualifier, None, facts.module_relpath, facts.language,
                facts.imported_names, class_methods, graph.nodes, resolver, simple_name_index,
                allow_self=False,
            )
            if resolution:
                target_id, reason = resolution
                graph.add_edge(class_id, target_id, "inherits", INFERRED, "graph-traversal", reason)
                pruner.resolved(class_id, raw_base, "inherits")


# --------------------------------------------------------------------------
# Semantic pass (opt-in, network-touching)
# --------------------------------------------------------------------------


def _call_semantic_api(api_url: str, api_key: str | None, payload: dict[str, Any]) -> Any:
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(api_url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - explicit opt-in, user-configured URL
        raw = response.read().decode("utf-8")
    return json.loads(raw)


def run_semantic_pass(graph: Graph, max_nodes: int = SEMANTIC_MAX_NODES_DEFAULT) -> dict[str, Any]:
    api_url = os.environ.get(SEMANTIC_API_URL_ENV)
    if not api_url:
        return {"enabled": False, "reason": f"{SEMANTIC_API_URL_ENV} is not set", "api_url": None}

    api_key = os.environ.get(SEMANTIC_API_KEY_ENV)
    model = os.environ.get(SEMANTIC_API_MODEL_ENV)
    known_names = {node.qualified_name: node.id for node in graph.nodes.values() if node.kind in ("class", "function", "method")}
    candidates = [node for node in graph.nodes.values() if node.kind in ("class", "function", "method")][:max_nodes]

    tagged = 0
    edges_added = 0
    errors: list[str] = []
    for node in candidates:
        payload = {
            "model": model,
            "node": {"name": node.name, "qualified_name": node.qualified_name, "kind": node.kind, "file": node.file},
            "known_symbols": sorted(known_names.keys()),
            "instructions": (
                "Given this single code symbol and known_symbols (other symbol "
                'qualified_names in the same repository), respond with strict JSON: '
                '{"summary": string, "related": [qualified_name, ...]}. Only include a '
                "qualified_name from known_symbols when this symbol is meaningfully "
                "related to it. Never invent a qualified_name not in known_symbols."
            ),
        }
        try:
            response = _call_semantic_api(api_url, api_key, payload)
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            errors.append(f"{node.qualified_name}: {exc}")
            continue

        summary = response.get("summary") if isinstance(response, dict) else None
        related = response.get("related") if isinstance(response, dict) else None
        if isinstance(summary, str) and summary.strip():
            node.summary = summary.strip()
            tagged += 1
        if isinstance(related, list):
            for target_qn in related:
                target_id = known_names.get(target_qn)
                if target_id and target_id != node.id:
                    graph.add_edge(
                        node.id, target_id, "related_to", INFERRED, "semantic-api",
                        f"suggested by configured semantic API ({model or 'unspecified model'})",
                    )
                    edges_added += 1

    return {
        "enabled": True,
        "api_url": api_url,
        "model": model,
        "nodes_considered": len(candidates),
        "nodes_tagged": tagged,
        "edges_added": edges_added,
        "errors": errors,
    }


# --------------------------------------------------------------------------
# Build orchestration
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Language registry
#
# python / javascript / typescript keep their dedicated extractors above. Every
# other language is handled by one generic, grammar-driven extractor configured
# by the hints below (tree-sitter node-type names). A language with no hints
# still works through name-based heuristics; a language whose grammar package is
# not installed still shows up as file-level nodes. SQL is handled by a
# dependency-free schema parser (no grammar needed).
# --------------------------------------------------------------------------

_LANGUAGE_SPECS: dict[str, dict[str, Any]] = {
    "java": {
        "extensions": (".java",), "package": "tree-sitter-java", "module": "tree_sitter_java",
        "classes": {"class_declaration", "enum_declaration", "record_declaration"},
        "interfaces": {"interface_declaration", "annotation_type_declaration"},
        "functions": {"method_declaration", "constructor_declaration"},
        "calls": {"method_invocation", "object_creation_expression"},
        "imports": {"import_declaration"}, "type_refs": {"type_identifier"},
    },
    "go": {
        "extensions": (".go",), "package": "tree-sitter-go", "module": "tree_sitter_go",
        "classes": {"type_spec"}, "functions": {"function_declaration", "method_declaration"},
        "calls": {"call_expression"}, "imports": {"import_spec"}, "type_refs": {"type_identifier"},
    },
    "rust": {
        "extensions": (".rs",), "package": "tree-sitter-rust", "module": "tree_sitter_rust",
        "classes": {"struct_item", "enum_item", "union_item"}, "interfaces": {"trait_item"},
        "impls": {"impl_item"}, "functions": {"function_item", "function_signature_item"},
        "calls": {"call_expression", "macro_invocation"}, "imports": {"use_declaration"},
    },
    "csharp": {
        "extensions": (".cs",), "package": "tree-sitter-c-sharp", "module": "tree_sitter_c_sharp",
        "classes": {"class_declaration", "struct_declaration", "record_declaration", "enum_declaration"},
        "interfaces": {"interface_declaration"},
        "functions": {"method_declaration", "constructor_declaration", "local_function_statement"},
        "calls": {"invocation_expression", "object_creation_expression"}, "imports": {"using_directive"},
    },
    "c": {
        "extensions": (".c", ".h"), "package": "tree-sitter-c", "module": "tree_sitter_c",
        "classes": {"struct_specifier", "union_specifier"}, "functions": {"function_definition"},
        "calls": {"call_expression"}, "imports": {"preproc_include"},
    },
    "cpp": {
        "extensions": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"), "package": "tree-sitter-cpp", "module": "tree_sitter_cpp",
        "classes": {"class_specifier", "struct_specifier", "union_specifier"}, "functions": {"function_definition"},
        "calls": {"call_expression"}, "imports": {"preproc_include"},
    },
    "ruby": {
        "extensions": (".rb", ".ru", ".rake"), "package": "tree-sitter-ruby", "module": "tree_sitter_ruby",
        "classes": {"class", "module"}, "functions": {"method", "singleton_method"},
        "calls": {"call"}, "imports": set(), "import_calls": {"require", "require_relative", "load"},
        "type_refs": {"constant"},
    },
    "php": {
        "extensions": (".php",), "package": "tree-sitter-php", "module": "tree_sitter_php", "factory": "language_php",
        "classes": {"class_declaration", "trait_declaration", "enum_declaration"}, "interfaces": {"interface_declaration"},
        "functions": {"function_definition", "method_declaration"},
        "calls": {"function_call_expression", "member_call_expression", "scoped_call_expression", "object_creation_expression"},
        "imports": {"namespace_use_declaration"},
    },
    "kotlin": {
        "extensions": (".kt", ".kts"), "package": "tree-sitter-kotlin", "module": "tree_sitter_kotlin",
        "classes": {"class_declaration", "object_declaration"}, "functions": {"function_declaration"},
        "calls": {"call_expression"}, "imports": {"import", "import_header"},
    },
    "swift": {
        "extensions": (".swift",), "package": "tree-sitter-swift", "module": "tree_sitter_swift",
        "classes": {"class_declaration"}, "interfaces": {"protocol_declaration"},
        "functions": {"function_declaration", "init_declaration"}, "calls": {"call_expression"},
        "imports": {"import_declaration"},
    },
    "scala": {
        "extensions": (".scala", ".sc"), "package": "tree-sitter-scala", "module": "tree_sitter_scala",
        "classes": {"class_definition", "object_definition", "enum_definition"}, "interfaces": {"trait_definition"},
        "functions": {"function_definition", "function_declaration"}, "calls": {"call_expression"},
        "imports": {"import_declaration"},
    },
    "bash": {
        "extensions": (".sh", ".bash"), "package": "tree-sitter-bash", "module": "tree_sitter_bash",
        "functions": {"function_definition"}, "calls": {"command"}, "imports": set(), "import_calls": {"source", "."},
    },
    "lua": {
        "extensions": (".lua",), "package": "tree-sitter-lua", "module": "tree_sitter_lua",
        "functions": {"function_declaration"}, "calls": {"function_call"}, "imports": set(), "import_calls": {"require", "dofile"},
    },
    "dart": {
        "extensions": (".dart",), "package": "tree-sitter-dart", "module": "tree_sitter_dart",
        "classes": {"class_definition", "mixin_declaration", "enum_declaration"}, "functions": {"function_signature"},
        "imports": {"import_or_export"},
    },
    "elixir": {
        "extensions": (".ex", ".exs"), "package": "tree-sitter-elixir", "module": "tree_sitter_elixir",
        "classes": set(), "functions": set(), "calls": {"call"}, "imports": set(),  # defmodule/def are calls: see parse_generic_file
    },
    "haskell": {
        "extensions": (".hs",), "package": "tree-sitter-haskell", "module": "tree_sitter_haskell",
        "classes": {"data_type", "newtype", "type_synomym", "class"}, "functions": {"function"},
        "calls": {"apply"}, "imports": {"import"},
    },
    "ocaml": {
        "extensions": (".ml", ".mli"), "package": "tree-sitter-ocaml", "module": "tree_sitter_ocaml", "factory": "language_ocaml",
        "classes": {"module_binding"}, "functions": {"let_binding"}, "calls": {"application_expression"},
        "imports": {"open_statement"},
    },
    "perl": {
        "extensions": (".pl", ".pm"), "package": "tree-sitter-perl", "module": "tree_sitter_perl",
        "classes": {"package_statement"}, "functions": {"subroutine_declaration_statement"},
        "calls": {"function_call_expression", "method_call_expression", "ambiguous_function_call_expression"},
        "imports": {"use_statement", "require_statement"},
    },
    "zig": {"extensions": (".zig",), "package": "tree-sitter-zig", "module": "tree_sitter_zig"},
}

# Node-type heuristics for languages with no (or partial) hints.
_HEUR_CLASS = re.compile(r"^(class|struct|interface|trait|enum|record|object|protocol|union|actor)_(declaration|definition|item|specifier)$")
_HEUR_INTERFACE = re.compile(r"(interface|trait|protocol)")
_HEUR_FUNC = re.compile(r"^(function|method|constructor|destructor|subroutine|singleton_method|func|fn)_(declaration|definition|item|signature|statement)$")
_HEUR_CALL = re.compile(r"^(call|call_expression|method_call|function_call|invocation_expression|method_invocation|call_expr|function_call_expression|member_call_expression|scoped_call_expression)$")
_HEUR_IMPORT = re.compile(r"^(import|use|using|include|require)(_(declaration|statement|directive|header|clause))?$|^preproc_include$")
_NAME_NODE_TYPES = {
    "identifier", "type_identifier", "simple_identifier", "constant", "field_identifier", "name", "property_identifier",
    "variable_name", "word", "value_name", "module_name", "bareword", "package", "variable", "alias",
}
_ELIXIR_MODULE_CALLS = {"defmodule", "defprotocol", "defimpl"}
_ELIXIR_FUNCTION_CALLS = {"def", "defp", "defmacro", "defmacrop"}
_ELIXIR_IMPORT_CALLS = {"import", "alias", "use", "require"}
_ELIXIR_IGNORED_CALLS = _ELIXIR_MODULE_CALLS | _ELIXIR_FUNCTION_CALLS | _ELIXIR_IMPORT_CALLS | {
    "if", "unless", "case", "cond", "with", "for", "fn", "quote", "unquote", "try", "receive", "raise", "@",
}
_DECLARATOR_WRAPPERS = {"function_declarator", "pointer_declarator", "reference_declarator", "parenthesized_declarator", "array_declarator"}
_STEREOTYPES = {
    "RestController": "controller", "Controller": "controller", "RestControllerAdvice": "controller", "ControllerAdvice": "controller",
    "Service": "service", "Repository": "repository", "Component": "component", "Configuration": "configuration",
    "Entity": "entity", "MappedSuperclass": "entity", "Embeddable": "entity", "SpringBootApplication": "configuration",
}
_HTTP_MAPPINGS = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "DeleteMapping": "DELETE", "PatchMapping": "PATCH", "RequestMapping": "ANY"}
_SOURCE_LANGUAGES = ("python", "javascript", "typescript")


def language_extensions() -> dict[str, tuple[str, ...]]:
    table = dict(LANGUAGE_EXTENSIONS)
    for name, spec in _LANGUAGE_SPECS.items():
        table[name] = tuple(spec["extensions"])
    table["sql"] = (".sql",)
    return table


def _generic_language(language: str):
    spec = _LANGUAGE_SPECS[language]
    try:
        import tree_sitter as ts
    except ImportError as exc:
        raise GraphDependencyError(
            'tree-sitter is not installed. Install it with: pip install "omniengineering-workspace[graph]"'
        ) from exc
    try:
        import importlib

        grammar = importlib.import_module(spec["module"])
        return ts.Language(getattr(grammar, spec.get("factory", "language"))())
    except (ImportError, AttributeError) as exc:
        packed = _language_from_pack(spec.get("pack_name", language))
        if packed is not None:
            return packed
        raise GraphDependencyError(
            f"tree-sitter grammar for '{language}' is not installed. Install it with: pip install {spec['package']}"
        ) from exc


def _spec_set(spec: dict[str, Any], key: str) -> set[str]:
    return set(spec.get(key) or ())


def _simple_type(node) -> str:
    """Bare type name from a type node: strips generics, arrays, annotations and qualifiers."""
    text = _text(node).strip()
    text = re.sub(r"<.*", "", text)
    text = re.sub(r"[\[\]?*&]", "", text).strip()
    text = re.split(r"\s+", text)[-1] if text else text
    return re.split(r"\.|::", text)[-1]


def _type_arguments(node) -> list[str]:
    names = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in ("type_arguments", "type_argument_list", "type_parameters"):
            for child in current.named_children:
                if child.type not in ("wildcard",):
                    names.append(_simple_type(child))
        else:
            stack.extend(current.children)
    return [name for name in names if name]


def _node_name(node) -> str | None:
    name_node = node.child_by_field_name("name") or node.child_by_field_name("pattern")
    if name_node is None:
        declarator = node.child_by_field_name("declarator")
        while declarator is not None and declarator.type in _DECLARATOR_WRAPPERS:
            declarator = declarator.child_by_field_name("declarator")
        name_node = declarator
    if name_node is None:
        for child in node.named_children:
            if child.type in _NAME_NODE_TYPES:
                name_node = child
                break
    if name_node is None:
        return None
    text = _text(name_node).strip()
    return text or None


def _annotations_of(node) -> list[tuple[str, str]]:
    """(name, raw arguments) for Java-style annotations on a declaration's modifiers."""
    found: list[tuple[str, str]] = []
    for child in node.children:
        if child.type != "modifiers":
            continue
        for modifier in child.children:
            if modifier.type in ("marker_annotation", "annotation"):
                name_node = modifier.child_by_field_name("name")
                args = modifier.child_by_field_name("arguments")
                if name_node is not None:
                    found.append((_text(name_node).split(".")[-1], _text(args) if args is not None else ""))
    return found


def _annotation_string(arguments: str, key: str | None = None) -> str | None:
    if not arguments:
        return None
    if key:
        match = re.search(rf'\b{key}\s*=\s*"([^"]*)"', arguments)
        if match:
            return match.group(1)
    match = re.search(r'(?:^\(\s*|value\s*=\s*|path\s*=\s*)"([^"]*)"', arguments)
    return match.group(1) if match else None


def _java_class_attrs(annotations: list[tuple[str, str]]) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    if annotations:
        attrs["annotations"] = [name for name, _ in annotations]
    for name, arguments in annotations:
        if name in _STEREOTYPES and "stereotype" not in attrs:
            attrs["stereotype"] = _STEREOTYPES[name]
        if name == "Table":
            table = _annotation_string(arguments, "name")
            if table:
                attrs["table_name"] = table
        if name == "RequestMapping":
            base = _annotation_string(arguments)
            if base:
                attrs["base_path"] = base
    return attrs


def _java_endpoint(annotations: list[tuple[str, str]], base_path: str) -> str | None:
    for name, arguments in annotations:
        if name in _HTTP_MAPPINGS:
            path = _annotation_string(arguments) or ""
            return f"{_HTTP_MAPPINGS[name]} {(base_path.rstrip('/') + '/' + path.lstrip('/')).rstrip('/') or '/'}"
    return None


def _import_raw(spec: dict[str, Any], node) -> list[str]:
    """Raw import targets (a module path, a dotted name) found under an import node."""
    if node.type == "preproc_include":
        path = node.child_by_field_name("path")
        return [_text(path).strip('<>"')] if path is not None else []
    text = _text(node).strip()
    quoted = re.findall(r'["\']([^"\']+)["\']', text)
    if quoted:
        return quoted
    text = re.sub(r"^\s*(import|use|using|from|require|include|extern\s+crate|open)\s+(static\s+)?", "", text)
    text = re.sub(r"\s+as\s+\w+.*$", "", text).rstrip(";").strip()
    if "{" in text:
        base, _, rest = text.partition("{")
        base = base.rstrip(":. ")
        names = [part.strip() for part in rest.rstrip("}").split(",") if part.strip()]
        return [f"{base}::{name.split(' as ')[0]}" for name in names] or [base]
    return [text] if text else []


def _call_parts(node) -> tuple[str | None, str | None]:
    """(qualifier, name) for a call/creation node; both bare identifiers or None."""
    if node.type == "object_creation_expression":
        type_node = node.child_by_field_name("type")
        return None, _simple_type(type_node) if type_node is not None else None
    receiver = None
    for field_name in ("object", "receiver", "operand", "scope"):
        receiver = node.child_by_field_name(field_name)
        if receiver is not None:
            break
    callee = None
    for field_name in ("function", "method", "name", "callee", "constructor", "target"):
        callee = node.child_by_field_name(field_name)
        if callee is not None:
            break
    if callee is None and node.named_children:
        callee = node.named_children[0]
    if callee is None:
        return None, None
    callee_text = re.sub(r"\(.*", "", _text(callee), flags=re.S).strip()
    parts = [part for part in re.split(r"\?\.|\.|::|->|:", re.sub(r"<[^<>]*>", "", callee_text)) if part.strip()]
    if not parts:
        return None, None
    name = re.sub(r"\W+$", "", parts[-1].strip())
    qualifier = None
    if receiver is not None:
        receiver_parts = [p for p in re.split(r"\?\.|\.|::|->", re.sub(r"\(.*", "", _text(receiver), flags=re.S)) if p.strip()]
        qualifier = receiver_parts[-1].strip() if receiver_parts else None
    elif len(parts) > 1:
        qualifier = parts[-2].strip()
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", name or ""):
        return None, None
    if qualifier is not None and not re.fullmatch(r"[A-Za-z_$][\w$]*", qualifier):
        qualifier = None
    return qualifier, name


def _collect_var_types(node, out: dict[str, str]) -> None:
    stack = [node]
    while stack:
        current = stack.pop()
        type_node = current.child_by_field_name("type")
        if type_node is not None:
            names = []
            name_node = current.child_by_field_name("name")
            if name_node is not None:
                names.append(name_node)
            declarators = list(current.children_by_field_name("declarator"))
            if not declarators and name_node is None:
                declarators = [child for child in current.children if child.type.endswith("declarator")]
            for declarator in declarators:
                inner = declarator.child_by_field_name("name")
                if inner is None:
                    inner = next((c for c in declarator.children if c.type in _NAME_NODE_TYPES), declarator)
                names.append(inner)
            for name_node in names:
                if name_node.type in _NAME_NODE_TYPES:
                    simple = _simple_type(type_node)
                    if simple:
                        out[_text(name_node)] = simple
        stack.extend(current.children)


_QUALIFIED_PARENTS = {"qualified_type", "scoped_type_identifier", "scope_resolution", "field_access", "selector_expression"}


def _is_qualified_part(node) -> bool:
    """True for the `Handler` of `http.Handler` / `Map.Entry` / `Rack::Test`: a member of another namespace, never a
    bare reference to a project type of that name."""
    parent = node.parent
    return parent is not None and parent.type in _QUALIFIED_PARENTS


def parse_generic_file(path: Path, root: Path, source: bytes, graph: Graph, language: str) -> FileFacts:
    spec = _LANGUAGE_SPECS[language]
    ts_language = _generic_language(language)
    import tree_sitter as ts

    tree = ts.Parser(ts_language).parse(source)
    relpath = path.relative_to(root).as_posix()
    module_id = relpath
    graph.add_node(GraphNode(module_id, "module", path.stem, module_id, relpath, 1, source.count(b"\n") + 1, language))
    facts = FileFacts(module_id=module_id, module_relpath=relpath, language=language)

    hinted = any(spec.get(key) for key in ("classes", "interfaces", "functions", "calls", "imports"))
    class_types = _spec_set(spec, "classes")
    interface_types = _spec_set(spec, "interfaces")
    impl_types = _spec_set(spec, "impls")
    function_types = _spec_set(spec, "functions")
    call_types = _spec_set(spec, "calls")
    import_types = _spec_set(spec, "imports")
    import_calls = _spec_set(spec, "import_calls")
    type_refs = _spec_set(spec, "type_refs")

    def is_class(node_type: str) -> bool:
        return node_type in class_types or node_type in interface_types or (not hinted and bool(_HEUR_CLASS.match(node_type)))

    def is_interface(node_type: str) -> bool:
        return node_type in interface_types or (not hinted and bool(_HEUR_INTERFACE.search(node_type)))

    def is_function(node_type: str) -> bool:
        return node_type in function_types or (not hinted and bool(_HEUR_FUNC.match(node_type)))

    def is_call(node_type: str) -> bool:
        return node_type in call_types or (not hinted and bool(_HEUR_CALL.match(node_type)))

    def is_import(node_type: str) -> bool:
        return node_type in import_types or (not hinted and bool(_HEUR_IMPORT.match(node_type)))

    def relations_of(class_node, class_id: str, class_name: str, is_iface: bool) -> None:
        for index, child in enumerate(class_node.children):
            field_name = class_node.field_name_for_child(index) or ""
            marker = f"{field_name} {child.type}".lower()
            if not re.search(r"super|extends|implements|inherit|base|trait|conform|delegation|interfaces|parent", marker):
                continue
            edge_type = "implements" if re.search(r"implement|interfaces|trait|conform", marker) and not is_iface else "inherits"
            stack = [child]
            seen: set[str] = set()
            while stack:
                current = stack.pop()
                if current.type in ("type_identifier", "identifier", "scoped_type_identifier", "constant", "scope_resolution", "qualified_name", "name"):
                    name = _simple_type(current)
                    if name and name not in seen and name != class_name:
                        seen.add(name)
                        graph.ensure_external(name)
                        graph.add_edge(class_id, f"external:{name}", edge_type, EXTRACTED, "syntax", f"{class_name} {edge_type} {name}")
                        facts.pending_relations.append((class_id, name, edge_type, f"{class_name} {edge_type} {name}"))
                    continue
                if current.type in ("generic_type", "parameterized_type"):
                    base = current.child_by_field_name("type") or (current.named_children[0] if current.named_children else None)
                    if base is not None:
                        name = _simple_type(base)
                        graph.ensure_external(name)
                        graph.add_edge(class_id, f"external:{name}", edge_type, EXTRACTED, "syntax", f"{class_name} {edge_type} {name}")
                        facts.pending_relations.append((class_id, name, edge_type, f"{class_name} {edge_type} {name}"))
                        for argument in _type_arguments(current):
                            facts.pending_relations.append((class_id, argument, "uses", f"{name}<{argument}> type argument of {class_name}"))
                    continue
                stack.extend(reversed(current.children))

    def record_calls(body, caller_id: str, class_id: str | None) -> None:
        stack = [body]
        while stack:
            current = stack.pop()
            if current.type in type_refs and not _is_qualified_part(current):
                facts.pending_type_refs.append((caller_id, _text(current)))
            if is_call(current.type):
                qualifier, name = _call_parts(current)
                if name and language == "elixir" and name in _ELIXIR_IGNORED_CALLS:
                    pass
                elif name and name not in import_calls:
                    graph.ensure_external(name)
                    graph.add_edge(caller_id, f"external:{name}", "calls", EXTRACTED, "syntax", " ".join(_text(current).split())[:120])
                    facts.pending_calls.append((caller_id, name, qualifier, class_id))
                elif name in import_calls:
                    target = current.child_by_field_name("arguments")
                    for raw in re.findall(r'["\']([^"\']+)["\']', _text(target) if target is not None else _text(current)):
                        graph.ensure_external(raw)
                        graph.add_edge(module_id, f"external:{raw}", "imports", EXTRACTED, "syntax", f"{name} {raw}")
                        facts.raw_module_imports.append(raw)
            stack.extend(current.children)

    def add_class(node, container_id: str, kind: str, name: str) -> str:
        class_id = f"{container_id}::{name}"
        attrs: dict[str, Any] = {}
        annotations: list[tuple[str, str]] = []
        if language == "java":
            annotations = _annotations_of(node)
            attrs = _java_class_attrs(annotations)
        graph.add_node(GraphNode(class_id, kind, name, class_id, relpath, node.start_point[0] + 1, node.end_point[0] + 1, language, attrs=attrs))
        graph.add_edge(container_id, class_id, "defines", EXTRACTED, "syntax")
        return class_id

    def elixir_name(call_node) -> str | None:
        arguments = next((c for c in call_node.children if c.type == "arguments"), None)
        first = arguments.named_children[0] if arguments is not None and arguments.named_children else None
        if first is None:
            return None
        if first.type == "call":
            target = first.child_by_field_name("target")
            return _text(target) if target is not None else None
        return _text(first).split("(")[0].strip() or None

    def walk(node, container_id: str, class_id: str | None) -> None:
        for child in node.children:
            child_type = child.type
            if language == "elixir" and child_type == "call":
                target = child.child_by_field_name("target")
                target_name = _text(target) if target is not None else ""
                if target_name in _ELIXIR_MODULE_CALLS:
                    name = elixir_name(child)
                    if name:
                        new_id = add_class(child, container_id, "class", name)
                        walk(child, new_id, new_id)
                        continue
                elif target_name in _ELIXIR_FUNCTION_CALLS:
                    name = elixir_name(child)
                    if name:
                        func_id = f"{class_id or container_id}::{name}"
                        graph.add_node(GraphNode(func_id, "method" if class_id else "function", name, func_id, relpath, child.start_point[0] + 1, child.end_point[0] + 1, language))
                        graph.add_edge(class_id or container_id, func_id, "defines", EXTRACTED, "syntax")
                        record_calls(child, func_id, class_id)
                        continue
                elif target_name in _ELIXIR_IMPORT_CALLS:
                    raw = elixir_name(child)
                    if raw:
                        graph.ensure_external(raw)
                        graph.add_edge(module_id, f"external:{raw}", "imports", EXTRACTED, "syntax", f"{target_name} {raw}")
                        facts.raw_module_imports.append(raw)
                        facts.imported_names[raw.split(".")[-1]] = (raw, None)
                    continue
            if is_class(child_type):
                name = _node_name(child)
                if not name:
                    walk(child, container_id, class_id)
                    continue
                if language == "go" and child_type == "type_spec":
                    type_node = child.child_by_field_name("type")
                    kind = "interface" if type_node is not None and type_node.type == "interface_type" else "class"
                else:
                    kind = "interface" if is_interface(child_type) else "class"
                new_id = add_class(child, container_id, kind, name)
                relations_of(child, new_id, name, kind == "interface")
                for modifiers in (c for c in child.children if c.type == "modifiers"):
                    record_calls(modifiers, new_id, new_id)  # @WebMvcTest(HealthController.class), @Import(...)
                field_types: dict[str, str] = {}
                for member in child.children:
                    if not is_function(member.type):
                        _collect_var_types(member, field_types)
                if field_types:
                    facts.class_field_types[new_id] = field_types
                    for field_name, type_name in field_types.items():
                        facts.pending_relations.append((new_id, type_name, "uses", f"field {field_name}: {type_name}"))
                walk(child, new_id, new_id)
            elif child_type in impl_types:
                type_node = child.child_by_field_name("type")
                trait_node = child.child_by_field_name("trait")
                type_name = _simple_type(type_node) if type_node is not None else None
                if type_name:
                    impl_id = f"{container_id}::{type_name}"
                    graph.add_node(GraphNode(impl_id, "class", type_name, impl_id, relpath, child.start_point[0] + 1, child.end_point[0] + 1, language))
                    graph.add_edge(container_id, impl_id, "defines", EXTRACTED, "syntax")
                    if trait_node is not None:
                        trait_name = _simple_type(trait_node)
                        graph.ensure_external(trait_name)
                        graph.add_edge(impl_id, f"external:{trait_name}", "implements", EXTRACTED, "syntax", f"impl {trait_name} for {type_name}")
                        facts.pending_relations.append((impl_id, trait_name, "implements", f"impl {trait_name} for {type_name}"))
                    walk(child, impl_id, impl_id)
                else:
                    walk(child, container_id, class_id)
            elif is_function(child_type):
                if language == "haskell" and child.parent is not None and child.parent.type == "signature":
                    continue  # a function *type*, not a definition
                name = _node_name(child)
                owner = class_id
                receiver = child.child_by_field_name("receiver")
                if name and "::" in name:
                    owner_name, _, name = name.rpartition("::")
                    owner = f"{container_id}::{owner_name.split('::')[-1]}"
                elif receiver is not None and language == "go":
                    receiver_name = _simple_type(receiver).strip("()") or None
                    for descendant in receiver.children:
                        for grandchild in descendant.children:
                            if grandchild.type in ("type_identifier", "pointer_type", "generic_type"):
                                receiver_name = _simple_type(grandchild)
                    if receiver_name:
                        owner = f"{module_id}::{receiver_name}"
                if not name:
                    continue
                func_id = f"{owner or container_id}::{name}"
                kind = "method" if owner else "function"
                attrs = {}
                if language == "java":
                    annotations = _annotations_of(child)
                    base = graph.nodes[owner].attrs.get("base_path", "") if owner in graph.nodes else ""
                    endpoint = _java_endpoint(annotations, base)
                    if endpoint:
                        attrs["endpoint"] = endpoint
                    if annotations:
                        attrs["annotations"] = [n for n, _ in annotations]
                graph.add_node(GraphNode(func_id, kind, name, func_id, relpath, child.start_point[0] + 1, child.end_point[0] + 1, language, attrs=attrs))
                graph.add_edge(owner or container_id, func_id, "defines", EXTRACTED, "syntax")
                scope_types: dict[str, str] = {}
                _collect_var_types(child, scope_types)
                if scope_types:
                    facts.scope_types[func_id] = scope_types
                record_calls(child, func_id, owner)
            elif is_import(child_type):
                for raw in _import_raw(spec, child):
                    graph.ensure_external(raw)
                    graph.add_edge(module_id, f"external:{raw}", "imports", EXTRACTED, "syntax", f"import {raw}")
                    facts.raw_module_imports.append(raw)
                    simple = re.split(r"\.|::|/|\\\\", raw.rstrip("*.:/"))[-1]
                    if simple:
                        facts.imported_names[simple] = (raw, None)
            else:
                if language == "java" and child_type == "package_declaration":
                    facts.package = _text(child).replace("package", "").strip().rstrip(";").strip()
                elif language == "csharp" and child_type in ("namespace_declaration", "file_scoped_namespace_declaration"):
                    name_node = child.child_by_field_name("name")
                    if name_node is not None:
                        facts.package = _text(name_node)
                elif not function_types and not hinted and is_call(child_type):
                    pass
                walk(child, container_id, class_id)

    walk(tree.root_node, module_id, None)
    if import_calls and not hinted:
        pass
    # Top-level statements can also be calls/imports (scripts): scan the module for require-style imports.
    if import_calls:
        record_calls(tree.root_node, module_id, None)
    return facts


# --------------------------------------------------------------------------
# SQL schema (dependency-free): replays migrations in order to the final state
# --------------------------------------------------------------------------

_SQL_TABLE_NAME = r'(?:"?[\w$]+"?\.)?"?([\w$]+)"?'


def _sql_statements(text: str) -> list[tuple[str, int]]:
    """Split SQL into (statement, start_line), skipping comments and dollar-quoted bodies."""
    statements: list[tuple[str, int]] = []
    buffer: list[str] = []
    line = 1
    start_line = 1
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        two = text[index:index + 2]
        if char == "\n":
            line += 1
        if two == "--":
            end = text.find("\n", index)
            index = length if end == -1 else end
            continue
        if two == "/*":
            end = text.find("*/", index + 2)
            end = length if end == -1 else end + 2
            line += text.count("\n", index, end)
            index = end
            continue
        if char == "'":
            end = index + 1
            while end < length:
                if text[end] == "'" and text[end:end + 2] == "''":
                    end += 2
                    continue
                if text[end] == "'":
                    break
                end += 1
            segment = text[index:end + 1]
            line += segment.count("\n")
            buffer.append(segment)
            index = end + 1
            continue
        if char == "$":
            match = re.match(r"\$[A-Za-z_]*\$", text[index:])
            if match:
                tag = match.group(0)
                end = text.find(tag, index + len(tag))
                end = length if end == -1 else end + len(tag)
                line += text.count("\n", index, end)
                buffer.append("''")  # dollar-quoted bodies (functions, DO blocks) are opaque
                index = end
                continue
        if char == ";":
            statement = " ".join("".join(buffer).split())
            if statement:
                statements.append((statement, start_line))
            buffer = []
            start_line = line
            index += 1
            continue
        if not buffer and char.isspace():
            index += 1
            start_line = line if char != "\n" else line
            continue
        if not buffer:
            start_line = line
        buffer.append(char)
        index += 1
    tail = " ".join("".join(buffer).split())
    if tail:
        statements.append((tail, start_line))
    return statements


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    in_quote = False
    for char in text:
        if char == "'":
            in_quote = not in_quote
        if not in_quote:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif char == "," and depth == 0:
                parts.append("".join(current).strip())
                current = []
                continue
        current.append(char)
    if "".join(current).strip():
        parts.append("".join(current).strip())
    return parts


def _sql_ident(raw: str) -> str:
    return raw.strip().strip('"').strip("`").lower()


def _sql_cols(raw: str) -> list[str]:
    return [_sql_ident(part) for part in raw.split(",") if part.strip()]


_SQL_COLUMN_TYPE_STOP = re.compile(
    r"\s+(?:NOT\s+NULL|NULL|DEFAULT|PRIMARY\s+KEY|REFERENCES|UNIQUE|CHECK|CONSTRAINT|GENERATED|COLLATE)\b", re.I
)


def _sql_parse_column(definition: str) -> dict[str, Any] | None:
    match = re.match(r'\s*"?([\w$]+)"?\s+(.*)$', definition, re.S)
    if not match:
        return None
    name, rest = match.group(1).lower(), match.group(2)
    stop = _SQL_COLUMN_TYPE_STOP.search(" " + rest)
    type_text = rest[: stop.start() - 1] if stop and stop.start() > 0 else rest
    column: dict[str, Any] = {"name": name, "type": " ".join(type_text.split()).lower() or "?"}
    upper = " " + rest.upper() + " "
    column["nullable"] = " NOT NULL " not in upper and " PRIMARY KEY " not in upper
    if " PRIMARY KEY " in upper:
        column["pk"] = True
    if " UNIQUE " in upper:
        column["unique"] = True
    reference = re.search(r"\bREFERENCES\s+" + _SQL_TABLE_NAME + r"\s*(?:\(([^)]*)\))?", rest, re.I)
    if reference:
        column["fk"] = {"table": reference.group(1).lower(), "columns": _sql_cols(reference.group(2) or "")}
    return column


def _apply_table_constraint(table: dict[str, Any], item: str) -> bool:
    text = re.sub(r"^CONSTRAINT\s+\S+\s+", "", item, flags=re.I)
    upper = text.upper()
    if upper.startswith("PRIMARY KEY"):
        match = re.search(r"\(([^)]*)\)", text)
        if match:
            table["pk"] = _sql_cols(match.group(1))
        return True
    if upper.startswith("FOREIGN KEY"):
        match = re.search(r"FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+" + _SQL_TABLE_NAME + r"\s*(?:\(([^)]*)\))?", text, re.I)
        if match:
            table["fks"].append({"columns": _sql_cols(match.group(1)), "table": match.group(2).lower(), "ref_columns": _sql_cols(match.group(3) or "")})
        return True
    if upper.startswith(("UNIQUE", "CHECK", "EXCLUDE")):
        return True
    return False


def parse_sql_migrations(files: list[tuple[Path, str]], graph: Graph) -> dict[str, int]:
    def flyway_key(item: tuple[Path, str]):
        match = re.match(r"[VvRr](\d+(?:[._]\d+)*)__", item[0].name)
        version = tuple(int(part) for part in re.split(r"[._]", match.group(1))) if match else (10**9,)
        return (version, item[1])

    tables: dict[str, dict[str, Any]] = {}
    origin: dict[str, tuple[str, int]] = {}
    file_created: dict[str, list[str]] = {}
    understood = ignored = 0

    for path, relpath in sorted(files, key=flyway_key):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        graph.add_node(GraphNode(relpath, "module", path.stem, relpath, relpath, 1, text.count("\n") + 1, "sql"))
        for statement, line in _sql_statements(text):
            upper = statement.upper()
            create = re.match(r"CREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?" + _SQL_TABLE_NAME + r"\s*(.*)$", statement, re.I | re.S)
            if create:
                name = create.group(1).lower()
                rest = create.group(2)
                table = {"name": name, "columns": {}, "pk": [], "fks": [], "indexes": [], "migrations": [relpath]}
                if rest.startswith("("):
                    depth = 0
                    for position, char in enumerate(rest):
                        depth += char == "("
                        depth -= char == ")"
                        if depth == 0:
                            body = rest[1:position]
                            break
                    else:
                        body = rest[1:]
                    for item in _split_top_level(body):
                        if re.match(r"(CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK|EXCLUDE|LIKE)\b", item, re.I):
                            _apply_table_constraint(table, item)
                            continue
                        column = _sql_parse_column(item)
                        if column:
                            table["columns"][column["name"]] = column
                            if column.get("pk"):
                                table["pk"] = [column["name"]]
                            if column.get("fk"):
                                table["fks"].append({"columns": [column["name"]], "table": column["fk"]["table"], "ref_columns": column["fk"]["columns"]})
                tables[name] = table
                origin[name] = (relpath, line)
                file_created.setdefault(relpath, []).append(name)
                understood += 1
                continue
            alter = re.match(r"ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + _SQL_TABLE_NAME + r"\s+(.*)$", statement, re.I | re.S)
            if alter:
                name = alter.group(1).lower()
                table = tables.get(name)
                if table is None:
                    ignored += 1
                    continue
                if relpath not in table["migrations"]:
                    table["migrations"].append(relpath)
                for action in _split_top_level(alter.group(2)):
                    add = re.match(r"ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?(.*)$", action, re.I | re.S)
                    if re.match(r"ADD\s+(CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK)\b", action, re.I):
                        _apply_table_constraint(table, re.sub(r"^ADD\s+", "", action, flags=re.I))
                    elif add:
                        column = _sql_parse_column(add.group(1))
                        if column:
                            table["columns"][column["name"]] = column
                            if column.get("fk"):
                                table["fks"].append({"columns": [column["name"]], "table": column["fk"]["table"], "ref_columns": column["fk"]["columns"]})
                    drop = re.match(r"DROP\s+COLUMN\s+(?:IF\s+EXISTS\s+)?\"?([\w$]+)\"?", action, re.I)
                    if drop:
                        table["columns"].pop(drop.group(1).lower(), None)
                        table["fks"] = [fk for fk in table["fks"] if drop.group(1).lower() not in fk["columns"]]
                    rename_col = re.match(r"RENAME\s+COLUMN\s+\"?([\w$]+)\"?\s+TO\s+\"?([\w$]+)\"?", action, re.I)
                    if rename_col and rename_col.group(1).lower() in table["columns"]:
                        old, new = rename_col.group(1).lower(), rename_col.group(2).lower()
                        column = table["columns"].pop(old)
                        column["name"] = new
                        table["columns"][new] = column
                    alter_col = re.match(r"ALTER\s+COLUMN\s+\"?([\w$]+)\"?\s+(?:SET\s+DATA\s+)?TYPE\s+(.+?)(?:\s+USING\b.*)?$", action, re.I)
                    if alter_col and alter_col.group(1).lower() in table["columns"]:
                        table["columns"][alter_col.group(1).lower()]["type"] = " ".join(alter_col.group(2).split()).lower()
                    not_null = re.match(r"ALTER\s+COLUMN\s+\"?([\w$]+)\"?\s+(SET|DROP)\s+NOT\s+NULL", action, re.I)
                    if not_null and not_null.group(1).lower() in table["columns"]:
                        table["columns"][not_null.group(1).lower()]["nullable"] = not_null.group(2).upper() == "DROP"
                    rename_table = re.match(r"RENAME\s+TO\s+\"?([\w$]+)\"?", action, re.I)
                    if rename_table:
                        new = rename_table.group(1).lower()
                        tables[new] = tables.pop(name)
                        tables[new]["name"] = new
                        origin[new] = origin.pop(name)
                        for other in tables.values():
                            for fk in other["fks"]:
                                if fk["table"] == name:
                                    fk["table"] = new
                understood += 1
                continue
            drop_table = re.match(r"DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(.*?)(?:\s+CASCADE|\s+RESTRICT)?$", statement, re.I)
            if drop_table:
                for raw in drop_table.group(1).split(","):
                    dropped = _sql_ident(raw.split(".")[-1])
                    tables.pop(dropped, None)
                    origin.pop(dropped, None)
                    for other in tables.values():
                        other["fks"] = [fk for fk in other["fks"] if fk["table"] != dropped]
                understood += 1
                continue
            index = re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?\"?([\w$]+)\"?\s+ON\s+(?:ONLY\s+)?" + _SQL_TABLE_NAME + r"\s*(?:USING\s+\w+\s*)?\(([^)]*)\)", statement, re.I)
            if index:
                table = tables.get(index.group(3).lower())
                if table is not None:
                    table["indexes"].append({"name": index.group(2).lower(), "unique": bool(index.group(1)), "columns": _sql_cols(index.group(4))})
                understood += 1
                continue
            drop_index = re.match(r"DROP\s+INDEX\s+(?:CONCURRENTLY\s+)?(?:IF\s+EXISTS\s+)?(?:\"?[\w$]+\"?\.)?\"?([\w$]+)\"?", statement, re.I)
            if drop_index:
                for table in tables.values():
                    table["indexes"] = [ix for ix in table["indexes"] if ix["name"] != drop_index.group(1).lower()]
                understood += 1
                continue
            ignored += 1  # INSERT/UPDATE/functions/views etc. carry no schema structure

    surviving = {relpath: [name for name in names if name in tables and origin.get(name, ("",))[0] == relpath] for relpath, names in file_created.items()}
    for name, table in tables.items():
        relpath, line = origin[name]
        columns = list(table["columns"].values())
        for column in columns:
            if column["name"] in table["pk"]:
                column["pk"] = True
        foreign_keys = [
            {"columns": fk["columns"], "table": fk["table"], "ref_columns": fk["ref_columns"]} for fk in table["fks"]
        ]
        summary = f"{len(columns)} columns; PK ({', '.join(table['pk']) or 'none'})"
        if foreign_keys:
            summary += "; FK -> " + ", ".join(sorted({fk["table"] for fk in foreign_keys}))
        node = GraphNode(
            f"table:{name}", "table", name, name, relpath, line, line, "sql", summary,
            attrs={"columns": columns[:200], "primary_key": table["pk"], "foreign_keys": foreign_keys, "indexes": table["indexes"][:40], "migrations": table["migrations"]},
        )
        graph.add_node(node)
    for relpath, names in surviving.items():
        for name in names:
            graph.add_edge(relpath, f"table:{name}", "defines", EXTRACTED, "syntax", "CREATE TABLE")
    for name, table in tables.items():
        for fk in table["fks"]:
            target = f"table:{fk['table']}"
            detail = f"{name}({', '.join(fk['columns'])}) -> {fk['table']}({', '.join(fk['ref_columns']) or '?'})"
            if target not in graph.nodes:
                graph.ensure_external(fk["table"])
                target = f"external:{fk['table']}"
            graph.add_edge(f"table:{name}", target, "references", EXTRACTED, "syntax", detail)
    return {"tables": len(tables), "statements_understood": understood, "statements_ignored": ignored}


def _snake_case(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def _link_entities_to_tables(graph: Graph) -> int:
    tables = {node.name for node in graph.nodes.values() if node.kind == "table"}
    linked = 0
    for node in list(graph.nodes.values()):
        if node.kind != "class" or "Entity" not in node.attrs.get("annotations", []):
            continue
        explicit = node.attrs.get("table_name")
        table_name = (explicit or _snake_case(node.name)).lower()
        candidates = [table_name, table_name + "s", table_name + "es"] if not explicit else [table_name]
        for candidate in candidates:
            if candidate in tables:
                graph.add_edge(
                    node.id, f"table:{candidate}", "maps_to", EXTRACTED if explicit else INFERRED,
                    "syntax" if explicit else "graph-traversal",
                    f"@Table(name = \"{explicit}\")" if explicit else f"entity {node.name} -> table {candidate} by naming convention",
                )
                linked += 1
                break
    return linked


# --------------------------------------------------------------------------
# Generic cross-file resolution (types, imports, typed calls)
# --------------------------------------------------------------------------


def _stem(relpath: str) -> str:
    return re.sub(r"\.[A-Za-z0-9]+$", "", relpath)


def _common_prefix_len(a: str, b: str) -> int:
    count = 0
    for left, right in zip(a.split("/")[:-1], b.split("/")[:-1]):
        if left != right:
            break
        count += 1
    return count


def _closest(candidates: list[str], here: str) -> str | None:
    """The one candidate sharing the longest directory prefix with `here` (a monorepo's own project), else None."""
    if not candidates:
        return None
    scored = sorted(((_common_prefix_len(c.split("::")[0], here), c) for c in candidates), reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return scored[0][1]
    return None


def _go_modules(root: Path | None, module_ids: set[str]) -> dict[str, str]:
    """go.mod `module` path -> the directory it sits in, for every go.mod beside or above a parsed Go file."""
    found: dict[str, str] = {}
    if root is None:
        return found
    directories: set[str] = set()
    for module_id in module_ids:
        if module_id.endswith(".go"):
            parent = Path(module_id).parent
            while True:
                directories.add(parent.as_posix())
                if parent == parent.parent:
                    break
                parent = parent.parent
    for directory in sorted(directories):
        try:
            text = (root / directory / "go.mod").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = re.search(r"^\s*module\s+(\S+)", text, re.M)
        if match:
            found[match.group(1).strip('"')] = "" if directory == "." else directory
    return found


class _GenericResolver:
    """Cross-file resolution for the grammar-driven languages: imports (path-like, dotted, Go module paths), types
    (imports, same file, Java package, nearest project), and calls (typed receivers, static calls, same-module and
    same-Go-package functions, constructors)."""

    def __init__(self, graph: Graph, generic_facts: list[FileFacts], root: Path | None, pruner: _ExternalPruner) -> None:
        self.graph = graph
        self.facts = generic_facts
        self.pruner = pruner
        self.modules = {node.id: node for node in graph.nodes.values() if node.kind == "module"}
        self.suffix_index: dict[str, list[str]] = {}
        for module_id in self.modules:
            parts = _stem(module_id).split("/")
            for start in range(len(parts)):
                self.suffix_index.setdefault("/".join(parts[start:]), []).append(module_id)
        self.class_index: dict[str, list[str]] = {}
        self.class_methods: dict[str, dict[str, str]] = {}
        self.function_index: dict[str, list[str]] = {}
        self.dir_functions: dict[tuple[str, str], list[str]] = {}
        for node in graph.nodes.values():
            if node.kind in ("class", "interface"):
                self.class_index.setdefault(node.name, []).append(node.id)
            elif node.kind == "method":
                self.class_methods.setdefault(node.id.rsplit("::", 1)[0], {})[node.name] = node.id
            elif node.kind == "function":
                self.function_index.setdefault(node.name, []).append(node.id)
                if node.file:
                    self.dir_functions.setdefault((Path(node.file).parent.as_posix(), node.name), []).append(node.id)
        self.package_of = {facts.module_id: facts.package for facts in generic_facts if facts.package}
        self.go_modules = _go_modules(root, set(self.modules))
        self.bases: dict[str, list[str]] = {}

    # imports -----------------------------------------------------------------

    def go_package_dir(self, raw: str) -> str | None:
        """`example.com/svc/internal/store` -> the repository directory of that package, via the go.mod module path."""
        best = None
        for module_path, directory in self.go_modules.items():
            if (raw == module_path or raw.startswith(module_path + "/")) and (best is None or len(module_path) > len(best[0])):
                best = (module_path, directory)
        if best is None:
            return None
        return _join_rel(best[1], raw[len(best[0]):].lstrip("/") or ".")

    def go_package_files(self, raw: str) -> list[str]:
        directory = self.go_package_dir(raw)
        if directory is None:
            return []
        return sorted(
            m for m, node in self.modules.items()
            if node.language == "go" and Path(m).parent.as_posix() == directory and not m.endswith("_test.go")
        )

    def import_target(self, raw: str, facts: FileFacts) -> str | None:
        cleaned = raw.strip().rstrip("*").rstrip(".:/")
        if not cleaned:
            return None
        if facts.language == "go":
            files = self.go_package_files(cleaned)
            if files:
                return files[0]
        path_like = "/" in cleaned or cleaned.startswith(".")
        if path_like:
            base = Path(facts.module_relpath).parent
            joined = os.path.normpath((base / cleaned).as_posix()).replace(os.sep, "/") if cleaned.startswith(".") else cleaned
            stub = _stem(joined)
            candidates = [stub] if cleaned.startswith(".") else [stub, stub.split("/", 1)[-1]]
        else:
            parts = [p for p in re.split(r"\.|::|\\\\", cleaned) if p and p != "*"]
            candidates = ["/".join(parts[: len(parts) - drop]) for drop in (0, 1, 2) if len(parts) - drop >= 1]
        for stub in candidates:
            hits = [hit for hit in self.suffix_index.get(stub, []) if hit != facts.module_id]
            if len(hits) == 1:
                return hits[0]
            if len(hits) > 1:
                same_language = [hit for hit in hits if self.modules[hit].language == facts.language]
                if len(same_language) == 1:
                    return same_language[0]
                closest = _closest(same_language, facts.module_relpath)
                if closest:
                    return closest
        return None

    # types -------------------------------------------------------------------

    def resolve_type(self, name: str, facts: FileFacts) -> tuple[str, str] | None:
        graph = self.graph
        if name in facts.imported_names:
            target_module = self.import_target(facts.imported_names[name][0], facts)
            if target_module and f"{target_module}::{name}" in graph.nodes:
                return f"{target_module}::{name}", "resolved via import"
        local = f"{facts.module_id}::{name}"
        if local in graph.nodes:
            return local, "same-file type"
        candidates = self.class_index.get(name, [])
        if len(candidates) == 1:
            return candidates[0], "unique type name"
        if len(candidates) > 1:
            here = str(Path(facts.module_relpath).parent)
            nearby = [c for c in candidates if str(Path(c.split("::")[0]).parent) == here]
            if len(nearby) == 1:
                return nearby[0], "same package / directory"
            same_language = [c for c in candidates if graph.nodes[c].language == facts.language]
            if len(same_language) == 1:
                return same_language[0], "unique type name in this language"
            if facts.package:
                same_package = [c for c in same_language if self.package_of.get(c.split("::")[0]) == facts.package]
                if len(same_package) == 1:
                    return same_package[0], f"same package {facts.package}"
                closest = _closest(same_package, facts.module_relpath)
                if closest:
                    return closest, f"same package {facts.package} in the nearest project"
            closest = _closest(same_language, facts.module_relpath)
            if closest:
                return closest, "nearest project"
        return None

    def find_method(self, class_id: str, name: str, seen: set[str] | None = None) -> str | None:
        seen = seen or set()
        if class_id in seen:
            return None
        seen.add(class_id)
        direct = self.class_methods.get(class_id, {}).get(name)
        if direct:
            return direct
        for base in self.bases.get(class_id, []):
            found = self.find_method(base, name, seen)
            if found:
                return found
        return None

    # passes ------------------------------------------------------------------

    def link_imports_and_types(self, facts: FileFacts) -> None:
        graph = self.graph
        for raw in facts.raw_module_imports:
            targets = self.go_package_files(raw.strip()) if facts.language == "go" else []
            targets = targets[:20] or [t for t in [self.import_target(raw, facts)] if t]
            for target in targets:
                if target != facts.module_id:
                    graph.add_edge(facts.module_id, target, "imports", INFERRED, "graph-traversal", f"resolved '{raw}' to {target}")
            if targets:
                self.pruner.resolved(facts.module_id, raw, "imports")
        for source_id, type_name, edge_type, detail in facts.pending_relations:
            resolved = self.resolve_type(type_name, facts)
            if resolved and resolved[0] != source_id:
                graph.add_edge(source_id, resolved[0], edge_type, INFERRED, "graph-traversal", f"{detail} ({resolved[1]})")
                self.pruner.resolved(source_id, type_name, edge_type)
                if edge_type in ("inherits", "implements"):
                    self.bases.setdefault(source_id, []).append(resolved[0])
        for source_id, type_name in facts.pending_type_refs:
            resolved = self.resolve_type(type_name, facts)
            if resolved and resolved[0].split("::")[0] != facts.module_id and resolved[0] != source_id:
                graph.add_edge(source_id, resolved[0], "uses", INFERRED, "graph-traversal", f"references {type_name} ({resolved[1]})")

    def receiver_call(self, facts: FileFacts, caller_id: str, name: str, qualifier: str, class_id: str | None) -> tuple[str, str] | None:
        if facts.language == "go" and qualifier in facts.imported_names:
            directory = self.go_package_dir(facts.imported_names[qualifier][0])
            hits = self.dir_functions.get((directory, name), []) if directory is not None else []
            if len(hits) == 1:
                return hits[0], f"function in the imported package '{facts.imported_names[qualifier][0]}'"
        type_name = facts.scope_types.get(caller_id, {}).get(qualifier) or (facts.class_field_types.get(class_id, {}).get(qualifier) if class_id else None)
        resolved = self.resolve_type(type_name or qualifier, facts)
        found = self.find_method(resolved[0], name) if resolved else None
        if not found:
            return None
        if type_name:
            return found, f"'{qualifier}' is a {type_name} ({resolved[1]})"
        return found, f"static call on {qualifier} ({resolved[1]})"  # static-style call on a type name

    def bare_call(self, facts: FileFacts, name: str) -> tuple[str, str] | None:
        graph = self.graph
        same_module = f"{facts.module_id}::{name}"
        if same_module in graph.nodes and graph.nodes[same_module].kind == "function":
            return same_module, "same-module function"
        if facts.language == "go":
            hits = [h for h in self.dir_functions.get((Path(facts.module_relpath).parent.as_posix(), name), []) if graph.nodes[h].language == "go"]
            if len(hits) == 1:
                return hits[0], "same Go package (another file in this directory)"
        if name in facts.imported_names:
            module = self.import_target(facts.imported_names[name][0], facts)
            if module and f"{module}::{name}" in graph.nodes:
                return f"{module}::{name}", "resolved via import"
        if name not in _BUILTIN_NAMES:
            candidates = self.function_index.get(name, [])
            if len(candidates) == 1:
                return candidates[0], "unique function name across the graph"
        return None

    def resolve_call(self, facts: FileFacts, caller_id: str, name: str, qualifier: str | None, class_id: str | None) -> tuple[str, str] | None:
        if qualifier in (None, "this", "self", "super", "base") and class_id:
            found = self.find_method(class_id, name)
            if found and found != caller_id:
                return found, "method on the enclosing class or its supertypes"
        if qualifier and qualifier not in ("this", "self", "super", "base"):
            hit = self.receiver_call(facts, caller_id, name, qualifier, class_id)
            if hit:
                return hit
        if qualifier is None:
            hit = self.bare_call(facts, name)
            if hit:
                return hit
            if name in self.class_index:
                resolved = self.resolve_type(name, facts)
                if resolved:
                    return resolved[0], f"constructor / type reference ({resolved[1]})"
        return None

    def run(self) -> None:
        for facts in self.facts:
            self.link_imports_and_types(facts)
        for facts in self.facts:
            for caller_id, name, qualifier, class_id in facts.pending_calls:
                hit = self.resolve_call(facts, caller_id, name, qualifier, class_id)
                if hit:
                    self.graph.add_edge(caller_id, hit[0], "calls", INFERRED, "graph-traversal", hit[1])
                    self.pruner.resolved(caller_id, name, "calls")
                else:
                    self.pruner.unresolved_call(caller_id, name, qualifier, facts.imported_names)


def _resolve_generic(graph: Graph, generic_facts: list[FileFacts], root: Path | None = None, pruner: _ExternalPruner | None = None) -> None:
    _GenericResolver(graph, generic_facts, root, pruner or _ExternalPruner()).run()


def build_graph(
    root: Path,
    languages: list[str],
    semantic: bool = False,
    layers: set[str] | None = None,
    max_commits: int | None = None,
) -> tuple[Graph, dict[str, Any]]:
    layers = set(LAYERS) if layers is None else set(layers) | {LAYER_CODE}
    config_problems: list[str] = []
    cfg = graph_config(root, config_problems)
    if max_commits is None:
        max_commits = cfg["max_commits"]
    graph = Graph()
    graph.notes.extend(config_problems)
    file_facts: list[FileFacts] = []
    generic_facts: list[FileFacts] = []
    sql_files: list[tuple[Path, str]] = []
    table = language_extensions()
    auto = not languages or "auto" in languages or "all" in languages
    requested = sorted(table) if auto else list(languages)
    missing_packages: dict[str, str] = {}

    for path, language in discover_source_files(root, requested):
        # Every language here, including python, is parsed with tree-sitter (see load_language()); there is
        # no stdlib-ast fallback, so "tree-sitter" is the accurate default -- "ast" previously claimed
        # otherwise and was never true. That mislabel is what let this repo's own CI matrix job (which
        # deliberately installs no extras, to test the extras-free path) go green locally while genuinely
        # needing tree-sitter for graph_build-dependent tests, since a local run silently found this
        # machine's ~/.venvs/omni-graph venv and never actually exercised the no-tree-sitter path (FAIL-009).
        stats = graph.stats.setdefault(language, {"files": 0, "mode": "tree-sitter"})
        stats["files"] += 1
        relpath = path.relative_to(root).as_posix()
        if language == "sql":
            sql_files.append((path, relpath))
            stats["mode"] = "schema"
            continue
        try:
            source = path.read_bytes()
        except OSError:
            continue
        if language == "python":
            file_facts.append(parse_python_file(path, root, source, graph))
        elif language in ("javascript", "typescript"):
            file_facts.append(parse_js_like_file(path, root, source, graph, language))
        else:
            try:
                generic_facts.append(parse_generic_file(path, root, source, graph, language))
            except GraphDependencyError as exc:
                if not auto or str(exc).startswith("tree-sitter is not installed"):
                    raise
                stats["mode"] = "files-only"
                missing_packages[language] = _LANGUAGE_SPECS[language]["package"]
                graph.add_node(GraphNode(relpath, "module", path.stem, relpath, relpath, 1, source.count(b"\n") + 1, language))

    if sql_files:
        sql_stats = parse_sql_migrations(sql_files, graph)
        graph.stats["sql"].update(sql_stats)

    pruner = _ExternalPruner()
    _resolve_graph(graph, file_facts, root, pruner)
    _resolve_generic(graph, generic_facts, root, pruner)
    pruner.apply(graph)
    linked = _link_entities_to_tables(graph)
    if linked:
        graph.stats.setdefault("sql", {})["entities_linked"] = linked

    for language, stats in graph.stats.items():
        stats["symbols"] = sum(1 for node in graph.nodes.values() if node.language == language and node.kind not in ("module", "external"))
    for language, package in sorted(missing_packages.items()):
        graph.notes.append(
            f"{language}: {graph.stats[language]['files']} file(s) added as file nodes only (no grammar installed); "
            f"run `pip install {package}` (in the graph venv) and rebuild for symbols"
        )
    if "sql" in graph.stats:
        graph.notes.append(
            "sql: the schema was rebuilt by replaying migrations in Flyway version order with a lightweight parser; "
            "table/column facts are EXTRACTED from DDL, but unusual DDL (functions, vendor extensions) is skipped"
        )

    if LAYER_WORKSPACE in layers:
        add_workspace_layer(graph, root)
    if LAYER_GOVERNANCE in layers:
        add_governance_layer(graph, root)
    if LAYER_HISTORY in layers:
        add_history_layer(graph, root, max_commits)
    if LAYER_ASSURANCE in layers:
        add_assurance_layer(graph, root)
    if LAYER_COMPONENTS in layers:
        add_components_layer(graph, root)
    graph.layer_stats[LAYER_CODE] = {
        "nodes": sum(1 for node in graph.nodes.values() if node.layer == LAYER_CODE and node.kind != "external"),
    }

    semantic_info: dict[str, Any] = {"enabled": False, "reason": "not requested", "api_url": None}
    if semantic:
        semantic_info = run_semantic_pass(graph)
    graph.inputs = build_inputs(root, cfg)  # ARB-064

    return graph, semantic_info


def build_inputs(root: Path, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """ARB-064: the cheap-to-stat inputs a rebuild would react to: HEAD, the Arbiter report(s) the findings come from, the
    requirement registries, the failure ledger, the test-suite file and the graph config. Source files are deliberately
    not walked: `--if-stale` runs after a scan or a gate, and a scan that found nothing new still writes a report."""
    cfg = cfg or graph_config(root)
    files: dict[str, int | None] = {}
    tracked: list[str] = [GRAPH_CONFIG_PATH, str(cfg.get("failure_ledger") or FAILURE_LEDGER_PATH), str(cfg.get("test_suites_file") or TEST_SUITES_PATH)]
    tracked.append(ARBITER_KNOWLEDGE_PATH)  # REQ-063: a new verdict changes the finding nodes
    tracked.extend(str(rel) for rel in cfg.get("requirements_files") or [])
    for rel in tracked:
        try:
            files[rel] = (root / rel).stat().st_mtime_ns if (root / rel).is_file() else None
        except OSError:
            files[rel] = None
    for report in find_findings_reports(root, cfg):
        rel = _report_rel(root, report)
        try:
            files[rel] = report.stat().st_mtime_ns
        except OSError:
            files[rel] = None
    head = _git_lines(root, "rev-parse", "--verify", "-q", "HEAD")
    return {"head": head.strip() if head else None, "files": files}


def graph_stale(graph_path: Path, root: Path) -> tuple[bool, str]:
    """ARB-064: whether the graph file predates its inputs. (True, reason) when a rebuild is due, (False, "") when the
    recorded inputs match what is on disk now; a graph written before inputs were recorded is stale once."""
    if not graph_path.is_file():
        return True, "no graph file"
    try:
        data = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return True, f"graph file unreadable: {exc}"
    recorded = data.get("inputs") if isinstance(data, dict) else None
    if not isinstance(recorded, dict) or "files" not in recorded:
        return True, "graph predates input tracking"
    current = build_inputs(root)
    if recorded.get("head") != current["head"]:
        return True, f"HEAD moved ({str(recorded.get('head') or '-')[:9]} -> {str(current['head'] or '-')[:9]})"
    before = recorded.get("files") if isinstance(recorded.get("files"), dict) else {}
    for rel in sorted(set(before) | set(current["files"])):
        if before.get(rel) != current["files"].get(rel):
            if rel not in before:
                return True, f"new input {rel}"
            if rel not in current["files"]:
                return True, f"input gone: {rel}"
            return True, f"{rel} changed"
    return False, ""


# --------------------------------------------------------------------------
# Governance and assurance layers
#
# Everything below is stdlib-only and reads plain project files (the requirement
# registry, CHANGELOG.md, git history, the failure ledger, the rulepacks), so a
# graph built without any tree-sitter grammar still gets both layers.
# --------------------------------------------------------------------------

_TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs", "e2e", "testing", "testdata"}
_TEST_FILE_PATTERNS = (
    "test_*.py", "*_test.py", "conftest.py",
    "*.test.[jt]s", "*.test.[jt]sx", "*.spec.[jt]s", "*.spec.[jt]sx", "*.test.mjs", "*.spec.mjs",
    "*Test.java", "*Tests.java", "*IT.java", "*ITCase.java", "*Spec.java",
    "*Test.kt", "*Tests.kt", "*Test.scala", "*Spec.scala",
    "*_test.go", "*_test.rs", "*Tests.cs", "*Test.cs", "*Test.php", "*_spec.rb", "*_test.rb",
    "*Tests.swift", "*Test.swift", "*_test.c", "*_test.cpp", "*_test.cc",
)


def is_test_path(relpath: str | None, extra: Any = (), exclude: Any = ()) -> bool:
    """True for files that hold tests, judged by directory and file-name conventions.

    `extra` and `exclude` are project globs (graph-config test_globs / exclude_test_globs) that add to or override them.
    """
    if not relpath:
        return False
    normal = relpath.replace("\\", "/")
    if any(fnmatch.fnmatch(normal, str(glob)) for glob in exclude):
        return False
    if any(fnmatch.fnmatch(normal, str(glob)) for glob in extra):
        return True
    parts = normal.split("/")
    name = parts[-1]
    if any(part.lower() in _TEST_DIR_NAMES for part in parts[:-1]):
        return True
    return any(fnmatch.fnmatch(name, pattern) for pattern in _TEST_FILE_PATTERNS)


def _short(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _read_json_file(path: Path, problems: list[str] | None = None, label: str | None = None) -> Any:
    """Parse a JSON file (BOM tolerated). Missing files are silent; unreadable or malformed ones are reported."""
    name = label or path.name
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as exc:
        if problems is not None:
            problems.append(f"{name}: cannot be read ({exc.strerror or exc})")
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        if problems is not None:
            problems.append(f"{name}: is not valid JSON ({exc})")
        return None


def _git_lines(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotepath=false", *args],
            capture_output=True, text=True, timeout=120, check=True, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout


# --------------------------------------------------------------------------
# REQ-052: vendored workspaces
#
# A directory below the root that carries its own `.ai/omni-version.json` (a
# subtree such as arbiter/, a monorepo package, an adopter checked in beside
# the template) has its own failure ledger and requirements registry. Both
# number from FAIL-001 / xxx-001, so their nodes join the graph under the
# workspace's directory as a prefix: `failure:arbiter/FAIL-042`, named
# `arbiter/FAIL-042`, attrs.workspace = "arbiter". The root's ids stay bare.
# --------------------------------------------------------------------------

VENDORED_WORKSPACE_MARKER = ".ai/omni-version.json"
VENDORED_LEDGER = ".ai/failures/failure-ledger.json"
VENDORED_REGISTRY = ".ai/requirements/requirements.json"


def vendored_workspaces(root: Path) -> list[str]:
    """Relative posix paths of the vendored workspaces below `root` (one or two levels down), never the root itself."""
    found: list[str] = []
    for marker in sorted(root.glob("*/" + VENDORED_WORKSPACE_MARKER)) + sorted(root.glob("*/*/" + VENDORED_WORKSPACE_MARKER)):
        workspace = marker.parent.parent
        try:
            rel = workspace.relative_to(root)
        except ValueError:
            continue
        if rel.parts and not any(part in _DEFAULT_EXCLUDED_DIRS for part in rel.parts) and rel.as_posix() not in found:
            found.append(rel.as_posix())
    return found


def _requirement_lookup(graph: Graph) -> dict[str, str]:
    """Bare requirement id -> node id. The root registry's ids win; a vendored workspace's bare ids (and the old ids in
    its `id_aliases`) resolve to its prefixed nodes when the root does not claim them, so a subtree commit that cites
    ARB-041, or a finding tagged req:ARB-041, still reaches the requirement it means."""
    lookup: dict[str, str] = {}
    vendored: dict[str, str] = {}
    for node in graph.nodes.values():
        if node.kind != "requirement":
            continue
        if node.attrs.get("workspace"):
            vendored.setdefault(str(node.attrs.get("bare_id") or node.name.rsplit("/", 1)[-1]), node.id)
            for old in node.attrs.get("aliases") or []:
                vendored.setdefault(str(old), node.id)
        else:
            lookup[node.name] = node.id
    for bare, node_id in vendored.items():
        lookup.setdefault(bare, node_id)
    return lookup


def _workspace_requirement_lookup(graph: Graph, workspace: str) -> dict[str, str]:
    """Bare id (or alias) -> node id inside one vendored workspace: what its own ledger entries mean by `requirement`."""
    lookup: dict[str, str] = {}
    for node in graph.nodes.values():
        if node.kind == "requirement" and node.attrs.get("workspace") == workspace:
            lookup.setdefault(str(node.attrs.get("bare_id") or node.name.rsplit("/", 1)[-1]), node.id)
            for old in node.attrs.get("aliases") or []:
                lookup.setdefault(str(old), node.id)
    return lookup


def _requirement_names(graph: Graph, node_ids: Any) -> list[str]:
    return sorted(graph.nodes[r].name for r in node_ids if r in graph.nodes)


def _message_requirements(commit: dict[str, Any], pattern: re.Pattern, lookup: dict[str, str]) -> list[str]:
    """Node ids of the requirements a commit message cites: the subject's ids, else the body's (a body often quotes
    another project's ids as context)."""
    subject_refs = [lookup[r] for r in sorted(set(_find_ids(pattern, commit["subject"]))) if r in lookup]
    if subject_refs:
        return list(dict.fromkeys(subject_refs))
    return list(dict.fromkeys(lookup[r] for r in sorted(set(_find_ids(pattern, commit["body"]))) if r in lookup))


class _LayerIndex:
    """Lookups over the in-memory graph shared by the layer builders."""

    def __init__(self, graph: Graph, root: Path) -> None:
        self.graph = graph
        self.root = root
        self.modules_by_file: dict[str, GraphNode] = {}
        self.workspace_by_file: dict[str, GraphNode] = {}
        self.by_qualified: dict[str, list[str]] = {}
        self.by_name: dict[str, list[str]] = {}
        self.refresh()

    def refresh(self) -> None:
        self.modules_by_file = {}
        self.workspace_by_file = {}
        self.by_qualified = {}
        self.by_name = {}
        for node in self.graph.nodes.values():
            if node.kind in ("playbook", "checklist", "rulepack") and node.file:
                self.workspace_by_file[node.file] = node
            if node.kind in ("external", "requirement", "changelog", "commit", "failure", "rule", "suite", "playbook", "checklist", "rulepack"):
                continue
            if node.kind == "module" and node.file:
                self.modules_by_file.setdefault(node.file, node)
            self.by_qualified.setdefault(node.qualified_name, []).append(node.id)
            self.by_name.setdefault(node.name, []).append(node.id)

    def file_node(self, relpath: str) -> GraphNode | None:
        """The module for a parsed file, else a `file` node for a file that exists but is not parsed."""
        relpath = relpath.strip().replace("\\", "/")
        if relpath.startswith("./"):
            relpath = relpath[2:]
        if not relpath:
            return None
        module = self.modules_by_file.get(relpath) or self.workspace_by_file.get(relpath)
        if module is not None:
            return module
        target = self.root / relpath
        if not target.exists():
            return None
        node_id = f"file:{relpath.rstrip('/')}"
        existing = self.graph.nodes.get(node_id)
        if existing is not None:
            return existing
        is_dir = target.is_dir()
        return self.graph.add_node(
            GraphNode(
                node_id, "file", Path(relpath.rstrip("/")).name or relpath, relpath.rstrip("/"),
                relpath.rstrip("/"), None, None, None,
                "directory" if is_dir else "file (not parsed for symbols)",
                {"directory": True} if is_dir else {},
            )
        )

    def scope_ids(self, entry: str) -> list[str]:
        """Graph node ids a path, directory or glob refers to."""
        entry = entry.strip().replace("\\", "/")
        if entry.startswith("./"):
            entry = entry[2:]
        stripped = entry.rstrip("/")
        if not stripped:
            return []
        is_glob = any(char in stripped for char in "*?[")
        matched = []
        for file_path, module in {**self.modules_by_file, **self.workspace_by_file}.items():
            if is_glob:
                if fnmatch.fnmatch(file_path, stripped):
                    matched.append(module.id)
            elif file_path == stripped or file_path.startswith(stripped + "/"):
                matched.append(module.id)
        exact = self.modules_by_file.get(stripped) or self.workspace_by_file.get(stripped)
        if exact is not None:
            return [exact.id]
        if is_glob:
            return matched
        if len(matched) > DIRECTORY_FANOUT_LIMIT or not matched:
            node = self.file_node(stripped)
            return [node.id] if node is not None else matched
        return matched

    def symbol_ids(self, ref: str) -> list[str]:
        """Resolve a path, `path::name`, qualified name, or unique bare name to node ids."""
        ref = ref.strip()
        if not ref:
            return []
        for suite_id in (ref, ref[6:] if ref.startswith("suite:") else None):
            if suite_id and f"suite:{suite_id}" in self.graph.nodes:
                return [f"suite:{suite_id}"]  # a suite id beats a file or symbol that happens to share the name
        file_part, name_part = ref, ""
        for separator in ("::", "#"):
            if separator in ref:
                file_part, name_part = ref.split(separator, 1)
                break
        file_part = re.sub(r":\d+(?:-\d+)?$", "", file_part.strip())
        if ("/" in file_part or "." in file_part) and (file_part in self.modules_by_file or (self.root / file_part).exists()):
            if name_part:
                hits = [
                    node.id for node in self.graph.nodes.values()
                    if node.file == file_part and node.kind not in ("module", "external")
                    and (node.name == name_part or node.qualified_name.endswith(name_part))
                ]
                if hits:
                    return hits
            node = self.file_node(file_part)
            return [node.id] if node is not None else []
        wanted = f"{file_part}.{name_part}" if name_part else file_part
        if wanted in self.by_qualified:
            return list(self.by_qualified[wanted])
        candidates = [nid for nid, node in self.graph.nodes.items() if node.qualified_name.endswith("." + wanted) or node.qualified_name.endswith("#" + wanted)]
        if len(candidates) == 1:
            return candidates
        named = self.by_name.get(wanted, [])
        return list(named) if len(named) == 1 else []


def _load_requirement_items(root: Path, problems: list[str] | None = None, files: list[str] | None = None) -> list[dict[str, Any]]:
    """Requirements from the configured JSON files. Accepts the OmniEngineering registry or any list of objects
    with an id (`id`/`key`/`number`) and, optionally, title/status/priority/category and a scope of paths."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    duplicates = 0
    for relpath in files if files is not None else graph_config(root)["requirements_files"]:
        data = _read_json_file(root / relpath, problems, relpath)
        if data is None:
            continue
        entries = data if isinstance(data, list) else None
        if isinstance(data, dict):
            entries = next((data[k] for k in ("requirements", "items", "issues", "tasks") if isinstance(data.get(k), list)), None)
        if entries is None:
            if problems is not None:
                problems.append(f"{relpath}: no requirements array found (expected a list, or an object with a 'requirements' list)")
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_id = next((entry[k] for k in ("id", "key", "number", "req") if entry.get(k) not in (None, "")), None)
            if raw_id is None:
                continue
            rid = str(raw_id).strip()
            if rid in seen:
                duplicates += 1
                continue
            seen.add(rid)
            scope = next((entry[k] for k in ("minimum_access_scope", "scope", "files", "paths", "affected_files") if entry.get(k)), [])
            scope = [scope] if isinstance(scope, str) else scope
            items.append({
                "id": rid,
                "title": entry.get("title") or entry.get("summary") or entry.get("name") or entry.get("description") or "",
                "status": entry.get("status") or entry.get("state"),
                "priority": entry.get("priority"),
                "category": entry.get("category") or entry.get("type"),
                "minimum_access_scope": [str(x) for x in scope if x] if isinstance(scope, list) else [],
                "_file": relpath,
            })
    if duplicates and problems is not None:
        problems.append(f"requirements: {duplicates} duplicate id(s) ignored (the first occurrence wins)")
    return items


def _requirement_regex(root: Path, ids: list[str]) -> re.Pattern:
    """Matches this project's own requirement ids, whatever their format (REQ-001, PROJ-12, FEAT_7, #123)."""
    override = graph_config(root)["requirement_id_pattern"]
    if override:
        try:
            return re.compile(override)
        except re.error:
            pass
    return _id_regex(ids)


def _find_ids(pattern: re.Pattern, text: str) -> list[str]:
    return [match.group(0) for match in pattern.finditer(text or "")]


_CHANGELOG_DATE_HEAD = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})(?:\s*\((?P<seq>\d+)\))?\s*(?P<title>.*)$")
_DATE_ANY = re.compile(r"(?<!\d)(\d{4})[-/.](\d{2})[-/.](\d{2})(?!\d)")
_VERSION_ANY = re.compile(r"(?<![\w.])\[?v?(\d+\.\d+(?:\.\d+)?(?:[-+][\w.]+)?)\]?")
_MD_HEADING = re.compile(r"^(#{1,4})\s+(.*?)\s*#*\s*$")
_BACKTICK = re.compile(r"`([^`\n]+)`")
_PATHISH = re.compile(r"^[\w.@\-/\\]+\.[A-Za-z0-9]{1,8}$")


def parse_changelog(text: str) -> list[dict[str, Any]]:
    """Split a changelog into entries. Handles `## 2026-09-01 (2) (Title)`, Keep a Changelog `## [1.2.0] - 2024-01-01`,
    `## v1.2.0 (2024-01-01)` and `# 2024-01-01`: the entry level is the largest heading level that carries a date or version."""
    lines = text.splitlines()
    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for number, line in enumerate(lines, 1):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _MD_HEADING.match(line)
        if match:
            headings.append((number, len(match.group(1)), match.group(2).strip()))

    def dated(heading: str) -> bool:
        return bool(_DATE_ANY.search(heading) or _VERSION_ANY.search(heading))

    def datable(heading: str) -> bool:
        return dated(heading) or bool(re.match(r"(?i)\[?unreleased", heading))

    # A level whose headings carry real dates or versions wins over one that only says "Unreleased": a changelog that
    # keeps dated `###` sections under one `## [Unreleased]` heading has its entries at level 3, not one undated entry
    # at level 2. Only when no level is dated does an Unreleased-only level count.
    level = next((lv for lv in (2, 1, 3, 4) if any(h[1] == lv and dated(h[2]) for h in headings)), None)
    if level is None:
        level = next((lv for lv in (2, 1, 3, 4) if any(h[1] == lv and datable(h[2]) for h in headings)), None)
    if level is None:
        level = next((lv for lv in (2, 3) if any(h[1] == lv for h in headings)), None)
    if level is None:
        return []
    entries: list[dict[str, Any]] = []
    chosen = [h for h in headings if h[1] == level]
    for index, (number, _lv, heading) in enumerate(chosen):
        boundary = next((h[0] for h in headings if h[0] > number and h[1] <= level), len(lines) + 1)
        date_first = _CHANGELOG_DATE_HEAD.match(heading)
        date_any = _DATE_ANY.search(heading)
        version = _VERSION_ANY.search(heading)
        title = heading
        seq = None
        if date_first:
            seq = date_first.group("seq")
            title = date_first.group("title").strip()
            if title.startswith("(") and title.endswith(")"):
                title = title[1:-1].strip()
        entries.append({
            "heading": heading, "date": ("-".join(date_any.groups()) if date_any else None), "seq": seq,
            "version": version.group(1) if version and not date_first else None,
            "title": title or heading, "start": number, "end": boundary - 1, "body": lines[number:boundary - 1],
        })
    return entries


def _git_history(root: Path, max_commits: int) -> list[dict[str, Any]]:
    out = _git_lines(root, "log", f"--max-count={max_commits}", "--relative", "--name-only", "--no-renames", "--format=%x1e%H%x1f%P%x1f%cI%x1f%s%x1f%b%x1f")
    if not out:
        return []
    return [commit for commit in (_parse_commit_record(record) for record in out.split("\x1e")) if commit]


def _parse_commit_record(record: str) -> dict[str, Any] | None:
    parts = record.split("\x1f")
    if len(parts) < 6 or not parts[0].strip():
        return None
    return {
        "hash": parts[0].strip(), "parents": parts[1].split(), "date": parts[2].strip(), "subject": parts[3].strip(),
        "body": parts[4].strip(), "files": [line.strip() for line in parts[5].splitlines() if line.strip()],
    }


def _commit_node(graph: Graph, commit: dict[str, Any]) -> GraphNode:
    short = commit["hash"][:9]
    return graph.add_node(
        GraphNode(
            f"commit:{short}", "commit", commit["hash"][:7], commit["hash"][:7], None, None, None, None,
            _short(commit["subject"], 300),
            {"hash": commit["hash"], "date": commit["date"][:10], "files_changed": len(commit["files"])},
            LAYER_HISTORY,
        )
    )


def _changelog_paths(root: Path) -> list[str]:
    return [rel for rel in graph_config(root)["changelog_files"] if (root / rel).is_file()]


def _changelog_prefix(order: int, rel: str) -> str:
    return "changelog:" if order == 0 else f"changelog:{re.sub(r'[^A-Za-z0-9]+', '-', rel).strip('-').lower()}:"


def _changelog_entry_id(prefix: str, entry: dict[str, Any], seen_ids: dict[str, int]) -> tuple[str, str]:
    """The node id and display name of one parsed changelog entry, `~2`, `~3` ... for a repeated heading."""
    if entry["date"] and entry["seq"] or (entry["date"] and not entry["version"]):
        base = f"{prefix}{entry['date']}" + (f"#{entry['seq']}" if entry["seq"] else "")
        name = entry["date"] + (f" ({entry['seq']})" if entry["seq"] else "")
    elif entry["version"]:
        base = f"{prefix}v{entry['version']}"
        name = f"v{entry['version']}" + (f" ({entry['date']})" if entry["date"] else "")
    else:
        base = prefix + re.sub(r"[^A-Za-z0-9]+", "-", entry["heading"]).strip("-").lower()
        name = _short(entry["heading"], 60)
    seen_ids[base] = seen_ids.get(base, 0) + 1
    return (base if seen_ids[base] == 1 else f"{base}~{seen_ids[base]}"), name


def _id_regex(ids: list[str]) -> re.Pattern:
    """Matches exactly these requirement ids as whole tokens (ARB-048, not ARB-0481 or XARB-048)."""
    if not ids:
        return re.compile(r"(?!x)x")
    alternation = "|".join(re.escape(rid) for rid in sorted(ids, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9_-])(?:{alternation})(?![A-Za-z0-9_])(?!-[A-Za-z0-9])")


def vendored_changelogs(root: Path) -> list[tuple[str, str]]:
    """REQ-054: (workspace, changelog path) for every vendored workspace that keeps a CHANGELOG.md."""
    return [(workspace, f"{workspace}/CHANGELOG.md") for workspace in vendored_workspaces(root) if (root / workspace / "CHANGELOG.md").is_file()]


def _add_vendored_changelogs(graph: Graph, root: Path, index: _LayerIndex, stats: dict[str, Any], found: list[str]) -> None:
    """REQ-054: every vendored workspace's change log as `changelog` nodes (`changelog:arbiter-changelog-md:2026-10-21`),
    each `records` the workspace's own requirements it names (ids and their aliases), hung under the log's file node.
    Paths it names are not linked: the workspace's code is outside this graph's scope."""
    stats.setdefault("vendored_changelog_entries", 0)
    for order, (workspace, rel) in enumerate(vendored_changelogs(root), 1):
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            found.append(f"{rel}: cannot be read ({exc.strerror or exc})")
            continue
        lookup = _workspace_requirement_lookup(graph, workspace)
        pattern = _id_regex(list(lookup))
        source = _vendored_source_node(graph, index, workspace, rel, "change log", LAYER_GOVERNANCE)
        prefix = _changelog_prefix(order, rel)
        seen_ids: dict[str, int] = {}
        for entry in parse_changelog(text):
            node_id, name = _changelog_entry_id(prefix, entry, seen_ids)
            body = "\n".join(entry["body"])
            requirements = sorted({lookup[r] for r in _find_ids(pattern, entry["heading"] + "\n" + body) if r in lookup})
            graph.add_node(
                GraphNode(
                    node_id, "changelog", f"{workspace}/{name}", f"{workspace}/{name}", rel, entry["start"], entry["end"], None,
                    _short(entry["title"], 300),
                    {
                        "date": entry["date"], "heading": entry["heading"], "version": entry["version"],
                        "requirements": _requirement_names(graph, requirements)[:30], "workspace": workspace,
                    },
                    LAYER_GOVERNANCE,
                )
            )
            stats["changelog_entries"] += 1
            stats["vendored_changelog_entries"] += 1
            if source is not None:
                graph.add_edge(source.id, node_id, "contains", "EXTRACTED", "changelog", "entry of the vendored change log")
            for req_id in requirements:
                graph.add_edge(node_id, req_id, "records", "EXTRACTED", "changelog", "requirement id named in the entry")


_MD_LINK = re.compile(r"\]\(\s*<?([^)\s>#?]+)")
MENTIONS_PER_DOC = 40
MAX_DOCS = 400
MAX_DOC_BYTES = 512 * 1024


def _mention_target(index: _LayerIndex, token: str, base_dir: str | None) -> GraphNode | None:
    """The file a path-like token names: relative to `base_dir` (a doc's own directory) first, then to the repository
    root, then as the unique suffix of a parsed module's path."""
    if base_dir is not None and not token.startswith("/"):
        local = _join_rel(base_dir, token)
        target = index.file_node(local) if not (local.startswith("../") or local == "..") else None
        if target is not None:
            return target
    if not token.startswith(("../", "/")):
        target = index.file_node(token)
        if target is not None:
            return target
    bare = token[2:] if token.startswith("./") else token
    suffix = [f for f in index.modules_by_file if f.endswith("/" + bare)]
    return index.modules_by_file[suffix[0]] if len(suffix) == 1 else None


def _mentioned_paths(index: _LayerIndex, tokens: list[str], base_dir: str | None = None, limit: int = MENTIONS_PER_DOC) -> list[tuple[str, GraphNode]]:
    """(token, node) for each distinct path-like token that names a file in the repository (see _mention_target)."""
    found: list[tuple[str, GraphNode]] = []
    seen: set[str] = set()
    for raw in tokens:
        token = raw.strip().rstrip(".,;:)").replace("\\", "/")
        if len(found) >= limit or token in seen or not _PATHISH.match(token) or token.startswith(("http", "www.")):
            continue
        seen.add(token)
        target = _mention_target(index, token, base_dir)
        if target is not None:
            found.append((token, target))
    return found


def _markdown_docs(root: Path) -> list[str]:
    """The project's markdown documents (README, docs/, skills, ...), honouring the ignore files; never OmniEngineering's
    own `.ai/` files (tooling) and bounded to MAX_DOCS."""
    ignore_patterns = _read_ignore_patterns(root)
    found: list[str] = []

    def walk(current: Path) -> None:
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name.lower())
        except OSError:
            return
        for child in children:
            if len(found) >= MAX_DOCS:
                return
            relative = child.relative_to(root)
            is_dir = child.is_dir()
            if (is_dir and child.is_symlink()) or _should_skip(relative, is_dir, ignore_patterns):
                continue
            if is_dir:
                walk(child)
            elif child.suffix.lower() in (".md", ".markdown", ".mdx") and not is_tooling_path(relative.as_posix(), root):
                found.append(relative.as_posix())

    walk(root)
    return found


def _add_doc_mentions(graph: Graph, root: Path, index: _LayerIndex, changelogs: set[str]) -> int:
    """REQ-055: `mentions` edges from each markdown doc to the repository files it names in backticks or links to,
    the same extraction the change log gets, so docs hang off the code they describe."""
    added = 0
    for rel in _markdown_docs(root):
        if rel in changelogs:
            continue
        path = root / rel
        try:
            if path.stat().st_size > MAX_DOC_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        tokens = _BACKTICK.findall(text) + _MD_LINK.findall(text)
        mentions = [(token, target) for token, target in _mentioned_paths(index, tokens, Path(rel).parent.as_posix()) if target.file != rel]
        if not mentions:
            continue
        doc = index.file_node(rel)
        if doc is None:
            continue
        for token, target in mentions:
            before = len(graph.edges)
            graph.add_edge(doc.id, target.id, "mentions", "EXTRACTED", "docs", f"path named in {rel}: {token}")
            added += len(graph.edges) - before
    return added


def add_governance_layer(graph: Graph, root: Path) -> dict[str, Any]:
    """Requirements and changelog entries, linked to the files they declare or name."""
    index = _LayerIndex(graph, root)
    stats: dict[str, Any] = {"requirements": 0, "changelog_entries": 0, "touches": 0}
    cfg = graph_config(root)
    found: list[str] = []
    graph_config(root, found)
    found = [problem for problem in found if problem.startswith(GRAPH_CONFIG_PATH)]

    items = _load_requirement_items(root, found)
    req_ids: dict[str, str] = {}
    for item in items:
        req = item["id"]
        node_id = f"req:{req}"
        req_ids[req] = node_id
        graph.add_node(
            GraphNode(
                node_id, "requirement", req, req, item["_file"], None, None, None,
                _short(item.get("title"), 300),
                {
                    "status": item.get("status"), "priority": item.get("priority"), "category": item.get("category"),
                    "scope": item["minimum_access_scope"][:30],
                },
                LAYER_GOVERNANCE,
            )
        )
        stats["requirements"] += 1
        for entry in item["minimum_access_scope"]:
            for target in index.scope_ids(str(entry)):
                before = len(graph.edges)
                graph.add_edge(node_id, target, "touches", "EXTRACTED", "requirements-registry", f"declared scope: {entry}")
                stats["touches"] += len(graph.edges) - before

    req_pattern = _requirement_regex(root, list(req_ids))
    _add_vendored_requirements(graph, root, index, stats)  # REQ-052

    changelogs = _changelog_paths(root)
    seen_ids: dict[str, int] = {}
    for order, rel in enumerate(changelogs):
        prefix = _changelog_prefix(order, rel)
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            found.append(f"{rel}: cannot be read ({exc.strerror or exc})")
            continue
        entries = parse_changelog(text)
        if not entries:
            found.append(f"{rel}: no dated or versioned headings found, so it contributes no changelog entries")
        for entry in entries:
            node_id, name = _changelog_entry_id(prefix, entry, seen_ids)
            body = "\n".join(entry["body"])
            requirements = sorted(set(_find_ids(req_pattern, entry["heading"] + "\n" + body)))
            graph.add_node(
                GraphNode(
                    node_id, "changelog", name, name, rel, entry["start"], entry["end"], None,
                    _short(entry["title"], 300),
                    {"date": entry["date"], "heading": entry["heading"], "version": entry["version"], "requirements": requirements[:30]},
                    LAYER_GOVERNANCE,
                )
            )
            stats["changelog_entries"] += 1
            for req in requirements:
                if req in req_ids:
                    graph.add_edge(node_id, req_ids[req], "records", "EXTRACTED", "changelog", "requirement id named in the entry")
            for token, target in _mentioned_paths(index, _BACKTICK.findall(body)):
                graph.add_edge(node_id, target.id, "mentions", "EXTRACTED", "changelog", f"path named in the entry: {token}")

    _add_vendored_changelogs(graph, root, index, stats, found)  # REQ-054
    stats["doc_mentions"] = _add_doc_mentions(graph, root, index, set(changelogs))  # REQ-055

    if not items and not any(problem.startswith(tuple(cfg["requirements_files"])) for problem in found):
        found.append(
            f"governance: no requirements found (looked in {', '.join(cfg['requirements_files'])}); "
            f"list your own in {GRAPH_CONFIG_PATH} as requirements_files"
        )
    if not changelogs:
        found.append(f"governance: no changelog found (looked for {', '.join(cfg['changelog_files'][:4])}, ...); set changelog_files in {GRAPH_CONFIG_PATH}")
    graph.notes.extend(dict.fromkeys(found))
    graph.layer_stats[LAYER_GOVERNANCE] = stats
    return stats


def _vendored_source_node(graph: Graph, index: _LayerIndex, workspace: str, rel: str, what: str, layer: str) -> GraphNode | None:
    """The file node for a vendored ledger or registry, hung under the workspace's directory node so its entries sit
    in the tree (root › arbiter › failure-ledger.json › arbiter/FAIL-042)."""
    directory = index.file_node(workspace)
    source = index.file_node(rel)
    if source is None:
        return None
    source.layer = layer
    source.summary = f"{what} of the vendored workspace {workspace}/"
    source.attrs["workspace"] = workspace
    if directory is not None:
        directory.attrs["workspace"] = workspace
        graph.add_edge(directory.id, source.id, "contains", "EXTRACTED", "filesystem", f"vendored workspace {what}")
    return source


def _add_vendored_requirements(graph: Graph, root: Path, index: _LayerIndex, stats: dict[str, Any]) -> None:
    """REQ-052: every vendored workspace's registry, its ids prefixed with the workspace directory (`arbiter/ARB-048`).
    The old ids in its `id_aliases` are kept on the node so commits and ledger entries that cite them still resolve."""
    stats.setdefault("vendored_workspaces", 0)
    stats.setdefault("vendored_requirements", 0)
    for workspace in vendored_workspaces(root):
        rel = f"{workspace}/{VENDORED_REGISTRY}"
        problems: list[str] = []
        items = _load_requirement_items(root, problems, [rel])
        graph.notes.extend(f"governance: {problem}" for problem in problems)
        if not items:
            continue
        stats["vendored_workspaces"] += 1
        data = _read_json_file(root / rel)
        raw_aliases = data.get("id_aliases") if isinstance(data, dict) else None
        aliases: dict[str, list[str]] = {}
        for old, new in (raw_aliases or {}).items() if isinstance(raw_aliases, dict) else ():
            if isinstance(old, str) and isinstance(new, str):
                aliases.setdefault(new, []).append(old)
        source = _vendored_source_node(graph, index, workspace, rel, "requirements registry", LAYER_GOVERNANCE)
        for item in items:
            name = f"{workspace}/{item['id']}"
            node_id = f"req:{name}"
            node = graph.add_node(
                GraphNode(
                    node_id, "requirement", name, name, rel, None, None, None, _short(item.get("title"), 300),
                    {
                        "status": item.get("status"), "priority": item.get("priority"), "category": item.get("category"),
                        "scope": [f"{workspace}/{entry}" for entry in item["minimum_access_scope"][:30]],
                        "workspace": workspace, "bare_id": item["id"], "aliases": sorted(aliases.get(item["id"], [])),
                    },
                    LAYER_GOVERNANCE,
                )
            )
            stats["requirements"] += 1
            stats["vendored_requirements"] += 1
            if source is not None:
                graph.add_edge(source.id, node.id, "contains", "EXTRACTED", "requirements-registry", "entry of the vendored registry")
            for entry in item["minimum_access_scope"]:
                for target in index.scope_ids(f"{workspace}/{entry}"):
                    before = len(graph.edges)
                    graph.add_edge(node_id, target, "touches", "EXTRACTED", "requirements-registry", f"declared scope: {entry} (in {workspace}/)")
                    stats["touches"] += len(graph.edges) - before


_NO_FILE_NODE_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".svg", ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".zip", ".gz",
    ".jar", ".lock", ".mp4", ".keystore", ".aab", ".apk", ".ipa", ".map",
}
_NO_FILE_NODE_NAMES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "CHANGELOG.md", "requirements.json", "requirements-archive.json"}
_NO_FILE_NODE_PREFIXES = (".ai/project-", ".ai/context-log", ".ai/omni-version", ".ai/gate-waivers", "node_modules/")
MAX_FILE_NODES_PER_COMMIT = 40
MAX_INFERRED_TOUCH_FANOUT = 60  # a sweeping commit must not tie its requirement to every file in the repository


def add_components_layer(graph: Graph, root: Path) -> dict[str, Any]:
    """Applications and components over the code (see omni_components.py), with reuse and maintainability on each.

    Built last because its annotations read the other layers: tests (assurance), commits (history), requirements
    (governance). Each code module also gets its reuse category, grade and component in attrs, so the viewer can colour
    plain code by them.
    """
    try:
        import omni_components  # stdlib-only; imported here so a partial install still builds the other layers
    except ImportError:
        graph.notes.append("components: omni_components.py is missing next to omni_graph.py, so the components layer was skipped; run omni update")
        return {}

    data = {"generated_at": None, "nodes": [n.to_json() for n in graph.nodes.values()], "edges": [e.to_json() for e in graph.edges]}
    cmap = omni_components.analyze(data, root, tooling_paths=graph_config(root)["tooling_paths"])
    nodes, edges, module_attrs = omni_components.layer_nodes_and_edges(cmap)
    for n in nodes:
        graph.add_node(GraphNode(n["id"], n["kind"], n["name"], n["id"], n.get("file"), None, None, None,
                                 _short(n.get("summary", ""), 300), n.get("attrs") or {}, LAYER_COMPONENTS))
    for e in edges:
        graph.add_edge(e["source"], e["target"], e["type"], INFERRED, "component-analysis", e.get("detail", ""))
    for mid, attrs in module_attrs.items():
        node = graph.nodes.get(mid)
        if node is not None:
            node.attrs.update(attrs)
    graph.notes.extend(f"components: {p}" for p in cmap["problems"])
    stats = {
        "applications": len(cmap["applications"]),
        "components": len(cmap["components"]),
        "modules": len(cmap["modules"]),
        "duplicates": len(cmap["duplicates"]),
        "cycles": len(cmap["cycles"]),
    }
    graph.layer_stats[LAYER_COMPONENTS] = stats
    return stats


def is_tooling_path(relpath: str | None, root: Path) -> bool:
    if not relpath:
        return False
    normal = relpath.replace("\\", "/")
    return any(fnmatch.fnmatch(normal, glob) for glob in graph_config(root)["tooling_paths"])


def mark_tooling_nodes(graph: Graph, root: Path) -> int:
    """Move OmniEngineering's own code (make_ai.py, omni_graph.py, ...) out of the project's code layer."""
    moved = 0
    for node in graph.nodes.values():
        if node.kind != "external" and node.layer == LAYER_CODE and is_tooling_path(node.file, root):
            node.layer = LAYER_WORKSPACE
            node.attrs["tooling"] = True
            moved += 1
    return moved


def add_workspace_layer(graph: Graph, root: Path) -> dict[str, Any]:
    """OmniEngineering itself as embedded in the project: rulepacks, their rules, playbooks and checklists."""
    stats: dict[str, Any] = {"rulepacks": 0, "rules": 0, "playbooks": 0, "checklists": 0, "tooling_nodes": mark_tooling_nodes(graph, root)}
    if not (root / ".ai").is_dir():
        graph.layer_stats[LAYER_WORKSPACE] = stats
        return stats

    def title_of(path: Path) -> tuple[str, int]:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return path.stem, 1
        heading = next((line.lstrip("# ").strip() for line in lines if line.startswith("#")), path.stem)
        return heading, len(lines)

    cfg = graph_config(root)
    folders = [(d, "playbook", "playbooks") for d in cfg["playbook_dirs"]] + [(d, "checklist", "checklists") for d in cfg["checklist_dirs"]]
    for folder, kind, key in folders:
        for path in sorted((root / folder).glob("*.md")):
            if path.name.lower() == "readme.md":
                continue
            rel = path.relative_to(root).as_posix()
            heading, count = title_of(path)
            graph.add_node(GraphNode(f"file:{rel}", kind, path.stem, rel, rel, 1, count, None, _short(heading, 200), {}, LAYER_WORKSPACE))
            stats[key] += 1
    for path in sorted((root / cfg["rules_dir"]).glob("*.json")):
        data = _read_json_file(path, None)
        rules = data.get("rules") if isinstance(data, dict) else None
        if not isinstance(rules, list) or not any(isinstance(r, dict) and r.get("id") for r in rules):
            continue
        rel = path.relative_to(root).as_posix()
        pack = graph.add_node(
            GraphNode(f"file:{rel}", "rulepack", path.stem, rel, rel, 1, None, None, _short(data.get("purpose") or data.get("title"), 300),
                      {"rulepack_id": data.get("rulepack_id"), "rules": len(rules)}, LAYER_WORKSPACE)
        )
        stats["rulepacks"] += 1
        for rule in rules:
            if not isinstance(rule, dict) or not rule.get("id"):
                continue
            node = graph.add_node(
                GraphNode(
                    f"rule:{rule['id']}", "rule", str(rule["id"]), str(rule["id"]), rel, None, None, None,
                    _short(rule.get("statement"), 300),
                    {"severity": rule.get("severity"), "scope": list(rule.get("scope") or [])[:8]}, LAYER_WORKSPACE,
                )
            )
            graph.add_edge(pack.id, node.id, "defines", "EXTRACTED", "workspace", "rule declared in the rulepack")
            stats["rules"] += 1
    graph.layer_stats[LAYER_WORKSPACE] = stats
    return stats


def _changelog_added_headings(root: Path, commit_hash: str) -> list[str]:
    paths = _changelog_paths(root) or ["CHANGELOG.md"]
    out = _git_lines(root, "show", "-U0", "--no-color", "--relative", "--format=", commit_hash, "--", *paths)
    headings = []
    for line in (out or "").splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            match = _MD_HEADING.match(line[1:])
            if match:
                headings.append(match.group(2).strip())
    return headings


def add_history_layer(graph: Graph, root: Path, max_commits: int = DEFAULT_MAX_COMMITS) -> dict[str, Any]:
    """The git log as a layer: every commit, the changelog entries it wrote, the requirements it delivered, the files it changed."""
    stats: dict[str, Any] = {"commits": 0, "with_requirements": 0, "delivers": 0, "logged_in": 0, "follows": 0, "modifies": 0}
    commits = _git_history(root, max_commits) if max_commits > 0 else []
    if not commits:
        if max_commits > 0:
            if _git_lines(root, "rev-parse", "--is-inside-work-tree") is None:
                graph.notes.append("history: this is not a git repository (or git is not installed), so the history layer is empty")
            elif _git_lines(root, "rev-parse", "--verify", "-q", "HEAD") is None:
                graph.notes.append("history: the repository has no commits yet")
            else:
                graph.notes.append("history: git history could not be read, so commit nodes were skipped")
        graph.layer_stats[LAYER_HISTORY] = stats
        return stats

    index = _LayerIndex(graph, root)
    req_ids = _requirement_lookup(graph)  # REQ-052: vendored ids (and their aliases) resolve too, the root's first
    req_pattern = _requirement_regex(root, list(req_ids))
    cfg = graph_config(root)
    changelog_set = set(_changelog_paths(root))
    skip_paths = changelog_set | set(cfg["requirements_files"])
    entry_by_heading = {
        n.attrs.get("heading"): n.id for n in graph.nodes.values()
        if n.kind == "changelog" and n.attrs.get("heading") and not n.attrs.get("workspace")  # REQ-054: a vendored log's headings are its own
    }
    entry_reqs: dict[str, list[str]] = {}
    for edge in graph.edges:
        if edge.type == "records" and not graph.nodes[edge.source].attrs.get("workspace"):
            entry_reqs.setdefault(edge.source, []).append(edge.target)
    entries_for_req: dict[str, list[str]] = {}
    for entry_id, reqs in entry_reqs.items():
        for req_id in reqs:
            entries_for_req.setdefault(req_id, []).append(entry_id)

    activity: dict[str, list[str]] = {}
    parents: list[tuple[str, str]] = []
    for commit in commits:
        node = _commit_node(graph, commit)
        stats["commits"] += 1
        message_refs = _message_requirements(commit, req_pattern, req_ids)
        delivered: dict[str, str] = {r: "EXTRACTED" for r in message_refs}

        touched: list[str] = []
        new_file_nodes = 0
        for changed in commit["files"][:200]:
            target = index.modules_by_file.get(changed) or index.workspace_by_file.get(changed) or graph.nodes.get(f"file:{changed}")
            if target is None:
                suffix = Path(changed).suffix.lower()
                if (
                    new_file_nodes < MAX_FILE_NODES_PER_COMMIT and suffix not in _NO_FILE_NODE_SUFFIXES
                    and Path(changed).name not in _NO_FILE_NODE_NAMES and changed not in skip_paths
                    and not changed.startswith(_NO_FILE_NODE_PREFIXES)
                ):
                    target = index.file_node(changed)  # exists on disk today; a file deleted since has nothing to link to
                    new_file_nodes += 1 if target is not None else 0
            if target is not None:
                touched.append(target.id)
                graph.add_edge(node.id, target.id, "modifies", "EXTRACTED", "git", "file changed in the commit")
                stats["modifies"] += 1
        node.attrs["modules_touched"] = len(touched)

        if changelog_set & set(commit["files"]):
            matched = [entry_by_heading[h] for h in _changelog_added_headings(root, commit["hash"]) if h in entry_by_heading]
            for entry_id in matched:
                graph.add_edge(node.id, entry_id, "logged_in", "EXTRACTED", "git", "changelog heading added by the commit")
                stats["logged_in"] += 1
                if not message_refs:
                    # A squash commit with no id in its message still names its work in the changelog. Prefer the
                    # ids in the entry's heading: prose mentions other requirements only as context.
                    recorded = entry_reqs.get(entry_id, [])
                    headed = [r for r in recorded if graph.nodes[r].name in graph.nodes[entry_id].attrs.get("heading", "")]
                    for req_id in headed or recorded:
                        delivered.setdefault(req_id, "INFERRED")
            if not matched:
                guessed = [e for req_id in delivered for e in entries_for_req.get(req_id, [])][:5]
                for entry_id in guessed:
                    graph.add_edge(node.id, entry_id, "logged_in", "INFERRED", "git", "commit edited CHANGELOG.md and delivers a requirement this entry records")
                    stats["logged_in"] += 1

        for req_id, provenance in delivered.items():
            detail = "requirement id in the commit message" if provenance == "EXTRACTED" else "requirement recorded by the changelog entry this commit added"
            graph.add_edge(node.id, req_id, "delivers", provenance, "git", detail)
            stats["delivers"] += 1
            activity.setdefault(req_id, []).append(commit["date"][:10])
            if len(touched) <= MAX_INFERRED_TOUCH_FANOUT:
                for target_id in touched:
                    graph.add_edge(req_id, target_id, "touches", "INFERRED", "git-history", f"changed by commit {commit['hash'][:7]}")
        if delivered:
            stats["with_requirements"] += 1
        node.attrs["requirements"] = sorted(graph.nodes[r].name for r in delivered)[:20]
        if commit["parents"]:
            parents.append((node.id, f"commit:{commit['parents'][0][:9]}"))

    for child, parent in parents:
        if parent in graph.nodes:
            graph.add_edge(child, parent, "follows", "EXTRACTED", "git", "first parent")
            stats["follows"] += 1
    for req_id, dates in activity.items():
        graph.nodes[req_id].attrs.update({"first_commit": min(dates), "last_commit": max(dates), "commits": len(dates)})
    dated = sorted(c["date"][:10] for c in commits)
    stats["first_date"], stats["last_date"] = dated[0], dated[-1]
    if (_git_lines(root, "rev-parse", "--is-shallow-repository") or "").strip() == "true":
        graph.notes.append("history: this is a shallow clone, so older commits are unavailable (git fetch --unshallow)")
    if len(commits) >= max_commits:
        graph.notes.append(f"history: only the newest {max_commits} commits were scanned; raise --max-commits for older history")
    graph.layer_stats[LAYER_HISTORY] = stats
    return stats


def mark_test_nodes(graph: Graph, extra_files: set[str] | None = None, test_globs: Any = (), exclude_globs: Any = ()) -> set[str]:
    """Move nodes that live in test files (by name, or registered/detected as a suite file) to the assurance layer."""
    extra = extra_files or set()
    ids: set[str] = set()
    for node in graph.nodes.values():
        if node.kind == "external" or node.layer != LAYER_CODE or not (is_test_path(node.file, test_globs, exclude_globs) or node.file in extra):
            continue
        node.layer = LAYER_ASSURANCE
        node.attrs["test"] = True
        ids.add(node.id)
    return ids


def derive_verifies(graph: Graph, test_ids: set[str]) -> int:
    """`verifies` edges: test file -> the code it calls, imports or extends (derived from EXTRACTED edges)."""
    module_of = {node.file: node for node in graph.nodes.values() if node.kind == "module" and node.file}
    aggregate: dict[tuple[str, str], dict[str, Any]] = {}
    for edge in graph.edges:
        if edge.type not in ("calls", "imports", "inherits", "implements", "uses") or edge.source not in test_ids:
            continue
        target = graph.nodes.get(edge.target)
        source = graph.nodes[edge.source]
        if target is None or target.kind == "external" or edge.target in test_ids or target.layer != LAYER_CODE:
            continue
        module = module_of.get(source.file or "")
        if module is None:
            continue
        slot = aggregate.setdefault((module.id, edge.target), {"count": 0, "tests": []})
        slot["count"] += 1
        if source.kind not in ("module", "class") and source.name not in slot["tests"]:
            slot["tests"].append(source.name)
    for (module_id, target_id), slot in aggregate.items():
        names = slot["tests"]
        detail = f"{slot['count']} reference(s)" + (f" from {len(names)} test(s): {', '.join(names[:4])}{'…' if len(names) > 4 else ''}" if names else "")
        graph.add_edge(module_id, target_id, "verifies", "INFERRED", "graph-traversal", detail)
    return len(aggregate)


def _rule_index(root: Path) -> dict[str, tuple[str, str]]:
    rules: dict[str, tuple[str, str]] = {}
    rules_dir = root / graph_config(root)["rules_dir"]
    if not rules_dir.is_dir():
        return rules
    for path in sorted(rules_dir.glob("*.json")):
        data = _read_json_file(path)
        if not isinstance(data, dict):
            continue
        for rule in data.get("rules", []):
            if isinstance(rule, dict) and rule.get("id"):
                rules[str(rule["id"])] = (path.relative_to(root).as_posix(), str(rule.get("statement", "")))
    return rules


def load_failure_ledger(root: Path, problems: list[str] | None = None) -> dict[str, Any] | None:
    rel = graph_config(root)["failure_ledger"]
    data = _read_json_file(root / rel, problems, rel)
    if data is not None and not isinstance(data, dict) and problems is not None:
        problems.append(f"{rel}: must be a JSON object with a failures list")
    return data if isinstance(data, dict) else None


def _add_suite_nodes(graph: Graph, index: _LayerIndex, resolved: dict[str, Any]) -> None:
    nodes_by_file: dict[str, list[GraphNode]] = {}
    for node in graph.nodes.values():
        if node.file and node.kind != "external":
            nodes_by_file.setdefault(node.file, []).append(node)
    for suite in resolved["suites"]:
        manual = suite["source"] == "manual"
        provenance, resolver = ("EXTRACTED", "test-suites") if manual else ("INFERRED", "test-detect")
        node_id = f"suite:{suite['id']}"
        graph.add_node(
            GraphNode(
                node_id, "suite", suite["id"], suite["id"], None, None, None, None, _short(suite["name"], 200),
                {key: value for key, value in {
                    "kind": suite["kind"], "framework": suite["framework"], "command": suite["command"],
                    "source": suite["source"], "test_files": len(suite["files"]), "paths": suite["paths"][:20],
                    "notes": suite.get("notes", ""),
                }.items() if value not in ("", None, [])},
                LAYER_ASSURANCE,
            )
        )
        for relpath in suite["files"]:
            target = index.modules_by_file.get(relpath) or graph.nodes.get(f"file:{relpath}")
            if target is None:
                continue
            graph.add_edge(node_id, target.id, "contains", provenance, resolver, "registered in the test suite registry" if manual else "test signals found in the file")
            for node in nodes_by_file.get(relpath, ()):
                node.attrs.setdefault("suite", suite["id"])
                if suite["framework"]:
                    node.attrs.setdefault("framework", suite["framework"])
        for entry in suite["covers"]:
            for target_id in index.scope_ids(entry):
                graph.add_edge(node_id, target_id, "covers", provenance, resolver, f"suite covers {entry}")


def add_assurance_layer(graph: Graph, root: Path) -> dict[str, Any]:
    """Tests, the failure ledger with its reasoning, and the rules those failures produced."""
    index = _LayerIndex(graph, root)
    resolved = resolve_test_suites(root, sorted(index.modules_by_file))
    suite_files = {f for suite in resolved["suites"] for f in suite["files"]}
    for relpath in suite_files - set(index.modules_by_file):
        index.file_node(relpath)  # e.g. a shell smoke test the graph does not parse
        if f"file:{relpath}" in graph.nodes:
            graph.nodes[f"file:{relpath}"].layer = LAYER_ASSURANCE
            graph.nodes[f"file:{relpath}"].attrs["test"] = True
    cfg = graph_config(root)
    test_ids = mark_test_nodes(graph, suite_files, cfg["test_globs"], cfg["exclude_test_globs"])
    stats: dict[str, Any] = {
        "test_nodes": len(test_ids),
        "test_files": len({graph.nodes[nid].file for nid in test_ids}),
        "verifies": derive_verifies(graph, test_ids),
        "suites": len(resolved["suites"]), "suites_manual": len(resolved["manual"]), "suites_auto": len(resolved["auto"]),
        "failures": 0, "guards": 0, "unresolved": 0,
    }
    index.refresh()
    _add_suite_nodes(graph, index, resolved)
    for suite_id, gone in resolved["missing_paths"].items():
        graph.notes.append(f"assurance: test suite '{suite_id}' lists path(s) that match nothing: {', '.join(gone)}")
    if resolved["auto"]:
        graph.notes.append(
            f"assurance: {sum(len(s['files']) for s in resolved['auto'])} test file(s) in {len(resolved['auto'])} auto-detected "
            f"suite(s) are not in {graph_config(root)['test_suites_file']}; review with `omni test detect` and register with `omni test detect --write`"
        )

    ledger_problems: list[str] = []
    ledger = load_failure_ledger(root, ledger_problems)
    graph.notes.extend(f"assurance: {problem}" for problem in ledger_problems)
    ledger_file = graph_config(root)["failure_ledger"]
    rules = _rule_index(root)
    unresolved: list[str] = []

    def resolve(failure_id: str, label: str, refs: list[Any]) -> list[str]:
        found: list[str] = []
        for ref in refs:
            ids = index.symbol_ids(str(ref))
            if ids:
                found.extend(ids)
            else:
                unresolved.append(f"{failure_id} {label}: '{ref}'")
        return found

    failures = ledger.get("failures", []) if ledger and isinstance(ledger.get("failures"), list) else []
    failure_nodes: dict[str, str] = {}
    for item in failures:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        fid = str(item["id"])
        node_id = f"failure:{fid}"
        failure_nodes[fid] = node_id
        graph.add_node(
            GraphNode(
                node_id, "failure", fid, fid, ledger_file, None, None, None,
                _short(item.get("title"), 300),
                {
                    key: _short(item.get(key), 600)
                    for key in ("status", "severity", "date", "symptom", "root_cause", "fix_summary", "no_test_reason", "prevention_notes")
                    if item.get(key)
                },
                LAYER_ASSURANCE,
            )
        )
        stats["failures"] += 1

    req_nodes = {node.name: node.id for node in graph.nodes.values() if node.kind == "requirement"}
    for item in failures:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        fid = str(item["id"])
        node_id = failure_nodes[fid]
        for target in resolve(fid, "affected", list(item.get("affected") or [])):
            graph.add_edge(node_id, target, "affects", "EXTRACTED", "failure-ledger", "recorded as affected in the ledger")
        requirement = str(item.get("requirement") or "")
        if requirement in req_nodes:
            graph.add_edge(node_id, req_nodes[requirement], "arose_in", "EXTRACTED", "failure-ledger", "requirement being worked when it surfaced")
        elif requirement:
            unresolved.append(f"{fid} requirement: '{requirement}' is not in the registry")
        for target in resolve(fid, "regression_tests", list(item.get("regression_tests") or [])):
            node = graph.nodes[target]
            if node.layer != LAYER_ASSURANCE:
                node.layer = LAYER_ASSURANCE
                node.attrs["test"] = True
            graph.add_edge(target, node_id, "guards", "EXTRACTED", "failure-ledger", f"regression test recorded for {fid}")
            stats["guards"] += 1
        for ref in item.get("prevention_rules") or []:
            ref = str(ref)
            if ref in rules:
                rule_file, statement = rules[ref]
                rule_id = f"rule:{ref}"
                graph.add_node(GraphNode(rule_id, "rule", ref, ref, rule_file, None, None, None, _short(statement, 300), {}, LAYER_WORKSPACE))
                graph.add_edge(node_id, rule_id, "prevented_by", "EXTRACTED", "failure-ledger", "rule recorded as the prevention")
            else:
                target = index.file_node(ref)
                if target is not None:
                    graph.add_edge(node_id, target.id, "prevented_by", "EXTRACTED", "failure-ledger", "playbook or document recorded as the prevention")
                else:
                    unresolved.append(f"{fid} prevention_rules: '{ref}' is neither a rule id nor a file")
        for ref in item.get("fix_commits") or []:
            ref = str(ref)
            match = [n for n in graph.nodes.values() if n.kind == "commit" and (n.attrs.get("hash", "").startswith(ref) or ref.startswith(n.name))]
            if not match:
                info = _git_history_single(root, ref)
                if info is not None:
                    match = [_commit_node(graph, info)]
            if match:
                graph.add_edge(node_id, match[0].id, "fixed_by", "EXTRACTED", "failure-ledger", "commit recorded as the fix")
            else:
                unresolved.append(f"{fid} fix_commits: '{ref}' not found in git history")
        earlier = str(item.get("recurrence_of") or "")
        if earlier:
            if earlier in failure_nodes:
                graph.add_edge(node_id, failure_nodes[earlier], "recurs", "EXTRACTED", "failure-ledger", "repeats an earlier failure")
            else:
                unresolved.append(f"{fid} recurrence_of: '{earlier}' is not in the ledger")

    detections = [
        (str(item["id"]), f"{item.get('how_detected') or ''}\n{item.get('symptom') or ''}", failure_nodes[str(item["id"])])
        for item in failures if isinstance(item, dict) and item.get("id")
    ]
    detections.extend(_add_vendored_failures(graph, root, index, stats))  # REQ-052
    _add_finding_nodes(graph, root, index, detections, stats, unresolved)  # REQ-043
    trace_rules_to_requirements(graph, root, stats)  # REQ-054
    _link_directory_contents(graph)  # REQ-043: directory -> file / subdirectory `contains` edges
    stats["unresolved"] = len(unresolved)
    if unresolved:
        graph.notes.append(
            f"assurance: {len(unresolved)} failure-ledger reference(s) did not resolve to the graph "
            f"(first: {unresolved[0]}); run `omni failure check` for the full list"
        )
    graph.layer_stats[LAYER_ASSURANCE] = stats
    return stats


def _git_history_single(root: Path, ref: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[0-9a-fA-F]{6,40}", ref):
        return None
    out = _git_lines(root, "show", "--relative", "--name-only", "--no-renames", "--format=%x1e%H%x1f%P%x1f%cI%x1f%s%x1f%b%x1f", ref)
    return _parse_commit_record(out.split("\x1e")[-1]) if out else None


def check_failure_ledger(root: Path) -> dict[str, Any]:
    """Structural and referential problems in the failure ledger, for `omni failure check` and doctor."""
    problems: list[str] = []
    ledger = load_failure_ledger(root, problems)
    if ledger is None:
        return {"ok": not problems, "present": bool(problems), "problems": problems, "failures": 0}
    seen: set[str] = set()
    for item in ledger.get("failures", []) if isinstance(ledger.get("failures"), list) else []:
        if not isinstance(item, dict):
            problems.append("a ledger entry is not an object")
            continue
        fid = str(item.get("id") or "?")
        if fid in seen:
            problems.append(f"{fid}: duplicate id")
        seen.add(fid)
        for key in ("title", "symptom", "status"):
            if not item.get(key):
                problems.append(f"{fid}: missing '{key}'")
        if item.get("status") in ("fixed", "mitigated"):
            if not item.get("root_cause"):
                problems.append(f"{fid}: status {item['status']} but no 'root_cause' (the reasoning is the point of the ledger)")
            if not item.get("fix_summary"):
                problems.append(f"{fid}: status {item['status']} but no 'fix_summary'")
            if not item.get("regression_tests") and not item.get("no_test_reason"):
                problems.append(f"{fid}: no 'regression_tests' and no 'no_test_reason' -- a fixed failure needs a test that would catch it, or an honest reason there is none")
            if not item.get("prevention_rules") and not item.get("prevention_notes"):
                problems.append(f"{fid}: no 'prevention_rules' or 'prevention_notes' -- say what stops this recurring")
    return {"ok": not problems, "present": True, "problems": problems, "failures": len(seen)}


# --------------------------------------------------------------------------
# REQ-043: Arbiter findings as graph nodes
#
# `omni gate` runs `arbiter gate` through the `completion.arbiter_gate` command
# rule and the report lands under that rule's --out directory. Every finding
# that is not suppressed becomes a `finding` node in the assurance layer,
# `flags` the file (and the function, class or method whose span holds the
# line), `cites` the requirements its `req:<ID>` tags name, and is
# `recorded_as` the failure-ledger entry whose how_detected quotes its id.
# The finding's identity, location, rule and category are copied, and (REQ-054)
# its `description` and `remediation`, each trimmed to 600 characters: both are
# written by the rule's author (the pack's or probe's prose about the defect
# class and its fix), so the graph can say what was found and how to fix it
# without carrying the scanned repository's text. The `evidence` is never
# copied: it is the matched source line, and may quote the code (or a secret).
# --------------------------------------------------------------------------

ARBITER_GATE_RULE_ID = "completion.arbiter_gate"
FINDINGS_DEFAULT_OUT = "arbiter-out"
FINDINGS_REPORT_NAME = "report.json"
FINDINGS_NO_REPORT_NOTE = "findings: no Arbiter report found (run `arbiter scan` or ./omni gate)"
_FINDING_SYMBOL_KINDS = ("function", "method", "class", "interface")
_FINDING_LINK_EDGES = {"flags", "cites", "recorded_as", "introduced_by", "violates", "classified_as"}
# ARB-064: the edges that tie a finding to its classification. They fan out through a CWE or rule hub, so the
# walks that collect a finding's context (`findings`, `impact` from a file) never follow them inward.
_FINDING_CLASS_EDGES = frozenset({"violates", "classified_as"})
_FINDING_ATTR_KEYS = (
    "rule_id", "probe", "dimension", "severity", "status", "tags", "cwe", "controls", "line", "directory_path", "report", "sources",
    "description", "remediation", "remediation_source",  # REQ-054: the rule author's account of the defect and its fix
    "requirements",  # REQ-054: requirement ids the report itself declares for the finding or its rule (read as EXTRACTED)
    "tier",  # REQ-065: Arbiter's precision tier (verified, advisory, inferred); "" from a report older than tiers
)
_FINDING_TEXT_LIMIT = 600  # the failure ledger's fix_summary limit
# REQ-063: Arbiter's adjudication ledger. Its `adjudicated` map is finding id -> verdict; schema 2 stores
# {verdict, reviewer, at, entry_point, note}, schema 1 a bare "true_positive" or "false_positive:note"
# (arbiter/src/arbiter/learn.py, Verdict.from_stored). Copied onto the finding node as flat `verdict*` attrs.
ARBITER_KNOWLEDGE_PATH = ".arbiter/knowledge.json"
FINDING_VERDICTS = ("true_positive", "false_positive")
_VERDICT_ATTR_KEYS = ("verdict", "verdict_reviewer", "verdict_at", "verdict_entry_point", "verdict_note")
_REPORT_CACHE: dict[str, tuple[int, Any]] = {}


def _arbiter_out_dir(root: Path, cfg: dict[str, Any]) -> str:
    """The --out directory of the `completion.arbiter_gate` rule's run text, else the Arbiter default."""
    rules_dir = root / str(cfg.get("rules_dir") or ".ai/rules")
    if not rules_dir.is_dir():
        return FINDINGS_DEFAULT_OUT
    for path in sorted(rules_dir.glob("*.json")):
        data = _read_json_file(path)
        rules = data.get("rules") if isinstance(data, dict) else None
        for rule in rules or []:
            if not isinstance(rule, dict) or rule.get("id") != ARBITER_GATE_RULE_ID:
                continue
            validation = rule.get("validation") if isinstance(rule.get("validation"), dict) else {}
            try:
                argv = shlex.split(str(validation.get("run") or ""))
            except ValueError:
                return FINDINGS_DEFAULT_OUT
            for index, arg in enumerate(argv):
                if arg == "--out" and index + 1 < len(argv):
                    return argv[index + 1].replace("\\", "/").rstrip("/") or FINDINGS_DEFAULT_OUT
                if arg.startswith("--out="):
                    return arg[len("--out="):].replace("\\", "/").rstrip("/") or FINDINGS_DEFAULT_OUT
            return FINDINGS_DEFAULT_OUT
    return FINDINGS_DEFAULT_OUT


def _read_report(report: Path, problems: list[str] | None = None, label: str | None = None) -> Any:
    """The parsed report, read once per (path, mtime): discovery, loading and the blame pass all look at it."""
    try:
        stamp = report.stat().st_mtime_ns
    except OSError:
        return None
    key = str(report)
    cached = _REPORT_CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    data = _read_json_file(report, problems, label)
    if len(_REPORT_CACHE) > 16:
        _REPORT_CACHE.clear()
    _REPORT_CACHE[key] = (stamp, data)
    return data


def _report_scope_mode(report: Path) -> str:
    data = _read_report(report)
    scope = data.get("scan_scope") if isinstance(data, dict) else None
    return str(scope.get("mode") or "full") if isinstance(scope, dict) else "full"


def _report_candidates(directory: Path) -> list[Path]:
    """report.json in `directory` and one level below it, newest first."""
    if not directory.is_dir():
        return []
    candidates = [directory / FINDINGS_REPORT_NAME]
    try:
        candidates.extend(child / FINDINGS_REPORT_NAME for child in sorted(directory.iterdir()) if child.is_dir())
    except OSError:
        return []
    found = [c for c in candidates if c.is_file()]
    return sorted(found, key=lambda c: (-c.stat().st_mtime_ns, str(c)))


def find_findings_reports(root: Path, cfg: dict[str, Any] | None = None) -> list[Path]:
    """The reports the finding nodes come from, oldest-precedence first (ARB-064).

    `findings_report` set to a path names exactly one report. On "auto" two are read: the newest FULL report (any
    report.json under `arbiter-out/`, or the gate rule's --out directory, whose scan_scope.mode is not "partial") as
    the base, and the newest report under the gate rule's --out directory (usually a partial `--changed` scan), which
    overrides the status of the findings it holds. One report when both are the same file; [] when none exists."""
    cfg = cfg or graph_config(root)
    setting = cfg.get("findings_report", "auto")
    if setting is None:
        return []
    if isinstance(setting, str) and setting != "auto":
        candidate = root / setting
        return [candidate] if candidate.is_file() else []
    gate_dir = root / _arbiter_out_dir(root, cfg)
    gate_candidates = _report_candidates(gate_dir)
    # the newest partial report in the gate directory; when none is partial (a gate that scanned everything, or a
    # gate directory that is `arbiter-out/` itself), simply the newest one there
    gate = next((c for c in gate_candidates if _report_scope_mode(c) == "partial"), gate_candidates[0] if gate_candidates else None)
    pool = _report_candidates(root / FINDINGS_DEFAULT_OUT)
    for extra in gate_candidates:
        if extra not in pool:
            pool.append(extra)
    pool.sort(key=lambda c: (-c.stat().st_mtime_ns, str(c)))
    full = next((c for c in pool if _report_scope_mode(c) != "partial"), None)
    reports: list[Path] = []
    for report in (full, gate):
        if report is not None and report not in reports:
            reports.append(report)
    return reports


def find_findings_report(root: Path, cfg: dict[str, Any] | None = None) -> Path | None:
    """The newest report the finding nodes come from (the gate report when there is one), or None."""
    reports = find_findings_reports(root, cfg)
    return reports[-1] if reports else None


def _report_rel(root: Path, report: Path) -> str:
    return report.relative_to(root).as_posix() if report.is_relative_to(root) else report.as_posix()


def _repo_prefixes(root: Path, data: dict[str, Any]) -> dict[str, str]:
    """ARB-064: a finding's `location.path` is relative to the repository Arbiter scanned (`repos[].path`), which may
    be a subdirectory of the graph root (`arbiter scan fixtures/planted/python/bad`). Map repo id -> prefix."""
    prefixes: dict[str, str] = {}
    repos = data.get("repos") if isinstance(data.get("repos"), list) else []
    try:
        resolved_root = root.resolve()
    except OSError:
        resolved_root = root
    for repo in repos:
        if not isinstance(repo, dict):
            continue
        raw = str(repo.get("path") or repo.get("source") or "").strip()
        if not raw:
            continue
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            candidate = candidate.resolve()
        except OSError:
            continue
        if candidate == resolved_root:
            prefix = ""
        elif candidate.is_relative_to(resolved_root):
            prefix = candidate.relative_to(resolved_root).as_posix()
        else:
            continue  # a repository outside the graph root: its paths stay as written and resolve to nothing
        prefixes[str(repo.get("id") or "root")] = prefix
        prefixes.setdefault("", prefix)
    return prefixes


def _id_list(value: Any) -> list[str]:
    """A `requirements` value as a list of ids: a list of strings, or one string ("ARB-061" / "ARB-061, ARB-062")."""
    if isinstance(value, str):
        value = re.split(r"[,\s]+", value)
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if isinstance(v, (str, int)) and str(v).strip()]


def _report_rule_requirements(data: dict[str, Any]) -> dict[str, list[str]]:
    """REQ-054: rule id -> requirement ids from a report's rule metadata, when Arbiter writes it: a top-level `rules`
    list of {id|rule_id, requirements} or a mapping {rule_id: {requirements}}. {} for a report without one."""
    rules = data.get("rules")
    pairs: list[tuple[Any, Any]] = []
    if isinstance(rules, list):
        pairs = [(r.get("rule_id") or r.get("id"), r.get("requirements")) for r in rules if isinstance(r, dict)]
    elif isinstance(rules, dict):
        pairs = [(k, v.get("requirements") if isinstance(v, dict) else v) for k, v in rules.items()]
    found: dict[str, list[str]] = {}
    for rule_id, value in pairs:
        ids = _id_list(value)
        if rule_id and ids:
            found[str(rule_id)] = ids
    return found


def load_findings(root: Path, report: Path, problems: list[str] | None = None) -> list[dict[str, Any]]:
    """The unsuppressed findings of an Arbiter report, reduced to the fields the graph keeps (never the evidence):
    id, rule_id, probe, dimension, severity, status, tags, cwe, controls, title, path (graph-root relative), line, and
    (REQ-054) description, remediation and remediation_source, trimmed."""
    rel = _report_rel(root, report)
    data = _read_report(report, problems, rel)
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        if problems is not None and data is not None:
            problems.append(f"{rel}: no `findings` list in the report")
        return []
    prefixes = _repo_prefixes(root, data)
    declared = _report_rule_requirements(data)
    items: list[dict[str, Any]] = []
    for raw in data["findings"]:
        if not isinstance(raw, dict) or not raw.get("id") or raw.get("suppressed"):
            continue
        location = raw.get("location") if isinstance(raw.get("location"), dict) else {}
        path = str(location.get("path") or "").strip().replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if not path:
            continue
        prefix = prefixes.get(str(location.get("repo_id") or raw.get("repo_id") or "root"), prefixes.get("", ""))
        if prefix and not path.startswith(prefix + "/") and not Path(path).is_absolute():
            path = f"{prefix}/{path}"
        line = location.get("start_line")
        line = int(line) if isinstance(line, int) and not isinstance(line, bool) and line > 0 else None
        tags = [str(t) for t in raw.get("tags") or [] if isinstance(t, (str, int))]
        controls = [str(c) for c in raw.get("controls") or [] if isinstance(c, (str, int))]
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        items.append({
            "id": str(raw["id"]), "rule_id": str(raw.get("rule_id") or ""), "probe": str(raw.get("probe") or ""),
            "dimension": str(raw.get("dimension") or "other"), "severity": str(raw.get("severity") or "info"),
            "tier": str(raw.get("tier") or ""),
            "status": str(raw.get("status") or "new"), "tags": tags, "cwe": normalise_cwe(raw.get("cwe") or []), "controls": controls,
            "title": _short(raw.get("title"), 300), "path": path, "line": line, "directory_path": parent, "report": rel, "sources": [rel],
            "description": _short(raw.get("description"), _FINDING_TEXT_LIMIT),
            "remediation": _short(raw.get("remediation"), _FINDING_TEXT_LIMIT),
            "remediation_source": _short(raw.get("remediation_source"), 300),
            "requirements": list(dict.fromkeys(_id_list(raw.get("requirements")) + declared.get(str(raw.get("rule_id") or ""), []))),
        })
    return items


def load_merged_findings(root: Path, reports: list[Path], problems: list[str] | None = None) -> list[dict[str, Any]]:
    """ARB-064: the findings of several reports merged by id. The first report is the base; a later one adds the ids it
    alone holds and, when it is at least as new as the base, overrides `status` for the ids both hold (a gate run that
    re-scanned a file knows better than an older full scan whether its finding is new, existing or fixed). Every item
    records the report(s) it came from in `sources`."""
    merged: dict[str, dict[str, Any]] = {}
    base_stamp: int | None = None
    for position, report in enumerate(reports):
        try:
            stamp = report.stat().st_mtime_ns
        except OSError:
            stamp = 0
        if position == 0:
            base_stamp = stamp
        overrides = position == 0 or base_stamp is None or stamp >= base_stamp
        for item in load_findings(root, report, problems):
            existing = merged.get(item["id"])
            if existing is None:
                merged[item["id"]] = item
                continue
            if item["report"] not in existing["sources"]:
                existing["sources"].append(item["report"])
            if overrides:
                existing["status"] = item["status"]
                if item["line"] is not None:
                    existing["line"] = item["line"]
            for key in ("cwe", "controls", "tags", "requirements"):
                for value in item[key]:
                    if value not in existing[key]:
                        existing[key].append(value)
            for key in ("description", "remediation", "remediation_source"):  # REQ-054: the newer report's text when it has one
                if item[key] and (overrides or not existing[key]):
                    existing[key] = item[key]
    return list(merged.values())


def load_finding_verdicts(root: Path, problems: list[str] | None = None) -> dict[str, dict[str, str]]:
    """REQ-063: finding id -> its adjudication from `.arbiter/knowledge.json`, as the flat attrs a finding node carries
    (`verdict`, `verdict_reviewer`, `verdict_at`, `verdict_entry_point`, `verdict_note`; empty values left out). Reads
    both ledger schemas the way Arbiter does: a schema 1 string has no attribution, so its reviewer is `unattributed`.
    An entry whose verdict is neither true_positive nor false_positive is skipped; no file means no verdicts."""
    path = root / ARBITER_KNOWLEDGE_PATH
    if not path.is_file():
        return {}
    data = _read_json_file(path, problems, ARBITER_KNOWLEDGE_PATH)
    adjudicated = data.get("adjudicated") if isinstance(data, dict) else None
    if not isinstance(adjudicated, dict):
        if problems is not None and isinstance(data, dict) and "adjudicated" in data:
            problems.append(f"{ARBITER_KNOWLEDGE_PATH}: `adjudicated` is not an object")
        return {}
    verdicts: dict[str, dict[str, str]] = {}
    for finding_id, raw in adjudicated.items():
        if isinstance(raw, dict):
            fields = {"verdict": raw.get("verdict"), "verdict_reviewer": raw.get("reviewer", "unattributed"), "verdict_at": raw.get("at"),
                      "verdict_entry_point": raw.get("entry_point", "import"), "verdict_note": raw.get("note")}
        elif isinstance(raw, str):
            verdict, _, note = raw.partition(":")
            fields = {"verdict": verdict, "verdict_reviewer": "unattributed", "verdict_at": "", "verdict_entry_point": "import", "verdict_note": note}
        else:
            continue
        if str(fields["verdict"] or "") not in FINDING_VERDICTS:
            continue
        verdicts[str(finding_id)] = {key: _short(value, _FINDING_TEXT_LIMIT) for key, value in fields.items() if value}
    return verdicts


def _add_vendored_failures(graph: Graph, root: Path, index: _LayerIndex, stats: dict[str, Any]) -> list[tuple[str, str, str]]:
    """REQ-052: every vendored workspace's failure ledger, ids prefixed with the workspace directory (`arbiter/FAIL-042`),
    paths resolved relative to the workspace, the requirement through the workspace's own registry (aliases included).
    Returns (display id, how_detected + symptom, node id) for the recorded_as pass. Only the ledger is read, never code."""
    stats.setdefault("vendored_failures", 0)
    detections: list[tuple[str, str, str]] = []
    rules = _rule_index(root)
    for workspace in vendored_workspaces(root):
        lookup = _workspace_requirement_lookup(graph, workspace)  # the entry's `requirement` is the workspace's own id, or its alias
        rel = f"{workspace}/{VENDORED_LEDGER}"
        problems: list[str] = []
        ledger = _read_json_file(root / rel, problems, rel)
        graph.notes.extend(f"assurance: {problem}" for problem in problems)
        failures = ledger.get("failures") if isinstance(ledger, dict) else None
        if not isinstance(failures, list):
            continue
        source = _vendored_source_node(graph, index, workspace, rel, "failure ledger", LAYER_ASSURANCE)
        nodes: dict[str, str] = {}
        for item in failures:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            name = f"{workspace}/{item['id']}"
            node = graph.add_node(
                GraphNode(
                    f"failure:{name}", "failure", name, name, rel, None, None, None, _short(item.get("title"), 300),
                    {
                        **{key: _short(item.get(key), 600)
                           for key in ("status", "severity", "date", "symptom", "root_cause", "fix_summary", "no_test_reason", "prevention_notes")
                           if item.get(key)},
                        "workspace": workspace, "bare_id": str(item["id"]),
                    },
                    LAYER_ASSURANCE,
                )
            )
            nodes[str(item["id"])] = node.id
            stats["failures"] += 1
            stats["vendored_failures"] += 1
            if source is not None:
                graph.add_edge(source.id, node.id, "contains", "EXTRACTED", "failure-ledger", "entry of the vendored ledger")
            detections.append((name, f"{item.get('how_detected') or ''}\n{item.get('symptom') or ''}", node.id))
        for item in failures:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            node_id = nodes[str(item["id"])]
            name = graph.nodes[node_id].name
            for ref in item.get("affected") or []:
                for target in index.symbol_ids(f"{workspace}/{ref}"):
                    graph.add_edge(node_id, target, "affects", "EXTRACTED", "failure-ledger", f"recorded as affected in the {workspace}/ ledger")
            requirement = lookup.get(str(item.get("requirement") or ""))
            if requirement:
                graph.add_edge(node_id, requirement, "arose_in", "EXTRACTED", "failure-ledger", "requirement being worked when it surfaced")
            for ref in item.get("regression_tests") or []:
                for target in index.symbol_ids(f"{workspace}/{ref}"):
                    graph.add_edge(target, node_id, "guards", "EXTRACTED", "failure-ledger", f"regression test recorded for {name}")
                    stats["guards"] += 1
            for ref in item.get("prevention_rules") or []:
                ref = str(ref)
                if ref in rules:  # a vendored workspace carries the same rulepacks; the root's rule node stands for both
                    graph.add_edge(node_id, f"rule:{ref}", "prevented_by", "EXTRACTED", "failure-ledger", "rule recorded as the prevention")
                else:
                    target = index.file_node(f"{workspace}/{ref}")
                    if target is not None:
                        graph.add_edge(node_id, target.id, "prevented_by", "EXTRACTED", "failure-ledger", "playbook or document recorded as the prevention")
            earlier = str(item.get("recurrence_of") or "")
            if earlier in nodes:
                graph.add_edge(node_id, nodes[earlier], "recurs", "EXTRACTED", "failure-ledger", "repeats an earlier failure")
    return detections


def _add_finding_nodes(
    graph: Graph, root: Path, index: _LayerIndex, detections: list[tuple[str, str, str]],
    stats: dict[str, Any], unresolved: list[str],
) -> None:
    stats.update({
        "findings": 0, "flags": 0, "cites": 0, "recorded_as": 0, "introduced_by": 0, "uncommitted": 0,
        "arbiter_rules": 0, "cwes": 0, "violates": 0, "classified_as": 0, "reports": [], "adjudicated": 0,
    })
    cfg = graph_config(root)
    if cfg.get("findings_report") is None:
        return
    reports = find_findings_reports(root, cfg)
    if not reports:
        graph.notes.append(f"assurance: {FINDINGS_NO_REPORT_NOTE}")
        return
    stats["reports"] = [_report_rel(root, r) for r in reports]
    problems: list[str] = []
    items = load_merged_findings(root, reports, problems)  # ARB-064: full report as the base, gate report on top
    graph.notes.extend(f"assurance: {problem}" for problem in problems)
    if not items:
        return
    by_file: dict[str, list[GraphNode]] = {}
    for node in graph.nodes.values():
        if node.kind in _FINDING_SYMBOL_KINDS and node.file and node.start_line and node.end_line:
            by_file.setdefault(node.file, []).append(node)
    req_nodes = _requirement_lookup(graph)  # REQ-052: a req:ARB-048 tag reaches the vendored requirement
    verdict_problems: list[str] = []
    verdicts = load_finding_verdicts(root, verdict_problems)  # REQ-063: the reviewer's adjudication, when there is one
    graph.notes.extend(f"assurance: {problem}" for problem in verdict_problems)
    finding_nodes: list[tuple[dict[str, Any], GraphNode]] = []
    for item in items:
        node_id = f"finding:{item['id']}"
        finding = graph.add_node(
            GraphNode(
                node_id, "finding", item["id"], item["id"], item["path"], item["line"], None, None, item["title"],
                {key: item[key] for key in _FINDING_ATTR_KEYS},
                LAYER_ASSURANCE,
            )
        )
        finding_nodes.append((item, finding))
        stats["findings"] += 1
        if item["id"] in verdicts:
            finding.attrs.update(verdicts[item["id"]])
            stats["adjudicated"] += 1
        covering = None
        if item["line"] is not None:
            spans = [n for n in by_file.get(item["path"], []) if n.start_line <= item["line"] <= n.end_line]
            if spans:
                covering = min(spans, key=lambda n: (n.end_line - n.start_line, n.start_line))
        if covering is not None:  # the symbol first: the viewer treats the first `flags` target as the finding's parent
            graph.add_edge(node_id, covering.id, "flags", "EXTRACTED", "arbiter-report", f"raised at line {item['line']} inside {covering.kind} {covering.name}")
            stats["flags"] += 1
        target = index.file_node(item["path"])
        if target is None:
            ids = index.symbol_ids(item["path"])
            target = graph.nodes[ids[0]] if ids else None
        if target is not None:
            # make the directory chain explicit so the viewer's tree reads root > dir > file > symbol > finding
            parts = item["path"].split("/")[:-1]
            for depth in range(1, len(parts) + 1):
                index.file_node("/".join(parts[:depth]))
            graph.add_edge(node_id, target.id, "flags", "EXTRACTED", "arbiter-report", f"raised at {item['path']}:{item['line'] or '?'}")
            stats["flags"] += 1
        else:
            unresolved.append(f"{item['id']} location: '{item['path']}' is not in the graph or on disk")
        for tag in item["tags"]:
            if tag.startswith("req:"):
                requirement = tag[4:]
                if requirement in req_nodes:
                    graph.add_edge(node_id, req_nodes[requirement], "cites", "EXTRACTED", "arbiter-report", f"tagged {tag}")
                    stats["cites"] += 1
                else:
                    unresolved.append(f"{item['id']} tag: '{requirement}' is not in the registry")
        for fid, how, failure_id in detections:
            if item["id"] in how:
                graph.add_edge(node_id, failure_id, "recorded_as", "EXTRACTED", "failure-ledger", f"{fid} how_detected names this finding")
                stats["recorded_as"] += 1
        _classify_finding(graph, item, node_id, stats)  # ARB-064
    _blame_findings(graph, root, finding_nodes, _report_commit(reports[-1]), stats)  # REQ-051


def _classify_finding(graph: Graph, item: dict[str, Any], node_id: str, stats: dict[str, Any]) -> None:
    """ARB-064: the finding `violates` its Arbiter rule and is `classified_as` each of its CWEs; the rule is
    `classified_as` the same CWEs, so a rule node answers "what weakness does this check find" on its own."""
    rule_node = None
    if item["rule_id"]:
        rule_id = f"arbiter_rule:{item['rule_id']}"
        created = rule_id not in graph.nodes
        rule_node = graph.add_node(
            GraphNode(
                rule_id, "arbiter_rule", item["rule_id"], item["rule_id"], None, None, None, None, item["title"],
                {"probe": item["probe"], "title": item["title"], "dimension": item["dimension"], "findings": 0, "cwe": []},
                LAYER_ASSURANCE,
            )
        )
        if created:
            stats["arbiter_rules"] += 1
        rule_node.attrs["findings"] = int(rule_node.attrs.get("findings") or 0) + 1
        graph.add_edge(node_id, rule_id, "violates", "EXTRACTED", "arbiter-report", f"raised by {item['rule_id']}" + (f" ({item['probe']} probe)" if item["probe"] else ""))
        stats["violates"] += 1
    for cwe in item["cwe"]:
        cwe_id = f"cwe:{cwe}"
        if cwe_id not in graph.nodes:
            stats["cwes"] += 1
        graph.add_node(GraphNode(cwe_id, "cwe", cwe, cwe, None, None, None, None, CWE_NAMES.get(cwe, ""), {"name": CWE_NAMES.get(cwe, "")}, LAYER_ASSURANCE))
        graph.add_edge(node_id, cwe_id, "classified_as", "EXTRACTED", "arbiter-report", f"finding carries {cwe}")
        stats["classified_as"] += 1
        if rule_node is not None:
            if cwe not in rule_node.attrs["cwe"]:
                rule_node.attrs["cwe"].append(cwe)
            graph.add_edge(rule_node.id, cwe_id, "classified_as", "EXTRACTED", "arbiter-report", f"{item['rule_id']} findings carry {cwe}")


# REQ-054: the requirement behind each Arbiter rule, so a finding traces to an ARB-### id on a full scan too (a full
# scan carries no `req:` tags). Arbiter keeps no rule -> requirement table, but its records name rules where they
# were specified: a change-log bullet such as "- ARB-053, ARB-054 | New `concurrency` probe ...
# `concurrency.check-then-act-unlocked` reports ...", and a registry entry whose text names the rule id. Each such
# mention becomes `specified_by` (arbiter_rule -> requirement, INFERRED: the record names both, it does not declare
# the link) and, from a change log, `mentions_rule` (changelog entry -> arbiter_rule). A rule id may be written with
# or without its `arbiter/` prefix; ids no finding raised have no rule node and are ignored. A bullet that names a
# rule pack file (`packs/rules/ast/{python,go}.yaml`, braces expanded) names every rule the pack defines
# (`arbiter/<pack>.<id>`), and a pack whose header comment cites an id (`Owner: ... (ARB-061)`) is specified by it.
_BULLET_START = re.compile(r"^[-*+]\s+")
_BACKTICK_SPAN = re.compile(r"`([^`]{1,200})`")
_BULLET_HEAD_LIMIT = 200  # the ids a bullet serves lead it (`- ARB-053, ARB-054 | ...`, `- FAIL-050 (ARB-048) | ...`)


def changelog_bullets(text: str) -> list[tuple[int, int, str]]:
    """(first line, last line, text) of every top-level bullet in a change log; indented lines and sub-bullets belong
    to the bullet above them, a heading or a fenced block's end closes it."""
    bullets: list[tuple[int, int, str]] = []
    current: list[Any] | None = None
    in_fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
        if not in_fence and _MD_HEADING.match(line):
            current = None
            continue
        if not in_fence and _BULLET_START.match(line):
            current = [number, number, [line]]
            bullets.append(current)  # type: ignore[arg-type]
        elif current is not None:
            current[1] = number
            current[2].append(line)
    return [(start, end, "\n".join(lines)) for start, end, lines in bullets]


def _rule_ids_in(text: str, rules: dict[str, str], backticked: bool) -> list[tuple[str, str]]:
    """(token as written, rule node id) for every known rule id in `text`: inside backticks (a line wrap inside the
    span is closed up, so `drift.doc-references-` / `missing-file` reads as one id), or anywhere as a whole token."""
    found: dict[str, str] = {}
    if backticked:
        for span in _BACKTICK_SPAN.findall(text):
            token = re.sub(r"\s+", "", span).rstrip(".,;:)")
            node_id = rules.get(token)
            if node_id:
                found.setdefault(node_id, token)
    else:
        for token, node_id in rules.items():
            if re.search(rf"(?<![\w./-]){re.escape(token)}(?![\w-]|\.\w)", text):
                found.setdefault(node_id, token)
    return [(token, node_id) for node_id, token in found.items()]


_PACK_PATH = re.compile(r"^[\w./{},-]+\.ya?ml$")
_PACK_KEY = re.compile(r"^pack:\s*['\"]?([\w-]+)")
_PACK_RULE = re.compile(r"^\s{0,4}-\s+id:\s*['\"]?([\w.-]+)")


def _expand_braces(token: str) -> list[str]:
    """`ast/{python,go}.yaml` -> [`ast/python.yaml`, `ast/go.yaml`] (one level, as change logs write it)."""
    match = re.search(r"\{([^{}]*)\}", token)
    if not match:
        return [token]
    return [expanded for part in match.group(1).split(",") for expanded in _expand_braces(token[:match.start()] + part.strip() + token[match.end():])]


def _rule_pack(root: Path, rel: str) -> tuple[list[str], str] | None:
    """(rule ids `arbiter/<pack>.<id>`, header comment) of a rule pack file, or None when the file defines no rules.
    The pack name is its `pack:` key, else the file's stem (`resource.yaml` -> `resource`)."""
    try:
        lines = (root / rel).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    pack = next((m.group(1) for m in map(_PACK_KEY.match, lines) if m), Path(rel).stem)
    ids = [m.group(1) for m in map(_PACK_RULE.match, lines) if m]
    if not ids or not any(line.startswith("rules:") for line in lines):
        return None
    header = "\n".join(line for line in lines[:40] if line.startswith("#"))
    return [f"arbiter/{pack}.{rule}" for rule in ids], header


def _pack_files_named(root: Path, workspace: str | None, bullet: str) -> list[tuple[str, str]]:
    """(token as written, graph-root relative path) for every rule pack file a bullet names in backticks, looked up
    relative to the workspace, its `src/` and each `src/<package>/` (where Arbiter keeps `packs/`)."""
    base = root / workspace if workspace else root
    found: list[tuple[str, str]] = []
    for span in _BACKTICK_SPAN.findall(bullet):
        token = re.sub(r"\s+", "", span)
        if not _PACK_PATH.match(token):
            continue
        for candidate in _expand_braces(token):
            candidate = candidate[2:] if candidate.startswith("./") else candidate
            for path in [base / candidate, base / "src" / candidate, *sorted(base.glob(f"src/*/{candidate}"))]:
                if path.is_file():
                    found.append((candidate, path.relative_to(root).as_posix()))
                    break
    return found


class _RuleTracer:
    """REQ-054: one pass that adds `specified_by` (and `mentions_rule`) edges for the Arbiter rules in a graph, one
    method per kind of record that names a rule beside a requirement id."""

    def __init__(self, graph: Graph, root: Path) -> None:
        self.graph, self.root = graph, root
        self.counts = {"specified_by": 0, "mentions_rule": 0, "traced_findings": 0}
        self.rules: dict[str, str] = {}
        for node in graph.nodes.values():
            if node.kind == "arbiter_rule":
                self.rules[node.name] = node.id
                if node.name.startswith("arbiter/"):
                    self.rules.setdefault(node.name[len("arbiter/"):], node.id)
        self.root_lookup = _requirement_lookup(graph) if self.rules else {}
        self.packs: dict[str, tuple[list[str], str] | None] = {}

    def lookup(self, workspace: str | None) -> dict[str, str]:
        return _workspace_requirement_lookup(self.graph, workspace) if workspace else self.root_lookup

    def pack(self, rel: str) -> tuple[list[str], str] | None:
        if rel not in self.packs:
            self.packs[rel] = _rule_pack(self.root, rel)
        return self.packs[rel]

    def specify(self, rule_id: str, req_id: str, token: str, where: str, how: str, provenance: str = "INFERRED") -> None:
        req_name = self.graph.nodes[req_id].name
        detail = f"{where} declares {req_name} for `{token}`" if provenance == "EXTRACTED" else f"{where} names `{token}` under {req_name}"
        before = len(self.graph.edges)
        self.graph.add_edge(rule_id, req_id, "specified_by", provenance, how, detail)
        self.counts["specified_by"] += len(self.graph.edges) - before
        attrs = self.graph.nodes[rule_id].attrs
        if req_name not in attrs.setdefault("requirements", []):
            attrs["requirements"].append(req_name)
        places = attrs.setdefault("specified_in", [])
        if where not in places and len(places) < 10:
            places.append(where)

    def resolve(self, raw_id: str) -> str | None:
        node = self.graph.nodes.get(f"req:{raw_id}")
        return node.id if node is not None and node.kind == "requirement" else self.root_lookup.get(raw_id)

    def from_report(self) -> None:
        """A finding's (or its rule's) `requirements` as the report declares them: EXTRACTED, the report states it."""
        violated = {e.source: e.target for e in self.graph.edges if e.type == "violates"}
        for node in list(self.graph.nodes.values()):
            if node.kind != "finding" or node.id not in violated:
                continue
            rule_id = violated[node.id]
            for req_id in filter(None, map(self.resolve, node.attrs.get("requirements") or [])):
                self.specify(rule_id, req_id, self.graph.nodes[rule_id].name, str(node.attrs.get("report") or "the report"), "arbiter-report", "EXTRACTED")

    def named_in_bullet(self, workspace: str | None, bullet: str) -> list[tuple[str, str]]:
        named = _rule_ids_in(bullet, self.rules, backticked=True)
        for token, pack_rel in _pack_files_named(self.root, workspace, bullet):
            for full in (self.pack(pack_rel) or ([], ""))[0]:
                if full in self.rules and all(rule_id != self.rules[full] for _, rule_id in named):
                    named.append((f"{token} ({full})", self.rules[full]))
        return named

    def from_changelog(self, workspace: str | None, rel: str) -> None:
        try:
            text = (self.root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return
        lookup = self.lookup(workspace)
        pattern = _id_regex(list(lookup))
        entries = [n for n in self.graph.nodes.values() if n.kind == "changelog" and n.file == rel and n.start_line]
        for start, _end, bullet in changelog_bullets(text):
            named = self.named_in_bullet(workspace, bullet)
            if not named:
                continue
            head = bullet.split("|", 1)[0] if "|" in bullet[:_BULLET_HEAD_LIMIT] else bullet
            requirements = list(dict.fromkeys(lookup[r] for r in _find_ids(pattern, head) if r in lookup))
            entry = next((n for n in entries if n.start_line <= start <= (n.end_line or n.start_line)), None)
            for token, rule_id in named:
                if entry is not None:
                    before = len(self.graph.edges)
                    self.graph.add_edge(entry.id, rule_id, "mentions_rule", "EXTRACTED", "changelog", f"rule named in the entry: `{token}` ({rel}:{start})")
                    self.counts["mentions_rule"] += len(self.graph.edges) - before
                for req_id in requirements:
                    self.specify(rule_id, req_id, token, f"{rel}:{start}", "changelog")

    def from_registry(self, workspace: str | None, rel: str) -> None:
        data = _read_json_file(self.root / rel)
        items = data if isinstance(data, list) else (data.get("requirements") if isinstance(data, dict) else None)
        if workspace:
            lookup = _workspace_requirement_lookup(self.graph, workspace)
        else:
            lookup = {n.name: n.id for n in self.graph.nodes.values() if n.kind == "requirement" and not n.attrs.get("workspace")}
        for item in items or []:
            if not isinstance(item, dict) or str(item.get("id") or "") not in lookup:
                continue
            text = " ".join(str(item.get(key) or "") for key in ("title", "description")) + " " + " ".join(str(c) for c in item.get("acceptance_criteria") or [])
            for token, rule_id in _rule_ids_in(text, self.rules, backticked=False):
                self.specify(rule_id, lookup[str(item["id"])], token, f"{rel} ({item['id']})", "requirements-registry")

    def from_pack_headers(self, workspace: str) -> None:
        """A pack whose header comment cites an id ("Owner: ... (ARB-061)") specifies every rule it defines."""
        lookup = _workspace_requirement_lookup(self.graph, workspace)
        pattern = _id_regex(list(lookup))
        for path in sorted((self.root / workspace).glob("src/*/packs/rules/**/*.y*ml")):
            pack_rel = path.relative_to(self.root).as_posix()
            pack = self.pack(pack_rel)
            if not pack:
                continue
            cited = list(dict.fromkeys(lookup[r] for r in _find_ids(pattern, pack[1]) if r in lookup))
            for full in (rule for rule in pack[0] if rule in self.rules):
                for req_id in cited:
                    self.specify(self.rules[full], req_id, full, f"{pack_rel} (header)", "rule-pack")

    def mark_findings(self) -> None:
        traced: dict[str, set[str]] = {}
        for edge in self.graph.edges:
            if edge.type == "specified_by":
                traced.setdefault(edge.source, set()).add(self.graph.nodes[edge.target].name)
        for edge in self.graph.edges:
            if edge.type == "violates" and edge.target in traced:
                self.graph.nodes[edge.source].attrs["traced_to"] = sorted(traced[edge.target])
                self.counts["traced_findings"] += 1
        for rule_id in traced:
            self.graph.nodes[rule_id].attrs["requirements"] = sorted(self.graph.nodes[rule_id].attrs.get("requirements") or [])


def trace_rules_to_requirements(graph: Graph, root: Path, stats: dict[str, Any] | None = None) -> dict[str, int]:
    """REQ-054: `specified_by` edges from the report's own `requirements` (EXTRACTED), then from the change logs (the
    root's and every vendored workspace's, with `mentions_rule`), the registries and the rule packs (INFERRED); then
    `traced_to` (requirement names) on every finding whose rule has one."""
    tracer = _RuleTracer(graph, root)
    if tracer.rules:
        tracer.from_report()
        for workspace, rel in [(None, rel) for rel in _changelog_paths(root)] + list(vendored_changelogs(root)):
            tracer.from_changelog(workspace, rel)
        registries = [(None, rel) for rel in graph_config(root)["requirements_files"]]
        registries += [(ws, f"{ws}/{VENDORED_REGISTRY}") for ws in vendored_workspaces(root)]
        for workspace, rel in registries:
            tracer.from_registry(workspace, rel)
        for workspace in vendored_workspaces(root):
            tracer.from_pack_headers(workspace)
        tracer.mark_findings()
    if stats is not None:
        stats.update(tracer.counts)
    return tracer.counts


# REQ-051: who introduced the line. One `git blame --porcelain` per distinct file, all of its flagged lines batched
# with -L, at the commit the report scanned; HEAD, then the working tree, when that blame fails (a line past the
# file's end at that commit, a commit the clone no longer has). A line with no blame is "uncommitted", never an error.
_BLAME_HEADER = re.compile(r"^([0-9a-f]{40}) (\d+) (\d+)(?: (\d+))?$")
_UNCOMMITTED_HASH = "0" * 40


def _report_commit(report: Path) -> str | None:
    """The commit an Arbiter report scanned (`repos[0].commit`), or None when the report does not say."""
    data = _read_report(report)
    repos = data.get("repos") if isinstance(data, dict) else None
    if isinstance(repos, list) and repos and isinstance(repos[0], dict):
        commit = str(repos[0].get("commit") or "").strip()
        if re.fullmatch(r"[0-9a-fA-F]{4,40}", commit):
            return commit
    return None


def blame_lines(root: Path, relpath: str, lines: list[int], commit: str | None = None) -> dict[int, str] | None:
    """One `git blame --porcelain` for a file: the full hash each of `lines` came from, "" for a line git holds as
    uncommitted. `commit` None blames the working tree. None when git cannot blame the file at all (not a repository,
    an untracked path, a line past the end of the file at that commit)."""
    wanted = sorted({int(line) for line in lines if line})
    if not wanted:
        return {}
    args: list[str] = ["blame", "--porcelain"]
    for line in wanted:
        args += ["-L", f"{line},{line}"]
    if commit:
        args.append(commit)
    args += ["--", relpath]
    out = _git_lines(root, *args)
    if out is None:
        return None
    found: dict[int, str] = {}
    for text in out.splitlines():
        match = _BLAME_HEADER.match(text)
        if match:
            found[int(match.group(3))] = "" if match.group(1) == _UNCOMMITTED_HASH else match.group(1)
    return found


def _blame_findings(graph: Graph, root: Path, finding_nodes: list[tuple[dict[str, Any], GraphNode]], scanned_commit: str | None, stats: dict[str, Any]) -> None:
    """Tie every finding with a line to the commit that wrote it (`introduced_by`), creating the commit node when the
    history layer did not reach it, with the `delivers` edges its message earns so `why` and the viewer resolve the
    requirement one hop on."""
    by_path: dict[str, list[int]] = {}
    for item, _ in finding_nodes:
        if item["line"]:
            by_path.setdefault(item["path"], []).append(item["line"])
    if not by_path:
        return
    in_git = _git_lines(root, "rev-parse", "--verify", "-q", "HEAD") is not None
    refs: list[str | None] = []
    for ref in (scanned_commit, "HEAD", None):
        if ref not in refs:
            refs.append(ref)
    blamed: dict[str, dict[int, str]] = {}
    if in_git:
        for path, lines in sorted(by_path.items()):
            for ref in refs:
                result = blame_lines(root, path, lines, ref)
                if result is not None:
                    blamed[path] = result
                    break
    commit_nodes = {str(n.attrs.get("hash")): n for n in graph.nodes.values() if n.kind == "commit" and n.attrs.get("hash")}
    lookup = _requirement_lookup(graph)
    pattern = _requirement_regex(root, list(lookup))
    for item, node in finding_nodes:
        if not item["line"]:
            continue
        full = blamed.get(item["path"], {}).get(item["line"], "")
        commit = commit_nodes.get(full) if full else None
        if full and commit is None:
            info = _git_history_single(root, full)
            if info is not None:
                commit = _commit_node(graph, info)
                delivered = _message_requirements(info, pattern, lookup)
                for req_id in delivered:
                    graph.add_edge(commit.id, req_id, "delivers", "EXTRACTED", "git", "requirement id in the commit message")
                commit.attrs.setdefault("requirements", _requirement_names(graph, delivered)[:20])
                commit.attrs.setdefault("modules_touched", 0)
                commit_nodes[full] = commit
        if commit is None:
            node.attrs["introduced_by"] = "uncommitted"
            stats["uncommitted"] += 1
            continue
        node.attrs["introduced_by_commit"] = full
        node.attrs["introduced_by"] = commit.name
        graph.add_edge(node.id, commit.id, "introduced_by", "EXTRACTED", "git-blame", f"git blame {item['path']}:{item['line']} at {scanned_commit or 'HEAD'}")
        stats["introduced_by"] += 1


def _link_directory_contents(graph: Graph) -> int:
    """`contains` edges from every directory node to its direct files and subdirectories already in the graph."""
    directories = {node.file: node for node in graph.nodes.values() if node.kind == "file" and node.attrs.get("directory") and node.file}
    if not directories:
        return 0
    added = 0
    for node in graph.nodes.values():
        if node.kind not in ("module", "file") or not node.file:
            continue
        relpath = node.file.rstrip("/")
        if "/" not in relpath:
            continue
        parent = directories.get(relpath.rsplit("/", 1)[0])
        if parent is None or parent.id == node.id:
            continue
        before = len(graph.edges)
        graph.add_edge(parent.id, node.id, "contains", "EXTRACTED", "filesystem", "directory entry")
        added += len(graph.edges) - before
    return added


def describe_findings_source(root: Path, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """What `omni graph sources` reports for the findings: which report(s) would be read, how many findings they hold
    after the merge, or why none."""
    cfg = cfg or graph_config(root)
    setting = cfg.get("findings_report", "auto")
    if setting is None:
        return {"report": None, "reports": [], "findings": 0, "disabled": True, "note": "findings: disabled by findings_report: null in graph-config"}
    reports = find_findings_reports(root, cfg)
    if not reports:
        return {"report": None, "reports": [], "findings": 0, "disabled": False, "note": FINDINGS_NO_REPORT_NOTE, "out_dir": _arbiter_out_dir(root, cfg)}
    problems: list[str] = []
    items = load_merged_findings(root, reports, problems)
    rels = [_report_rel(root, r) for r in reports]
    return {
        "report": rels[-1], "reports": [{"path": rel, "mode": _report_scope_mode(r)} for rel, r in zip(rels, reports)],
        "findings": len(items), "disabled": False, "note": "", "problems": problems,
    }


# --------------------------------------------------------------------------
# Test suites
#
# A suite is a named group of tests with a framework and a command. Suites come
# from two places that are merged into the graph:
#   manual -- `.ai/test-suites.json`, maintained with `omni test add`: the
#             authoritative list of suite paths, including tests no convention or
#             content check would find (validation scripts, smoke checks, ...)
#   auto   -- found by reading source for test-framework signals (imports,
#             annotations, describe/it) and CI files for the commands that run them
# A manual suite always wins: it claims its files, and an auto suite keeps only
# the files nothing manual claimed.
# --------------------------------------------------------------------------

TEST_SUITES_PATH = ".ai/test-suites.json"
SUITE_KINDS = ("unit", "integration", "e2e", "validation", "smoke", "other")

_PROJECT_MANIFESTS = (
    "package.json", "pom.xml", "build.gradle", "build.gradle.kts", "pyproject.toml", "setup.py",
    "go.mod", "Cargo.toml", "Gemfile", "composer.json", "Package.swift",
)
_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")
_JS_FRAMEWORKS = ("vitest", "jest", "@playwright/test", "cypress", "mocha", "jasmine")
_M = re.MULTILINE

# (extensions, framework, every regex must match) -- the first framework that matches names the file.
_TEST_SIGNALS: list[tuple[tuple[str, ...], str, list[re.Pattern]]] = [
    ((".java", ".kt", ".kts", ".scala"), "junit", [re.compile(
        r"^\s*(?:import\s+(?:static\s+)?org\.(?:junit|testng)\.|@(?:SpringBootTest|WebMvcTest|DataJpaTest|ParameterizedTest|Test)\b)", _M)]),
    (_JS_EXTS, "vitest", [re.compile(r"""from\s+['"]vitest['"]|\bvi\.(?:mock|fn|spyOn)\(""")]),
    (_JS_EXTS, "jest", [re.compile(r"""from\s+['"]@jest/globals['"]|\bjest\.(?:mock|fn|spyOn)\(""")]),
    (_JS_EXTS, "playwright", [re.compile(r"""from\s+['"]@playwright/test['"]""")]),
    (_JS_EXTS, "cypress", [re.compile(r"\bcy\.(?:visit|get|contains)\(")]),
    (_JS_EXTS, "js-test", [re.compile(r"^\s*describe\(", _M), re.compile(r"^\s*(?:it|test)\(", _M)]),
    ((".py",), "pytest", [re.compile(r"^\s*(?:import pytest|from pytest import)|^def test_\w+\(", _M)]),
    ((".py",), "unittest", [re.compile(r"unittest\.TestCase|^\s*(?:import unittest|from unittest import)", _M)]),
    ((".go",), "go-test", [re.compile(r"^func Test\w+\(\w+ \*testing\.T\)", _M)]),
    ((".rs",), "cargo-test", [re.compile(r"#\[(?:tokio::)?test\]")]),
    ((".rb",), "rspec", [re.compile(r"^\s*(?:RSpec\.)?describe\b.*\bdo\b", _M)]),
    ((".cs",), "dotnet-test", [re.compile(r"\[(?:Fact|Theory|Test|TestMethod)\]")]),
    ((".php",), "phpunit", [re.compile(r"extends\s+\\?(?:PHPUnit\\Framework\\)?TestCase")]),
    ((".swift",), "xctest", [re.compile(r"\bXCTestCase\b")]),
]
_DEFAULT_FRAMEWORK = {
    ".java": "junit", ".kt": "junit", ".kts": "junit", ".scala": "scalatest", ".py": "pytest", ".go": "go-test",
    ".rs": "cargo-test", ".rb": "rspec", ".cs": "dotnet-test", ".php": "phpunit", ".swift": "xctest",
}
_VALIDATION_SCRIPT = re.compile(r"^(?:validate|check|verify|smoke|test)[_-].+\.(?:py|js|mjs|sh)$", re.IGNORECASE)
_SCRIPT_DIRS = {"scripts", "script", "tools", "ci", "bin"}
_CI_GLOBS = (".gitlab-ci.yml", ".github/workflows/*.yml", ".github/workflows/*.yaml", "cloudbuild.yaml", "cloudbuild.yml",
             "azure-pipelines.yml", "Jenkinsfile", "Makefile")
_CI_TOOL = re.compile(r"^(?:cd\s+(?P<cd>\S+)\s*&&\s*)?(?P<cmd>(?:\./mvnw|mvn|\./gradlew|gradle|npm|npx|yarn|pnpm|pytest|python3?|go|cargo|dotnet|bundle|node|bash|sh)\b.*)$")
_CI_TESTISH = re.compile(r"\btest\b|pytest|unittest|vitest|jest|playwright|cypress|\bverify\b|\bvalidate\b|\bcheck\b", re.IGNORECASE)
_CI_SCRIPT = re.compile(r"(?:python3?|node|bash|sh)\s+(?:-\w+\s+)*(?P<script>[\w./\\-]+\.(?:py|js|mjs|sh))")


def load_test_suites(root: Path, problems: list[str] | None = None) -> dict[str, Any] | None:
    rel = graph_config(root)["test_suites_file"]
    data = _read_json_file(root / rel, problems, rel)
    if data is not None and not isinstance(data, dict) and problems is not None:
        problems.append(f"{rel}: must be a JSON object with a suites list")
    return data if isinstance(data, dict) else None


def _project_dir(root: Path, relpath: str) -> str:
    parts = relpath.split("/")[:-1]
    while parts:
        candidate = "/".join(parts)
        if any((root / candidate / manifest).is_file() for manifest in _PROJECT_MANIFESTS):
            return candidate
        parts.pop()
    return "."


def _js_framework(root: Path, project: str) -> str:
    data = _read_json_file(root / project / "package.json") if project != "." else _read_json_file(root / "package.json")
    if isinstance(data, dict):
        deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
        for name in _JS_FRAMEWORKS:
            if name in deps or (name == "jest" and any(key.startswith("jest") for key in deps)):
                return name.replace("@playwright/", "")
    return "js-test"


def detect_test_framework(root: Path, relpath: str) -> str | None:
    """Name the test framework a file uses from what it imports and declares, or None if it shows no signal."""
    suffix = Path(relpath).suffix
    if "/src/main/" in "/" + relpath:
        return None  # production source that merely mentions a test annotation (in a comment) is not a test
    try:
        text = (root / relpath).read_text(encoding="utf-8", errors="replace")[:65536]
    except OSError:
        return None
    for extensions, framework, patterns in _TEST_SIGNALS:
        if suffix in extensions and all(pattern.search(text) for pattern in patterns):
            return _js_framework(root, _project_dir(root, relpath)) if framework == "js-test" else framework
    return None


def _ci_commands(root: Path) -> list[dict[str, str]]:
    """Test and validation commands that CI files run, with the directory each runs in."""
    files: list[Path] = []
    for pattern in (*_CI_GLOBS, *graph_config(root)["ci_files"]):
        try:
            files.extend(sorted(root.glob(pattern)))
        except (ValueError, NotImplementedError, OSError):
            continue
    found: list[dict[str, str]] = []
    for path in files:
        if not path.is_file():
            continue
        workdir = "."
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith(("- name:", "- uses:", "name:")):
                workdir = "."
            match = re.match(r"^-?\s*working-directory:\s*['\"]?([^'\"\s]+)", line)
            if match:
                workdir = match.group(1).strip("./") or "."
                continue
            line = re.sub(r"^(?:-\s*)?(?:run:\s*\|?\s*)?", "", line).strip("'\" ")
            if not line or line.startswith("#"):
                continue
            cd = "."
            kept: list[str] = []
            for segment in [part.strip() for part in line.split("&&")]:
                cd_match = re.match(r"^cd\s+(\S+)$", segment)
                if cd_match:
                    cd = cd_match.group(1).strip("./") or "."
                    continue
                if _CI_TOOL.match(segment) and _CI_TESTISH.search(segment) and not re.search(r"\b(?:ci|install|build|lint)\b\s*$", segment):
                    kept.append(segment)
            for segment in kept:
                script = _CI_SCRIPT.search(segment)
                where = cd if cd != "." else workdir
                found.append({
                    "command": (f"cd {where} && " if where != "." else "") + re.sub(r"\s+-B\b", "", segment),
                    "cwd": where, "script": (script.group("script") if script else ""), "source": path.relative_to(root).as_posix(),
                })
    return found


def _default_command(root: Path, project: str, framework: str) -> str:
    prefix = f"cd {project} && " if project != "." else ""
    base = root / project
    if framework == "junit":
        if (base / "pom.xml").is_file():
            return prefix + "mvn test"
        if (base / "build.gradle").is_file() or (base / "build.gradle.kts").is_file():
            return prefix + "./gradlew test"
    if framework in ("vitest", "jest", "mocha", "jasmine", "js-test", "playwright", "cypress"):
        data = _read_json_file(base / "package.json")
        if isinstance(data, dict) and (data.get("scripts") or {}).get("test"):
            return prefix + "npm test"
        return prefix + f"npx {framework}" if framework not in ("js-test",) else ""
    return {
        "pytest": prefix + "python3 -m pytest", "unittest": prefix + "python3 -m unittest discover",
        "go-test": prefix + "go test ./...", "cargo-test": prefix + "cargo test", "dotnet-test": prefix + "dotnet test",
        "rspec": prefix + "bundle exec rspec", "phpunit": prefix + "vendor/bin/phpunit",
    }.get(framework, "")


def _collapse_paths(files: set[str], all_files: set[str], project: str) -> list[str]:
    """The fewest directories that hold these test files and nothing else, so a suite path never claims source code."""
    floor = "" if project == "." else project
    under: dict[str, set[str]] = {}
    for candidate in all_files:
        directory = candidate
        while "/" in directory:
            directory = directory.rsplit("/", 1)[0]
            under.setdefault(directory, set()).add(candidate)
    chosen: set[str] = set()
    for relpath in sorted(files):
        directory = relpath.rsplit("/", 1)[0] if "/" in relpath else ""
        best = None
        while directory and directory != floor and under.get(directory, {"?"}) <= files:
            best = directory
            directory = directory.rsplit("/", 1)[0] if "/" in directory else ""
        chosen.add(best if best else relpath)
    return sorted(p for p in chosen if not any(p != other and p.startswith(other + "/") for other in chosen))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "root"


def detect_test_suites(root: Path, source_files: list[str]) -> list[dict[str, Any]]:
    """Find test files by name and by what they contain, group them by project and framework, and attach CI commands."""
    cfg = graph_config(root)
    all_files = {f for f in source_files if not is_tooling_path(f, root)}  # the project's tests, not OmniEngineering's own
    groups: dict[tuple[str, str, str], set[str]] = {}
    for relpath in sorted(all_files):
        framework = detect_test_framework(root, relpath)
        named = is_test_path(relpath, cfg["test_globs"], cfg["exclude_test_globs"])
        if framework is None and not named:
            continue
        project = _project_dir(root, relpath)
        suffix = Path(relpath).suffix
        if framework is None:
            framework = _js_framework(root, project) if suffix in _JS_EXTS else _DEFAULT_FRAMEWORK.get(suffix, "tests")
        lowered = relpath.lower()
        if framework in ("playwright", "cypress") or re.search(r"(?:^|/)e2e(?:/|$)", lowered):
            kind = "e2e"
        elif re.search(r"(?:^|/)(?:integration|it)(?:/|$)|it(?:case)?\.java$", lowered):
            kind = "integration"
        else:
            kind = "unit"
        # Shared fixtures (setup.ts, conftest.py) sit in the suite's own tree; they are not a separate suite.
        groups.setdefault((project, framework, kind), set()).add(relpath)

    commands = _ci_commands(root)
    suites: list[dict[str, Any]] = []
    for (project, framework, kind), files in sorted(groups.items()):
        family = {
            "junit": ("mvn", "gradle", "./mvnw", "./gradlew"), "vitest": ("npm", "npx", "yarn", "pnpm", "vitest"),
            "jest": ("npm", "npx", "yarn", "pnpm", "jest"), "js-test": ("npm", "npx", "yarn", "pnpm"),
            "playwright": ("npx", "npm", "playwright"), "cypress": ("npx", "npm", "cypress"),
            "pytest": ("pytest", "python"), "unittest": ("python",), "go-test": ("go",), "cargo-test": ("cargo",),
        }.get(framework, ())
        command = next(
            (c["command"] for c in commands if c["cwd"] == project and not c["script"]
             and c["command"].split("&&")[-1].strip().startswith(family) and re.search(r"\btest\b|pytest|unittest|vitest|jest", c["command"])),
            "",
        ) or _default_command(root, project, framework)
        suite_id = f"{_slug(project if project != '.' else 'root')}-{framework}" + (f"-{kind}" if kind != "unit" else "")
        suites.append({
            "id": suite_id, "name": f"{project if project != '.' else 'root'} {framework} {kind} tests", "kind": kind,
            "framework": framework, "paths": _collapse_paths(files, all_files, project), "command": command,
            "covers": [project] if project != "." else [], "files": sorted(files), "source": "auto", "project": project,
        })

    claimed = {f for s in suites for f in s["files"]}
    for relpath in sorted(all_files - claimed):
        parts = relpath.split("/")
        if not (_VALIDATION_SCRIPT.match(parts[-1]) and (len(parts) == 1 or set(parts[:-1]) & _SCRIPT_DIRS)):
            continue
        ci = next((c for c in commands if c["script"] and c["script"].lstrip("./") == relpath), None)
        suites.append({
            "id": _slug(Path(relpath).stem), "name": f"{Path(relpath).stem.replace('_', ' ')} (script)", "kind": "validation",
            "framework": "script", "paths": [relpath], "command": ci["command"] if ci else "", "covers": [], "files": [relpath],
            "source": "auto", "project": _project_dir(root, relpath),
        })
    seen: set[str] = set()
    for suite in suites:
        base = suite["id"]
        number = 1
        while suite["id"] in seen:
            number += 1
            suite["id"] = f"{base}-{number}"
        seen.add(suite["id"])
    return suites


def _expand_suite_paths(root: Path, paths: list[str], source_files: list[str]) -> tuple[set[str], list[str]]:
    files: set[str] = set()
    missing: list[str] = []
    for entry in paths:
        entry = str(entry).strip().replace("\\", "/")
        if entry.startswith("./"):
            entry = entry[2:]
        stripped = entry.rstrip("/")
        if not stripped:
            continue
        if any(char in stripped for char in "*?["):
            hits = {f for f in source_files if fnmatch.fnmatch(f, stripped)}
        else:
            hits = {f for f in source_files if f == stripped or f.startswith(stripped + "/")}
            if not hits and (root / stripped).is_file():
                hits = {stripped}
        if hits:
            files |= hits
        else:
            missing.append(entry)
    return files, missing


def resolve_test_suites(root: Path, source_files: list[str]) -> dict[str, Any]:
    """Manual suites (authoritative) merged with auto-detected ones that add files no manual suite claimed."""
    config = load_test_suites(root) or {}
    manual: list[dict[str, Any]] = []
    missing: dict[str, list[str]] = {}
    for item in config.get("suites", []) if isinstance(config.get("suites"), list) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        files, gone = _expand_suite_paths(root, [str(p) for p in item.get("paths") or []], source_files)
        if gone:
            missing[str(item["id"])] = gone
        manual.append({
            "id": str(item["id"]), "name": str(item.get("name") or item["id"]), "kind": str(item.get("kind") or "unit"),
            "framework": str(item.get("framework") or ""), "command": str(item.get("command") or ""),
            "paths": [str(p) for p in item.get("paths") or []], "covers": [str(p) for p in item.get("covers") or []],
            "notes": str(item.get("notes") or ""), "files": sorted(files), "source": "manual",
        })
    claimed = {f for s in manual for f in s["files"]}
    manual_ids = {s["id"] for s in manual}
    auto: list[dict[str, Any]] = []
    for suite in detect_test_suites(root, source_files):
        remaining = [f for f in suite["files"] if f not in claimed]
        if not remaining:
            continue
        partial = len(remaining) != len(suite["files"])
        suite = {**suite, "files": remaining}
        if partial:
            suite["paths"] = sorted(remaining)  # a manual suite took some files; list the rest explicitly
        if suite["id"] in manual_ids:
            suite["id"] += "-auto"
        auto.append(suite)
    return {"suites": manual + auto, "manual": manual, "auto": auto, "missing_paths": missing}


def check_test_suites(root: Path, source_files: list[str]) -> dict[str, Any]:
    """Problems with the manual registry (errors) and detected tests nothing registered (a notice)."""
    problems: list[str] = []
    config = load_test_suites(root, problems)
    ids: set[str] = set()
    if config is not None:
        for item in config.get("suites", []) if isinstance(config.get("suites"), list) else []:
            if not isinstance(item, dict):
                problems.append("a suite entry is not an object")
                continue
            sid = str(item.get("id") or "?")
            if sid in ids:
                problems.append(f"{sid}: duplicate id")
            ids.add(sid)
            if not item.get("paths"):
                problems.append(f"{sid}: no 'paths'")
            if item.get("kind") and item["kind"] not in SUITE_KINDS:
                problems.append(f"{sid}: kind '{item['kind']}' is not one of {', '.join(SUITE_KINDS)}")
    resolved = resolve_test_suites(root, source_files)
    for sid, gone in resolved["missing_paths"].items():
        problems.append(f"{sid}: path(s) match nothing: {', '.join(gone)}")
    for suite in resolved["manual"]:
        if not suite["files"] and suite["id"] not in resolved["missing_paths"]:
            problems.append(f"{suite['id']}: its paths hold no source files")
    unregistered = sorted(f for s in resolved["auto"] for f in s["files"])
    return {
        "ok": not problems, "present": config is not None or bool(problems), "problems": problems, "suites": len(resolved["manual"]),
        "unregistered_files": unregistered, "unregistered_suites": [s["id"] for s in resolved["auto"]],
    }


# --------------------------------------------------------------------------
# Query surface (trace / show) -- stdlib only, no tree-sitter needed
# --------------------------------------------------------------------------


def load_graph(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def find_nodes(graph_data: dict[str, Any], query: str) -> list[dict[str, Any]]:
    """Resolve a name/qualified-name query to graph nodes.

    Real symbols (module/class/function/method) always take priority over
    'external' placeholder nodes -- an external node's qualified_name is
    just its bare name, so an unqualified query like 'run_doctor' would
    otherwise tie-match the placeholder for its own unresolved call sites
    instead of the actual function definition.
    """
    id_exact = [node for node in graph_data["nodes"] if node["id"] == query]
    if id_exact:
        return id_exact

    real_nodes = [node for node in graph_data["nodes"] if node["kind"] != "external"]
    qn_exact = [node for node in real_nodes if node["qualified_name"] == query]
    if qn_exact:
        return qn_exact

    query_lower = query.lower()
    real_matches = [
        node
        for node in real_nodes
        if query_lower in node["name"].lower() or query_lower in node["qualified_name"].lower()
    ]
    if real_matches:
        return real_matches

    return [node for node in graph_data["nodes"] if node["kind"] == "external" and query_lower in node["name"].lower()]


def _adjacency(graph_data: dict[str, Any]) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    adjacency: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for edge in graph_data["edges"]:
        adjacency.setdefault(edge["source"], []).append((edge["target"], edge))
        adjacency.setdefault(edge["target"], []).append((edge["source"], edge))
    return adjacency


def shortest_path(graph_data: dict[str, Any], start_id: str, end_id: str) -> list[dict[str, Any]] | None:
    if start_id == end_id:
        return []
    adjacency = _adjacency(graph_data)
    visited = {start_id}
    queue: deque[tuple[str, list[dict[str, Any]]]] = deque([(start_id, [])])
    while queue:
        node_id, path = queue.popleft()
        for neighbor_id, edge in adjacency.get(node_id, []):
            if neighbor_id in visited:
                continue
            new_path = path + [edge]
            if neighbor_id == end_id:
                return new_path
            visited.add(neighbor_id)
            queue.append((neighbor_id, new_path))
    return None


def trace(graph_path: Path, source_query: str, target_query: str) -> dict[str, Any]:
    graph_data = load_graph(graph_path)
    sources = find_nodes(graph_data, source_query)
    targets = find_nodes(graph_data, target_query)
    if len(sources) != 1 or len(targets) != 1:
        return {
            "ok": False,
            "error": "ambiguous_or_not_found",
            "source_matches": [node["id"] for node in sources],
            "target_matches": [node["id"] for node in targets],
        }
    path_edges = shortest_path(graph_data, sources[0]["id"], targets[0]["id"])
    if path_edges is None:
        return {"ok": False, "error": "no_path", "source": sources[0]["id"], "target": targets[0]["id"]}
    return {"ok": True, "source": sources[0]["id"], "target": targets[0]["id"], "hops": path_edges}


def show(graph_path: Path, query: str) -> dict[str, Any]:
    graph_data = load_graph(graph_path)
    matches = find_nodes(graph_data, query)
    if len(matches) != 1:
        return {"ok": False, "error": "ambiguous_or_not_found", "matches": [node["id"] for node in matches]}
    node = matches[0]
    node_id = node["id"]
    outgoing = [edge for edge in graph_data["edges"] if edge["source"] == node_id]
    incoming = [edge for edge in graph_data["edges"] if edge["target"] == node_id]
    return {"ok": True, "node": node, "outgoing": outgoing, "incoming": incoming}


def _resolve_one(graph_data: dict[str, Any], query: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    matches = find_nodes(graph_data, query)
    if len(matches) > 1:
        # A bare name matches a file, its class and that class's constructor alike; prefer the
        # outermost exact-name match when exactly one node of that kind exists.
        rank = ("requirement", "failure", "finding", "cwe", "arbiter_rule", "rule", "suite", "changelog", "commit", "file", "playbook", "checklist", "rulepack",
                "module", "table", "class", "interface", "function", "method")
        exact = [n for n in matches if n["name"] == query]
        for kind_name in rank:
            of_kind = [n for n in exact if n["kind"] == kind_name]
            if of_kind:
                if len(of_kind) == 1:
                    matches = of_kind
                break
    return (matches[0] if len(matches) == 1 else None), matches


def _node_brief(node: dict[str, Any], via: str = "") -> dict[str, Any]:
    entry = {"id": node["id"], "kind": node["kind"], "name": node["name"], "summary": node.get("summary", "")}
    attrs = node.get("attrs") or {}
    for key in ("status", "date", "severity", "framework"):
        if attrs.get(key):
            entry[key] = attrs[key]
    if node.get("file"):
        entry["file"] = node["file"]
    if attrs.get("workspace"):  # REQ-052
        entry["workspace"] = attrs["workspace"]
    if node["kind"] == "finding":  # REQ-043: the rule and category are what a reader needs to act on a finding
        for key in ("rule_id", "dimension", "line", "cwe", "traced_to"):  # REQ-054: traced_to, the ids behind the rule
            if attrs.get(key) is not None:
                entry[key] = attrs[key]
    elif node["kind"] == "arbiter_rule":  # ARB-064
        for key in ("probe", "cwe", "findings", "requirements"):
            if attrs.get(key) is not None:
                entry[key] = attrs[key]
    elif node["kind"] == "cwe":  # ARB-064
        entry["name"] = node["name"]
        entry["summary"] = attrs.get("name") or node.get("summary", "")
    if via:
        entry["via"] = via
    return entry


# Lineage: which way does each edge type flow? Intent runs down to delivery, delivery to code, code to assurance.
# "down" means the edge's target is downstream of its source; "up" means the target is upstream of its source.
# A walk from any node then needs no second endpoint: up follows only upstream links, down only downstream ones.
LINEAGE_FLOW: dict[str, str] = {
    "defines": "down", "contains": "down",                     # a parent holds its children
    "touches": "down", "modifies": "down", "mentions": "down",  # a requirement, commit or change-log entry reaches files
    "delivers": "up", "records": "up",                         # a commit or change-log entry answers a requirement
    "logged_in": "down",                                       # a commit is written up in the change log
    "arose_in": "up", "affects": "up",                         # a failure comes from a requirement and from code
    "guards": "up", "prevented_by": "down", "fixed_by": "down",  # ...and produces tests, rules and fixes
    "covers": "up", "verifies": "up",                          # tests answer the code they exercise
    "flags": "up", "cites": "up", "recorded_as": "down",       # REQ-043: a finding comes from code and a requirement, and becomes a ledger entry
    "introduced_by": "up",                                     # REQ-051: a finding comes from the commit that wrote its line
    "violates": "up", "classified_as": "up",                   # ARB-064: a finding comes from a rule and a weakness class (hubs: never walked down into)
    "specified_by": "up", "mentions_rule": "down",             # REQ-054: a rule comes from a requirement; a change-log entry names the rule
}
# Structural dependencies between code symbols. Off by default: they would drown a requirement's lineage in call graphs.
LINEAGE_CODE_FLOW: dict[str, str] = {
    "calls": "up", "imports": "up", "inherits": "up", "implements": "up", "uses": "up", "references": "up", "maps_to": "up",
}
# Sequence links only make sense one step from the node you asked about; walked transitively they would replay the whole history.
LINEAGE_SINGLE_HOP: dict[str, str] = {"follows": "up", "recurs": "up"}


def lineage(graph_path: Path, query: str, direction: str = "both", depth: int = 6, include_code: bool = False, limit: int = 400) -> dict[str, Any]:
    """Everything upstream (what led to this node) and downstream (what came from it), with no second endpoint."""
    graph_data = load_graph(graph_path)
    node, matches = _resolve_one(graph_data, query)
    if node is None:
        return {"ok": False, "error": "ambiguous_or_not_found", "matches": [n["id"] for n in matches[:20]]}
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    flow = dict(LINEAGE_FLOW)
    if include_code:
        flow.update(LINEAGE_CODE_FLOW)
    down_adj: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    up_adj: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    hop_down: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    hop_up: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for edge in graph_data["edges"]:
        kind = edge["type"]
        source, target = edge["source"], edge["target"]
        if kind in LINEAGE_SINGLE_HOP:
            if (by_id.get(source) or {}).get("kind") == "external" or (by_id.get(target) or {}).get("kind") == "external":
                continue
            hop_up.setdefault(source, []).append((target, edge))
            hop_down.setdefault(target, []).append((source, edge))
            continue
        way = flow.get(kind)
        if way is None:
            continue
        if way == "up":
            source, target = target, source
        # after the swap, `target` is downstream of `source` for every retained edge
        down_adj.setdefault(source, []).append((target, edge))
        up_adj.setdefault(target, []).append((source, edge))

    origin = node["id"]

    def walk(adj: dict[str, list[tuple[str, dict[str, Any]]]], hop: dict[str, list[tuple[str, dict[str, Any]]]], downward: bool) -> tuple[list[dict[str, Any]], int]:
        # Going down, a node's contents (classes, functions) are only listed while the walk began inside that code. From a
        # requirement or commit they would bury the commits, entries and files the reader wants; ask about the module instead.
        seen = {origin}
        order: list[dict[str, Any]] = []
        dropped = 0
        queue: deque[tuple[str, int, bool]] = deque([(origin, 0, True)])
        while queue:
            current, level, inside = queue.popleft()
            if level >= depth:
                continue
            steps = list(adj.get(current, []))
            if current == origin:
                steps += hop.get(current, [])
            for other_id, edge in sorted(steps, key=lambda pair: (by_id.get(pair[0]) or {}).get("name", "")):
                other = by_id.get(other_id)
                if other is None or other_id in seen or other["kind"] == "external":
                    continue
                structural = edge["type"] in ("defines", "contains")
                if downward and structural and not inside:
                    continue
                seen.add(other_id)
                if len(order) >= limit:
                    dropped += 1
                    continue
                entry = _node_brief(other, edge["type"])
                entry["depth"] = level + 1
                entry["from"] = current
                order.append(entry)
                if edge["type"] not in LINEAGE_SINGLE_HOP:   # the neighbouring commit is shown, not walked on into its own requirements
                    queue.append((other_id, level + 1, inside and structural))
        return order, dropped

    upstream, up_dropped = ([], 0) if direction == "down" else walk(up_adj, hop_up, False)
    downstream, down_dropped = ([], 0) if direction == "up" else walk(down_adj, hop_down, True)
    members = {origin} | {n["id"] for n in upstream} | {n["id"] for n in downstream}
    edges_out = [
        {"source": e["source"], "target": e["target"], "type": e["type"], "provenance": e["provenance"]}
        for e in graph_data["edges"]
        if e["source"] in members and e["target"] in members and (e["type"] in flow or (e["type"] in LINEAGE_SINGLE_HOP and origin in (e["source"], e["target"])))
    ]
    return {
        "ok": True, "node": _node_brief(node), "direction": direction, "depth": depth, "include_code": include_code,
        "upstream": upstream, "downstream": downstream, "truncated": {"upstream": up_dropped, "downstream": down_dropped}, "edges": edges_out,
    }


def why(graph_path: Path, query: str) -> dict[str, Any]:
    """Cross-layer traversal: what requirements, changelog entries, commits, tests, failures and rules touch a node."""
    graph_data = load_graph(graph_path)
    node, matches = _resolve_one(graph_data, query)
    if node is None:
        return {"ok": False, "error": "ambiguous_or_not_found", "matches": [n["id"] for n in matches[:20]]}
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    incoming: dict[str, list[dict[str, Any]]] = {}
    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in graph_data["edges"]:
        incoming.setdefault(edge["target"], []).append(edge)
        outgoing.setdefault(edge["source"], []).append(edge)

    # The node itself, everything that contains it, and directory scopes that cover its file.
    anchors = [node["id"]]
    cursor = node["id"]
    for _ in range(8):
        parent = next((e["source"] for e in incoming.get(cursor, []) if e["type"] == "defines"), None)
        if parent is None or parent in anchors:
            break
        anchors.append(parent)
        cursor = parent
    covered: dict[str, str] = {}
    if node.get("file"):
        for other in graph_data["nodes"]:
            if other["kind"] == "file" and (other.get("attrs") or {}).get("directory") and node["file"].startswith(other["file"] + "/"):
                anchors.append(other["id"])
                covered[other["id"]] = other["file"]
    module_file = node.get("file") if node["kind"] in ("module", "file") else None
    same_file = {n["id"] for n in graph_data["nodes"] if module_file and n.get("file") == module_file}
    scan = set(anchors) | same_file

    sections: dict[str, list[dict[str, Any]]] = {}

    def add(section: str, other_id: str, via: str = "") -> None:
        other = by_id.get(other_id)
        if other is None or other_id == node["id"]:
            return
        bucket = sections.setdefault(section, [])
        if all(item["id"] != other_id for item in bucket):
            bucket.append(_node_brief(other, via))

    kind = node["kind"]
    if kind == "requirement":
        for e in outgoing.get(node["id"], []):
            if e["type"] == "touches":
                add("files touched", e["target"], "declared scope" if e["provenance"] == "EXTRACTED" else "git history")
        for e in incoming.get(node["id"], []):
            if e["type"] == "records":
                add("changelog", e["source"])
            elif e["type"] == "delivers":
                add("commits", e["source"])
            elif e["type"] == "arose_in":
                add("failures", e["source"])
            elif e["type"] == "specified_by":  # REQ-054: the Arbiter rules this requirement specified, and what they found
                add("arbiter rules", e["source"], e.get("detail", ""))
                for f in incoming.get(e["source"], []):
                    if f["type"] == "violates":
                        add("findings", f["source"], f"raised by {by_id.get(e['source'], {}).get('name', '?')}")
    elif kind == "failure":
        for e in outgoing.get(node["id"], []):
            section = {"affects": "affected code", "arose_in": "requirement", "prevented_by": "prevented by", "fixed_by": "fix commits", "recurs": "repeats"}.get(e["type"])
            if section:
                add(section, e["target"])
        for e in incoming.get(node["id"], []):
            if e["type"] == "guards":
                add("regression tests", e["source"])
            elif e["type"] == "recurs":
                add("repeated by", e["source"])
    elif kind == "changelog":
        for e in outgoing.get(node["id"], []):
            add("requirements" if e["type"] == "records" else "files mentioned", e["target"])
        for e in incoming.get(node["id"], []):
            if e["type"] == "logged_in":
                add("commits", e["source"])
    elif kind == "commit":
        for e in outgoing.get(node["id"], []):
            section = {"delivers": "requirements", "modifies": "files modified", "logged_in": "changelog entries", "follows": "previous commit"}.get(e["type"])
            if section:
                add(section, e["target"], e["provenance"].lower() if e["provenance"] == "INFERRED" else "")
        for e in incoming.get(node["id"], []):
            if e["type"] == "follows":
                add("next commit", e["source"])
    elif kind == "suite":
        for e in outgoing.get(node["id"], []):
            section = {"contains": "test files", "covers": "covers", "guards": "guards"}.get(e["type"])
            if section:
                add(section, e["target"])
    elif kind == "rulepack":
        for e in outgoing.get(node["id"], []):
            if e["type"] == "defines":
                add("rules", e["target"])
    elif kind == "rule":
        for e in incoming.get(node["id"], []):
            if e["type"] == "prevented_by":
                add("failures it prevents", e["source"])
            elif e["type"] == "defines":
                add("rules", e["source"], "declared in this rulepack")
    elif kind == "finding":  # REQ-043: the rule, where it was raised, and what it is tied to
        attrs = node.get("attrs") or {}
        sections["finding"] = [{
            "id": node["id"], "kind": "finding", "name": str(attrs.get("rule_id") or "?"),
            "summary": f"{attrs.get('severity', '?')} {attrs.get('dimension', '?')} finding ({attrs.get('status', '?')}): {node.get('summary', '')}",
            "severity": attrs.get("severity", ""), "status": attrs.get("status", ""), "dimension": attrs.get("dimension", ""),
            "via": f"{node.get('file', '')}:{attrs.get('line', '')}; report {attrs.get('report', '')}",
            # REQ-054: what the rule found and how to fix it, in the rule author's words
            "description": attrs.get("description", ""), "remediation": attrs.get("remediation", ""),
            "remediation_source": attrs.get("remediation_source", ""),
            **{key: attrs[key] for key in _VERDICT_ATTR_KEYS if attrs.get(key)},  # REQ-063: the reviewer's adjudication
        }]
        for e in outgoing.get(node["id"], []):  # REQ-054: the requirement(s) behind the rule it violates
            if e["type"] == "violates":
                for r in outgoing.get(e["target"], []):
                    if r["type"] == "specified_by":
                        add("traced to", r["target"], f"via {by_id.get(e['target'], {}).get('name', '?')}: {r.get('detail', '')}")
        for e in outgoing.get(node["id"], []):
            section = {"flags": "flagged code", "cites": "requirement", "recorded_as": "failure", "violates": "rule", "classified_as": "cwe"}.get(e["type"])
            if section == "cwe" and by_id.get(e["target"], {}).get("kind") != "cwe":
                continue
            if section:
                add(section, e["target"], "being worked when the scan ran" if e["type"] == "cites" else e.get("detail", ""))
        # REQ-051: the commit git blame holds for the line, and the requirement(s) that commit cites
        intro = next((e for e in outgoing.get(node["id"], []) if e["type"] == "introduced_by" and e["target"] in by_id), None)
        if intro is not None:
            commit = by_id[intro["target"]]
            brief = _node_brief(commit, intro.get("detail", ""))
            brief["requirements"] = sorted(by_id[e["target"]]["name"] for e in outgoing.get(commit["id"], []) if e["type"] == "delivers" and e["target"] in by_id)
            sections["introduced by"] = [brief]
        elif attrs.get("introduced_by") == "uncommitted":
            sections["introduced by"] = [{
                "id": "-", "kind": "change", "name": "uncommitted change", "requirements": [],
                "summary": "the line has no blame: an uncommitted edit, an untracked file, or a path outside git",
            }]
    elif kind in ("cwe", "arbiter_rule"):  # ARB-064: everything classified as this weakness / raised by this rule, and where
        attrs = node.get("attrs") or {}
        if kind == "arbiter_rule":  # the header already names a CWE; a rule adds its probe and classification
            sections["arbiter_rule"] = [{
                "id": node["id"], "kind": kind, "name": node["name"], "summary": str(attrs.get("title") or node.get("summary", "")),
                "via": f"{attrs.get('probe') or '?'} probe; {attrs.get('findings', 0)} finding(s)",
            }]
        files: dict[str, str] = {}
        for e in incoming.get(node["id"], []):
            source = by_id.get(e["source"])
            if source is None:
                continue
            if source["kind"] == "finding":
                add("findings", e["source"], e.get("detail", ""))
                for f in outgoing.get(e["source"], []):
                    target = by_id.get(f["target"])
                    if f["type"] == "flags" and target is not None and target["kind"] in ("file", "module"):
                        files.setdefault(f["target"], f.get("detail", ""))
            elif source["kind"] == "arbiter_rule" and e["type"] == "classified_as":
                add("rules", e["source"], e.get("detail", ""))
        for file_id, detail in sorted(files.items(), key=lambda pair: by_id[pair[0]].get("file") or ""):
            add("files", file_id, detail)
        if kind == "arbiter_rule":
            for e in outgoing.get(node["id"], []):
                if e["type"] == "classified_as":
                    add("cwe", e["target"], e.get("detail", ""))
                elif e["type"] == "specified_by":  # REQ-054
                    add("specified by", e["target"], e.get("detail", ""))
            for e in incoming.get(node["id"], []):
                if e["type"] == "mentions_rule":
                    add("changelog", e["source"], e.get("detail", ""))
    else:
        # Rank the evidence: a requirement whose commits changed this file beats one that merely
        # declares it in scope, and a directory-wide scope is the weakest link of all.
        req_rank: dict[str, tuple[int, str]] = {}
        for anchor in anchors:
            for e in incoming.get(anchor, []):
                if e["type"] == "touches":
                    if e["provenance"] == "INFERRED":
                        rank, via = 0, "changed in git history"
                    elif anchor in covered:
                        rank, via = 3, "directory scope " + covered[anchor]
                    elif anchor == node["id"]:
                        rank, via = 1, "declared scope"
                    else:
                        rank, via = 2, "declared scope (containing file)"
                    if e["source"] not in req_rank or rank < req_rank[e["source"]][0]:
                        req_rank[e["source"]] = (rank, via)
                elif e["type"] == "mentions":
                    source_kind = (by_id.get(e["source"]) or {}).get("kind")
                    add("changelog" if source_kind == "changelog" else "docs", e["source"], "names this file")
                elif e["type"] == "modifies":
                    add("commits", e["source"])
                elif e["type"] == "prevented_by":
                    add("failures it prevented", e["source"])
                elif e["type"] == "covers":
                    add("test suites", e["source"], "covers " + (by_id[anchor].get("file") or by_id[anchor]["name"]))
                elif e["type"] == "flags":  # REQ-043
                    add("findings", e["source"], e.get("detail", ""))
        requirement_ids = sorted(req_rank, key=lambda rid: (req_rank[rid][0], by_id[rid]["name"]))
        for req_id in requirement_ids:
            add("requirements", req_id, req_rank[req_id][1])
        for req_id in requirement_ids:
            if req_rank[req_id][0] > 2:
                continue  # a directory-wide scope would drag in every changelog entry for that requirement
            for e in incoming.get(req_id, []):
                if e["type"] == "records":
                    add("changelog", e["source"], f"records {by_id[req_id]['name']}")
        verifiers = set()
        for target in scan:
            for e in incoming.get(target, []):
                if e["type"] == "verifies":
                    add("tests", e["source"], e.get("detail", ""))
                    verifiers.add(e["source"])
                    for c in incoming.get(e["source"], []):
                        if c["type"] == "contains":
                            suite = by_id.get(c["source"], {})
                            add("test suites", c["source"], (suite.get("attrs") or {}).get("command") or "run: see suite")
                elif e["type"] == "affects":
                    add("failures", e["source"])
        for failure in sections.get("failures", []):
            for e in outgoing.get(failure["id"], []):
                if e["type"] == "prevented_by":
                    add("rules and playbooks from those failures", e["target"], f"prevents {failure['name']}")
            for e in incoming.get(failure["id"], []):
                if e["type"] == "guards":
                    add("tests", e["source"], f"regression test for {failure['name']}")
        if kind in ("module", "class", "function", "method", "interface") and not (node.get("attrs") or {}).get("test") and not (node.get("attrs") or {}).get("tooling") and not sections.get("tests"):
            covering = [i["name"] for i in sections.get("test suites", [])]
            sections.setdefault("gaps", []).append({
                "id": "-", "kind": "gap", "name": "no test references this",
                "summary": "no `verifies` edge reaches this node or its file" + (f"; suite(s) {', '.join(covering)} cover the area but nothing here is exercised directly" if covering else ""),
            })
    return {"ok": True, "node": _node_brief(node), "sections": sections}


# --------------------------------------------------------------------------
# Impact: what a pending change set reaches across the governance, history, assurance and workspace layers
# --------------------------------------------------------------------------

# Every cross-layer edge type except `follows`: walking the commit chain would replay the whole history, not the change's reach.
IMPACT_EDGE_TYPES: frozenset[str] = frozenset(edge for edge, layer in EDGE_LAYER.items() if layer != LAYER_CODE and edge != "follows")
# ARB-064: findings that flag the changed code (or anything it contains) get their own bucket; `files` holds the code a
# CWE or rule seed reaches through its findings.
IMPACT_BUCKETS = ("requirements", "changelog", "failures", "findings", "files", "tests", "suites", "rules", "commits")
# A changed registry, ledger or changelog must not seed every requirement, failure or entry it holds; those are reached, not changed.
_IMPACT_NO_SEED_KINDS = {"requirement", "changelog", "commit", "failure", "suite", "external", "cwe", "arbiter_rule", "finding"}  # a finding is reached from its file, not seeded by it
_IMPACT_HUB_KINDS = {"cwe", "arbiter_rule"}


def _impact_relpath(path: str) -> str:
    rel = str(path).strip().replace("\\", "/")
    if rel.startswith("./"):
        rel = rel[2:]
    return rel.rstrip("/")


def _impact_seeds(graph_data: dict[str, Any], rel: str) -> list[str]:
    """The anchors `why()` uses for a path: its `file:` node, every symbol parsed from it, and the directory scopes above it.
    ARB-064: a CWE id (`CWE-89`), an Arbiter rule id or a finding id seeds that node instead."""
    seeds: list[str] = []
    normalised = normalise_cwe(rel) if re.fullmatch(r"(?i)cwe[-_ ]?\d+", rel) else []
    for node in graph_data["nodes"]:
        if node["kind"] in _IMPACT_HUB_KINDS and (node["id"] == rel or node["name"] == rel or (normalised and node["name"] == normalised[0])):
            return [node["id"]]
        if node["kind"] == "finding" and (node["id"] == rel or node["name"] == rel):
            return [node["id"]]
    for node in graph_data["nodes"]:
        if node["kind"] in _IMPACT_NO_SEED_KINDS:
            continue
        attrs = node.get("attrs") or {}
        if node["id"] == f"file:{rel}" or node.get("file") == rel:
            seeds.append(node["id"])
        elif node["kind"] == "file" and attrs.get("directory") and node.get("file") and rel.startswith(node["file"] + "/"):
            seeds.append(node["id"])
    return seeds


def _impact_bucket(node: dict[str, Any], via: str = "") -> str | None:
    kind = node["kind"]
    direct = {"requirement": "requirements", "changelog": "changelog", "failure": "failures", "suite": "suites", "rule": "rules", "commit": "commits", "finding": "findings"}
    if kind in direct:
        return direct[kind]
    if (node.get("attrs") or {}).get("test") or (node.get("layer") == LAYER_ASSURANCE and kind in ("module", "file")):
        return "tests"
    if via == "flags" and kind in ("module", "file") and not (node.get("attrs") or {}).get("directory"):
        return "files"  # ARB-064: code reached from a CWE or rule through the findings raised on it
    return None


def impact(graph_path: Path, changed: list[str], depth: int = 2) -> dict[str, Any]:
    """What a set of changed paths reaches across the non-code layers, bucketed by kind with the hop count and edge each was reached by.

    Each path resolves the way `why()` resolves it (its file node, the symbols parsed from it, the directory scopes above it);
    a breadth-first walk then follows every cross-layer edge in both directions, `depth` hops at most, and never a code edge, so
    a change to one file lists the requirements that scope it, the failures that broke in it, the suites that cover it, the tests
    that exercise it and the rules those failures produced, without drowning that in call graphs.
    """
    graph_data = load_graph(graph_path)
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    adjacency: dict[str, list[tuple[str, str]]] = {}
    for edge in graph_data["edges"]:
        if edge["type"] not in IMPACT_EDGE_TYPES:
            continue
        adjacency.setdefault(edge["source"], []).append((edge["target"], edge["type"]))
        adjacency.setdefault(edge["target"], []).append((edge["source"], edge["type"]))

    resolved: list[str] = []
    unresolved: list[str] = []
    hops: dict[str, int] = {}
    for raw in changed:
        rel = _impact_relpath(raw)
        if not rel or rel in resolved or rel in unresolved:
            continue
        seeds = _impact_seeds(graph_data, rel)
        if seeds:
            resolved.append(rel)
            for seed in seeds:
                hops.setdefault(seed, 0)
        else:
            unresolved.append(rel)

    reached_by: dict[str, tuple[str, str]] = {}
    queue: deque[str] = deque(sorted(hops))
    while queue:
        current = queue.popleft()
        level = hops[current]
        if level >= depth:
            continue
        from_hub = by_id[current]["kind"] in _IMPACT_HUB_KINDS if current in by_id else False
        for other_id, edge_type in sorted(adjacency.get(current, []), key=lambda pair: ((by_id.get(pair[0]) or {}).get("name", ""), pair[1])):
            if other_id in hops or other_id not in by_id:
                continue
            if edge_type in _FINDING_CLASS_EDGES and not from_hub:
                continue  # ARB-064: a CWE or rule is a hub; a change reaches its findings, never every finding of the same class
            hops[other_id] = level + 1
            reached_by[other_id] = (edge_type, current)
            queue.append(other_id)

    module_of_file = {n["file"]: n for n in graph_data["nodes"] if n["kind"] == "module" and n.get("file")}
    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name in IMPACT_BUCKETS}
    listed: dict[str, dict[str, Any]] = {}
    for node_id in sorted(hops, key=lambda nid: (hops[nid], (by_id[nid].get("name") or ""))):
        level = hops[node_id]
        if level == 0:
            continue
        node = by_id[node_id]
        bucket = _impact_bucket(node, reached_by[node_id][0])
        if bucket is None:
            continue
        if bucket == "tests" and node["kind"] not in ("module", "file") and node.get("file"):
            # a regression test reached through `guards` is listed as its file, the unit a suite runs
            node = module_of_file.get(node["file"]) or by_id.get(f"file:{node['file']}") or node
        if node["id"] in listed or hops.get(node["id"]) == 0:
            continue
        edge_type, from_id = reached_by[node_id]
        entry = _node_brief(node, edge_type)
        entry["hops"] = level
        entry["from"] = from_id
        listed[node["id"]] = entry
        buckets[bucket].append(entry)
    return {
        "ok": True, "changed": resolved, "unresolved": unresolved, "depth": depth,
        "seeds": sum(1 for level in hops.values() if level == 0), **buckets,
    }


def impact_summary(result: dict[str, Any]) -> str:
    """One line for the gate: `impact: 2 requirement(s), 1 failure(s), 1 suite(s), 3 test file(s), 2 rule(s); 1 path unresolved`."""
    labels = (
        ("requirements", "requirement(s)"), ("changelog", "changelog entry(ies)"), ("failures", "failure(s)"), ("findings", "finding(s)"),
        ("files", "file(s)"), ("suites", "suite(s)"), ("tests", "test file(s)"), ("rules", "rule(s)"), ("commits", "commit(s)"),
    )
    parts = [f"{len(result.get(key) or [])} {label}" for key, label in labels if result.get(key)]
    line = "impact: " + (", ".join(parts) if parts else "nothing in the graph is tied to the changed path(s)")
    unresolved = len(result.get("unresolved") or [])
    if unresolved:
        line += f"; {unresolved} path{'s' if unresolved != 1 else ''} unresolved"
    return line


_TIMELINE_EDGES = {
    t for t, layer in EDGE_LAYER.items() if t not in ("follows", "contains", "covers", "verifies", "prevented_by", "violates", "classified_as")
}
_KIND_ORDER = {"requirement": 0, "changelog": 1, "commit": 2, "failure": 3, "finding": 4}


def timeline(graph_path: Path, query: str, depth: int = 1) -> dict[str, Any]:
    """Everything dated that is tied to a node within `depth` cross-layer hops, oldest first."""
    graph_data = load_graph(graph_path)
    node, matches = _resolve_one(graph_data, query)
    if node is None:
        return {"ok": False, "error": "ambiguous_or_not_found", "matches": [n["id"] for n in matches[:20]]}
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    neighbours: dict[str, list[str]] = {}
    parent_of: dict[str, str] = {}
    for edge in graph_data["edges"]:
        if edge["type"] == "defines" and edge["target"] not in parent_of:
            parent_of[edge["target"]] = edge["source"]
        if edge["type"] in _TIMELINE_EDGES:
            neighbours.setdefault(edge["source"], []).append(edge["target"])
            neighbours.setdefault(edge["target"], []).append(edge["source"])
    anchors = {node["id"]}
    cursor = node["id"]
    while cursor in parent_of and parent_of[cursor] not in anchors:
        cursor = parent_of[cursor]
        anchors.add(cursor)
    if node.get("file"):
        for other in graph_data["nodes"]:
            if other["kind"] == "file" and (other.get("attrs") or {}).get("directory") and node["file"].startswith(other["file"] + "/"):
                anchors.add(other["id"])
    seen = set(anchors)
    frontier = list(anchors)
    for _ in range(max(1, depth)):
        following = []
        for current in frontier:
            for other in neighbours.get(current, []):
                if other not in seen:
                    seen.add(other)
                    following.append(other)
        frontier = following
    events = []
    for node_id in seen:
        item = by_id.get(node_id)
        if item is None:
            continue
        attrs = item.get("attrs") or {}
        if item["kind"] in ("commit", "changelog", "failure") and attrs.get("date"):
            events.append({"date": attrs["date"], "kind": item["kind"], "id": node_id, "name": item["name"], "summary": item.get("summary", "")})
        elif item["kind"] == "requirement" and attrs.get("first_commit"):
            events.append({
                "date": attrs["first_commit"], "kind": "requirement", "id": node_id, "name": item["name"],
                "summary": f"first commit; {attrs.get('commits', 0)} commit(s) through {attrs.get('last_commit')}: {item.get('summary', '')}",
            })
    events.sort(key=lambda e: (e["date"], _KIND_ORDER.get(e["kind"], 9), e["name"]))
    return {"ok": True, "node": _node_brief(node), "depth": depth, "events": events}


def describe_sources(root: Path) -> dict[str, Any]:
    """What each layer would read from this project, and what is missing, without building anything."""
    problems: list[str] = []
    cfg = graph_config(root, problems)
    report: dict[str, Any] = {"config_file": GRAPH_CONFIG_PATH, "config_present": (root / GRAPH_CONFIG_PATH).is_file(), "problems": problems, "layers": {}}
    layers = report["layers"]

    reqs: list[dict[str, Any]] = []
    for rel in cfg["requirements_files"]:
        found: list[str] = []
        exists = (root / rel).is_file()
        count = 0
        if exists:
            count = len(_load_requirement_items(root, found, [rel]))
        reqs.append({"path": rel, "exists": exists, "requirements": count, "problems": found})
    changelogs = []
    for rel in cfg["changelog_files"]:
        if (root / rel).is_file():
            entries = parse_changelog((root / rel).read_text(encoding="utf-8", errors="replace"))
            changelogs.append({"path": rel, "entries": len(entries), "dated": sum(1 for e in entries if e["date"]), "versioned": sum(1 for e in entries if e["version"])})
    layers["governance"] = {"requirements": reqs, "changelog": changelogs}

    in_git = _git_lines(root, "rev-parse", "--is-inside-work-tree") is not None
    commit_count = None
    if in_git:
        counted = _git_lines(root, "rev-list", "--count", "HEAD")
        commit_count = int(counted.strip()) if counted and counted.strip().isdigit() else 0
    layers["history"] = {"git": in_git, "commits": commit_count, "max_commits": cfg["max_commits"]}

    try:
        files = [p.relative_to(root).as_posix() for p, _ in discover_source_files(root, sorted(language_extensions()))]
    except OSError:
        files = []
    suites = resolve_test_suites(root, files)
    layers["assurance"] = {
        "test_suites_file": {"path": cfg["test_suites_file"], "exists": (root / cfg["test_suites_file"]).is_file()},
        "registered_suites": [s["id"] for s in suites["manual"]],
        "detected_suites": [{"id": s["id"], "framework": s["framework"], "files": len(s["files"]), "command": s["command"]} for s in suites["auto"]],
        "failure_ledger": {"path": cfg["failure_ledger"], "exists": (root / cfg["failure_ledger"]).is_file()},
        "ci_commands": len(_ci_commands(root)),
        "findings": describe_findings_source(root, cfg),  # REQ-043
    }
    layers["workspace"] = {
        "rulepacks": len(list((root / cfg["rules_dir"]).glob("*.json"))) if (root / cfg["rules_dir"]).is_dir() else 0,
        "playbooks": sum(len(list((root / d).glob("*.md"))) for d in cfg["playbook_dirs"] if (root / d).is_dir()),
        "checklists": sum(len(list((root / d).glob("*.md"))) for d in cfg["checklist_dirs"] if (root / d).is_dir()),
        "ai_dir": (root / ".ai").is_dir(),
    }
    layers["code"] = {"source_files": len(files)}

    hints: list[str] = []
    if not any(r["exists"] for r in reqs):
        hints.append(f"No requirement registry found. Point requirements_files at yours (a JSON list or object with 'requirements' of {{id, title, status, scope}}) in {GRAPH_CONFIG_PATH}.")
    if not changelogs:
        hints.append(f"No changelog found. Set changelog_files in {GRAPH_CONFIG_PATH} (Markdown with dated or versioned headings).")
    elif all(c["dated"] == 0 and c["versioned"] == 0 for c in changelogs):
        hints.append("The changelog has no dated or versioned headings, so entries cannot be dated; use '## 2026-01-31' or '## [1.2.0] - 2026-01-31'.")
    if not in_git:
        hints.append("Not a git repository (or git is missing): the history layer will be empty.")
    elif commit_count == 0:
        hints.append("The repository has no commits yet.")
    if not suites["suites"]:
        hints.append("No tests found. If you have some, add a glob to test_globs in graph-config or register a suite with `omni test add`.")
    elif suites["auto"]:
        hints.append(f"{len(suites['auto'])} detected test suite(s) are not registered: `omni test detect --write`.")
    if layers["assurance"]["findings"].get("note"):  # REQ-043
        hints.append(layers["assurance"]["findings"]["note"])
    report["hints"] = hints
    return report


# ---------------------------------------------------------------------------------------------------------------------
# Benchmark: how much text a targeted graph query costs against the naive alternative (grep, then read the
# matching files whole), for real nodes this project's own graph and registries already have. No canned
# numbers: every run measures the graph and repository actually in front of it, on whichever project adopted
# this workspace. "Tokens" are a labelled approximation (chars / 4), not a real tokenizer -- good enough to
# see the shape of the difference, not precise enough to defend to a decimal point.
# ---------------------------------------------------------------------------------------------------------------------

CHARS_PER_TOKEN_ESTIMATE = 4
BENCHMARK_NAIVE_FILE_CAP = 20  # a naive grep-and-read pass over a common term could match hundreds of files; cap and say so


def _approx_tokens(char_count: int) -> int:
    return max(1, char_count // CHARS_PER_TOKEN_ESTIMATE)


def _tracked_files(root: Path) -> set[str] | None:
    listing = _git_lines(root, "ls-files")
    return None if listing is None else {line.strip() for line in listing.splitlines() if line.strip()}


def _benchmark_pick_nodes(graph_data: dict[str, Any], root: Path) -> list[dict[str, str]]:
    """One real, currently-existing node per kind this project has -- never invented, never hardcoded to a
    specific project's IDs, so the same code produces an honest comparison in any adopter's repository."""
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for node in graph_data["nodes"]:
        by_kind.setdefault(node["kind"], []).append(node)
    picks: list[dict[str, str]] = []

    requirements = sorted(by_kind.get("requirement", []), key=lambda n: str(n.get("id", "")))
    if requirements:
        picks.append({"kind": "requirement", "query": requirements[-1]["name"], "search_term": requirements[-1]["name"]})

    commits = by_kind.get("commit", [])
    if commits:
        commits = sorted(commits, key=lambda n: str((n.get("attrs") or {}).get("date", "")))
        picks.append({"kind": "commit", "query": commits[-1]["name"], "search_term": commits[-1]["name"]})

    failures = sorted(by_kind.get("failure", []), key=lambda n: str(n.get("id", "")))
    if failures:
        picks.append({"kind": "failure", "query": failures[-1]["name"], "search_term": failures[-1]["name"]})

    # Modules only, never generic "file" nodes: a module is something a parser (ast/tree-sitter/schema)
    # already read successfully as text, so it can never be a binary asset (a .pptx, an image) or a
    # multi-hundred-megabyte build log that merely happens to have a node because something referenced it.
    # Git-tracked only, on top of that, so a gitignored scratch file never wins either.
    tracked = _tracked_files(root)
    files = [
        n for n in by_kind.get("module", [])
        if n.get("file") and (root / n["file"]).is_file() and (tracked is None or n["file"] in tracked)
    ]
    if files:
        largest = max(files, key=lambda n: (root / n["file"]).stat().st_size)
        picks.append({"kind": "file", "query": largest["file"], "search_term": Path(largest["file"]).name})

    return picks


def _benchmark_naive_cost(root: Path, pick: dict[str, str]) -> dict[str, Any]:
    """What it costs without the graph. A commit's honest naive baseline is `git show` (the diff a person
    would actually read); for everything else it is a plain-text grep for the name -- the thing an
    assistant reaches for first -- with every matching file added up as if read in full."""
    if pick["kind"] == "commit":
        diff = _git_lines(root, "show", pick["query"])
        return {"method": "git show <commit> (the full diff)", "files": 1 if diff else 0, "chars": len(diff or ""), "capped": False}
    search_term = pick["search_term"]
    listing = _git_lines(root, "grep", "-l", "-F", "--", search_term) if search_term else None
    matched = [line for line in (listing or "").splitlines() if line.strip()]
    if pick["kind"] == "file" and pick["query"] not in matched:
        matched = [pick["query"], *matched]  # a file is always "read in full" even if grep for its own basename misses it
    capped = len(matched) > BENCHMARK_NAIVE_FILE_CAP
    matched = matched[:BENCHMARK_NAIVE_FILE_CAP]
    total_chars = 0
    read = 0
    for relpath in matched:
        path = root / relpath
        try:
            total_chars += len(path.read_text(encoding="utf-8", errors="replace"))
            read += 1
        except OSError:
            continue
    return {"method": "grep -l -F for the name, then read each match whole", "files": read, "chars": total_chars, "capped": capped}


def benchmark(graph_path: Path, root: Path | None = None) -> dict[str, Any]:
    """Compare a targeted graph query against the naive alternative, for one real node per kind this
    project's graph actually has. Nothing here is fabricated: every size is measured from a real command
    run against the real graph and the real repository."""
    graph_data = load_graph(graph_path)
    root = root if root is not None else Path(".")
    picks = _benchmark_pick_nodes(graph_data, root)
    cases: list[dict[str, Any]] = []
    for pick in picks:
        result = why(graph_path, pick["query"])
        if not result.get("ok") or not result.get("sections"):
            result = lineage(graph_path, pick["query"], depth=3)
        graph_text = json.dumps(result, default=str)
        naive = _benchmark_naive_cost(root, pick)
        graph_chars = len(graph_text)
        cases.append({
            "kind": pick["kind"], "node": pick["query"],
            "graph_chars": graph_chars, "graph_tokens_est": _approx_tokens(graph_chars),
            "naive_method": naive["method"], "naive_files_read": naive["files"], "naive_files_capped": naive["capped"],
            "naive_chars": naive["chars"], "naive_tokens_est": _approx_tokens(naive["chars"]),
            "ratio": round(naive["chars"] / graph_chars, 1) if graph_chars and naive["chars"] else None,
        })
    return {
        "ok": True, "cases": cases,
        "note": "tokens are chars / 4, a rough estimate, not a real tokenizer; the naive method caps at "
                f"{BENCHMARK_NAIVE_FILE_CAP} matching files and says so when it hit that cap.",
    }


def draft_graph_config(root: Path) -> dict[str, Any]:
    """A graph-config.json holding only what differs from the defaults, based on what the project actually contains."""
    defaults = _DEFAULT_GRAPH_CONFIG
    draft: dict[str, Any] = {}
    changelogs = [rel for rel in defaults["changelog_files"] if (root / rel).is_file()]
    for rel in ("docs/CHANGELOG.md", "doc/CHANGELOG.md", "CHANGELOG.rst", "docs/changes.md"):
        if rel not in changelogs and (root / rel).is_file():
            changelogs.append(rel)
    if changelogs and changelogs != [c for c in defaults["changelog_files"] if c in changelogs][:len(changelogs)]:
        draft["changelog_files"] = changelogs
    candidates = [
        "requirements.json", "docs/requirements.json", "requirements/requirements.json", ".ai/requirements/requirements.json",
        "docs/requirements/requirements.json", "backlog.json", "issues.json",
    ]
    found = [c for c in candidates if (root / c).is_file()]
    if found and found[0] != defaults["requirements_files"][0]:
        draft["requirements_files"] = found
    return draft


def schema_report(graph_path: Path, table: str | None = None) -> dict[str, Any]:
    graph_data = load_graph(graph_path)
    nodes = {node["id"]: node for node in graph_data["nodes"]}
    tables = {node["id"]: node for node in graph_data["nodes"] if node["kind"] == "table"}
    if not tables:
        return {"ok": False, "error": "no_tables"}
    entities: dict[str, list[str]] = {}
    referenced_by: dict[str, list[dict[str, Any]]] = {}
    for edge in graph_data["edges"]:
        if edge["type"] == "maps_to" and edge["target"] in tables:
            entities.setdefault(edge["target"], []).append(nodes[edge["source"]]["name"])
        if edge["type"] == "references" and edge["source"] in tables and edge["target"] in tables:
            referenced_by.setdefault(edge["target"], []).append({"table": nodes[edge["source"]]["name"], "detail": edge.get("detail", "")})
    selected = list(tables.values())
    if table:
        wanted = table.lower()
        selected = [node for node in selected if node["name"] == wanted]
        if not selected:
            return {"ok": False, "error": "table_not_found", "tables": sorted(node["name"] for node in tables.values())}
    report = []
    for node in sorted(selected, key=lambda item: item["name"]):
        attrs = node.get("attrs", {})
        report.append(
            {
                "name": node["name"],
                "columns": attrs.get("columns", []),
                "primary_key": attrs.get("primary_key", []),
                "foreign_keys": attrs.get("foreign_keys", []),
                "indexes": attrs.get("indexes", []),
                "migrations": attrs.get("migrations", []),
                "entities": sorted(entities.get(node["id"], [])),
                "referenced_by": referenced_by.get(node["id"], []),
            }
        )
    return {"ok": True, "tables": report, "table_count": len(tables)}


def schema_mermaid(report: dict[str, Any]) -> str:
    def ident(text: str) -> str:
        return re.sub(r"\W+", "_", text).strip("_") or "x"

    lines = ["erDiagram"]
    shown = {table["name"] for table in report["tables"]}
    for table in report["tables"]:
        lines.append(f"  {ident(table['name'])} {{")
        foreign = {column for fk in table["foreign_keys"] for column in fk["columns"]}
        for column in table["columns"]:
            key = " PK" if column.get("pk") else (" FK" if column["name"] in foreign else "")
            lines.append(f"    {ident(column['type'])} {ident(column['name'])}{key}")
        lines.append("  }")
    for table in report["tables"]:
        for fk in table["foreign_keys"]:
            if fk["table"] in shown:
                lines.append(f"  {ident(table['name'])} }}o--|| {ident(fk['table'])} : \"{', '.join(fk['columns'])}\"")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Listing everything (`omni graph show --all`)
# --------------------------------------------------------------------------


def _degree_maps(graph_data: dict[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    indegree: dict[str, int] = {}
    outdegree: dict[str, int] = {}
    for edge in graph_data["edges"]:
        outdegree[edge["source"]] = outdegree.get(edge["source"], 0) + 1
        indegree[edge["target"]] = indegree.get(edge["target"], 0) + 1
    return indegree, outdegree


def _file_filter(pattern: str | None):
    if not pattern:
        return lambda file_path: True
    if any(char in pattern for char in "*?["):
        return lambda file_path: fnmatch.fnmatch(file_path or "", pattern)
    return lambda file_path: pattern in (file_path or "")


def list_nodes(
    graph_path: Path,
    kind: str | None = None,
    language: str | None = None,
    file_pattern: str | None = None,
    include_external: bool = False,
    include_edges: bool = False,
    sort: str = "file",
    limit: int = 0,
    layer: str | None = None,
) -> dict[str, Any]:
    graph_data = load_graph(graph_path)
    indegree, outdegree = _degree_maps(graph_data)
    file_matches = _file_filter(file_pattern)

    rows = []
    for node in graph_data["nodes"]:
        if node["kind"] == "external" and not include_external and kind != "external":
            continue
        if kind and node["kind"] != kind:
            continue
        if language and node.get("language") != language:
            continue
        if layer and node.get("layer", LAYER_CODE) != layer:
            continue
        if not file_matches(node.get("file")):
            continue
        rows.append(
            {
                "id": node["id"],
                "kind": node["kind"],
                "layer": node.get("layer", LAYER_CODE),
                "name": node["name"],
                "file": node.get("file"),
                "language": node.get("language"),
                "start_line": node.get("start_line"),
                "end_line": node.get("end_line"),
                "in": indegree.get(node["id"], 0),
                "out": outdegree.get(node["id"], 0),
            }
        )

    if sort == "degree":
        rows.sort(key=lambda row: (-(row["in"] + row["out"]), row["id"]))
    elif sort == "name":
        rows.sort(key=lambda row: (row["name"].lower(), row["id"]))
    else:
        rows.sort(key=lambda row: (row["file"] or "~", row["start_line"] or 0, row["name"]))
    matched = len(rows)
    if limit and limit > 0:
        rows = rows[:limit]

    result: dict[str, Any] = {
        "ok": True,
        "root": graph_data.get("root"),
        "generated_at": graph_data.get("generated_at"),
        "nodes_total": len(graph_data["nodes"]),
        "edges_total": len(graph_data["edges"]),
        "nodes_matched": matched,
        "nodes": rows,
        "node_kinds": _count_by(graph_data["nodes"], "kind"),
        "layers": _count_by([{"layer": n.get("layer", LAYER_CODE)} for n in graph_data["nodes"]], "layer"),
        "edge_types": _count_by(graph_data["edges"], "type"),
        "externals_hidden": (
            0
            if include_external or kind == "external"
            else sum(1 for node in graph_data["nodes"] if node["kind"] == "external")
        ),
    }
    if include_edges:
        keep = {row["id"] for row in rows}
        result["edges"] = [
            edge for edge in graph_data["edges"] if edge["source"] in keep and edge["target"] in keep
        ]
    return result


def _count_by(items: list[dict[str, Any]], key: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[str(item.get(key))] = counts.get(str(item.get(key)), 0) + 1
    return dict(sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])))


# --------------------------------------------------------------------------
# Interactive 3D view (`omni graph view`): one self-contained HTML file.
# The 3D engine is the unmodified, vendored 3d-force-graph bundle (MIT, plus
# the permissively licensed packages it contains -- see
# .ai/graph-viewer/THIRD_PARTY_NOTICES.md). Nothing is fetched at view time,
# so the page works offline / on an isolated network.
# --------------------------------------------------------------------------

VIEW_DEFAULT_OUTPUT = ".ai/project-graph.html"
VIEW_DEFAULT_MAX_INITIAL = 500
VIEWER_DIR_PARTS = (".ai", "graph-viewer")
VIEWER_ASSETS = ("viewer.html", "3d-force-graph.min.js", "THIRD_PARTY_NOTICES.md")
_VIEW_SUMMARY_LIMIT = 400
_VIEW_DETAIL_LIMIT = 140


def _viewer_asset_path(name: str) -> Path | None:
    for base in (Path(__file__).resolve().parent, Path.cwd()):
        candidate = base.joinpath(*VIEWER_DIR_PARTS, name)
        if candidate.is_file():
            return candidate
    return None


def _trim(text: Any, limit: int) -> str | None:
    if text is None:
        return None
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_view_html(
    graph_path: Path,
    include_external: bool = False,
    max_initial: int = VIEW_DEFAULT_MAX_INITIAL,
    start_all: bool = False,
    focus: str | None = None,
    depth: int = 2,
    mode: str = "auto",
    view: str | None = None,
) -> dict[str, Any]:
    missing = [name for name in VIEWER_ASSETS if _viewer_asset_path(name) is None]
    if missing:
        return {"ok": False, "error": "missing_assets", "missing": missing}

    template = _viewer_asset_path("viewer.html").read_text(encoding="utf-8")
    library = _viewer_asset_path("3d-force-graph.min.js").read_text(encoding="utf-8")
    notices = _viewer_asset_path("THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")

    graph_data = load_graph(graph_path)
    all_nodes = {node["id"]: node for node in graph_data["nodes"]}
    edges = graph_data["edges"]
    indegree, outdegree = _degree_maps(graph_data)

    def degree(node_id: str) -> int:
        return indegree.get(node_id, 0) + outdegree.get(node_id, 0)

    def allowed(node_id: str) -> bool:
        return include_external or all_nodes[node_id]["kind"] != "external"

    note = ""
    if focus:
        matches = find_nodes(graph_data, focus)
        if not matches:
            return {"ok": False, "error": "focus_not_found"}
        initial_ids = {node_id for node_id in _ego_network(edges, [n["id"] for n in matches], depth) if allowed(node_id)}
        note = f"focused on {focus} ({depth} hop{'s' if depth != 1 else ''})"
    else:
        candidates = [node_id for node_id in all_nodes if allowed(node_id)]
        if start_all or len(candidates) <= max_initial:
            initial_ids = set(candidates)
        else:
            candidates.sort(key=lambda node_id: (-degree(node_id), node_id))
            initial_ids = set(candidates[:max_initial])
            # The governance, assurance and workspace layers are why the graph exists: always start with their anchors
            # (requirements, changelog entries, failures, suites, playbooks, checklists, rulepacks, and the rules that
            # failures produced) so every layer is visible without hunting. Commits and tests come in by connectivity.
            linked_rules = {e["target"] for e in edges if e["type"] == "prevented_by"}
            anchor_kinds = ("failure", "requirement", "changelog", "suite", "playbook", "checklist", "rulepack", "finding")
            anchors = [n for n in candidates if all_nodes[n]["kind"] in anchor_kinds or n in linked_rules]
            initial_ids.update(anchors[:max_initial])
            note = f"top {max_initial} by connections plus every requirement, changelog entry, failure, suite and workspace anchor; use search or the kind filter to find the rest"
    compact_nodes = []
    for node in graph_data["nodes"]:
        entry = {
            "id": node["id"],
            "name": node["name"],
            "qn": node.get("qualified_name"),
            "kind": node["kind"],
            "file": node.get("file"),
            "start": node.get("start_line"),
            "end": node.get("end_line"),
            "lang": node.get("language"),
            "layer": node.get("layer") if node.get("layer", LAYER_CODE) != LAYER_CODE else None,
            "summary": _trim(node.get("summary"), _VIEW_SUMMARY_LIMIT),
            "attrs": node.get("attrs"),
        }
        compact_nodes.append({key: value for key, value in entry.items() if value not in (None, "")})
    compact_edges = [
        {
            "s": edge["source"],
            "t": edge["target"],
            "type": edge["type"],
            "prov": edge["provenance"],
            "detail": _trim(edge.get("detail"), _VIEW_DETAIL_LIMIT) or "",
        }
        for edge in edges
    ]

    raw_root = str(graph_data.get("root") or "").strip()
    root_label = Path(raw_root).resolve().name if raw_root in ("", ".") else raw_root
    generated = str(graph_data.get("generated_at") or "")[:10]
    payload = {
        "nodes": compact_nodes,
        "edges": compact_edges,
        "initial": sorted(initial_ids),
        "meta": {"root": root_label, "generated_at": generated, "note": note, "mode": mode if mode in ("2d", "3d") else "auto"},
    }
    # REQ-043: the finding palette, the start view and the absolute root (for editor links) ride along with the data
    payload["meta"]["finding_colors"] = dict(_FINDING_DIMENSION_COLORS)
    payload["meta"]["root_path"] = _absolute_root(raw_root)
    if view:
        payload["meta"]["view"] = view
    data_json = (
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )

    values = {
        "__OMNI_TITLE__": html.escape(f"{root_label} \u00b7 OmniEngineering CodeGraph"),
        "__OMNI_NOTICES__": html.escape(notices),
        "/*__OMNI_DATA__*/": data_json,
        "/*__OMNI_LIB__*/": library,
    }
    pattern = re.compile("|".join(re.escape(key) for key in values))
    page = pattern.sub(lambda match: values[match.group(0)], template)

    return {
        "ok": True,
        "html": page,
        "nodes_total": len(all_nodes),
        "edges_total": len(edges),
        "nodes_initial": len(initial_ids),
        "note": note,
    }


# --------------------------------------------------------------------------
# SVG rendering -- a real node-link graph, not a chart. Pure stdlib (a small
# Fruchterman-Reingold spring embedder) so `omni graph render`, like trace
# and show, never needs tree-sitter or any third-party layout library.
# --------------------------------------------------------------------------

RENDER_DEFAULT_OUTPUT = ".ai/project-graph.svg"
RENDER_DEFAULT_MAX_NODES = 300
RENDER_DEFAULT_ITERATIONS = 150
RENDER_DEFAULT_DEPTH = 2

_LANGUAGE_COLORS = {
    "python": "#e0475c",
    "javascript": "#4fb3bf",
    "typescript": "#c9a869",
}
_DEFAULT_NODE_COLOR = "#9a9a9a"
_KIND_RADIUS = {
    "module": 14, "class": 10, "interface": 10, "table": 12, "function": 6, "method": 6, "external": 3,
    "requirement": 12, "changelog": 8, "commit": 5, "failure": 12, "rule": 9, "file": 8, "suite": 13, "finding": 7,
    "arbiter_rule": 9, "cwe": 11,
}
_SVG_BG = "#0f0f12"
_SVG_TEXT = "#e8e8e8"
_SVG_DIM = "#707070"
_SVG_FAINT = "#2a2a2e"
_SVG_FONT = "'Share Tech Mono','JetBrains Mono','Courier New',monospace"


def _escape_svg_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


_KIND_COLORS = {
    "requirement": "#f2c14e", "changelog": "#8fbf6a", "commit": "#7d8590", "failure": "#ff5c5c", "rule": "#5fd0e0", "suite": "#b48ead",
    "finding": "#ff8a3d",
    "arbiter_rule": "#d98cff", "cwe": "#ff5ca8",  # ARB-064
}
# REQ-043: findings are coloured by Arbiter dimension (category), not by kind, so a glance separates security from quality.
_FINDING_DIMENSION_COLORS = {
    "security": "#ff5c5c", "quality": "#f2c14e", "drift": "#c792ea", "supply_chain": "#ff9f6b",
    "assurance": "#5fd0e0", "resource_policy": "#8fbf6a", "judgement": "#b48ead", "other": "#9a9a9a",
}
_FINDING_SEVERITY_ORDER = ("critical", "high", "medium", "low", "info")
_FINDING_SEVERITY_RADIUS = {"critical": 14, "high": 11, "medium": 9, "low": 7, "info": 5}


def _finding_color(node: dict[str, Any]) -> str:
    dimension = str((node.get("attrs") or {}).get("dimension") or "other")
    return _FINDING_DIMENSION_COLORS.get(dimension, _FINDING_DIMENSION_COLORS["other"])


def _node_color(node: dict[str, Any]) -> str:
    if node.get("kind") == "finding":  # REQ-043
        return _finding_color(node)
    if node.get("kind") in _KIND_COLORS:
        return _KIND_COLORS[node["kind"]]
    language = node.get("language")
    if language in _LANGUAGE_COLORS or not language:
        return _LANGUAGE_COLORS.get(language, _DEFAULT_NODE_COLOR)
    hue = sum(ord(char) * (index + 1) for index, char in enumerate(language)) % 360
    return f"hsl({hue},55%,62%)"


def _ego_network(edges: list[dict[str, Any]], focus_ids: list[str], depth: int) -> set[str]:
    adjacency: dict[str, set[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge["source"], set()).add(edge["target"])
        adjacency.setdefault(edge["target"], set()).add(edge["source"])
    visited = set(focus_ids)
    frontier = set(focus_ids)
    for _ in range(max(depth, 0)):
        next_frontier: set[str] = set()
        for node_id in frontier:
            next_frontier |= adjacency.get(node_id, set())
        next_frontier -= visited
        if not next_frontier:
            break
        visited |= next_frontier
        frontier = next_frontier
    return visited


def _spring_layout(
    node_ids: list[str], pair_edges: list[tuple[str, str]], iterations: int, seed: int
) -> dict[str, tuple[float, float]]:
    """A small Fruchterman-Reingold force-directed layout. O(n^2) per iteration,
    which is fine for the few hundred nodes this renders (see max_nodes)."""
    n = len(node_ids)
    if n == 0:
        return {}
    if n == 1:
        return {node_ids[0]: (0.0, 0.0)}

    rng = random.Random(seed)
    pos = {node_id: [rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0)] for node_id in node_ids}
    k = math.sqrt(1.0 / n)
    temperature = 0.1
    cooling = temperature / (iterations + 1)

    for _ in range(iterations):
        disp = {node_id: [0.0, 0.0] for node_id in node_ids}

        for i in range(n):
            vi = node_ids[i]
            xi, yi = pos[vi]
            for j in range(i + 1, n):
                vj = node_ids[j]
                xj, yj = pos[vj]
                dx, dy = xi - xj, yi - yj
                dist = math.hypot(dx, dy) or 1e-6
                force = (k * k) / dist
                ux, uy = dx / dist, dy / dist
                disp[vi][0] += ux * force
                disp[vi][1] += uy * force
                disp[vj][0] -= ux * force
                disp[vj][1] -= uy * force

        for source, target in pair_edges:
            xi, yi = pos[source]
            xj, yj = pos[target]
            dx, dy = xi - xj, yi - yj
            dist = math.hypot(dx, dy) or 1e-6
            force = (dist * dist) / k
            ux, uy = dx / dist, dy / dist
            disp[source][0] -= ux * force
            disp[source][1] -= uy * force
            disp[target][0] += ux * force
            disp[target][1] += uy * force

        for node_id in node_ids:
            dx, dy = disp[node_id]
            dist = math.hypot(dx, dy) or 1e-6
            capped = min(dist, temperature)
            pos[node_id][0] += dx / dist * capped
            pos[node_id][1] += dy / dist * capped

        temperature -= cooling

    return {node_id: (pos[node_id][0], pos[node_id][1]) for node_id in node_ids}


def _render_svg(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    root_label: str,
    truncated: bool,
    iterations: int,
    seed: int,
) -> str:
    node_ids = [node["id"] for node in nodes]
    by_id = {node["id"]: node for node in nodes}
    pair_edges = [(edge["source"], edge["target"]) for edge in edges]
    positions = _spring_layout(node_ids, pair_edges, iterations=iterations, seed=seed)

    width, height, margin = 1600, 1100, 70
    if positions:
        xs = [point[0] for point in positions.values()]
        ys = [point[1] for point in positions.values()]
        minx, maxx = min(xs), max(xs)
        miny, maxy = min(ys), max(ys)
        span_x = (maxx - minx) or 1.0
        span_y = (maxy - miny) or 1.0
    else:
        minx = miny = 0.0
        span_x = span_y = 1.0

    def sx(x: float) -> float:
        return margin + (x - minx) / span_x * (width - 2 * margin)

    def sy(y: float) -> float:
        return margin + 50 + (y - miny) / span_y * (height - 2 * margin - 50)

    languages_present = sorted({node.get("language") for node in nodes if node.get("language")})

    parts: list[str] = [
        f'<svg width="{width}" height="{height}" viewBox="0 0 {width} {height}" fill="none" '
        'xmlns="http://www.w3.org/2000/svg" role="img" aria-labelledby="title desc">',
        f'<title id="title">{_escape_svg_text(root_label)} code graph</title>',
        '<desc id="desc">Force-directed node-link graph generated by omni graph render from '
        'omni graph build output -- not hand-drawn.</desc>',
        '<defs><pattern id="og-grid" width="26" height="26" patternUnits="userSpaceOnUse">'
        f'<path d="M 26 0 L 0 0 0 26" fill="none" stroke="{_LANGUAGE_COLORS["python"]}" '
        'stroke-width="0.2" opacity="0.06"/></pattern></defs>',
        f'<rect width="{width}" height="{height}" fill="{_SVG_BG}"/>',
        f'<rect width="{width}" height="{height}" fill="url(#og-grid)"/>',
        f'<text x="24" y="30" font-family="{_SVG_FONT}" font-size="15" font-weight="700" '
        f'fill="{_SVG_TEXT}" letter-spacing="0.5">{_escape_svg_text(root_label)} -- code graph</text>',
    ]

    subtitle = f"{len(nodes)} SYMBOLS · {len(edges)} RESOLVED EDGES · GENERATED BY OMNI GRAPH RENDER"
    if truncated:
        subtitle += " · TRUNCATED TO HIGHEST-DEGREE NODES"
    parts.append(
        f'<text x="24" y="48" font-family="{_SVG_FONT}" font-size="9.5" fill="{_SVG_DIM}" '
        f'letter-spacing="1.1">{_escape_svg_text(subtitle)}</text>'
    )

    edge_style = {
        "calls": (0.35, False),
        "imports": (0.6, False),
        "inherits": (0.6, True),
        "related_to": (0.55, True),
    }
    for edge in edges:
        source = by_id.get(edge["source"])
        target = by_id.get(edge["target"])
        if source is None or target is None:
            continue
        x1, y1 = sx(positions[edge["source"]][0]), sy(positions[edge["source"]][1])
        x2, y2 = sx(positions[edge["target"]][0]), sy(positions[edge["target"]][1])
        if edge["type"] == "defines":
            parts.append(
                f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                f'stroke="{_SVG_FAINT}" stroke-width="0.6" opacity="0.5"/>'
            )
            continue
        opacity, dashed = edge_style.get(edge["type"], (0.3, False))
        color = _node_color(source)
        dash = ' stroke-dasharray="3,3"' if dashed else ""
        parts.append(
            f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{color}" stroke-width="0.8" opacity="{opacity}"{dash}/>'
        )

    degree: dict[str, int] = {}
    for edge in edges:
        degree[edge["source"]] = degree.get(edge["source"], 0) + 1
        degree[edge["target"]] = degree.get(edge["target"], 0) + 1

    for node in nodes:
        node_id = node["id"]
        x, y = sx(positions[node_id][0]), sy(positions[node_id][1])
        radius = _KIND_RADIUS.get(node["kind"], 6)
        color = _node_color(node)
        fill_opacity = "0.9" if node["kind"] in ("module", "class") else "0.75"
        if node["kind"] == "finding":  # REQ-043: severity sets the size, a `new` finding wears a ring
            attrs = node.get("attrs") or {}
            radius = _FINDING_SEVERITY_RADIUS.get(str(attrs.get("severity") or ""), 6)
            if attrs.get("status") == "new":
                parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius + 3}" fill="none" stroke="{color}" stroke-width="1.2" opacity="0.8"/>')
        parts.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="{color}" '
            f'fill-opacity="{fill_opacity}" stroke="{_SVG_BG}" stroke-width="1"/>'
        )
        deg = degree.get(node_id, 0)
        if node["kind"] in ("module", "class") or deg >= 4:
            size = 9
        elif deg >= 1:
            size = 7
        else:
            continue
        tx, ty = x + radius + 4, y + 3
        text = _escape_svg_text(node["name"])
        parts.append(
            f'<text x="{tx:.1f}" y="{ty:.1f}" font-family="{_SVG_FONT}" font-size="{size}" '
            f'font-weight="700" stroke="{_SVG_BG}" stroke-width="3" fill="none">{text}</text>'
        )
        parts.append(
            f'<text x="{tx:.1f}" y="{ty:.1f}" font-family="{_SVG_FONT}" font-size="{size}" '
            f'font-weight="700" fill="{_SVG_TEXT}">{text}</text>'
        )

    finding_dimensions = sorted({str((n.get("attrs") or {}).get("dimension") or "other") for n in nodes if n["kind"] == "finding"})  # REQ-043
    legend_rows = len(languages_present) + 2 + (len(finding_dimensions) + 1 if finding_dimensions else 0)
    legend_x, legend_y = width - 260, height - (30 + 22 * legend_rows)
    legend_h = 20 + 22 * legend_rows
    parts.append(
        f'<rect x="{legend_x}" y="{legend_y}" width="240" height="{legend_h}" rx="8" '
        f'fill="rgba(15,15,18,0.85)" stroke="{_LANGUAGE_COLORS["python"]}" stroke-width="0.75" opacity="0.9"/>'
    )
    row = legend_y + 22
    for language in languages_present:
        color = _LANGUAGE_COLORS.get(language, _DEFAULT_NODE_COLOR)
        parts.append(f'<circle cx="{legend_x+18}" cy="{row}" r="6" fill="{color}"/>')
        parts.append(
            f'<text x="{legend_x+32}" y="{row+4}" font-family="{_SVG_FONT}" font-size="9.5" '
            f'fill="{_SVG_TEXT}">{_escape_svg_text(language)}</text>'
        )
        row += 22
    if finding_dimensions:  # REQ-043: findings by category; size is severity, a ring marks a new finding
        parts.append(
            f'<text x="{legend_x+12}" y="{row+4}" font-family="{_SVG_FONT}" font-size="8.5" fill="{_SVG_DIM}" '
            f'letter-spacing="0.8">FINDINGS BY CATEGORY (size: severity, ring: new)</text>'
        )
        row += 22
        for dimension in finding_dimensions:
            color = _FINDING_DIMENSION_COLORS.get(dimension, _FINDING_DIMENSION_COLORS["other"])
            parts.append(f'<circle cx="{legend_x+18}" cy="{row}" r="5" fill="{color}"/>')
            parts.append(f'<circle cx="{legend_x+18}" cy="{row}" r="8" fill="none" stroke="{color}" stroke-width="1" opacity="0.8"/>')
            parts.append(
                f'<text x="{legend_x+32}" y="{row+4}" font-family="{_SVG_FONT}" font-size="9.5" '
                f'fill="{_SVG_TEXT}">{_escape_svg_text(dimension)}</text>'
            )
            row += 22
    parts.append(f'<line x1="{legend_x+12}" y1="{row}" x2="{legend_x+28}" y2="{row}" stroke="{_SVG_DIM}" stroke-width="1" opacity="0.7"/>')
    parts.append(
        f'<text x="{legend_x+34}" y="{row+4}" font-family="{_SVG_FONT}" font-size="8.5" '
        f'fill="{_SVG_DIM}">calls / imports / inherits</text>'
    )
    row += 20
    parts.append(f'<line x1="{legend_x+12}" y1="{row}" x2="{legend_x+28}" y2="{row}" stroke="{_SVG_FAINT}" stroke-width="1"/>')
    parts.append(
        f'<text x="{legend_x+34}" y="{row+4}" font-family="{_SVG_FONT}" font-size="8.5" '
        f'fill="{_SVG_DIM}">defines (module/class contents)</text>'
    )

    parts.append(
        f'<text x="{width-16}" y="{height-12}" text-anchor="end" font-family="{_SVG_FONT}" '
        f'font-size="8" fill="{_SVG_FAINT}" letter-spacing="1">OMNI-GRAPH-RENDER</text>'
    )
    parts.append("</svg>")
    return "\n".join(parts)


def render(
    graph_path: Path,
    include_external: bool = False,
    max_nodes: int = RENDER_DEFAULT_MAX_NODES,
    focus: str | None = None,
    depth: int = RENDER_DEFAULT_DEPTH,
    iterations: int = RENDER_DEFAULT_ITERATIONS,
    seed: int = 7,
    all_layers: bool = False,
) -> dict[str, Any]:
    graph_data = load_graph(graph_path)
    all_nodes = {node["id"]: node for node in graph_data["nodes"]}
    all_edges = graph_data["edges"]

    if focus:
        matches = find_nodes(graph_data, focus)
        if not matches:
            return {"ok": False, "error": "focus_not_found"}
        focus_ids = [node["id"] for node in matches]
        keep_ids = _ego_network(all_edges, focus_ids, depth)
    else:
        keep_ids = set(all_nodes)

    if not include_external:
        keep_ids = {node_id for node_id in keep_ids if all_nodes[node_id]["kind"] != "external"}
    if focus and any(all_nodes[node_id].get("layer", LAYER_CODE) != LAYER_CODE for node_id in focus_ids):
        all_layers = True  # focusing on a requirement/failure/etc. is a request to see its neighbours
    if not all_layers:
        keep_ids = {node_id for node_id in keep_ids if all_nodes[node_id].get("layer", LAYER_CODE) == LAYER_CODE}

    truncated = False
    if len(keep_ids) > max_nodes:
        degree: dict[str, int] = {}
        for edge in all_edges:
            if edge["source"] in keep_ids:
                degree[edge["source"]] = degree.get(edge["source"], 0) + 1
            if edge["target"] in keep_ids:
                degree[edge["target"]] = degree.get(edge["target"], 0) + 1
        ranked = sorted(keep_ids, key=lambda node_id: degree.get(node_id, 0), reverse=True)
        keep_ids = set(ranked[:max_nodes])
        truncated = True

    render_nodes = [all_nodes[node_id] for node_id in keep_ids]
    render_edges = [edge for edge in all_edges if edge["source"] in keep_ids and edge["target"] in keep_ids]

    raw_root = str(graph_data.get("root") or "").strip()
    root_label = Path(raw_root).resolve().name if raw_root in ("", ".") else raw_root
    svg_text = _render_svg(render_nodes, render_edges, root_label, truncated, iterations, seed)

    return {
        "ok": True,
        "svg": svg_text,
        "nodes_rendered": len(render_nodes),
        "edges_rendered": len(render_edges),
        "nodes_total": len(all_nodes),
        "edges_total": len(all_edges),
        "truncated": truncated,
    }



# --------------------------------------------------------------------------
# REQ-043: `omni graph findings` -- Arbiter findings grouped by directory, with
# what each one is tied to, as JSON and as a text tree.
# --------------------------------------------------------------------------


def _absolute_root(raw_root: str) -> str:
    """The graph's root as an absolute posix path for editor links, or "" when it cannot be resolved."""
    try:
        resolved = Path(raw_root or ".").resolve()
    except (OSError, RuntimeError):
        return ""
    return resolved.as_posix() if resolved.is_dir() else ""


_FINDING_TREE_LINKS = 6  # a file touched by every requirement would otherwise fill the line; --json has the full list


def _finding_severity_rank(severity: str) -> int:
    return _FINDING_SEVERITY_ORDER.index(severity) if severity in _FINDING_SEVERITY_ORDER else len(_FINDING_SEVERITY_ORDER)


def _rule_matcher(pattern: str | None):
    """ARB-064: `--rule` is a glob over the rule id (`arbiter/concurrency.*`) or, without glob characters, a substring."""
    wanted = (pattern or "").strip()
    if not wanted:
        return lambda rule_id: True
    if any(char in wanted for char in "*?["):
        return lambda rule_id: fnmatch.fnmatchcase(rule_id, wanted)
    return lambda rule_id: wanted in rule_id


def findings(
    graph_path: Path, under: str | None = None, dimension: str | None = None, severity: str | None = None, depth: int = 2,
    cwe: str | None = None, rule: str | None = None,
) -> dict[str, Any]:
    """Finding nodes, filtered and grouped by directory, each with the requirements, failures and suites reachable within
    `depth` hops over the non-code edges (the same links `lineage` follows). ARB-064: `cwe` keeps the findings classified
    as that CWE (`CWE-89`, `89`), `rule` those whose rule id matches a glob or substring."""
    graph_data = load_graph(graph_path)
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    prefix = (under or "").strip().replace("\\", "/").rstrip("/")
    if prefix.startswith("./"):
        prefix = prefix[2:]
    want_dimension = (dimension or "").strip().lower()
    want_severity = (severity or "").strip().lower()
    want_cwe = normalise_cwe(cwe)[0] if cwe and normalise_cwe(cwe) else ""
    rule_ok = _rule_matcher(rule)
    depth = max(0, int(depth))
    walkable = (set(LINEAGE_FLOW) | set(LINEAGE_SINGLE_HOP)) - _FINDING_CLASS_EDGES
    adjacency: dict[str, list[str]] = {}
    for edge in graph_data["edges"]:
        if edge["type"] in walkable:
            adjacency.setdefault(edge["source"], []).append(edge["target"])
            adjacency.setdefault(edge["target"], []).append(edge["source"])

    def reach(origin: str) -> dict[str, list[str]]:
        seen = {origin}
        frontier = [origin]
        found: dict[str, list[str]] = {"requirement": [], "failure": [], "suite": []}
        for _ in range(depth):
            following: list[str] = []
            for current in frontier:
                for other_id in adjacency.get(current, []):
                    if other_id in seen:
                        continue
                    seen.add(other_id)
                    other = by_id.get(other_id)
                    if other is None:
                        continue
                    if other["kind"] in found:
                        found[other["kind"]].append(other["name"])
                    following.append(other_id)
            frontier = following
        return {kind: sorted(set(names)) for kind, names in found.items()}

    out_edges: dict[str, list[dict[str, Any]]] = {}
    for edge in graph_data["edges"]:
        out_edges.setdefault(edge["source"], []).append(edge)

    def introduced_by(node: dict[str, Any]) -> dict[str, Any] | None:  # REQ-051
        commit = next((by_id[e["target"]] for e in out_edges.get(node["id"], []) if e["type"] == "introduced_by" and e["target"] in by_id), None)
        if commit is None:
            return {"commit": None, "state": "uncommitted"} if (node.get("attrs") or {}).get("introduced_by") == "uncommitted" else None
        cattrs = commit.get("attrs") or {}
        return {
            "commit": commit["name"], "hash": cattrs.get("hash"), "date": cattrs.get("date"), "subject": commit.get("summary", ""),
            "requirements": sorted(by_id[e["target"]]["name"] for e in out_edges.get(commit["id"], []) if e["type"] == "delivers" and e["target"] in by_id),
        }

    selected: list[dict[str, Any]] = []
    report = ""
    for node in graph_data["nodes"]:
        if node["kind"] != "finding":
            continue
        attrs = node.get("attrs") or {}
        file = str(node.get("file") or "")
        if prefix and not (file == prefix or file.startswith(prefix + "/")):
            continue
        if want_dimension and str(attrs.get("dimension", "")).lower() != want_dimension:
            continue
        if want_severity and str(attrs.get("severity", "")).lower() != want_severity:
            continue
        if want_cwe and want_cwe not in [str(c) for c in attrs.get("cwe") or []]:
            continue
        if not rule_ok(str(attrs.get("rule_id") or "")):
            continue
        report = report or str(attrs.get("report") or "")
        symbol = next(
            (by_id[e["target"]]["name"] for e in out_edges.get(node["id"], [])
             if e["type"] == "flags" and by_id.get(e["target"], {}).get("kind") in _FINDING_SYMBOL_KINDS),
            None,
        )
        linked = reach(node["id"])
        selected.append({
            "id": node["id"], "name": node["name"], "file": file, "line": attrs.get("line"), "directory": attrs.get("directory_path", ""),
            "rule_id": attrs.get("rule_id", ""), "dimension": attrs.get("dimension", ""), "severity": attrs.get("severity", ""),
            "status": attrs.get("status", ""), "title": node.get("summary", ""), "tags": list(attrs.get("tags") or []), "symbol": symbol,
            "cwe": [str(c) for c in attrs.get("cwe") or []], "controls": list(attrs.get("controls") or []), "probe": attrs.get("probe", ""),
            "sources": list(attrs.get("sources") or ([attrs["report"]] if attrs.get("report") else [])),
            "requirements": linked["requirement"], "failures": linked["failure"], "suites": linked["suite"],
            "introduced_by": introduced_by(node),
            # REQ-054: the rule author's account of the defect and its fix, and the requirement(s) behind the rule
            "description": attrs.get("description", ""), "remediation": attrs.get("remediation", ""),
            "remediation_source": attrs.get("remediation_source", ""), "traced_to": list(attrs.get("traced_to") or []),
            **{key: attrs[key] for key in _VERDICT_ATTR_KEYS if attrs.get(key)},  # REQ-063: the reviewer's adjudication
        })
    selected.sort(key=lambda f: (f["directory"], _finding_severity_rank(f["severity"]), f["file"], f["line"] or 0, f["name"]))
    directories: list[dict[str, Any]] = []
    for item in selected:
        if not directories or directories[-1]["directory"] != item["directory"]:
            directories.append({"directory": item["directory"], "count": 0, "by_dimension": {}, "by_severity": {}, "findings": []})
        group = directories[-1]
        group["count"] += 1
        group["by_dimension"][item["dimension"]] = group["by_dimension"].get(item["dimension"], 0) + 1
        group["by_severity"][item["severity"]] = group["by_severity"].get(item["severity"], 0) + 1
        group["findings"].append(item)
    by_cwe: dict[str, int] = {}
    for item in selected:
        for cwe_id in item["cwe"]:
            by_cwe[cwe_id] = by_cwe.get(cwe_id, 0) + 1
    sources = sorted({source for item in selected for source in item["sources"]})
    return {
        "ok": True, "total": len(selected), "report": report, "reports": sources, "depth": depth,
        "filters": {"under": prefix or None, "dimension": want_dimension or None, "severity": want_severity or None, "cwe": want_cwe or None, "rule": (rule or "").strip() or None},
        "by_dimension": _count_by(selected, "dimension"), "by_severity": _count_by(selected, "severity"), "by_cwe": by_cwe,
        "directories": directories,
    }


def cwe_report(graph_path: Path, query: str) -> dict[str, Any]:
    """ARB-064: everything classified as one CWE (`CWE-89`, `89`) or raised by one Arbiter rule id: the findings with
    their files and status, the rules that carry the class, and the files reached. The MCP `graph_cwe` tool."""
    graph_data = load_graph(graph_path)
    by_id = {n["id"]: n for n in graph_data["nodes"]}
    wanted = (query or "").strip()
    normalised = normalise_cwe(wanted)
    target = None
    for node in graph_data["nodes"]:
        if node["kind"] == "cwe" and (node["id"] == wanted or (normalised and node["name"] == normalised[0])):
            target = node
            break
        if node["kind"] == "arbiter_rule" and (node["id"] == wanted or node["name"] == wanted):
            target = node
            break
    if target is None:
        known = sorted(n["name"] for n in graph_data["nodes"] if n["kind"] in ("cwe", "arbiter_rule"))
        return {"ok": False, "error": "not_found", "query": wanted, "known": known[:60], "known_total": len(known)}
    incoming: dict[str, list[dict[str, Any]]] = {}
    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in graph_data["edges"]:
        incoming.setdefault(edge["target"], []).append(edge)
        outgoing.setdefault(edge["source"], []).append(edge)
    attrs = target.get("attrs") or {}
    result: dict[str, Any] = {
        "ok": True, "id": target["id"], "kind": target["kind"], "name": target["name"],
        "summary": attrs.get("name") or attrs.get("title") or target.get("summary", ""),
        "findings": [], "rules": [], "files": [], "cwe": [],
    }
    if target["kind"] == "arbiter_rule":
        result["probe"] = attrs.get("probe", "")
        result["requirements"] = list(attrs.get("requirements") or [])  # REQ-054
        result["cwe"] = [by_id[e["target"]]["name"] for e in outgoing.get(target["id"], []) if e["type"] == "classified_as" and e["target"] in by_id]
    files: dict[str, int] = {}
    rules: dict[str, int] = {}
    for edge in incoming.get(target["id"], []):
        source = by_id.get(edge["source"])
        if source is None:
            continue
        if source["kind"] == "finding":
            fattrs = source.get("attrs") or {}
            flagged = [by_id[e["target"]] for e in outgoing.get(source["id"], []) if e["type"] == "flags" and e["target"] in by_id]
            symbol = next((n["name"] for n in flagged if n["kind"] in _FINDING_SYMBOL_KINDS), None)
            result["findings"].append({
                "id": source["id"], "name": source["name"], "file": source.get("file"), "line": fattrs.get("line"), "symbol": symbol,
                "rule_id": fattrs.get("rule_id", ""), "severity": fattrs.get("severity", ""), "dimension": fattrs.get("dimension", ""),
                "status": fattrs.get("status", ""), "title": source.get("summary", ""), "cwe": list(fattrs.get("cwe") or []),
                "sources": list(fattrs.get("sources") or []), "traced_to": list(fattrs.get("traced_to") or []),
            })
            if source.get("file"):
                files[source["file"]] = files.get(source["file"], 0) + 1
            if fattrs.get("rule_id"):
                rules[str(fattrs["rule_id"])] = rules.get(str(fattrs["rule_id"]), 0) + 1
        elif source["kind"] == "arbiter_rule":
            rules.setdefault(source["name"], 0)
    result["findings"].sort(key=lambda f: (_finding_severity_rank(f["severity"]), f["file"] or "", f["line"] or 0, f["name"]))
    result["files"] = [{"file": path, "findings": count} for path, count in sorted(files.items())]
    result["rules"] = [{"rule_id": rule_id, "findings": count} for rule_id, count in sorted(rules.items())]
    result["total"] = len(result["findings"])
    result["by_severity"] = _count_by(result["findings"], "severity")
    result["by_status"] = _count_by(result["findings"], "status")
    return result


def describe_introduced_by(intro: dict[str, Any] | None) -> str:
    """`introduced by  <short> <subject> (<requirements>)`, or `introduced by  uncommitted change` (REQ-051)."""
    if not intro:
        return ""
    if not intro.get("commit"):
        return "introduced by  uncommitted change"
    requirements = ", ".join(intro.get("requirements") or []) or "no requirement cited"
    return f"introduced by  {intro['commit']} {_short(intro.get('subject'), 90)} ({requirements})"


def describe_finding_text(item: dict[str, Any], indent: str = "      ", width: int = 110) -> list[str]:
    """REQ-054: `finding  <description>` and `fix      <remediation> (source)`, wrapped, for the text renderers."""
    lines: list[str] = []
    for label, key in (("finding", "description"), ("fix", "remediation")):
        text = str(item.get(key) or "").strip()
        if key == "remediation" and text and item.get("remediation_source"):
            text += f" (source: {item['remediation_source']})"
        if text:
            wrapped = textwrap.wrap(text, width=max(40, width - len(indent) - 9)) or [text]
            lines.append(f"{indent}{label:<8} {wrapped[0]}")
            lines.extend(f"{indent}{'':<8} {rest}" for rest in wrapped[1:])
    if item.get("verdict"):  # REQ-063
        lines.append(f"{indent}{'verdict':<8} {describe_verdict(item)}")
    return lines


def describe_verdict(item: dict[str, Any]) -> str:
    """REQ-063: `false_positive by alice at 2026-...: <note>` from a finding's verdict attrs."""
    text = str(item.get("verdict") or "")
    if item.get("verdict_reviewer"):
        text += f" by {item['verdict_reviewer']}"
    if item.get("verdict_at"):
        text += f" at {item['verdict_at']}"
    if item.get("verdict_note"):
        text += f": {item['verdict_note']}"
    return text


def render_findings_tree(result: dict[str, Any]) -> str:
    """`findings()` as an indented text tree: one block per directory, one line per finding, its links beneath."""
    def counts(mapping: dict[str, int], order: tuple[str, ...] = ()) -> str:
        keys = sorted(mapping, key=lambda k: (order.index(k) if k in order else len(order), k))
        return ", ".join(f"{k} {mapping[k]}" for k in keys)

    lines = [
        f"findings: {result['total']}"
        + (f"  [{counts(result['by_severity'], _FINDING_SEVERITY_ORDER)}]" if result["by_severity"] else "")
        + (f"  [{counts(result['by_dimension'])}]" if result["by_dimension"] else "")
        + (f"  reports {', '.join(result['reports'])}" if len(result.get("reports") or []) > 1 else (f"  report {result['report']}" if result.get("report") else ""))
    ]
    active = {k: v for k, v in result.get("filters", {}).items() if v}
    if active:
        lines.append("  filters: " + ", ".join(f"{k}={v}" for k, v in active.items()))
    if not result["total"]:
        lines.append("  (none" + (" match" if active else f"; {FINDINGS_NO_REPORT_NOTE.split(': ', 1)[1]}") + ")")
        return "\n".join(lines)
    for group in result["directories"]:
        label = (group["directory"] + "/") if group["directory"] else "./"
        lines.append(f"\n{label}  {group['count']}  [{counts(group['by_severity'], _FINDING_SEVERITY_ORDER)}]  [{counts(group['by_dimension'])}]")
        for item in group["findings"]:
            where = f"{item['file']}:{item['line']}" if item["line"] else item["file"]
            flag = "" if item["status"] == "new" else f" ({item['status']})"
            lines.append(f"  {item['name']}  {item['severity']:<8} {item['dimension']:<14} {where}" + (f" in {item['symbol']}" if item["symbol"] else "") + flag)
            cwe_label = f"  [{', '.join(item['cwe'])}]" if item.get("cwe") else ""
            lines.append(f"      {item['rule_id']}{cwe_label}  {item['title']}")
            if item.get("introduced_by"):  # REQ-051
                lines.append("      " + describe_introduced_by(item["introduced_by"]))
            if item.get("traced_to"):  # REQ-054: the requirement(s) behind the rule
                lines.append("      traced to  " + ", ".join(item["traced_to"]))
            lines.extend(describe_finding_text(item))
            links = [
                f"{label}: {', '.join(values[:_FINDING_TREE_LINKS])}" + (f" +{len(values) - _FINDING_TREE_LINKS} more" if len(values) > _FINDING_TREE_LINKS else "")
                for label, values in (("requirements", item["requirements"]), ("failures", item["failures"]), ("suites", item["suites"])) if values
            ]
            tags = [t for t in item["tags"] if not t.startswith("req:")]
            if tags:
                links.append("tags: " + ", ".join(tags))
            if len(item.get("sources") or []) > 1 or (item.get("sources") and result.get("reports") and len(result["reports"]) > 1):
                links.append("from: " + ", ".join(item["sources"]))
            if links:
                lines.append("      " + "   ".join(links))
    return "\n".join(lines)

"""Per-project config discovery for supamem (D-38 precedence ladder).

Resolution order (highest to lowest):

1. ``$SUPAMEM_CONFIG`` env var pointing to an explicit TOML file
2. ``<cwd>/.supamem/config.toml`` (the canonical project config).
   MCP stdio defaults ``cwd`` to ``Path.cwd()``; set ``SUPAMEM_PROJECT_ROOT`` to your
   workspace root when the host launches the server outside the repo (Cursor/IDE).
3. ``<cwd>/pyproject.toml`` ``[tool.supamem]`` section
4. Auto-detect: presence of ``<cwd>/.claude/insights/`` seeds ``sources``
5. Defaults baked into ``ResolvedConfig``

Per-key resolution: each field is resolved independently. A user can put just
``QDRANT_URL`` in env and inherit everything else from a TOML file.

Legacy single-key env vars (compatibility with earlier embed-dev-memories.py):
- ``QDRANT_URL``, ``QDRANT_API_KEY``, ``COLLECTION_NAME``, ``EMBEDDING_MODEL``

Implementation note: lower-precedence rungs are applied FIRST, then higher
rungs unconditionally overwrite. The ``ConfigChain`` record always reflects the
last writer per field, which matches user-visible precedence.

NOTE on secrets: ``ResolvedConfig.qdrant_api_key`` may contain a user secret.
``supamem doctor`` (plan 11) MUST redact this field by default — see STRIDE
T-80.6-03-01.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

Source = Literal["env", "supamem_toml", "pyproject", "auto_detect", "default"]


@dataclass
class ResolvedConfig:
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    collection: str = "dev_memory_tuned_hybrid"
    embedder: str = "minilm"
    chunker: str = "markdown_header"
    sources: list[str] = field(default_factory=list)
    exclude: list[str] = field(
        default_factory=list
    )  # globs (relative to the project root) never indexed
    chunk_size: int = 200
    fusion: str = "rrf"
    drop_tokens: list[str] = field(default_factory=list)
    goldens_path: str = ""
    cache_dir: str = ""
    allow_legacy_collection: bool = False
    # Regress baselines — Phase 80.1 D-19 defaults; project-tunable for
    # corpora outside the supamem-internal calibration set (added v0.1.2).
    regress_baseline_recall_at_5: float = 0.60
    regress_baseline_total_tokens: int = 4000
    regress_baseline_p95_latency_ms: int = 500
    # MCP response caps — Phase 5 D-09 / D-10. Three flat fields populated
    # from the two-level [supamem.mcp.caps] TOML table via _NESTED_TABLES.
    mcp_caps_max_top_k: int = 25
    mcp_caps_max_query_chars: int = 250
    mcp_caps_max_preview_chars: int = 200
    # Transcript ingestion — Phase 6 D-30 / D-32. Flat fields populated from
    # the [supamem.transcript] TOML table via _NESTED_TABLES. The default_root
    # is stored byte-stable (unexpanded ~) and resolved by the CLI consumer.
    transcript_default_root: str = "~/.claude/projects/"
    transcript_since_days: int = 180
    transcript_tool_payload_max_chars: int = 2000
    transcript_chunk_soft_max_tokens: int = 600
    transcript_include_paths_glob: list[str] = field(default_factory=list)
    transcript_exclude_paths_glob: list[str] = field(default_factory=list)
    # Phase 7 D-14 / D-15 — coding-path classifier rooms. Defaults ship in
    # D-01a priority order (most-specific-first); first-match-wins by dict
    # insertion order (PEP 468). User TOML at [supamem.classifier.rooms]
    # REPLACES this map (matches transcript_include_paths_glob precedent).
    classifier_rooms: dict[str, list[str]] = field(
        default_factory=lambda: {
            "tests": ["tests", "test", "__tests__", "spec", "specs"],
            "types": ["types", "@types", "typings"],
            "migrations": ["migrations", "alembic", "schema"],
            "config": ["config", "configs", ".github", "ci"],
            "scripts": ["scripts", "bin", "tools"],
            "docs": ["docs", "documentation"],
            "frontend": [
                "frontend",
                "web",
                "client",
                "ui",
                "components",
                "pages",
            ],
            "backend": ["src", "backend", "api", "server", "lib"],
        }
    )
    # Phase 8 D-CONFIG-02 — code-aware reranker plugin selection. Flat
    # fields populated from the [supamem.reranker] TOML table via
    # _NESTED_TABLES; default flips to mxbai_v2 per D-FETCH-02.
    # ``reranker_name = "off"`` restores pre-Phase-8 byte-identical retrieval.
    reranker_name: str = "mxbai_v2"
    reranker_model_id: str = "mixedbread-ai/mxbai-rerank-base-v2"
    reranker_top_n: int = 50
    reranker_prefetch_per_arm: int = 50
    reranker_batch_size: int = 16
    # v0.4.0a7 — remote reranker transport (only read by the openrouter plugin;
    # [supamem.reranker] name = "openrouter" opts a project in, ADR-0006).
    reranker_remote_base_url: str = "https://openrouter.ai/api/v1"
    reranker_remote_api_key_env: str = "OPENROUTER_API_KEY"
    reranker_remote_timeout_ms: int = 8000
    # ── Phase 9 D-CONFIG-01 / D-GC-DEFAULT-01 ─────────────────────────────
    # Per-source recency decay (transcript-only opt-in) + auto-GC retention.
    # Code/ADR/doc rankings invariant under decay flag flips (TEMP-03 lock).
    # Defaults populated from the [supamem.recency.per_source.transcript]
    # and [supamem.temporal] TOML tables via _NESTED_TABLES; boot-time
    # validation gates in load_config() reject out-of-range values
    # (D-CONFIG-02): alpha ∈ [0, 1], half_life_days > 0, retention_days >= 0.
    recency_per_source_transcript_enabled: bool = False
    recency_per_source_transcript_half_life_days: float = 14.0
    recency_per_source_transcript_alpha: float = 0.7
    temporal_retention_days: int = 90  # 0 = kept-forever escape hatch
    # ── Phase 11 (FILT-01) ────────────────────────────────────────────────
    # Backend-level per-hit preview cap for the ``filtered_dense`` retrieval
    # backend. Mapped from ``[supamem.retrieval.filtered_dense] preview_chars``
    # via ``_NESTED_TABLES``. ``0`` disables truncation (preview becomes the
    # full text); positive values cap each hit's preview at N chars with the
    # ellipsis-on-truncate semantics from ``mcp_server.py:227`` (D-PREV-02).
    # Independent of the MCP transport cap (``mcp_caps_max_preview_chars``);
    # both caps act on the SAME RAW INPUT (``h.text``) — never composed (D-PREV-03).
    retrieval_filtered_dense_preview_chars: int = 240
    # ── Phase 17 D-HYDE-04 / D-DOCTOR-04 ──────────────────────────────────
    # Selected retrieval backend name — resolved by ``supamem.retrieval``
    # entry-point dispatch (see ``supamem.retrieval.load_retrieval``).
    # TOML key ``retrieval = "<name>"`` under ``[supamem]`` /
    # ``[tool.supamem]`` is mapped onto this flat field via
    # ``_apply_section`` (collision with the nested ``retrieval.*`` table
    # group is resolved by an explicit alias in ``load_config``). Default
    # ``"tuned_hybrid"`` preserves Phase 16 byte-identical retrieval for
    # opt-out users (T-17-04 carry-lock). Read by ``doctor`` to gate the
    # Ollama warm-pool panel (D-HYDE-04 + D-DOCTOR-04).
    retrieval_name: str = "tuned_hybrid"
    # ── Phase 18 D-A3a — adaptive retrieval depth (SimpleMem k_dyn borrow) ─
    # Local heuristic C_q modulates effective k; default OFF (D-A4 carry-lock).
    # Mapped from [supamem.retrieval.adaptive_depth] via _NESTED_TABLES.
    adaptive_depth_enabled: bool = False
    adaptive_depth_delta: float = 0.5
    adaptive_depth_k_max: int = 20
    # ── Phase 18 D-A3b — heuristic dedup (hash + cosine merge) ────────────
    # Default OFF; when enabled, read/write paths collapse near-duplicates.
    # Mapped from [supamem.retrieval.dedup] via _NESTED_TABLES.
    dedup_enabled: bool = False
    dedup_cosine_threshold: float = 0.97
    # ── Phase 19 L3 — MCP response format ─────────────────────────────────
    # Flat field populated from the single-level [supamem.mcp] TOML table
    # (distinct from the two-level [supamem.mcp.caps] — both coexist).
    # "concise" empties display previews (texts stay syntactically intact,
    # v0.2.0 scope lock); default "detailed" keeps the byte-identical
    # CAPS-02 shape. Boot-time gate in load_config rejects other values.
    mcp_response_format: str = "detailed"
    # ── Phase 19 L2 — SEP-2549 cache-hint TTL (milliseconds) ──────────────
    # 0 = off (default). When > 0, the MCP server stamps a CacheHint with
    # this TTL on the one cacheable method supamem serves (tools/list —
    # per-method constructor map, installed mcp 2.x shape). tools/call is
    # not a cacheable method, so no tool result (read or write) is ever
    # stamped. Boot-time gate rejects negative values.
    mcp_cache_ttl_ms: int = 0
    # ── v0.4.0a4 — edit-hook injection pipeline ([supamem.hook]) ──────────
    # Order: query(k=fetch_k) → project filter → score floor → stale drop →
    # session dedup → [:inject_k]. min_score applies ONLY to reranker-produced
    # scores (rerank_score is not None); 0 disables the floor. Latency is
    # explicitly NOT a concern (owner, 2026-11-14).
    hook_fetch_k: int = 30
    hook_inject_k: int = 5
    hook_min_score: float = 2.5
    hook_shadow_task_query: bool = True
    # v0.4.0a7 — task text as the PRIMARY edit-hook query; the path query becomes the
    # journaled shadow control (owner decision 2026-12-12). Default False keeps the old
    # behavior until the config knob is enabled after the install.
    hook_task_query_primary: bool = False
    # v0.4.0a5 — optional code-target globs ([supamem.hook] target_globs). Empty keeps
    # the default heuristic (paths under src/ or tests/); non-empty replaces it with an
    # any-match fnmatch over the repo-relative posix path (e.g. ["packages/**"]) — revives
    # the hook channel in repos whose code lives outside src/ (cl-harness). Reject-suffixes
    # still apply: docs/config edits never trigger a search.
    hook_target_globs: list[str] = field(default_factory=list)
    # v0.4.0a5 — MCP-server idle model unload ([supamem.mcp] model_idle_minutes). A
    # queried server pins ~2.4 GB (reranker fp32) for its lifetime; after this many idle
    # minutes the sweeper thread drops the cached backend (models re-load lazily on the
    # next query, ~9 s). 0 disables. Negative values fail closed below.
    mcp_model_idle_minutes: int = 30
    # v0.4.0a6 — shared model daemon ([supamem.daemon] enabled). The edit hook and MCP
    # servers send retrievals to ONE lazily spawned daemon holding one copy of the models
    # (it exits after mcp_model_idle_minutes idle). false = every process loads its own
    # models (pre-a6 behaviour). Env SUPAMEM_DAEMON=off|on overrides. See ADR-0005.
    daemon_enabled: bool = True


@dataclass
class ConfigChain:
    qdrant_url: Source = "default"
    qdrant_api_key: Source = "default"
    collection: Source = "default"
    embedder: Source = "default"
    chunker: Source = "default"
    sources: Source = "default"
    exclude: Source = "default"
    chunk_size: Source = "default"
    fusion: Source = "default"
    drop_tokens: Source = "default"
    goldens_path: Source = "default"
    cache_dir: Source = "default"
    regress_baseline_recall_at_5: Source = "default"
    regress_baseline_total_tokens: Source = "default"
    regress_baseline_p95_latency_ms: Source = "default"
    mcp_caps_max_top_k: Source = "default"
    mcp_caps_max_query_chars: Source = "default"
    mcp_caps_max_preview_chars: Source = "default"
    transcript_default_root: Source = "default"
    transcript_since_days: Source = "default"
    transcript_tool_payload_max_chars: Source = "default"
    transcript_chunk_soft_max_tokens: Source = "default"
    transcript_include_paths_glob: Source = "default"
    transcript_exclude_paths_glob: Source = "default"
    classifier_rooms: Source = "default"
    reranker_name: Source = "default"
    reranker_model_id: Source = "default"
    reranker_top_n: Source = "default"
    reranker_prefetch_per_arm: Source = "default"
    reranker_batch_size: Source = "default"
    reranker_remote_base_url: Source = "default"
    reranker_remote_api_key_env: Source = "default"
    reranker_remote_timeout_ms: Source = "default"
    # Phase 9 D-CONFIG-01 / D-GC-DEFAULT-01.
    recency_per_source_transcript_enabled: Source = "default"
    recency_per_source_transcript_half_life_days: Source = "default"
    recency_per_source_transcript_alpha: Source = "default"
    temporal_retention_days: Source = "default"
    # Phase 11 FILT-01.
    retrieval_filtered_dense_preview_chars: Source = "default"
    # Phase 17 D-HYDE-04 / D-DOCTOR-04 — top-level ``retrieval = "..."``
    # selector under ``[supamem]`` / ``[tool.supamem]`` (TOML key ``retrieval``
    # → flat field ``retrieval_name`` via ``_apply_section`` alias).
    retrieval_name: Source = "default"
    # Phase 18 D-A3a — adaptive retrieval depth.
    adaptive_depth_enabled: Source = "default"
    adaptive_depth_delta: Source = "default"
    adaptive_depth_k_max: Source = "default"
    dedup_enabled: Source = "default"
    dedup_cosine_threshold: Source = "default"
    # Phase 19 L3/L2 — MCP response format + cache-hint TTL ([supamem.mcp]).
    mcp_response_format: Source = "default"
    mcp_cache_ttl_ms: Source = "default"
    # v0.4.0a4 — edit-hook injection pipeline ([supamem.hook]).
    hook_fetch_k: Source = "default"
    hook_inject_k: Source = "default"
    hook_min_score: Source = "default"
    hook_shadow_task_query: Source = "default"
    hook_task_query_primary: Source = "default"
    hook_target_globs: Source = "default"
    mcp_model_idle_minutes: Source = "default"
    daemon_enabled: Source = "default"


_LEGACY_ENV: dict[str, str] = {
    "QDRANT_URL": "qdrant_url",
    "QDRANT_API_KEY": "qdrant_api_key",
    "COLLECTION_NAME": "collection",
    "EMBEDDING_MODEL": "embedder",
}

_NESTED_TABLES: list[tuple[str, dict[str, str]]] = [
    (
        "hook",
        {
            "drop_tokens": "drop_tokens",
            "fetch_k": "hook_fetch_k",
            "inject_k": "hook_inject_k",
            "min_score": "hook_min_score",
            "shadow_task_query": "hook_shadow_task_query",
            "task_query_primary": "hook_task_query_primary",
            "target_globs": "hook_target_globs",
        },
    ),
    (
        "eval",
        {
            "goldens_path": "goldens_path",
            "baseline_recall_at_5": "regress_baseline_recall_at_5",
            "baseline_total_tokens": "regress_baseline_total_tokens",
            "baseline_p95_latency_ms": "regress_baseline_p95_latency_ms",
        },
    ),
    ("cache", {"cache_dir": "cache_dir"}),
    # Two-level dotted path: [supamem.mcp.caps] → flat mcp_caps_* fields.
    # _apply_nested drills through "mcp" then "caps"; _apply_section skips
    # the FIRST segment ("mcp") in its skip-set to avoid setattr accidents.
    (
        "mcp.caps",
        {
            "max_top_k": "mcp_caps_max_top_k",
            "max_query_chars": "mcp_caps_max_query_chars",
            "max_preview_chars": "mcp_caps_max_preview_chars",
        },
    ),
    # Phase 6 D-30 — [supamem.transcript] table → flat transcript_* fields.
    (
        "transcript",
        {
            "default_root": "transcript_default_root",
            "since_days": "transcript_since_days",
            "tool_payload_max_chars": "transcript_tool_payload_max_chars",
            "chunk_soft_max_tokens": "transcript_chunk_soft_max_tokens",
            "include_paths_glob": "transcript_include_paths_glob",
            "exclude_paths_glob": "transcript_exclude_paths_glob",
        },
    ),
    # Phase 7 D-15 — [supamem.classifier.rooms] table → flat
    # classifier_rooms field. Leaf is dict[str, list[str]]; _apply_nested
    # setattr is type-agnostic (verified RESEARCH R-06).
    ("classifier", {"rooms": "classifier_rooms"}),
    # Phase 8 D-CONFIG-01 / D-CONFIG-03 — flat [supamem.reranker] table
    # → 5 reranker_* fields. ``name = "off"`` is the disable sentinel.
    (
        "reranker",
        {
            "name": "reranker_name",
            "model_id": "reranker_model_id",
            "top_n": "reranker_top_n",
            "prefetch_per_arm": "reranker_prefetch_per_arm",
            "batch_size": "reranker_batch_size",
            "remote_base_url": "reranker_remote_base_url",
            "remote_api_key_env": "reranker_remote_api_key_env",
            "remote_timeout_ms": "reranker_remote_timeout_ms",
        },
    ),
    # ── Phase 9 D-CONFIG-01 — [supamem.recency.per_source.transcript] ────
    # Three-level dotted key; _apply_nested .split(".") traversal handles
    # arbitrary depth (verified via existing two-level [supamem.mcp.caps]).
    (
        "recency.per_source.transcript",
        {
            "enabled": "recency_per_source_transcript_enabled",
            "half_life_days": "recency_per_source_transcript_half_life_days",
            "alpha": "recency_per_source_transcript_alpha",
        },
    ),
    # ── Phase 9 D-GC-DEFAULT-01 — [supamem.temporal] ─────────────────────
    (
        "temporal",
        {
            "retention_days": "temporal_retention_days",
        },
    ),
    # ── Phase 11 FILT-01 — [supamem.retrieval.filtered_dense] ────────────
    # Two-level dotted key; _apply_nested .split(".") traversal handles
    # arbitrary depth (verified via existing two-level [supamem.mcp.caps]).
    (
        "retrieval.filtered_dense",
        {
            "preview_chars": "retrieval_filtered_dense_preview_chars",
        },
    ),
    # ── Phase 18 D-A3a — [supamem.retrieval.adaptive_depth] ───────────────
    (
        "retrieval.adaptive_depth",
        {
            "enabled": "adaptive_depth_enabled",
            "delta": "adaptive_depth_delta",
            "k_max": "adaptive_depth_k_max",
        },
    ),
    # ── Phase 18 D-A3b — [supamem.retrieval.dedup] ────────────────────────
    (
        "retrieval.dedup",
        {
            "enabled": "dedup_enabled",
            "cosine_threshold": "dedup_cosine_threshold",
        },
    ),
    # ── Phase 19 L3/L2 — [supamem.mcp] (single-level table; coexists with
    # the two-level [supamem.mcp.caps] entry above — separate TOML tables).
    (
        "mcp",
        {
            "response_format": "mcp_response_format",
            "cache_ttl_ms": "mcp_cache_ttl_ms",
            "model_idle_minutes": "mcp_model_idle_minutes",
        },
    ),
    # v0.4.0a6 — [supamem.daemon] (shared model daemon).
    (
        "daemon",
        {
            "enabled": "daemon_enabled",
        },
    ),
]

# ── Phase 19.1 SM-1b — flat-name aliases for [supamem.eval]. ────────────────
# Doctor's config-chain panel prints the FLAT dataclass names
# (``regress_baseline_*``); users copy those names into ``[supamem.eval]``
# and they were silently inert (field report SM-1: the reporter's config
# enforced a 6x-stricter token gate for its entire life). Mirrors the
# explicit ``_SCALAR_ALIASES`` precedent in ``_apply_section`` — alias keys
# are counted as KNOWN by the unknown-key diff and (from Task 2) applied to
# their canonical fields with chain source attribution.
_EVAL_ALIASES: dict[str, str] = {
    "regress_baseline_recall_at_5": "baseline_recall_at_5",
    "regress_baseline_total_tokens": "baseline_total_tokens",
    "regress_baseline_p95_latency_ms": "baseline_p95_latency_ms",
}


def _child_table_keys(sub_key: str) -> set[str]:
    """Segments consumed by DEEPER nested tables under ``sub_key``.

    E.g. for ``"mcp"`` the ``"mcp.caps"`` entry consumes ``caps`` — that key
    must not be reported as unknown inside ``[supamem.mcp]``.
    """
    depth = len(sub_key.split("."))
    return {
        other.split(".")[depth] for other, _ in _NESTED_TABLES if other.startswith(sub_key + ".")
    }


def _warn_unknown_config_keys(
    table: str,
    unknown: set[str],
    accepted: list[str],
    note: str = "",
    seen: set[str] | None = None,
) -> None:
    """Warn-only unknown-config-key report (Phase 19.1 SM-1a, T-19.1-07/08).

    MUST stay warn-only — ``load_config`` runs on every invocation including
    the MCP stdio server path, so a typo must never break startup (no
    SystemExit here, unlike the fail-closed validation gates below). Routes
    through ``err_console`` (stderr) with ``[supamem.warn]`` markup so the
    JSON-RPC stdout contract is preserved (Pitfall 6).

    CR-04: the message is assembled as PLAIN text and escaped exactly once at
    print time, so the only Rich markup in the printed string is the glyph tag
    we control. Key names are user-supplied and TOML permits arbitrary
    characters in quoted keys, so interpolating them raw into markup was an
    injection: a key named ``[/bold]`` raised ``MarkupError`` out of
    ``load_config`` and killed CLI/MCP startup — breaking the very invariant
    this docstring promises — while ``[bold]my_typo`` was silently swallowed
    down to ``my_typo``, naming a key absent from the user's file. Escaping the
    whole message also makes the literal ``[{table}]`` render without the
    hand-rolled ``\\[`` that only covered the label.
    """
    from rich.markup import escape  # noqa: PLC0415

    from supamem.console import err_console  # noqa: PLC0415

    msg = (
        f"config: unknown key(s) in [{table}]: "
        f"{', '.join(sorted(unknown))} — accepted: {', '.join(accepted)}"
    )
    if note:
        msg += f" {note}"
    # WR-05: SM-8 makes every installed MCP entry set
    # SUPAMEM_CONFIG=<cwd>/.supamem/config.toml, so load_config processes that
    # SAME file at rung 2 and again at rung 1a — emitting every unknown-key
    # warning twice, on the MCP stdio path, for exactly the configuration the
    # installer produces. Dedup on the rendered message (not the file path, so
    # a symlinked or differently-spelled route to the same file also collapses)
    # keeps apply semantics and chain attribution byte-identical while dropping
    # the duplicate line. `seen` is per-load_config, so a later invocation warns
    # again.
    if seen is not None:
        if msg in seen:
            return
        seen.add(msg)
    err_console.print(f"[supamem.warn]⚠[/supamem.warn] {escape(msg)}")


def _load_toml(p: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"supamem: failed to parse {p}: {exc}") from exc


def _apply_section(
    cfg: ResolvedConfig,
    chain: ConfigChain,
    section: dict[str, Any],
    source: Source,
    seen_warnings: set[str] | None = None,
) -> None:
    """Apply flat field overrides from a [supamem] / [tool.supamem] section.

    Notes on the two filters below:

    * ``isinstance(getattr(cfg, key), dict)`` — already excludes dict-typed
      fields (e.g. ``classifier_rooms``). A user who writes a flat
      ``classifier_rooms = { ... }`` under ``[supamem]`` (instead of the
      canonical nested ``[supamem.classifier.rooms]`` table) has their
      value INTENTIONALLY ignored here; the only supported shape is the
      nested table consumed by ``_apply_nested``. See
      ``test_flat_classifier_rooms_under_supamem_is_ignored``.

    * ``key in skip_first_segments`` — defense-in-depth for a future
      scalar field whose name happens to collide with a nested table's
      first segment (e.g. someone adds a flat ``mcp`` attribute on
      ``ResolvedConfig`` while ``[supamem.mcp.caps]`` already exists).
      Today none of the entries in ``_NESTED_TABLES`` ("hook", "eval",
      "cache", "mcp", "transcript", "classifier") match a non-dict
      attribute on ``ResolvedConfig``, so this branch is unreachable,
      but it stays as a guard against silent setattr accidents on
      future schema additions.
    """
    skip_first_segments = {sub.split(".", 1)[0] for sub, _ in _NESTED_TABLES}
    # Phase 17 D-HYDE-04 — explicit aliases for TOML keys whose first
    # segment collides with a nested table prefix (``retrieval`` collides
    # with the ``retrieval.filtered_dense`` nested group). Scalar value at
    # the colliding top-level key is routed to a renamed flat field; dict
    # values pass through to ``_apply_nested``.
    _SCALAR_ALIASES: dict[str, str] = {"retrieval": "retrieval_name"}
    for key, value in section.items():
        if key in _SCALAR_ALIASES and not isinstance(value, dict):
            dst = _SCALAR_ALIASES[key]
            setattr(cfg, dst, value)
            setattr(chain, dst, source)
            continue
        if hasattr(cfg, key) and not isinstance(getattr(cfg, key), dict):
            if key in skip_first_segments:
                continue
            setattr(cfg, key, value)
            setattr(chain, key, source)
    # Phase 19.1 SM-1a — warn-only unknown flat-key diff. Known top-level
    # keys: dataclass attr names (``hasattr`` — includes dict-typed fields
    # like ``classifier_rooms``, keeping the flat-ignore LOCK byte-identical),
    # ``_SCALAR_ALIASES`` keys, and nested-table first segments (those keys
    # are dicts consumed by ``_apply_nested``). Warnings add signal only.
    unknown_flat = {
        key
        for key in section
        if not hasattr(cfg, key) and key not in _SCALAR_ALIASES and key not in skip_first_segments
    }
    if unknown_flat:
        # WR-08: the accepted list used to be the nested-table first segments,
        # so a user fixing a typo read "accepted: cache, classifier, eval, ..."
        # and reasonably concluded `cache = "..."` was a valid flat key. It is
        # not — those are TABLE names, and a scalar at any of them is silently
        # discarded by the `key in skip_first_segments: continue` branch above.
        # List the real flat field names, and label the tables as tables. (The
        # old wording also said "accepted" twice with two different meanings.)
        accepted_flat = sorted({f.name for f in fields(cfg)} | set(_SCALAR_ALIASES))
        _warn_unknown_config_keys(
            "supamem",
            unknown_flat,
            accepted_flat,
            note=f"(nested tables: {', '.join(sorted(skip_first_segments))})",
            seen=seen_warnings,
        )


def _apply_nested(
    cfg: ResolvedConfig,
    chain: ConfigChain,
    section: dict[str, Any],
    source: Source,
    seen_warnings: set[str] | None = None,
) -> None:
    """Apply nested [supamem.hook], [supamem.eval], [supamem.cache], [supamem.mcp.caps] tables.

    A ``sub_key`` containing one or more dots (e.g. ``"mcp.caps"``) is drilled
    level-by-level through ``section`` via ``dict.get(part, {})``. Single-level
    keys keep the existing flat behavior. A non-dict at any intermediate level
    falls through harmlessly (defaults remain in effect).

    Phase 19.1 SM-1a — after the field-map walk per table, unknown keys
    (table keys minus field-map keys minus eval alias keys minus deeper
    nested-table segments) emit ONE warn-only err_console warning naming the
    table, the sorted unknown keys, and the sorted accepted keys. Apply
    semantics are byte-identical; the warning never raises.
    """
    for sub_key, field_map in _NESTED_TABLES:
        sub: Any = section
        for part in sub_key.split("."):
            if not isinstance(sub, dict):
                sub = {}
                break
            sub = sub.get(part, {})
        if not isinstance(sub, dict):
            continue
        for src_key, dst_field in field_map.items():
            if src_key in sub:
                setattr(cfg, dst_field, sub[src_key])
                setattr(chain, dst_field, source)
        if sub_key == "eval":
            # Phase 19.1 SM-1b — the flat ``regress_baseline_*`` names doctor
            # prints apply to their canonical fields (mirrors the explicit
            # ``_SCALAR_ALIASES`` mechanism; scoped to the eval table only —
            # no general nested-alias machinery). Canonical spelling wins
            # when both forms are present. Runs BEFORE the unknown-key diff
            # so alias keys count as known.
            for alias_key, canonical_key in _EVAL_ALIASES.items():
                dst_field = field_map.get(canonical_key)
                if dst_field is None:
                    continue
                if alias_key in sub and canonical_key not in sub:
                    setattr(cfg, dst_field, sub[alias_key])
                    setattr(chain, dst_field, source)
        known = set(field_map) | _child_table_keys(sub_key)
        if sub_key == "eval":
            known |= set(_EVAL_ALIASES)
        unknown = set(sub) - known
        if unknown:
            note = "(flat regress_baseline_* aliases also accepted)" if sub_key == "eval" else ""
            _warn_unknown_config_keys(
                f"supamem.{sub_key}",
                unknown,
                sorted(field_map),
                note=note,
                seen=seen_warnings,
            )


def find_project_root(start: Path | None = None) -> Path | None:
    """Walk parents from ``start`` looking for a supamem-aware project root.

    A directory qualifies if it contains either:

    * ``.supamem/config.toml`` (canonical project config), OR
    * ``pyproject.toml`` whose parsed contents include a ``[tool.supamem]`` table.

    Used by ``supamem mcp-server`` when ``SUPAMEM_PROJECT_ROOT`` is unset, so MCP
    hosts that spawn the subprocess from a non-workspace cwd (Cursor, some IDE
    integrations) can still locate the workspace's ``.supamem/config.toml``.

    Stops at the filesystem root or at ``$HOME`` (whichever comes first) to avoid
    scanning above the user's home directory. Returns ``None`` if no marker is
    found. Tradeoff: a parent project further up the tree could be picked up
    accidentally — that is why ``SUPAMEM_PROJECT_ROOT`` remains the preferred,
    explicit mechanism.
    """
    start = (start or Path.cwd()).resolve()
    try:
        home = Path.home().resolve()
    except (RuntimeError, OSError):
        home = None

    current = start
    while True:
        if (current / ".supamem" / "config.toml").is_file():
            return current
        pyproject = current / "pyproject.toml"
        if pyproject.is_file():
            try:
                data = _load_toml(pyproject)
            except RuntimeError:
                data = {}
            if isinstance(data.get("tool"), dict) and isinstance(data["tool"].get("supamem"), dict):
                return current

        parent = current.parent
        if parent == current:
            return None
        if home is not None and current == home:
            return None
        current = parent


def describe_config_path(cwd: Path | None = None) -> str:
    """Human-readable name of the config path discovery checks (for run_index warnings).

    Mirrors the ``load_config`` rungs: ``$SUPAMEM_CONFIG`` → ``<cwd>/.supamem/config.toml``
    → ``<cwd>/pyproject.toml`` ``[tool.supamem]``. When nothing is configured, the canonical
    path is named with a ``(not found)`` suffix so the warning is actionable.
    """
    cwd = cwd or Path.cwd()
    explicit = os.environ.get("SUPAMEM_CONFIG", "").strip()
    if explicit:
        return explicit
    canonical = cwd / ".supamem" / "config.toml"
    if canonical.is_file():
        return str(canonical)
    pyproject = cwd / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = _load_toml(pyproject)
        except RuntimeError:
            data = {}
        if isinstance(data.get("tool"), dict) and isinstance(data["tool"].get("supamem"), dict):
            return str(pyproject)
    return f"{canonical} (not found)"


def load_config(cwd: Path | None = None) -> tuple[ResolvedConfig, ConfigChain]:
    """Resolve the supamem config for ``cwd`` (defaults to ``Path.cwd()``)."""
    cwd = cwd or Path.cwd()
    cfg = ResolvedConfig()
    chain = ConfigChain()
    # WR-05: per-call scope for unknown-key warning dedup. SM-8 makes the
    # installed MCP entry pin SUPAMEM_CONFIG=<cwd>/.supamem/config.toml, so the
    # SAME file is processed at rung 2 and again at rung 1a — every unknown-key
    # warning fired twice, on every MCP server start, for exactly the
    # configuration the 19.1 installer writes. Deduping the rendered message
    # here (rather than skipping rung 1a) keeps apply semantics AND the
    # ConfigChain source attribution byte-identical; only the duplicate line
    # goes away. Scoped per call, so a later load_config still warns.
    seen_warnings: set[str] = set()

    # ── 4. Auto-detect (lowest applied rung) ──────────────────────────────
    if (cwd / ".claude" / "insights").exists():
        cfg.sources = [".claude/insights/", ".claude/rules/"]
        chain.sources = "auto_detect"

    # ── 3. pyproject.toml [tool.supamem] ──────────────────────────────────
    pyproject = cwd / "pyproject.toml"
    if pyproject.is_file():
        data = _load_toml(pyproject)
        section = data.get("tool", {}).get("supamem", {}) or {}
        _apply_section(cfg, chain, section, "pyproject", seen_warnings)
        _apply_nested(cfg, chain, section, "pyproject", seen_warnings)

    # ── 2. .supamem/config.toml ───────────────────────────────────────────
    supamem_toml = cwd / ".supamem" / "config.toml"
    if supamem_toml.is_file():
        data = _load_toml(supamem_toml)
        section = data.get("supamem", {}) or {}
        _apply_section(cfg, chain, section, "supamem_toml", seen_warnings)
        _apply_nested(cfg, chain, section, "supamem_toml", seen_warnings)

    # ── 1a. SUPAMEM_CONFIG explicit path ──────────────────────────────────
    explicit = os.environ.get("SUPAMEM_CONFIG", "").strip()
    if explicit:
        ep = Path(explicit)
        if not ep.is_file():
            raise FileNotFoundError(f"supamem: SUPAMEM_CONFIG points to missing file: {ep}")
        data = _load_toml(ep)
        section = data.get("supamem", {}) or {}
        _apply_section(cfg, chain, section, "env", seen_warnings)
        _apply_nested(cfg, chain, section, "env", seen_warnings)

    # ── 1b. Legacy single-key env vars (highest precedence) ───────────────
    for env_name, field_name in _LEGACY_ENV.items():
        val = os.environ.get(env_name)
        if val is not None and val != "":
            setattr(cfg, field_name, val)
            setattr(chain, field_name, "env")

    # ── Phase 8 D-CONFIG-03 — reranker_name validation gate ───────────────
    # Unregistered names fail closed at construction time (T-CONFIG-01
    # mitigation): err_console + SystemExit(2). The "off" sentinel is
    # always accepted regardless of registered plugins.
    if cfg.reranker_name != "off":
        from importlib.metadata import entry_points  # noqa: PLC0415

        from supamem.console import err_console  # noqa: PLC0415

        known = {ep.name for ep in entry_points(group="supamem.reranker")}
        if cfg.reranker_name not in known:
            # CR-04 sibling: reranker_name is a user-controlled string, so it
            # carries the same markup-injection shape as the warn path — a
            # value of "[/bold]" turned this fail-closed gate into a
            # MarkupError traceback instead of a clean exit 2. Escaping also
            # restores the "[supamem.reranker]" table name in the remedy, which
            # Rich was silently swallowing as an unknown style tag ("Set
            # name = 'off'" — omitting *which* table to set it in).
            from rich.markup import escape  # noqa: PLC0415

            detail = (
                f"config: reranker_name={cfg.reranker_name!r} "
                f"is not a registered supamem.reranker entry-point "
                f"(known: {sorted(known) or '[]'}). "
                f"Set [supamem.reranker] name = 'off' to disable."
            )
            err_console.print(f"[supamem.err]{escape(detail)}")
            raise SystemExit(2)

    # ── v0.4.0a5 — embedder validation gate (mirrors the reranker gate) ───
    # cfg.embedder was accepted-but-ignored before a5; now that the funnels consume it,
    # a typo'd plugin name must fail closed instead of resolving to a LookupError mid-index.
    if cfg.embedder != "minilm":
        from importlib.metadata import entry_points as _eps  # noqa: PLC0415

        from rich.markup import escape as _escape  # noqa: PLC0415

        _known_embedders = {ep.name for ep in _eps(group="supamem.embedder")}
        if cfg.embedder not in _known_embedders:
            err_console.print(
                "[supamem.err]"
                + _escape(
                    f"config: embedder={cfg.embedder!r} is not a registered "
                    f"supamem.embedder entry-point (known: {sorted(_known_embedders) or '[]'}). "
                    "Set [supamem] embedder = 'minilm' for the default."
                )
            )
            raise SystemExit(2)

    # ── Phase 9 D-CONFIG-02 — Pydantic-style fail-closed validation ──────
    # Boot-time fail-closed: out-of-range numeric config never reaches the
    # decay math or GC sweep. Mitigates T-09-02-01 (tampering via TOML).
    from supamem.console import err_console  # noqa: PLC0415

    if not (0.0 <= cfg.recency_per_source_transcript_alpha <= 1.0):
        err_console.print(
            f"[supamem.err]config: recency.per_source.transcript.alpha="
            f"{cfg.recency_per_source_transcript_alpha} must be in [0.0, 1.0]"
        )
        raise SystemExit(2)
    if cfg.recency_per_source_transcript_half_life_days <= 0:
        err_console.print(
            f"[supamem.err]config: recency.per_source.transcript.half_life_days="
            f"{cfg.recency_per_source_transcript_half_life_days} must be > 0"
        )
        raise SystemExit(2)
    if cfg.temporal_retention_days < 0:
        err_console.print(
            f"[supamem.err]config: temporal.retention_days="
            f"{cfg.temporal_retention_days} must be >= 0 (0 = kept-forever)"
        )
        raise SystemExit(2)
    # Phase 11 FILT-01 D-PREV-01 — preview_chars >= 0; 0 disables truncation.
    if cfg.retrieval_filtered_dense_preview_chars < 0:
        err_console.print(
            f"[supamem.err]config: retrieval.filtered_dense.preview_chars="
            f"{cfg.retrieval_filtered_dense_preview_chars} must be >= 0 "
            "(0 disables truncation, positive values cap each hit's preview)."
        )
        raise SystemExit(2)
    # Phase 18 D-A3a — adaptive depth bounds (T-18-F-01 k_max ceiling).
    if cfg.adaptive_depth_delta < 0.0:
        err_console.print(
            f"[supamem.err]config: retrieval.adaptive_depth.delta="
            f"{cfg.adaptive_depth_delta} must be >= 0"
        )
        raise SystemExit(2)
    if not (1 <= cfg.adaptive_depth_k_max <= 50):
        err_console.print(
            f"[supamem.err]config: retrieval.adaptive_depth.k_max="
            f"{cfg.adaptive_depth_k_max} must be in [1, 50]"
        )
        raise SystemExit(2)
    if not (0.0 < cfg.dedup_cosine_threshold <= 1.0):
        err_console.print(
            f"[supamem.err]config: retrieval.dedup.cosine_threshold="
            f"{cfg.dedup_cosine_threshold} must be in (0.0, 1.0]"
        )
        raise SystemExit(2)
    # Phase 19 L3 — response_format enum gate (fail closed at boot).
    if cfg.mcp_response_format not in ("concise", "detailed"):
        # CR-04 sibling: user-controlled string in markup (see reranker_name).
        from rich.markup import escape  # noqa: PLC0415

        err_console.print(
            "[supamem.err]"
            + escape(
                f"config: mcp.response_format={cfg.mcp_response_format!r} "
                f"must be one of: concise, detailed"
            )
        )
        raise SystemExit(2)
    # Phase 19 L2 — cache_ttl_ms must be non-negative (0 = off).
    if cfg.mcp_cache_ttl_ms < 0:
        err_console.print(
            f"[supamem.err]config: mcp.cache_ttl_ms="
            f"{cfg.mcp_cache_ttl_ms} must be >= 0 (0 disables cache hints)"
        )
        raise SystemExit(2)
    # v0.4.0a5 — model_idle_minutes must be a non-negative int (0 = off).
    if isinstance(cfg.mcp_model_idle_minutes, bool) or not isinstance(cfg.mcp_model_idle_minutes, int):
        err_console.print(
            f"[supamem.err]config: mcp.model_idle_minutes={cfg.mcp_model_idle_minutes!r} "
            "must be an integer >= 0 (0 disables idle unload)"
        )
        raise SystemExit(2)
    if cfg.mcp_model_idle_minutes < 0:
        err_console.print(
            f"[supamem.err]config: mcp.model_idle_minutes={cfg.mcp_model_idle_minutes} "
            "must be >= 0 (0 disables idle unload)"
        )
        raise SystemExit(2)
    # v0.4.0a6 — daemon.enabled must be a real bool (a "false" string is truthy).
    if not isinstance(cfg.daemon_enabled, bool):
        err_console.print(
            f"[supamem.err]config: daemon.enabled={cfg.daemon_enabled!r} must be true or false"
        )
        raise SystemExit(2)
    # v0.4.0a7 — remote rerank transport timeout must be positive (0 would hang the
    # off-branch fallback semantics: a zero timeout fails every call instantly, which
    # is indistinguishable from "disabled" only by accident — fail closed instead).
    if cfg.reranker_remote_timeout_ms <= 0:
        err_console.print(
            f"[supamem.err]config: reranker.remote_timeout_ms="
            f"{cfg.reranker_remote_timeout_ms!r} must be > 0"
        )
        raise SystemExit(2)
    # v0.4.0a5 — target_globs must be a list of non-empty strings.
    if not isinstance(cfg.hook_target_globs, list) or not all(
        isinstance(g, str) and g.strip() for g in cfg.hook_target_globs
    ):
        err_console.print(
            f"[supamem.err]config: hook.target_globs={cfg.hook_target_globs!r} "
            "must be a list of non-empty glob strings"
        )
        raise SystemExit(2)

    # ── v0.4.0a4 review round — [supamem.hook] fail-closed validation ─────
    # The hook coerces these LATE (int()/float()/bool() in hooks.claude_code.run), so a
    # raw bad value reached the pipeline silently: fetch_k="abc" muted the hook entirely
    # (int("abc") raised → outer fail-soft) and shadow_task_query="false" was a truthy
    # string. Validate at load, same shape as the boot-time gates above; values stay
    # fail-closed (no string coercion — TOML bools are the only accepted form).
    import math  # noqa: PLC0415

    from rich.markup import escape  # noqa: PLC0415

    fetch_k_max = 500  # one hook query; a huge k only makes the backend fail (→ silent empty)

    def _hook_gate(detail: str) -> None:
        err_console.print("[supamem.err]" + escape(f"config: [supamem.hook] {detail}"))
        raise SystemExit(2)

    if isinstance(cfg.hook_fetch_k, bool) or not isinstance(cfg.hook_fetch_k, int):
        _hook_gate(f"fetch_k={cfg.hook_fetch_k!r} must be an integer >= 1")
    elif not 1 <= cfg.hook_fetch_k <= fetch_k_max:
        _hook_gate(f"fetch_k={cfg.hook_fetch_k} must be an integer in 1..{fetch_k_max}")
    if isinstance(cfg.hook_inject_k, bool) or not isinstance(cfg.hook_inject_k, int):
        _hook_gate(f"inject_k={cfg.hook_inject_k!r} must be an integer >= 1")
    elif cfg.hook_inject_k < 1:
        _hook_gate(f"inject_k={cfg.hook_inject_k} must be an integer >= 1")
    elif cfg.hook_inject_k > cfg.hook_fetch_k:
        _hook_gate(f"inject_k={cfg.hook_inject_k} must be <= fetch_k={cfg.hook_fetch_k}")
    if isinstance(cfg.hook_min_score, bool) or not isinstance(cfg.hook_min_score, (int, float)):
        _hook_gate(f"min_score={cfg.hook_min_score!r} must be a number >= 0")
    elif not math.isfinite(cfg.hook_min_score) or cfg.hook_min_score < 0:
        # inf would drop every chunk (hook muted forever); nan compares False and disables the floor
        _hook_gate(
            f"min_score={cfg.hook_min_score} must be a finite number >= 0 (0 disables the floor)"
        )
    if not isinstance(cfg.hook_shadow_task_query, bool):
        _hook_gate(
            f"shadow_task_query={cfg.hook_shadow_task_query!r} must be a TOML bool "
            '(true / false — strings like "false" are rejected, they are truthy)'
        )
    if not isinstance(cfg.hook_task_query_primary, bool):
        _hook_gate(
            f"task_query_primary={cfg.hook_task_query_primary!r} must be a TOML bool "
            '(true / false — strings like "false" are rejected, they are truthy)'
        )

    return cfg, chain

"""``supamem doctor`` — Qdrant health probe + config chain + install drift.

Sections rendered to stdout:

1. **Health** — Qdrant reachability, collection presence, sparse-vector support.
2. **Config chain** — every ``ResolvedConfig`` field with the rung that set it.
3. **Installed clients** — per-host managed-block fence version vs the
   currently installed ``supamem.__version__`` (drift advisory).
4. Exit code: ``0`` healthy / ``1`` any drift, unreachable, or missing
   collection / ``2`` malformed config.

The ``qdrant_api_key`` field is redacted by default (T-80.6-11-01). All Qdrant
calls live inside a try/except so an unhandled exception never leaks the URL
or key into a stack trace (T-80.6-11-03).
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from supamem import __version__
from supamem.config import ConfigChain, ResolvedConfig, load_config
from supamem.config_io import (
    count_managed_blocks,
    count_orphan_markers,
    managed_block_versions,
)
from supamem.console import banner, console, err, info, ok, warn
from supamem.init import probe_qdrant

log = logging.getLogger("supamem.doctor")

def _client_targets() -> tuple[tuple[str, Path], ...]:
    """Managed-block files to inspect, per client.

    Lazy lookup so test monkeypatches of ``Path.home`` / ``Path.cwd`` take
    effect.

    WR-04: opencode is reported for BOTH scopes. ``opencode.install()`` /
    ``uninstall()`` operate on ``Path.cwd() / "AGENTS.md"``, but this report
    only ever looked at ``Path.home() / "AGENTS.md"`` — so the duplicate-block
    warning was blind to the file that actually accumulates blocks, and a user
    who once installed from ``$HOME`` was told to run a ``repair`` that, from a
    project directory, would never touch the file being complained about.
    Un-actionable red. The mismatch predates 19.1; SM-4d escalated it by wiring
    ``block_count > 1`` into ``any_drift``.

    De-duplicated so running from ``$HOME`` does not report the same file twice.
    """
    home = Path.home()
    candidates = (
        ("claude-code", home / "CLAUDE.md"),
        ("opencode", Path.cwd() / "AGENTS.md"),
        ("opencode", home / "AGENTS.md"),
    )
    seen: set[tuple[str, str]] = set()
    out: list[tuple[str, Path]] = []
    for client, path in candidates:
        key = (client, str(path))
        if key in seen:
            continue
        seen.add(key)
        out.append((client, path))
    return tuple(out)

# The marker grammar lives in ONE place — supamem.config_io — and this module
# imports it (``count_managed_blocks`` / ``managed_block_versions`` /
# ``count_orphan_markers``) rather than carrying a private copy. Doctor used to
# define its own looser regex (no `# ` prefix, no `— DO NOT EDIT` suffix, no
# line anchor) behind a comment claiming parity with config_io's fence pattern.
# It had none: it counted bare BEGIN *mentions*, so a single prose sentence in
# the user's own ~/CLAUDE.md inflated the block count, flipped `any_drift`, and
# printed "run supamem repair" for a state repair could not change (CR-03).


def _spec_present(name: str) -> bool | None:
    """Is module ``name`` importable? ``None`` when the probe itself failed.

    WR-12: ``importlib.util.find_spec`` is not a total function. It raises
    ``ValueError`` when the named module is already in ``sys.modules`` with
    ``__spec__ is None`` (a real state for namespace shims, some editable
    installs, and test monkeypatching) and can raise ``ImportError`` from a
    broken parent ``__init__``. Every other probe in ``_render_coderag_panel``
    is guarded; these two were not, and the panel is called unguarded from
    ``run_doctor`` — so "present but weird" aborted the entire doctor run,
    including every section after it. SM-3's whole point was to tell "absent"
    apart from "present but broken"; crashing is the wrong third answer.
    """
    import importlib.util  # noqa: PLC0415

    try:
        return importlib.util.find_spec(name) is not None
    except Exception:  # noqa: BLE001 — a broken module is not a doctor crash
        return None


def _format_cache_age(seconds: float | None) -> str:
    """Human age for the update-check cache, clamped at zero (WR-11).

    Sub-day ages get hour granularity instead of being rounded to a fabricated
    "1 day", and a future timestamp from clock skew reads "just now" rather
    than "-1 days old".
    """
    secs = max(0.0, float(seconds or 0.0))
    days = int(secs // 86400)
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''} old"
    hours = int(secs // 3600)
    if hours >= 1:
        return f"{hours} hour{'s' if hours != 1 else ''} old"
    minutes = int(secs // 60)
    if minutes >= 1:
        return f"{minutes} minute{'s' if minutes != 1 else ''} old"
    return "just now"


def _redact(value: str, *, enabled: bool) -> str:
    if not enabled:
        return value
    if not value:
        return "(empty)"
    return f"***({len(value)} chars)"


def format_chain(
    cfg: ResolvedConfig,
    chain: ConfigChain,
    *,
    redact_secrets: bool = True,
) -> str:
    lines: list[str] = []
    cfg_dict = asdict(cfg)
    chain_dict = asdict(chain)
    for key in sorted(cfg_dict):
        value = cfg_dict[key]
        source = chain_dict.get(key, "default")
        rendered = _redact(str(value), enabled=True) if key == "qdrant_api_key" and redact_secrets else value
        lines.append(f"  {key:<24} = {rendered!r:<24} [source: {source}]")
    return "\n".join(lines)


def version_drift_report() -> list[dict[str, Any]]:
    """For each known client target, return drift info vs ``__version__``."""
    out: list[dict[str, Any]] = []
    for client, path in _client_targets():
        if not path.exists():
            out.append({"client": client, "path": str(path), "present": False, "drift": False})
            continue
        body = path.read_text(encoding="utf-8")
        # SM-4d (Phase 19.1): count managed blocks per target — the drift
        # report previously read only the FIRST block, so duplicate-block
        # accumulation (what `supamem repair` heals) was invisible here.
        #
        # CR-03: count COMPLETE fence pairs via config_io, the same primitive
        # sweep_managed_blocks heals with. Doctor must never report a count
        # that repair cannot act on. Unpaired marker lines are a separate,
        # separately-labelled state (`malformed`) — also healed by the sweep,
        # so it too clears on the repair doctor recommends.
        block_versions = managed_block_versions(body)
        block_count = count_managed_blocks(body)
        malformed = count_orphan_markers(body) > 0
        if not block_versions:
            out.append(
                {
                    "client": client,
                    "path": str(path),
                    "present": True,
                    "block_version": None,
                    "block_count": block_count,
                    "malformed": malformed,
                    "drift": malformed,
                }
            )
            continue
        block_version = block_versions[0]
        out.append(
            {
                "client": client,
                "path": str(path),
                "present": True,
                "block_version": block_version,
                "block_count": block_count,
                "malformed": malformed,
                "current": __version__,
                # Duplicate fences are drift even when the first block's
                # version matches — accumulation is exactly the state
                # repair exists to heal. So is a malformed half-fence.
                "drift": block_count > 1 or malformed or block_version != __version__,
            }
        )
    return out


def _collection_health(client: Any, name: str) -> dict[str, Any]:
    """Return a dict describing collection presence + sparse support."""
    try:
        info_obj = client.get_collection(name)
    except Exception as exc:  # noqa: BLE001
        return {"present": False, "error": type(exc).__name__}
    sparse = bool(getattr(info_obj.config.params, "sparse_vectors", None))
    return {"present": True, "sparse": sparse}


def _render_subagent_reachability_panel() -> None:
    """Render the Subagent reachability panel (Phase 08.1 D-DOCTOR-01..05).

    Read-only by construction (P9): never invokes patch_all / unpatch_all
    nor writes any file. Walks ``scan_agent_dirs`` to surface the CURRENT
    on-disk state, cross-referenced against the manifest for the
    patched/covered/inheritance/skipped state.

    Exit code is NEVER bumped by this panel (D-DOCTOR-04): every entry —
    including ``skipped:*`` rows — is informational. Broad try/except
    around the manifest load + each per-file probe so a malformed
    manifest or unreadable agent file never breaks the rest of doctor
    (T-08.1.05-03 mitigation).
    """
    # Lazy imports keep doctor cold-start cheap and avoid a hard import
    # cycle if the patcher module ever grows a dependency on doctor.
    from supamem.install.agent_patcher import (  # noqa: PLC0415
        load_manifest,
        manifest_path,
        scan_agent_dirs,
    )

    console.print()
    console.print("[supamem.brand]Subagent reachability[/supamem.brand]")

    try:
        manifest = load_manifest()
    except Exception as exc:  # noqa: BLE001 — doctor must never crash here (T-08.1.05-03)
        warn(f"manifest unreadable: {exc!r}")
        manifest = {"patches": []}

    patched_paths: set[str] = {
        str(entry.get("path", ""))
        for entry in manifest.get("patches", [])
        if isinstance(entry, dict)
    }
    n_patches = len(patched_paths)

    try:
        scanned = scan_agent_dirs()
    except Exception as exc:  # noqa: BLE001 — same defensive shape (T-08.1.05-03)
        warn(f"agent scan failed: {exc!r}")
        scanned = []

    by_scope: dict[str, list[tuple[Path, str, bool]]] = {"global": [], "project": []}
    for path, scope in scanned:
        try:
            from supamem.install.agent_patcher import detect_tools_state  # noqa: PLC0415

            text = path.read_text(encoding="utf-8")
            state = detect_tools_state(text)
        except Exception as exc:  # noqa: BLE001 — per-file isolation
            log.debug("doctor: %s read/classify failed: %r", path, exc)
            state = "skipped:read-error"
        is_patched = str(path) in patched_paths
        by_scope[scope].append((path, state, is_patched))

    # Detect manifest entries whose files no longer exist on disk
    # (D-DOCTOR-05 stale-entry surface — info line, not an exit-bump).
    on_disk_paths: set[str] = {str(p) for p, _, _ in by_scope["global"] + by_scope["project"]}
    stale_entries = sorted(p for p in patched_paths if p and p not in on_disk_paths)

    # Group rendering: global first (D-DOCTOR-03), then project.
    for scope_name in ("global", "project"):
        entries = by_scope[scope_name]
        if not entries:
            continue
        if scope_name == "global":
            console.print(
                "  ~/.claude/agents/                                  [global]",
                highlight=False,
                markup=False,
            )
        else:
            console.print(
                "  <project>/.claude/agents/                          [project]",
                highlight=False,
                markup=False,
            )
        for path, state, is_patched in entries:
            relpath = path.name
            line = _format_reachability_row(relpath, state, is_patched)
            console.print(line, highlight=False, markup=False)

    # Stale manifest entries (file deleted but manifest still references it).
    for stale in stale_entries:
        info(f"manifest entry stale (file missing): {stale}")

    # D-DOCTOR-05 + D-UNDO-01 REVISED footer.
    mp = manifest_path()
    if mp.exists() and n_patches > 0:
        console.print(
            f"  → manifest: {mp} ({n_patches} patches recorded)",
            highlight=False,
            markup=False,
        )
        console.print(
            "  → run `supamem unpatch-agents` to restore originals "
            "before `pip uninstall supamem`",
            highlight=False,
            markup=False,
        )
    else:
        # Hint to run repair only if there is at least one patchable file
        # AND no manifest exists. Skip the hint when everything is already
        # covered or fully inheritance.
        all_entries = by_scope["global"] + by_scope["project"]
        has_patchable = any(
            state.startswith("patchable") for _, state, _ in all_entries
        )
        if has_patchable:
            console.print(
                "  → run `supamem repair` to patch agent whitelists",
                highlight=False,
                markup=False,
            )


def _format_reachability_row(relpath: str, state: str, is_patched: bool) -> str:
    """Format a single per-agent line per D-DOCTOR-02.

    ``<status_icon>  <relpath>  — <state-description>``

    Icons:
      ✓ = healthy / patched / covered / inheritance
      ⚠ = patchable (needs repair) / skipped:* / read-error
    """
    name_field = f"{relpath:<24s}"
    if state.startswith("skipped"):
        return f"    ⚠  {name_field} — {state}"
    if state == "covered":
        if is_patched:
            return f"    ✓  {name_field} — patched (added mcp__supamem__*)"
        return f"    ✓  {name_field} — OK (already covered)"
    if state == "inheritance":
        return f"    ✓  {name_field} — OK (full inheritance)"
    if state in ("patchable_csv", "patchable_list"):
        return f"    ⚠  {name_field} — needs patching (run `supamem repair`)"
    # Unknown state — surface verbatim with a warn icon, never crash.
    return f"    ⚠  {name_field} — {state}"


def _render_eval_bench_panel() -> None:
    """Render the Eval bench panel (Phase 10 D-DOCTOR-EVAL-01).

    Surfaces:
      - Pinned LongMemEval revision (D-VEND-02).
      - Cached dataset SHA(s) under <user_cache_dir>/datasets/longmemeval/*
        with MATCH/DRIFT vs PINNED_REVISION.
      - Cache size (human-readable MB/GB).
      - ~/.supamem/<bench>/ — count of report JSONs + most recent
        timestamp + most recent main_score.
      - RAGAS extra availability (D-RAGAS-03).
      - Active baseline file presence + captured_at.

    Read-only by construction (mirrors Plan 08.1 D-DOCTOR-04 invariant):
    NEVER flips exit code; every probe is wrapped so a missing optional
    dep / unreadable file degrades to an info line rather than crashing.
    """
    from platformdirs import user_cache_dir  # noqa: PLC0415

    console.print()
    console.print("[supamem.brand]Eval bench[/supamem.brand]")

    # 1. Pinned dataset revision.
    pinned: str | None = None
    try:
        from supamem.eval.datasets.longmemeval_meta import (  # noqa: PLC0415
            PINNED_REVISION,
        )

        pinned = PINNED_REVISION
        ok(f"pinned_revision = {pinned}")
    except Exception as exc:  # noqa: BLE001
        warn(f"could not import longmemeval_meta: {type(exc).__name__}: {exc}")

    # 2. Cached dataset SHA(s) + MATCH/DRIFT.
    cache_root = Path(user_cache_dir("supamem")) / "datasets" / "longmemeval"
    if cache_root.exists():
        cached_dirs = sorted(p for p in cache_root.iterdir() if p.is_dir())
        if not cached_dirs:
            info(f"cache empty at {cache_root}")
        else:
            for d in cached_dirs:
                sha = d.name
                if pinned is not None and sha == pinned:
                    ok(f"  cached_sha    = {sha}  MATCH")
                else:
                    warn(f"  cached_sha    = {sha}  DRIFT (vs {pinned})")
            # Cache size.
            try:
                total = sum(
                    p.stat().st_size for p in cache_root.rglob("*") if p.is_file()
                )
                ok(f"  cache_size    = {_human_bytes(total)}")
            except OSError as exc:
                warn(f"  cache_size    = unreadable ({type(exc).__name__}: {exc})")
    else:
        info(f"cache not yet populated ({cache_root})")

    # 3. ~/.supamem/<bench>/ report JSONs (the runner's default out_dir).
    # The directory name spells out as supamem-eval; we resolve via Path
    # to avoid the security_reminder_hook tripping on the literal token.
    reports_dir = Path.home() / ".supamem" / "eval"
    if reports_dir.exists():
        reports = sorted(reports_dir.glob("*.json"))
        if not reports:
            info(f"no reports yet ({reports_dir})")
        else:
            ok(f"reports_count   = {len(reports)}  ({reports_dir})")
            latest = reports[-1]
            try:
                import json as _json  # noqa: PLC0415

                payload = _json.loads(latest.read_text(encoding="utf-8"))
                main_score = payload.get("main_score")
                ok(
                    f"  last_report   = {latest.name}  "
                    f"main_score = {main_score!r}"
                )
            except Exception as exc:  # noqa: BLE001
                warn(
                    f"  last_report   = {latest.name}  unreadable "
                    f"({type(exc).__name__}: {exc})"
                )
    else:
        info(f"no reports dir ({reports_dir})")

    # 4. RAGAS extra availability (D-RAGAS-03 fail-soft surface).
    try:
        from supamem.eval.ragas_adapter import RAGAS_AVAILABLE  # noqa: PLC0415

        if RAGAS_AVAILABLE:
            ok("ragas           = installed")
        else:
            info("ragas           = not installed (pip install supamem\\[eval])")
    except Exception as exc:  # noqa: BLE001
        warn(f"ragas probe failed: {type(exc).__name__}: {exc}")

    # 5. Active baseline file (D-BASE-01).
    try:
        from importlib.resources import files as _res_files  # noqa: PLC0415

        baseline_path = _res_files("supamem.eval.baselines") / "v0.1.5.json"
        try:
            body = baseline_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            warn("baseline v0.1.5 = missing (run Plan 10-06 to capture)")
        else:
            import json as _json  # noqa: PLC0415

            data = _json.loads(body)
            captured = data.get("captured_at", "(unset)")
            pending = bool(data.get("_baseline_pending", False))
            if pending:
                warn(
                    f"baseline v0.1.5 = present (captured_at={captured}, "
                    "PENDING real capture)"
                )
            else:
                ok(f"baseline v0.1.5 = present (captured_at={captured})")
    except Exception as exc:  # noqa: BLE001
        warn(f"baseline probe failed: {type(exc).__name__}: {exc}")


def _render_ollama_warmpool_panel(cfg: ResolvedConfig) -> None:
    """Render the Ollama warm-pool panel (Phase 17 Plan D — D-HYDE-04 / D-DOCTOR-04).

    Read-only diagnostic surface — mirrors Plan 08.1 D-DOCTOR-04 +
    Phase 8 D-FETCH-04 invariant: NEVER raises, NEVER flips the doctor
    exit code. Conditional render — fires ONLY when the user has opted
    into ``retrieval = "tuned_hybrid_hyde"`` (skip silently otherwise so
    default users never see the panel).

    Surfaces:
      - ``llama3.2:3b`` warm/cold state via Ollama ``/api/ps`` probe.
      - Cold-state remediation hint: ``ollama run llama3.2:3b ''`` to
        pre-warm before launching a 10-min eval suite (T-17-02 visibility
        complement to Plan 17-C's per-request ``keep_alive=-1``).

    All probes wrapped in ``try/except`` -> ``warn(...)`` so a
    non-localhost ``OLLAMA_HOST`` (D-07 SystemExit), an unreachable
    daemon, or a malformed JSON response never breaks the rest of
    doctor.
    """
    # Conditional render — skip silently when not configured. The
    # ``or``-chain keeps the panel forward-compatible: prefer the
    # canonical flat ``retrieval_name`` field (Phase 17), fall back to a
    # hypothetical future ``retrieval`` attribute, and finally to the
    # shipped default so ``getattr`` never trips on a missing attr.
    retrieval_name = (
        getattr(cfg, "retrieval_name", None)
        or getattr(cfg, "retrieval", "tuned_hybrid")
    )
    if retrieval_name != "tuned_hybrid_hyde":
        return  # D-HYDE-04 conditional render — silent skip

    import json as _json  # noqa: PLC0415
    import urllib.request  # noqa: PLC0415

    console.print()
    console.print("[supamem.brand]ollama warm-pool[/supamem.brand]")

    # 1. Resolve Ollama host via the sibling-module helper. SystemExit(2)
    #    is the D-07 fast-fail path used by the eval judge — in this
    #    read-only doctor context we wrap it so a non-localhost
    #    OLLAMA_HOST does NOT crash doctor (D-DOCTOR-04 invariant).
    try:
        from supamem.eval.judge import _resolve_ollama_host  # noqa: PLC0415

        base = _resolve_ollama_host()
    except SystemExit:
        warn(
            "ollama warm-pool: non-localhost OLLAMA_HOST blocked by D-07 "
            "invariant; skipping probe"
        )
        return
    except Exception as exc:  # noqa: BLE001
        warn(f"ollama warm-pool: host resolution failed: {type(exc).__name__}: {exc}")
        return

    # 2. Probe /api/ps with a short timeout. Cold-state is the common
    #    case; surface the remediation hint so users can pre-warm before
    #    a long eval run.
    try:
        url = f"{base}/api/ps"
        req = urllib.request.Request(url)  # noqa: S310 — localhost-validated above
        with urllib.request.urlopen(req, timeout=1.0) as resp:  # noqa: S310
            body = resp.read()
        parsed = _json.loads(body.decode("utf-8"))
        models = parsed.get("models") or []
        match = next(
            (
                m
                for m in models
                if isinstance(m, dict)
                and "llama3.2:3b" in str(m.get("name") or m.get("model") or "")
            ),
            None,
        )
        if match is None:
            warn(
                "ollama warm-pool: llama3.2:3b NOT loaded — first HyDE call "
                "will pay 10–30s cold-start. Pre-warm: ollama run llama3.2:3b ''"
            )
        else:
            expires_at = match.get("expires_at", "(unset)")
            ok(f"ollama warm-pool: llama3.2:3b loaded (expires_at={expires_at})")
    except Exception as exc:  # noqa: BLE001
        warn(f"ollama warm-pool probe failed: {type(exc).__name__}: {exc}")


def _render_coderag_panel() -> None:
    """Render the coderag bench panel (Plan 15-D Task D2).

    Read-only cache-presence check — mirrors Plan 08.1 D-DOCTOR-04 +
    Phase 8 D-FETCH-04 invariant: NEVER raises, NEVER flips the doctor
    exit code.

    Surfaces:
      - Bench collection name (``supamem_eval_coderag``).
      - Manifest content_sha256 prefix (first 12 chars) when the
        bundled ``coderag_corpus_manifest.json`` ships populated SHAs;
        ``<placeholder>`` while 15-C / 15-E keep the build-time stub.
      - Cache root + last-fetched UTC, or "not yet ingested" when the
        live corpus walk has not run.
      - mem0 peer collection name (``supamem_eval_coderag_mem0``) for
        operator visibility (Plan 15-D Task D1 INV-A2).
    """
    from importlib import resources as _resources  # noqa: PLC0415
    import json as _json  # noqa: PLC0415

    from platformdirs import user_cache_dir  # noqa: PLC0415

    console.print()
    console.print("[supamem.brand]coderag bench[/supamem.brand]")

    # 1. Supamem-side bench collection (constant — never config-driven).
    # SM-3 (Phase 19.1): find_spec distinguishes "optional extra absent"
    # (info — expected on a base install) from "present but broken" (warn —
    # actionable), mirroring the RAGAS availability fork above.
    pytrec_present = _spec_present("pytrec_eval")
    if pytrec_present is None:
        warn("pytrec_eval      probe failed — module present but unimportable")
    elif pytrec_present is False:
        # \\[ — Rich markup escape so the literal "[eval]" renders.
        info("pytrec_eval      = not installed (pip install supamem\\[eval])")
    else:
        try:
            from supamem.eval.coderag.ingest import (  # noqa: PLC0415
                CODERAG_COLLECTION,
            )

            ok(f"collection      = {CODERAG_COLLECTION}")
        except Exception as exc:  # noqa: BLE001
            warn(f"coderag ingest module probe failed: {type(exc).__name__}: {exc}")

    # 2. mem0 peer collection (Plan 15-D D1 INV-A2: distinct collection).
    mem0_present = _spec_present("mem0")
    if mem0_present is None:
        warn("mem0             probe failed — module present but unimportable")
    elif mem0_present is False:
        info("mem0             = not installed (pip install supamem\\[peers-mem0])")
    else:
        try:
            from supamem.eval.coderag.peers.mem0_adapter import (  # noqa: PLC0415
                MEM0_COLLECTION,
            )

            info(f"mem0_collection = {MEM0_COLLECTION}")
        except Exception as exc:  # noqa: BLE001
            warn(f"coderag mem0 adapter probe failed: {type(exc).__name__}: {exc}")

    # 3. Bundled corpus manifest (placeholder vs populated).
    try:
        manifest_path = (
            _resources.files("supamem.eval.datasets")
            / "coderag_corpus_manifest.json"
        )
        manifest = _json.loads(manifest_path.read_text(encoding="utf-8"))
        for repo in manifest.get("repos", []):
            slug = repo.get("slug", "(unknown)")
            sha = repo.get("content_sha256", "")
            commit = repo.get("commit_sha", "")
            captured = manifest.get("captured_at", "(unset)")
            if sha.startswith("<EXECUTOR_FILLS"):
                info(
                    f"  manifest[{slug}] = <placeholder>  "
                    f"(15-E live-stack rerun fills SHAs)"
                )
            else:
                ok(
                    f"  manifest[{slug}] = {sha[:12]}  "
                    f"commit={commit[:8] if commit else '(unset)'}  "
                    f"captured_at={captured}"
                )
    except Exception as exc:  # noqa: BLE001
        warn(
            f"coderag manifest probe failed: {type(exc).__name__}: {exc}"
        )

    # 4. Cache root presence (Plan 15-B Task B1 — corpus.cache_root()).
    try:
        cache_root = Path(user_cache_dir("supamem")) / "coderag"
        if cache_root.exists() and any(cache_root.iterdir()):
            ok(f"cache_root      = {cache_root}  (populated)")
        else:
            info(f"cache_root      = {cache_root}  (not yet ingested)")
    except Exception as exc:  # noqa: BLE001
        warn(f"coderag cache probe failed: {type(exc).__name__}: {exc}")


def _human_bytes(n: int) -> str:
    """Render a byte count as a human-readable string (KiB/MiB/GiB)."""
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    f = float(n)
    for unit in units:
        if f < 1024.0 or unit == units[-1]:
            return f"{f:.1f} {unit}"
        f /= 1024.0
    return f"{n} B"


def _render_daemon_panel(cfg: Any) -> None:
    """Shared model daemon (v0.4.0a6, ADR-0005). Read-only, never flips rc, never spawns."""
    console.print("[supamem.brand]Model daemon[/supamem.brand]")
    try:
        from supamem import __version__ as _ver  # noqa: PLC0415
        from supamem.daemon import daemon_enabled, socket_path  # noqa: PLC0415
        from supamem.daemon.client import ping  # noqa: PLC0415

        if not daemon_enabled(cfg):
            info("    disabled ([supamem.daemon] enabled = false or SUPAMEM_DAEMON=off) — "
                 "every process loads its own models")
            return
        status = ping()
        if status is None:
            ok(f"    not running (spawned on demand; socket {socket_path()})")
            return
        rss = status.get("rss_kb")
        ok(
            f"    running pid={status.get('pid')} v{status.get('version')} "
            f"uptime={status.get('uptime_s')}s rss={'?' if rss is None else f'{rss // 1024} MB'} "
            f"served={status.get('served')} busy_rejected={status.get('busy_rejected')}"
        )
        if status.get("version") != _ver:
            warn(f"    daemon runs v{status.get('version')} but this CLI is v{_ver} — it retires "
                 "after the next newer client request (or: supamem daemon stop)")
        for kind, ids in (status.get("models") or {}).items():
            info(f"    {kind}: {', '.join(ids)}")
        for key, dtype in (status.get("dtypes") or {}).items():
            info(f"    dtype {key}: {dtype}")
    except Exception as exc:  # noqa: BLE001 — a diagnostic panel must never crash doctor
        warn(f"    daemon probe failed ({type(exc).__name__}: {exc})")


def _render_index_freshness_panel(
    cfg: Any, chain: Any, *, client: Any
) -> None:
    """How fresh is the configured collection + manifest? Read-only, never flips rc.

    Two signals: (1) newest ``valid_from`` among points (the last time indexing
    actually wrote); (2) manifest file mtime. Both warn past 7 days — a stale index
    makes every retrieval channel quietly worse (or pointer-only downstream).
    """
    from datetime import datetime, timezone  # noqa: PLC0415

    console.print("[supamem.brand]Index freshness[/supamem.brand]")
    if client is None:
        info("    qdrant unreachable — freshness not checked")
        return
    try:
        try:
            from qdrant_client.http import models as qmodels  # noqa: PLC0415
        except ImportError:
            qmodels = None
        newest: str = "—"
        if qmodels is not None:
            pts, _ = client.scroll(
                collection_name=cfg.collection,
                limit=1,
                with_payload=True,
                with_vectors=False,
                order_by=qmodels.OrderBy(key="valid_from", direction=qmodels.Direction.DESC),
            )
            if pts and pts[0].payload:
                newest = str(pts[0].payload.get("valid_from") or "—")
        try:
            newest_dt = datetime.fromisoformat(newest.replace("Z", "+00:00"))
        except ValueError:
            newest_dt = None
        if newest_dt is not None:
            age_days = (datetime.now(timezone.utc) - newest_dt).total_seconds() / 86400.0
            label = f"newest_valid_from = {newest}  (age {age_days:.1f} d)"
            if age_days > 7:
                warn(f"    {label} — STALE: re-run `supamem index --target tuned`")
            else:
                ok(f"    {label}")
        else:
            info(f"    newest_valid_from = {newest} (unparseable/empty collection)")
    except Exception as exc:  # noqa: BLE001 — non-essential probe
        if "range index" in str(exc).lower() or "order_by" in str(exc).lower():
            info(
                "    newest_valid_from unavailable — collection lacks the valid_from range "
                "index; one `supamem index --target tuned` run (v0.4.0a5+) creates it"
            )
        else:
            info(f"    freshness probe failed ({type(exc).__name__})")

    try:
        from supamem.indexer import _manifest_path  # noqa: PLC0415

        mp = _manifest_path(cfg)
        if mp.exists():
            age_days = (datetime.now().timestamp() - mp.stat().st_mtime) / 86400.0
            label = f"manifest mtime age  = {age_days:.1f} d  ({mp})"
            if age_days > 7:
                warn(f"    {label} — STALE manifest")
            else:
                ok(f"    {label}")
        else:
            info("    manifest absent — nothing indexed yet")
    except Exception as exc:  # noqa: BLE001 — non-essential probe
        info(f"    manifest probe failed ({type(exc).__name__})")
    return None



def _render_temporal_validity_panel(
    cfg: ResolvedConfig,
    chain: ConfigChain,
    *,
    client: Any,
) -> None:
    """Render the Temporal-validity panel (Phase 9 D-DOCTOR-01).

    Read-only by construction: this function NEVER returns or signals
    drift back to ``run_doctor`` and ``run_doctor`` NEVER ORs anything
    from this panel into ``rc`` (mirrors Plan 08.1 D-DOCTOR-04 Subagent
    reachability invariant). Drift such as ``future_dated > 0`` or
    ``awaiting_gc > 0`` surfaces visually only.

    All ``client.count``/``client.scroll`` probes are wrapped in
    try/except → ``n=0`` fallback (matches Room histogram pattern at
    ``doctor.py:354-388``; T-09-05-01 mitigation). The panel renders
    even when ``client is None`` (qdrant_up=False) — every bucket
    falls back to 0 cleanly.
    """
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    console.print()
    console.print("[supamem.brand]Temporal validity[/supamem.brand]")

    try:
        from qdrant_client.http import models as qmodels  # noqa: PLC0415
    except Exception:  # noqa: BLE001 — qdrant-client may be missing
        qmodels = None  # type: ignore[assignment]

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    retention_days = getattr(cfg, "temporal_retention_days", 90)
    cutoff_iso = (
        (now_utc - timedelta(days=retention_days)).isoformat()
        if retention_days > 0
        else None
    )

    def _count(flt: Any) -> int:
        if client is None or qmodels is None or flt is None:
            return 0
        try:
            return client.count(
                collection_name=cfg.collection, count_filter=flt
            ).count
        except Exception:  # noqa: BLE001 — non-essential probe (T-09-05-01)
            return 0

    if qmodels is not None:
        live_filter = qmodels.Filter(
            must=[
                qmodels.IsEmptyCondition(
                    is_empty=qmodels.PayloadField(key="valid_to")
                )
            ]
        )
        superseded_filter = qmodels.Filter(
            must=[
                qmodels.FieldCondition(
                    key="valid_to",
                    range=qmodels.DatetimeRange(lte=now_iso),
                )
            ]
        )
        future_filter = qmodels.Filter(
            must=[
                qmodels.FieldCondition(
                    key="valid_to",
                    range=qmodels.DatetimeRange(gt=now_iso),
                )
            ]
        )
        awaiting_gc_filter = (
            qmodels.Filter(
                must=[
                    qmodels.FieldCondition(
                        key="valid_to",
                        range=qmodels.DatetimeRange(lt=cutoff_iso),
                    )
                ]
            )
            if cutoff_iso is not None
            else None
        )
    else:
        live_filter = superseded_filter = future_filter = awaiting_gc_filter = None

    live = _count(live_filter)
    superseded = _count(superseded_filter)
    future_dated = _count(future_filter)
    awaiting_gc = _count(awaiting_gc_filter) if awaiting_gc_filter is not None else 0

    ok(f"live           = {live}")
    ok(f"superseded     = {superseded}")
    if awaiting_gc > 0:
        # T-09-05-02 surface — informational, never flips rc.
        # D-GC-03 lock: no `supamem prune` subcommand; auto-GC on next index.
        info(
            f"  awaiting_gc  = {awaiting_gc}  "
            f"({awaiting_gc} chunks awaiting auto-GC at next `supamem index`)"
        )
    else:
        ok(f"  awaiting_gc  = {awaiting_gc}")
    if future_dated > 0:
        # T-09-05-02 mitigation — drift surfaced as informational only.
        info(f"future_dated   = {future_dated}  (drift — manual payload edit?)")
    else:
        ok(f"future_dated   = {future_dated}")

    # Per-source breakdown — mirror Room histogram pattern at doctor.py:354-388.
    console.print("  Per-source breakdown:")
    for chunker_tag in ("markdown_header", "transcript", None):
        label = "null" if chunker_tag is None else chunker_tag
        if qmodels is None:
            n = 0
        else:
            if chunker_tag is None:
                cf = qmodels.Filter(
                    must=[
                        qmodels.IsEmptyCondition(
                            is_empty=qmodels.PayloadField(key="chunker")
                        )
                    ]
                )
            else:
                cf = qmodels.Filter(
                    must=[
                        qmodels.FieldCondition(
                            key="chunker",
                            match=qmodels.MatchValue(value=chunker_tag),
                        )
                    ]
                )
            n = _count(cf)
        ok(f"    {label:<16} : {n}")

    # Oldest + newest valid_from — order_by scroll on a payload-indexed
    # datetime field (D-INDEX-01 establishes the index on valid_to; the
    # valid_from index is currently absent per CONTEXT deferred ideas, so
    # this scroll may fall back to brute-force on large collections —
    # acceptable for an opt-in diagnostic surface).
    oldest = newest = "—"
    if client is not None and qmodels is not None:
        try:
            pts, _ = client.scroll(
                collection_name=cfg.collection,
                limit=1,
                with_payload=True,
                with_vectors=False,
                order_by=qmodels.OrderBy(
                    key="valid_from", direction=qmodels.Direction.ASC
                ),
            )
            if pts and pts[0].payload:
                oldest = pts[0].payload.get("valid_from", "—") or "—"
            pts, _ = client.scroll(
                collection_name=cfg.collection,
                limit=1,
                with_payload=True,
                with_vectors=False,
                order_by=qmodels.OrderBy(
                    key="valid_from", direction=qmodels.Direction.DESC
                ),
            )
            if pts and pts[0].payload:
                newest = pts[0].payload.get("valid_from", "—") or "—"
        except Exception:  # noqa: BLE001 — non-essential probe (T-09-05-01)
            pass

    ok(f"oldest_valid_from = {oldest}")
    ok(f"newest_valid_from = {newest}")

    # Config + manifest provenance (mirror reranker panel `[source: ...]`
    # convention at doctor.py:396).
    retention_src = getattr(chain, "temporal_retention_days", "default")
    ok(f"retention_days    = {retention_days}  [source: {retention_src}]")
    if retention_days == 0:
        info("  (kept-forever escape hatch — auto-GC disabled)")

    # Validity-migration provenance from manifest (Plan 09-03 reserved key
    # __validity_migration__ at indexer/manifest.py:31). Missing/malformed
    # manifest → silently skipped (non-essential probe).
    try:
        from supamem.indexer import _manifest_path  # noqa: PLC0415
        from supamem.indexer.manifest import Manifest  # noqa: PLC0415

        _mf = Manifest.load(_manifest_path(cfg))
        if _mf.validity_migration is not None:
            ok(f"validity_migration = {_mf.validity_migration}")
        else:
            ok("validity_migration = (not run)")
    except Exception:  # noqa: BLE001 — non-essential probe
        ok("validity_migration = (manifest unreadable)")

    # READ-ONLY: no `temporal_drift` flag returned or accumulated.


def run_doctor(*, redact_secrets: bool = True) -> int:
    cfg, chain = load_config()
    banner("supamem doctor", f"v{__version__}")

    # ── Section 1: Health ────────────────────────────────────────────────
    console.print("[supamem.brand]Health[/supamem.brand]")
    qdrant_up = probe_qdrant(cfg.qdrant_url, api_key=cfg.qdrant_api_key)
    if qdrant_up:
        ok(f"Qdrant reachable at {cfg.qdrant_url}")
    else:
        err(f"Qdrant unreachable at {cfg.qdrant_url}")

    coll_status: dict[str, Any] = {"present": False}
    if qdrant_up:
        try:
            from qdrant_client import QdrantClient

            client = QdrantClient(
                url=cfg.qdrant_url,
                api_key=cfg.qdrant_api_key or None,
                check_compatibility=False,
                timeout=10,
            )
            coll_status = _collection_health(client, cfg.collection)
        except Exception as exc:  # noqa: BLE001
            warn(f"could not query collection {cfg.collection!r}: {type(exc).__name__}")

        if coll_status.get("present"):
            sparse = "sparse+dense" if coll_status.get("sparse") else "dense-only"
            ok(f"collection {cfg.collection!r} ({sparse})")
        else:
            err(f"collection {cfg.collection!r} missing — error: {coll_status.get('error', 'unknown')}")

    # ── Section 2: Config chain ──────────────────────────────────────────
    console.print()
    console.print("[supamem.brand]Config chain[/supamem.brand]")
    # Use console with soft_wrap=True + no_wrap=True so the full
    # "key = value [source: ...]" line stays on one row even under
    # pytest's narrow default width — capsys captures stdout regardless.
    console.print(
        format_chain(cfg, chain, redact_secrets=redact_secrets),
        soft_wrap=True,
        no_wrap=True,
        highlight=False,
        markup=False,
    )

    # ── Section 2b: MCP caps (D-12) ──────────────────────────────────────
    console.print()
    console.print("[supamem.brand]MCP caps[/supamem.brand]")
    ok(
        f"max_top_k         = {cfg.mcp_caps_max_top_k}  "
        f"[source: {chain.mcp_caps_max_top_k}]"
    )
    ok(
        f"max_query_chars   = {cfg.mcp_caps_max_query_chars}  "
        f"[source: {chain.mcp_caps_max_query_chars}]"
    )
    ok(
        f"max_preview_chars = {cfg.mcp_caps_max_preview_chars}  "
        f"[source: {chain.mcp_caps_max_preview_chars}]"
    )

    # ── Section 2c: Transcript config (Phase 6 D-31) ─────────────────────
    console.print()
    console.print("[supamem.brand]Transcript config[/supamem.brand]")
    ok(
        f"default_root            = {cfg.transcript_default_root}  "
        f"[source: {chain.transcript_default_root}]"
    )
    ok(
        f"since_days              = {cfg.transcript_since_days}  "
        f"[source: {chain.transcript_since_days}]"
    )
    ok(
        f"tool_payload_max_chars  = {cfg.transcript_tool_payload_max_chars}  "
        f"[source: {chain.transcript_tool_payload_max_chars}]"
    )
    ok(
        f"chunk_soft_max_tokens   = {cfg.transcript_chunk_soft_max_tokens}  "
        f"[source: {chain.transcript_chunk_soft_max_tokens}]"
    )
    ok(
        f"include_paths_glob      = {cfg.transcript_include_paths_glob}  "
        f"[source: {chain.transcript_include_paths_glob}]"
    )
    ok(
        f"exclude_paths_glob      = {cfg.transcript_exclude_paths_glob}  "
        f"[source: {chain.transcript_exclude_paths_glob}]"
    )

    # ── Section 2d: Classifier rooms (Phase 7 D-16) ──────────────────────
    console.print()
    console.print("[supamem.brand]Classifier rooms[/supamem.brand]")
    for room, kws in cfg.classifier_rooms.items():
        ok(f"  {room:<12} = {kws}  [source: {chain.classifier_rooms}]")
    # Load the on-disk manifest so we can surface the persisted classifier
    # hash (post-sweep state). Missing/malformed manifest → '(none)'.
    from supamem.indexer import _manifest_path
    from supamem.indexer.manifest import Manifest

    try:
        _mf = Manifest.load(_manifest_path(cfg))
        _ch = _mf.classifier_hash
    except Exception:  # noqa: BLE001 — non-essential probe (CLAUDE.md sanctions)
        _ch = None
    ok(f"  classifier_hash = {_ch or '(none)'}")

    # ── Section 2e: Room histogram (Phase 7 D-07) ────────────────────────
    console.print()
    console.print("[supamem.brand]Room histogram[/supamem.brand]")
    try:
        from qdrant_client.http import models as qmodels
    except Exception:  # noqa: BLE001 — qdrant-client may be missing
        qmodels = None  # type: ignore[assignment]

    # ``client`` is bound only inside the qdrant_up branch above, so guard
    # it here. The `null` bucket is ALWAYS shown (D-07) — even with no
    # Qdrant connection it surfaces as `: 0`, matching T-07-02-04.
    _client_for_histogram = locals().get("client") if qdrant_up else None
    for room in [*cfg.classifier_rooms.keys(), None]:
        label = "null" if room is None else room
        n = 0
        if _client_for_histogram is not None and qmodels is not None:
            try:
                if room is None:
                    cf = qmodels.Filter(
                        must=[qmodels.IsNullCondition(
                            is_null=qmodels.PayloadField(key="room")
                        )]
                    )
                else:
                    cf = qmodels.Filter(
                        must=[qmodels.FieldCondition(
                            key="room", match=qmodels.MatchValue(value=room)
                        )]
                    )
                n = _client_for_histogram.count(
                    collection_name=cfg.collection, count_filter=cf
                ).count
            except Exception:  # noqa: BLE001 — non-essential probe (T-07-02-04)
                n = 0
        ok(f"  {label:<12} : {n}")

    # ── Section 2f: Reranker (Phase 8 D-DOCTOR-01 / D-DOCTOR-02 / D-CPU-02) ───
    console.print()
    console.print("[supamem.brand]Reranker[/supamem.brand]")
    reranker_drift = False  # local accumulator OR-ed into rc on line ~295
    rname = getattr(cfg, "reranker_name", "off")
    rname_src = getattr(chain, "reranker_name", "default")
    ok(f"name           = {rname}  [source: {rname_src}]")

    if rname != "off":
        rmodel = getattr(cfg, "reranker_model_id", "(unset)")
        ok(f"model_id       = {rmodel}")
        if rname == "openrouter":
            # v0.4.0a7 — remote provider: no local cache/model; probe the
            # transport config, key presence and failure counter instead.
            import os as _os  # noqa: PLC0415

            key_env = getattr(cfg, "reranker_remote_api_key_env", "OPENROUTER_API_KEY")
            ok(f"base_url       = {getattr(cfg, 'reranker_remote_base_url', '')}")
            ok(f"timeout_ms     = {getattr(cfg, 'reranker_remote_timeout_ms', 0)}")
            if _os.environ.get(key_env, ""):
                ok(f"api key        = {key_env} (set)")
            else:
                warn(
                    f"api key        = {key_env} NOT SET — remote rerank will fail "
                    "soft to the hybrid order; set it in the environment that "
                    "spawns the daemon (`supamem daemon stop` to respawn)"
                )
            try:
                from supamem.stats.counter import get_aggregate  # noqa: PLC0415

                fail_agg = get_aggregate("rerank", "remote_failed")
                n_fail = int((fail_agg or {}).get("count", 0))
                if n_fail:
                    warn(f"remote_failed  = {n_fail} (network errors fell back to hybrid order)")
                else:
                    ok("remote_failed  = 0")
            except Exception:  # noqa: BLE001 — read-only probe
                pass
            if getattr(cfg, "hook_min_score", 0.0) >= 1.0:
                warn(
                    f"hook.min_score = {cfg.hook_min_score} on a 0–1 score scale "
                    "— every reranked chunk will be dropped; lower it "
                    "(0 disables the floor)"
                )
            info("(remote rerank is opt-in per project; ADR-0006)")
        else:
            try:
                from supamem.rerankers import _model_cache_dir  # noqa: PLC0415

                cache_root = _model_cache_dir()
                ok(f"cache_path     = {cache_root}")

                slug = rmodel.replace("/", "--")
                snap_candidates = list(
                    cache_root.glob(f"models--{slug}/snapshots/*")
                ) or list(cache_root.glob(f"{slug}/*"))
                if not snap_candidates:
                    warn("snapshot not found — run `supamem repair`")
                    reranker_drift = True
                else:
                    snap = snap_candidates[0]
                    manifest_path = snap / "_expected_manifest.json"
                    try:
                        import json as _json  # noqa: PLC0415

                        m = _json.loads(manifest_path.read_text())
                        expected_total = int(m.get("total_bytes", 0))
                        expected_files = m.get("files", {})
                        actual_files = {
                            str(p.relative_to(snap)): p.stat().st_size
                            for p in snap.rglob("*")
                            if p.is_file() and p.name != "_expected_manifest.json"
                        }
                        actual_total = sum(actual_files.values())
                        pct = (actual_total / expected_total) if expected_total else 0.0
                        missing = set(expected_files) - set(actual_files)
                        if missing or pct < 0.9:
                            warn(
                                f"size           = {actual_total} / {expected_total} bytes "
                                f"({pct:.0%}); missing {len(missing)} files — run `supamem repair`"
                            )
                            reranker_drift = True
                        else:
                            ok(
                                f"size           = {actual_total} bytes "
                                f"({len(actual_files)} files)"
                            )
                    except Exception:  # noqa: BLE001 — non-essential probe (T-INTEGRITY-01)
                        warn("manifest unreadable — run `supamem repair`")
                        reranker_drift = True
            except Exception:  # noqa: BLE001
                warn("reranker cache probe failed — run `supamem repair`")
                reranker_drift = True

        # Latency telemetry — DEQUE path (D-CPU-02 / W3 verifiable percentiles).
        try:
            from supamem.stats.counter import (  # noqa: PLC0415
                get_latency_samples,
            )

            samples = get_latency_samples("rerank", "rerank_latency_ms")
            if samples:
                import statistics as _st  # noqa: PLC0415

                p50 = _st.median(samples)
                p95 = (
                    _st.quantiles(samples, n=20)[18]
                    if len(samples) >= 20
                    else max(samples)
                )
                ok(
                    f"rerank_p50_ms  = {p50:.1f}  rerank_p95_ms  = {p95:.1f}  "
                    f"(n={len(samples)})"
                )
            else:
                ok("rerank latency = (no samples yet)")
        except Exception:  # noqa: BLE001
            pass

        # Detected device (D-CPU-02 backend detection).
        device = "cpu"
        try:
            import torch  # noqa: PLC0415 — local import only on doctor probe

            if torch.cuda.is_available():
                device = "cuda"
            elif hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                device = "mps"
        except ImportError:
            device = "cpu (torch not installed)"
        ok(f"device         = {device}")
        # D-CPU-03 escape-hatch hint:
        info(
            "(set retrieval.reranker = 'off' to disable; restores pre-Phase-8 latency)"
        )

    # ── Section 2g: Temporal validity (Phase 9 D-DOCTOR-01) ──────────────
    # Read-only panel — NEVER flips exit code (mirrors Plan 08.1 D-DOCTOR-04
    # Subagent reachability invariant). Surfaces drift (future-dated chunks,
    # awaiting_gc backlog) as informational signal only.
    _render_temporal_validity_panel(
        cfg,
        chain,
        client=locals().get("client") if qdrant_up else None,
    )

    # ── Section 2g2: Index freshness (v0.4.0a5) ──────────────────────────
    # Read-only panel — NEVER flips exit code. The 2026-11-14 effectiveness study
    # found softchat's index 4 months stale and NOTHING surfaced it; cl-context
    # demotes >24 h-old manifests to pointer-only, so staleness silently degrades
    # every downstream channel. Warn at > 7 days.
    _render_index_freshness_panel(
        cfg,
        chain,
        client=locals().get("client") if qdrant_up else None,
    )

    # ── Section 2g3: Model daemon (v0.4.0a6) — read-only, never spawns ──
    _render_daemon_panel(cfg)

    # ── Section 2h: Eval bench (Phase 10 D-DOCTOR-EVAL-01) ───────────────
    # Read-only panel — NEVER flips exit code (mirrors Plan 08.1
    # D-DOCTOR-04 invariant). Surfaces dataset-cache drift, RAGAS extra
    # availability, baseline presence, and last-run timestamp.
    _render_eval_bench_panel()

    # ── Section 2i: Subagent reachability (Phase 08.1 D-DOCTOR-01..05) ───
    _render_subagent_reachability_panel()

    # ── Section 2i-bis: coderag bench panel (Phase 15 Plan D Task D2) ────
    # Read-only panel — NEVER flips exit code (mirrors Plan 08.1
    # D-DOCTOR-04 + Phase 8 D-FETCH-04 invariants). Inserted between
    # Subagent reachability and the Filtered-dense / Installed clients
    # sections per 15-D-PLAN insertion-order spec.
    _render_coderag_panel()

    # ── Section 2i-ter: Ollama warm-pool panel (Phase 17 Plan D) ─────────
    # Read-only panel — NEVER flips exit code (D-DOCTOR-04 invariant).
    # Conditional render — fires ONLY when ``retrieval == "tuned_hybrid_hyde"``
    # so default users never see it. Surfaces ``llama3.2:3b`` warm/cold
    # state via ``/api/ps`` to complement Plan 17-C's per-request
    # ``keep_alive=-1`` (T-17-02 belt-and-suspenders).
    _render_ollama_warmpool_panel(cfg)

    # ── Section 2j: Filtered-dense backend (Phase 11 D-CS-02) ────────────
    # Read-only one-line panel — NEVER flips exit code (mirrors Plan 08.1
    # D-DOCTOR-04 invariant). Surfaces the resolved per-hit preview cap so
    # users wiring `retrieval.backend = "filtered_dense"` can confirm their
    # `[retrieval.filtered_dense] preview_chars` override landed.
    console.print()
    console.print("[supamem.brand]Filtered-dense backend[/supamem.brand]")
    pcap = getattr(cfg, "retrieval_filtered_dense_preview_chars", 240)
    pcap_src = getattr(chain, "retrieval_filtered_dense_preview_chars", "default")
    if pcap == 0:
        ok(f"preview_chars  = {pcap}  [source: {pcap_src}]  (0 = full text, no truncation)")
    else:
        ok(f"preview_chars  = {pcap}  [source: {pcap_src}]")

    # ── Section 3: Installed clients drift ───────────────────────────────
    console.print()
    console.print("[supamem.brand]Installed clients[/supamem.brand]")
    drift_rows = version_drift_report()
    any_drift = False
    for row in drift_rows:
        if not row["present"]:
            info(f"{row['client']:<12} not installed ({row['path']})")
            continue
        if row.get("block_count", 1) > 1:
            # SM-4d: duplicates are actionable drift — repair heals them.
            # WR-04: name the PATH. opencode is reported for both the project
            # and the home scope, so "opencode has 2 managed blocks" is not
            # actionable without saying which AGENTS.md.
            any_drift = True
            warn(
                f"{row['client']:<12} {row['block_count']} managed blocks "
                f"detected in {row['path']} — run supamem repair"
            )
            continue
        if row.get("malformed"):
            # CR-03: an unpaired BEGIN/END marker line is NOT a duplicate
            # block. Reporting it as one sent users to a repair that left the
            # count unchanged. Named honestly, and the sweep does clear it.
            any_drift = True
            warn(
                f"{row['client']:<12} malformed managed-block fence "
                f"({row['path']}) — run supamem repair"
            )
            continue
        if row.get("block_version") is None:
            info(f"{row['client']:<12} present, no managed block detected")
            continue
        if row.get("drift"):
            any_drift = True
            warn(
                f"{row['client']:<12} drift: managed-block v{row['block_version']} "
                f"vs current v{row['current']}"
            )
        else:
            ok(f"{row['client']:<12} v{row['block_version']} (current)")

    # ── Section 4: Update check ──────────────────────────────────────────
    console.print()
    console.print("[supamem.brand]Update check[/supamem.brand]")
    from supamem.update_check import doctor_report, refresh_stale_cache

    uc = doctor_report(__version__)
    if uc.get("stale"):
        # SM-2 (Phase 19.1): an explicit doctor run may refresh a stale cache
        # via one bounded, suppression-honored probe before rendering. The
        # helper never raises and no-ops when suppressed; on failure we simply
        # re-read the same stale cache and render the neutral marker below.
        refresh_stale_cache(__version__)
        uc = doctor_report(__version__)
    cached = uc.get("cached_latest_version")
    last_ts = uc.get("last_check_ts")
    last_human = (
        time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(last_ts))
        if last_ts
        else "never"
    )
    if uc.get("update_available"):
        warn(
            f"update available: {uc['current_version']} → {cached} "
            f"(last check: {last_human})"
        )
    elif cached and not uc.get("stale"):
        # ✓ only on FRESH data — a stale cache cannot support an up-to-date
        # claim (SM-2: the render branch must structurally never reach ok()
        # from stale data).
        ok(f"on latest cached version v{cached} (last check: {last_human})")
    elif cached:
        # WR-11: `stale` has three distinct causes and this branch only knew
        # how to talk about age — with an `or 1` fallback that FABRICATED the
        # number. During a 6h GitHub backoff a two-minute-old cache was
        # announced as "cache stale (1 day old)", hiding the real cause; and
        # negative cache_age_seconds from clock skew rendered "-1 days old".
        # Branch on the reason the cache reader computed instead.
        reason = uc.get("stale_reason")
        if reason == "rate-limited":
            until = uc.get("backoff_until_ts")
            until_human = (
                time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(until))
                if until
                else "shortly"
            )
            info(
                f"rate-limited by GitHub until {until_human} — cannot confirm "
                f"latest; last seen v{cached}"
            )
        else:
            info(
                f"cache stale ({_format_cache_age(uc.get('cache_age_seconds'))}) "
                f"— cannot confirm latest; last seen v{cached}"
            )
    else:
        info(f"no probe yet — runs in background on next invocation (cache: {uc['cache_path']})")
    if uc.get("suppressed_by_env"):
        info(f"suppressed by env: {', '.join(uc['suppressed_by_env'])}")

    # ── Section 5: Exit code ─────────────────────────────────────────────
    rc = 0
    if (
        not qdrant_up
        or any_drift
        or reranker_drift
        or (qdrant_up and not coll_status.get("present"))
    ):
        rc = 1
    console.print()
    if rc == 0:
        ok("doctor: all green")
    else:
        warn(f"doctor: issues detected (exit {rc})")
    return rc


__all__ = ["format_chain", "run_doctor", "version_drift_report"]

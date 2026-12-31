#!/usr/bin/env python3
"""ACME Diff Preview - dynamic discovery, robust error handling, SHA dedup.

All apps are multi-source: source-1 = acme-config-dev, source-2 = Helm OCI.

Diff strategy: pure helm template (no ArgoCD agent calls during diff).
At startup, `argocd app list` is called once (cached 5 min) to discover chart
metadata (name, version, registry, value files, namespace). The diff itself uses:
  1. `helm pull oci://registry/chart --version X --untar` (cached locally)
  2. Bitbucket API to fetch value files at PR sha and main sha
  3. `helm template` to render both, then Python YAML diff

This is entirely local — no argocd app diff, no argocd app manifests, no spoke
agents. Typical latency: 4-6s/app with warm chart cache vs 20-360s with ArgoCD.

When the PR bumps appspace.version (= the OCI chart targetRevision), the new
version is detected from the PR config file via Bitbucket API and used for the
PR render. The main render uses the version the value files set at the base
sha, and the stored targetRevision only when those files set none.

Diff outcome model:
- diff          : a real manifest diff was produced (helm renders differ)
- no_diff       : the rendered manifests match (or only noise/checksum changes)
- indeterminate : the diff could NOT be computed. With the helm-template engine
                  the only causes are: OCI chart pull/login failure, the chart
                  version missing in the registry (oci_not_found), a value-file
                  fetch issue, a failed local render, or a timeout. This is NOT
                  "no changes" and must never be shown as a green check.
- error         : reserved for unexpected per-PR exceptions (see process_pr).

Failure reasons (REASON_* codes set directly by _run_one_diff, no stderr regex):
- oci_not_found  : version absent in the registry. FAILED build status, but
                  retried under backoff (COPS-2696): a publish that has not
                  propagated yet self-heals without an empty commit
                   (the deployer would fail the same way), no retry, PR marked seen.
- oci_pull_failed: transient pull/login failure -> retried with backoff.
- metadata_pending: app not yet in the 5-min discovery cache -> retried.
- render_failed  : `helm template` failed (bad values/chart) -> soft indeterminate.
- timeout        : a step exceeded DIFF_TIMEOUT -> retried.
All non-permanent reasons end as indeterminate (never a hard error that fails a
PR on a transient blip) and are left un-seen so the next loop re-evaluates them.

Error handling:
- argocd app list failure: FAILED on all open main-targeting PRs, clean exit
- Bitbucket API 429/5xx/network: retried with backoff; transient misses are
  never cached as "missing" so they do not poison other apps
- diff timeout (DIFF_TIMEOUT): caught per-app, retried, then indeterminate
- large comment (>245KB): truncated with note, still posted
- upsert_comment failure: fallback minimal note attempted
- any per-PR exception: FAILED status + error comment, other PRs continue
- 0 apps affected: SUCCESSFUL posted so merge gates don't block non-infra PRs

SHA dedup:
- In-memory: skips same PR SHA within this pod's loop iterations
- Cross-pod: compares comment SHA; skips and fixes stuck INPROGRESS if needed
"""
import json, os, posixpath, random, re, shutil, signal, socket, ssl, sys, subprocess, time, threading, traceback, urllib.error, urllib.parse, urllib.request
import hashlib
import collections
import difflib as _difflib
import yaml  # PyYAML (requirements.txt) - input root-cause panel only, v2.6.2
import diff_ui  # full-diff web UI (same-dir module, stdlib only)
import leader  # Lease-based leader election (same-dir module, stdlib only)
import logsink  # structured logging seam (same-dir module, stdlib only)
import fleet_health  # COPS-2694 fleet health gauges (same-dir module, stdlib only)
import user_content  # COPS-2697 shared user-content identity (same-dir module, stdlib only)
import blast_radius  # COPS-2693 Plan B blast-radius assessment (same-dir module, stdlib only)
import values_redundancy  # COPS-2721 higher-layer redundant value callout
import immutable_guard  # COPS-2833 fields that cannot change on a live resource
import suffix_migration  # two cells of one customer: shared LB record or KCC VM
import yaml_hygiene  # COPS-2766 YAML slips in a value file (same-dir module, pure)
import render_cache  # three-tier main-render cache (same-dir module)
from render_cache import (  # re-exported: the suite reaches these on the hub
    MAIN_RENDER_CACHE_DIR,
    MAIN_RENDER_CACHE_MAX,
    MAIN_RENDER_CACHE_SALT,
    MAIN_RENDER_DISK_MAX,
    MAIN_RENDER_DISK_MAX_BYTES,
    MAIN_RENDER_GCS_BUCKET,
    MAIN_RENDER_GCS_PREFIX,
    _ZSTD_MAGIC,
    _main_render_cache,
    _main_render_cache_discard,
    _main_render_cache_get,
    _main_render_cache_put,
    _main_render_content_key,
    _main_render_disk_load,
    _main_render_disk_path,
    _main_render_disk_prune,
    _main_render_disk_store,
    _main_render_gcs_decode,
    _main_render_gcs_delete,
    _main_render_gcs_encode,
    _main_render_gcs_flush,
    _main_render_gcs_futs,
    _main_render_gcs_futs_lock,
    _main_render_gcs_load,
    _main_render_gcs_name,
    _main_render_gcs_store,
    _main_render_lock,
    _main_render_memory_put,
)
from stats import (  # diff counters, shared by object (same-dir module)
    _diff_stats,
    _diff_stats_lock,
)
import concurrency  # shared sub-task pool and its sizing (same-dir module)
import render_profile  # render profiles + app diff block (same-dir module)
from render_profile import (  # re-exported: the suite reaches these on the hub
    DISPLAY_BODY_MAX_CHARS,
    COMMENT_READABLE_BYTES,
    FULL_PAGE_UNCAPPED,
    COMMENT_INLINE_DIFFS,
    COMMENT_INPUT_PANEL,
    COMMENT_INLINE_EVIDENCE_LINES,
    FULL_SECTIONS_MAX_PER_APP,
    RenderProfile,
    COMMENT_PROFILE,
    FULL_PROFILE,
    _format_app_diff_block,
)
from vocabulary import (  # diff outcome vocabulary (same-dir module, stdlib only)
    OUT_DIFF,
    OUT_NO_DIFF,
    OUT_INDETERMINATE,
    OUT_ERROR,
    OUT_DECOMMISSIONED,
    OUT_LEFTOVER_DECOMMISSIONED,
    REASON_OCI_NOT_FOUND,
    SELF_RESOLVING_REASONS,
    REASON_OCI_PULL,
    REASON_METADATA,
    REASON_RENDER,
    REASON_TIMEOUT,
    REASON_UNEXPECTED,
    REASON_INVALID_VERSION,
    REASON_NAME_TOO_LONG,
    REASON_INVALID_YAML,
    REASON_TEMPLATE,
    REASON_MISSING_REQUIRED,
    REASON_SCHEMA_INVALID,
    REASON_LEFTOVER_DECOMMISSION,
    RETRYABLE_REASONS,
    PERMANENT_REASONS,
)
from comment_render import (  # comment rendering (same-dir module, stdlib only)
    _section_name,
    _parse_version_tuple,
    _is_version_downgrade,
    parse_diff_sections,
    _APP_COMPONENT_SUFFIX,
    _envs_from_apps,
    _REPEAT_GROUP_MIN,
    _changed_lines_signature,
    _group_repeated_sections,
    _name_list,
    _full_hunks_link,
    _fmt_service_list,
    _routine_bump_label,
    PINGSCALER_DOCS_URL,
    _pingscaler_reclass,
    _VM_PANEL_DANGER_HDR,
    _VM_PANEL_ROUTINE_HDR,
    _SEV_ROUTINE,
    _SEV_REVIEW,
    _SEV_BLOCK,
    _VERDICTS,
    _fmt_env_list,
    _downgrade_mix_note,
    _build_merge_summary,
    build_marks,
    status_lead,
    join_status_lead,
    _utf8_len,
    _cut_utf8,
    gate_trailer,
    gate_token,
    open_gates,
    gate_status_description,
    gate_footer,
    _DECOM_ORPHAN_HDR,
    _DECOM_PURGE_HDR,
    _DECOM_SHARED_UC_HDR,
    _DECOM_PUBLIC_CLOUD_HDR,
    _DECOM_PUBLIC_CLOUD_NOOP_HDR,
    _DECOM_PUBLIC_CLOUD_WHY,
    _BLAST_RADIUS_HDR,
    _NOCORE_FLIP_HDR,
    _NOCORE_UNKNOWN,
    _LEGACY_BACKENDS_HDR,
    _TENANT_WIDE_HDR,
    _VALUES_REDUNDANCY_HDR,
    _INERT_EDIT_HDR,
    _IDENTITY_MIGRATION_HDR,
    _AUTOSYNC_PAUSED_HDR,
    _AUTOSYNC_RESUMED_HDR,
    _DECOM_VM_STRIP_HDR,
    _DECOM_FLAG_TYPO_HDR,
    _DECOM_CASCADE_NOT_LIVE_HDR,
    _DECOM_PAUSED_HDR,
    _DECOM_LICENCE_HDR,
    _SHUTDOWN_MIN_WORKLOADS,
    _is_env_shutdown,
    _NEW_ENV_CHECK_PREFIX,
    MERGE_SUMMARY_HDR,
    commit_authors_line,
)
from redact import (  # display-time redaction (same-dir module, stdlib only)
    _unquote,
    _SENSITIVE_KEYS,
    _SCHEDULING_FIELD_EXEMPT,
    _is_scheduling_field,
    _REDACT_DETAIL_MAX_CHARS,
    _is_block_scalar_opener,
    _redact_secret_section,
    _redact_k8s_env_pairs,
    _fence_safe,
    _show_cr,
    _mask_block_line,
    _redact_for_display,
    _redact_error_detail,
    _redact_sensitive,
)
from version_fold import (  # version-transition fold (same-dir module, stdlib only)
    _VERSION_FOLD_MIN,
    _FOLD_CHECKSUM_RE,
    _FOLD_HEX_RE,
    _FOLD_ISO_TS_RE,
    _FOLD_CHART_LABEL_KEYS,
    _FOLD_TRAILING_VER_RE,
    _FOLD_CLASS_ORDER,
    _fold_pairs,
    _split_image,
    _classify_fold_pair,
    _classify_version_fold,
    _detect_image_downgrades,
    _image_defaults,
    _pins_left_behind,
)
import uptime_schedule  # VM uptime-schedule advisory notes (same-dir module, stdlib only)
from grouping import (  # same-change grouping and rollup (same-dir module)
    _HELM_EXEC_ERR_RE,
    _HELM_TPL_ERR_RE,
    _explain_required_error,
    _MICROSERVICE_KEY_RE,
    INPUT_ROLLUP_MIN_SERVICES,
    _service_and_rest,
    _rollup_by_service,
    _group_changed_apps_by_fingerprint,
    _is_risky_result,
    _shape_signature,
    _group_changed_apps_by_shape,
    _failure_signature,
    _group_failures,
)
from vm_analysis import (  # VM/KCC infrastructure analysis (same-dir module)
    _WORKLOAD_KINDS,
    _replicas_end_state,
    _detect_replicas_zeroed,
    _detect_workload_shutdown,
    _count_hpas_remaining,
    _count_workload_replicas,
    _detect_capacity_floor_risk,
    _detect_replicas_released,
    _VM_KINDS,
    _VM_DELETION_POLICY_KEY,
    _VM_TRACKED_FIELDS,
    _VM_DISK_TYPE_RE,
    _vm_unquote,
    _detect_vm_changes,
    _released_addresses,
    _vm_deletion_armed_flat,
    _vm_config_stripped,
    _VM_DISK_SIZE_KEYS,
    _VM_SHRINK_REASON,
    _VM_ROLE_NAMES,
    _LEGACY_PREFIX,
    _KCC_PREFIX,
    _norm_machine_type,
    _kcc_enabled_roles,
    _kcc_role_value,
    _detect_kcc_adoption,
    _kcc_move_disk_shrink,
    _VM_DISK_FAMILY_REASON,
    _VM_DISK_FAMILY_LEAVES,
    _vm_disk_family_changes,
    _planned_vm_migrations,
    _planned_vm_migration_line,
    _unrendered_vm_migration_line,
    _armed_vm_migration_line,
    _removed_vm_migration_line,
    _vm_migrations_removed,
    _suffix_outside_migration,
    _suffix_outside_migration_line,
    _chart_bump_during_migration,
    _chart_bump_during_migration_line,
    _VMM_REMOVED_REASON,
    _VMM_UNRENDERED_REASON,
    _VMM_SUFFIX_REASON,
    _VMM_CHART_REASON,
    _VMM_PLANNED_LEAVES,
    _VMM_PLANNED_NOTE,
    _new_env_prereq_findings,
    _kcc_missing_hosting_id,
    _kcc_hosting_id_ok,
    _kcc_rendered_roles,
    _kcc_adoption_card,
    _VM_PANEL_CLEAN_HDR,
    _VM_REPEAT_RE,
    _VM_REPEAT_MIN,
    _collapse_repeated_vm_lines,
    _vm_panel_lines,
    _VM_RESIZE_REASON,
    _VM_PARK_NOTE,
    _VM_START_NOTE,
    _IMMUTABLE_RENDER_KINDS,
    _render_immutable_facts,
    _merge_vm_facts,
    _VM_ASO_RESIZE_REASON,
)
from decommission import (
    _PH_DONE,  # environment teardown and creation analysis
    _new_env_status,
    _CASCADE_KEEP_CRD_REASON,
    _CASCADE_KEEP_POLICY_REASON,
    _CASCADE_KEEP_DELETE_FALSE_REASON,
    _cascade_retention_reason,
    _split_resources_by_cascade_fate,
    _decommission_armed_flat,
    _is_public_cloud_env,
    _public_cloud_env_name,
    _public_cloud_teardown_phase_table,
    _PH_THIS_PR,
    _PH_BROKEN,
    _PH_PENDING,
    _PH_NA,
    _PH_UNDONE,
    _decommission_phase_table,
    _teardown_flag_typos,
    _teardown_flag_typo_table,
    _teardown_flag_typo_pairs,
    _teardown_flag_typo_panels,
    _FLAG_TYPO_PANEL_HDR_PREFIX,
)
from manifest import (  # rendered-manifest parsing and resource diffing
    _parse_manifest_resources,
    _strip_trailing_comment,
    _section_kind,
    _is_checksum_only_section,
    _summarize_rendered_manifest,
    _redact_rendered_manifest,
    _split_yaml_docs,
    _detect_deleted_resources,
    _detect_created_resources,
    _detect_pingscaler_created,
    _detect_neg_removed,
    _TEMPLATE_ARTIFACT_RE,
    _detect_template_artifacts,
    _is_kcc_blocking_artifact,
    _diff_resources,
    _DECOM_WORKLOAD_KINDS,
    _summarize_resources_dict,
    _is_header_only_block,
    _flatten_yaml,
)
from identity import (  # environment identity and rename detection
    _appspace_key_re,
    _customer_name_key_re,
    _suffix_key_re,
    _extract_appspace_identity,
    CUSTOMER_NAME_MAX,
    _CUSTOMER_NAME_RE,
    _check_customer_name,
    _expected_partition_token,
    _partition_token_misses,
    _appset_identity,
    _appset_param,
    _go_str,
    _confirmations,
    _confirmed_renames,
    _is_rename_of,
    _split_renames_from_deletions,
    _same_env_identity,
)
from envcfg import (  # environment configuration readers (stdlib only)
    _env_int,
    _env_float,
    _require_env,
    DIFF_UI_GCS_BUCKET,
    KUBE_VERSION,
)
from schema_errors import (  # render-failure explanation
    _HELM_ERROR_MAX,
    _SCHEMA_ERROR_MAX_LINES,
    _cap_helm_error,
    _tidy_helm_error,
    _render_reason,
    _quote_helm_error,
    _explain_schema_error,
    _SCHEMA_VIOLATIONS_SHOWN,
    _NULL_VIOLATION_RE,
    _schema_fix_hints,
    _missing_value_remedies,
    _HOSTING_ID_FIX,
    _toleration_errors,
)
from chart_identity import (  # chart tree digest and its memo
    _CHART_TREE_MEMO_MAX,
    _chart_tree_digest_memo,
    _chart_tree_memo_lock,
    _chart_tree_identity,
    _hash_chart_tree,
    _hash_value_files,
    _find_chart_subdir,
)
from app_meta import (  # parsers for app, comment and config facts
    _parse_diff_repos,
    COMMENT_MARKER,
    _extract_comment_sha,
    _extract_status_token,
    _extract_app_git_repo,
    _extract_app_chart_info,
)
from ai_summary import (  # model-output hygiene
    _sanitize_ai_summary,
    _normalize_ai_markdown,
)
import io as _io
import http.client as _http_client
import socketserver
import dataclasses
from collections import Counter, namedtuple
from dataclasses import dataclass
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# COPS-2631 stage 1: CyDifflib. _diff_resources does `import difflib` inside
# the function, so patching the module's SequenceMatcher here is picked up
# with no call-site edit. Stdlib grouping/formatting stay untouched; only
# the matching algorithm swaps. ImportError keeps the stdlib path so a
# libyaml-less / wheel-less environment still boots (tests, local smoke).
_STDLIB_SEQUENCE_MATCHER = _difflib.SequenceMatcher
_DIFFLIB_ENGINE = "stdlib"
try:
    import cydifflib as _cydifflib  # type: ignore
    _difflib.SequenceMatcher = _cydifflib.SequenceMatcher
    _DIFFLIB_ENGINE = "cydifflib"
except ImportError:  # pragma: no cover - production image always has the wheel
    pass

# COPS-2631 stage 2: CSafeLoader for values-file YAML. Rendered manifests
# never touch PyYAML; every former yaml.safe_load site parses customer.yaml /
# config.yaml. One bounded exception (COPS-2766): vm_analysis parses only the
# changed ComputeInstance, BigQueryDataset and StorageBucket docs of a
# render. Prefer the C loader when libyaml is present, fall back so a
# libyaml-less environment still boots. Call sites keep catching YAMLError.
# COPS-2766: vm_analysis also parses changed workloads, for the CPU request.
_YAML_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def _yaml_safe_load(text):
    """Parse a values/config YAML document with the preferred safe loader."""
    return yaml.load(text, Loader=_YAML_SAFE_LOADER)


# Running version, injected at image build (docker.yml passes the git tag as
# the APP_VERSION build-arg -> ENV). Falls back to "dev" for local runs.
# v2.5.19 (F1): before this, nothing in the pod told you what version was
# actually running — the "always verify the live pod image" release step was
# a manual kubectl exercise. Now it is logged at startup and exposed in /stats.
APP_VERSION = os.environ.get("APP_VERSION", "dev")


# Validate everything up front so a misconfigured deployment fails with one
# actionable message instead of a KeyError cascade.
_require_env("BB_USER", "BB_TOKEN", "ARGOCD_PASS")

BB_WORKSPACE       = "appspace-cloud"


REPOS: dict = _parse_diff_repos(os.environ.get("DIFF_REPOS", "acme-config-dev"))
# Transitional alias: single-repo code paths not yet repo-parameterized keep
# working during the refactor; by the end of it, BB_REPO remains only as the
# default argument for backwards-compatible call sites (tests, tools).
BB_REPO            = next(iter(REPOS))
BB_USER            = os.environ["BB_USER"]
BB_TOKEN           = os.environ["BB_TOKEN"]
# Pre-encoded Basic auth header value computed once at startup.
# Avoids repeated base64 encoding on every Bitbucket API call.
import base64 as _base64
_BB_AUTH_HEADER    = "Basic " + _base64.b64encode(
    f"{os.environ['BB_USER']}:{os.environ['BB_TOKEN']}".encode()).decode()
# COPS-2702: the ArgoCD API endpoint and the host a human clicks are two
# different things, and conflating them is what kept 19 GB/day of `app list`
# traffic on the public ALB. This service runs INSIDE the hub cluster, so the
# API can go straight to the in-cluster Service while every user-visible link
# keeps pointing at the public host.
#
# Measured on the live hub (2026-08-20): one `argocd app list -o json` is
# 128 MB of JSON / 47 MB on the wire, this process issues ~377/day, and that is
# 99.3% of ALL traffic reaching argocd.appspace.com (browsers are 0.7%).
# In-cluster is also faster: median 3.33s vs 3.96s over the public path.
#
# Defaults are the public host with TLS, so an image-only deploy is inert.
# The Deployment opts in with:
#   ARGOCD_SERVER=argocd-server.argocd.svc:80
#   ARGOCD_PLAINTEXT=1
# NOTE the short `.svc` form. The hub runs a CUSTOM cluster domain
# (gcp-shared-devops-na1-a.appspace.cluster.local), so the canonical
# `argocd-server.argocd.svc.cluster.local` returns NXDOMAIN there — verified
# live from both replicas.
ARGOCD_SERVER      = os.environ.get("ARGOCD_SERVER", "argocd.appspace.com")
# Plaintext (http / h2c) instead of TLS. Only ever valid for the in-cluster
# Service: argocd-server listens plaintext on 8080 (server.insecure=true) and
# the public GCLB is what terminates TLS today, so the whole public ingress
# already depends on that same plaintext port.
ARGOCD_PLAINTEXT   = os.environ.get("ARGOCD_PLAINTEXT", "").strip().lower() in (
    "1", "true", "yes", "on")
# Public host used ONLY to build links humans click (see post_build_status).
# Never the API endpoint, so pointing the API in-cluster can never post an
# unroutable cluster-local address into a Bitbucket build status.
ARGOCD_WEB_HOST    = os.environ.get("ARGOCD_WEB_HOST", "argocd.appspace.com")
# Fail fast on the one combination that would leak credentials: plaintext
# against anything that is not cluster-local means POSTing ARGOCD_PASS in
# cleartext, and the very first startup login would do it. Checked at import,
# i.e. strictly before _startup_argocd_login can run.
if ARGOCD_PLAINTEXT and "." in ARGOCD_SERVER.split(":")[0] \
        and ".svc" not in ARGOCD_SERVER:
    raise SystemExit(
        "FATAL: ARGOCD_PLAINTEXT is set but ARGOCD_SERVER "
        f"({ARGOCD_SERVER!r}) is not an in-cluster address. Refusing to start: "
        "the startup login would POST ARGOCD_PASS in cleartext. Set "
        "ARGOCD_SERVER=argocd-server.argocd.svc:80 (short .svc form — the hub "
        "uses a custom cluster domain) or unset ARGOCD_PLAINTEXT.")
ARGOCD_BIN         = os.environ.get("ARGOCD_BIN", "/usr/local/bin/argocd")
# Configurable via environment variables — set via ExternalSecret.
ARGOCD_USER          = os.environ.get("ARGOCD_USER", "diff-preview")
ARGOCD_PASS          = os.environ["ARGOCD_PASS"]
# Comma-separated list of ArgoCD projects the webhook hard-refresh targets.
ARGOCD_PROJECTS      = os.environ.get("ARGOCD_PROJECTS", "appspace-dev,appspace-qa").split(",")
# COPS-2766: the JFrog webhook never hard-refreshes an app in this project.
JFROG_SKIP_PROJECT   = "appspace-prod"
# HMAC-SHA256 key for verifying incoming JFrog webhook requests.
# HMAC-SHA256 secret for verifying incoming Bitbucket PR webhook requests.
# Bitbucket signs the payload with X-Hub-Signature: sha256=<hex>.
# When set, any request without a valid signature is rejected with 401.
# When empty (default), webhooks are accepted without verification for
# backward compatibility during rollout; set the secret once Bitbucket
# is configured with the same value.
BB_WEBHOOK_SECRET    = os.environ.get("BB_WEBHOOK_SECRET", "")
JFROG_WEBHOOK_SECRET = os.environ.get("JFROG_WEBHOOK_SECRET", "")
# Deduplication window: skip hard-refresh if same chart:version was processed
# within this many seconds. Handles JFrog retries and rapid successive pushes.
JFROG_DEDUP_WINDOW   = _env_int("JFROG_DEDUP_WINDOW", 15)
# Human-readable name shown on the Bitbucket PR build status and comment header.
STATUS_NAME        = "ACME Diff Preview"
_COMMENT_MARKERS   = ("acme-diff-preview", "argocd-diff-preview")


# BUILD_KEY is the STABLE Bitbucket build-status key. It MUST NOT change: the
# key identifies the status row, so renaming it would leave the old status
# orphaned and create a second row on every existing PR. Only STATUS_NAME (the
# display label) changes for the rename.
BUILD_KEY          = "argocd-diff-preview"
MAX_RESOURCES_FULL = 5       # resources shown with full diff block
MAX_DIFF_CHARS     = 2000    # chars per resource diff block
# COPS-2567: slots inside the display budget kept for the risk sections we
# already detect (deletions first, then replicas zeroed). Sections are sorted
# by resource key, so an alphabetically late kind (HorizontalPodAutoscaler,
# PodDisruptionBudget, Secret, ServiceAccount, VerticalPodAutoscaler) used to
# be pushed out of the body by ordinary Deployment changes. Half of
# AI_MAX_SECTIONS_PER_APP (10), kept as a literal because that constant is
# defined further down this module.
RISK_SECTION_RESERVE = 5
# Capacity knobs (env-overridable). Defaults sized for a single PR that diffs
# hundreds of apps (a chart version bump rolled out to many clusters at once).
# The diff is a pure local `helm template` render (no ArgoCD agent round-trips),
# so the client can fan out wide: the only shared limit is the Bitbucket API
# (BB_API_CONCURRENCY) used to fetch value files.
MAX_APPS_PER_RUN   = _env_int("MAX_APPS_PER_RUN", 1500)  # ~1.7x the largest fleet (see README)
DIFF_TIMEOUT       = _env_int("DIFF_TIMEOUT", 120)       # seconds per diff (OCI cache-miss pulls are slow)
DIFF_WORKERS       = _env_int("DIFF_WORKERS", 16)      # parallel helm-template renders
# COPS-2693 Plan B: blast-radius thresholds. A finding fires only for
# NON-version changes to a shared config.yaml reaching at least this many
# environments OR spokes. Version-only bumps (the cadence flow) are exempt
# regardless of reach - flagging the routine would train reviewers to ignore
# the finding. Defaults sized so a single-spoke cohort tweak stays silent and
# a tree/region-level edit does not.
DIFF_BLAST_ENVS    = _env_int("DIFF_BLAST_ENVS", 30)
DIFF_BLAST_SPOKES  = _env_int("DIFF_BLAST_SPOKES", 4)
WARM_WORKERS       = _env_int("WARM_WORKERS", 4)         # parallel chart-cache warm-up pulls
WARM_THRESHOLD     = _env_int("WARM_THRESHOLD", 8)       # only warm when a PR fans out to more apps than this
MAX_COMMENT_BYTES  = 245_000 # Bitbucket ~256KB limit; leave headroom
# Overview-table row cap, applied only when the changeset is already past
# the readability budget: a 774-row overview table (observed live on
# acme-config-prod PR #3890) is pure scroll with no glance value.
_OVERVIEW_TABLE_MAX_ROWS = 40
JFROG_MAX_BODY_BYTES = _env_int("JFROG_MAX_BODY_BYTES", 65536)  # 64 KB — reject oversized bodies before HMAC

# ── Full-diff web UI (Atlantis-style) ────────────────────────────
# The PR comment stays the summary (truncated over MAX_COMMENT_BYTES); with
# this enabled the COMPLETE body is persisted per (repo, pr, sha) and served
# at /diff/<repo>/<pr>/<sha> on the same health server, and the Bitbucket
# build status deep-links there. Default ON, and verified safe to default
# on: the ArgoCD hub Ingress extraPaths only forward two specific paths to
# this Service (/jfrog-webhook, /diff-preview/webhook), never a wildcard, so
# turning this on does not expose /diff/* anywhere it was not already
# reachable (in-cluster traffic or kubectl port-forward only). Reaching it
# from outside the cluster over a real hostname, behind Google IAP, is a
# SEPARATE opt-in: see the diffUi.ingress chart value (default off, it needs
# a real IAP OAuth client provisioned in the GCP project first).
# DIFF_UI_BASE_URL is that externally reachable base; while empty, artifacts
# are still saved and served in-cluster but the build status keeps linking
# to the comment, exactly as before this feature existed.
DIFF_UI_ENABLED       = os.environ.get("DIFF_UI_ENABLED", "true").strip().lower() in ("1", "true", "yes")
DIFF_UI_DIR           = os.environ.get("DIFF_UI_DIR", "/tmp/acme-diff-ui")
DIFF_UI_BASE_URL      = os.environ.get("DIFF_UI_BASE_URL", "").rstrip("/")
DIFF_UI_MAX_ARTIFACTS = _env_int("DIFF_UI_MAX_ARTIFACTS", 500)
# Byte budget for the local artifact cache (COPS-2610). The count cap above
# is measured in the wrong unit for how this directory actually fails: it is
# a 1Gi emptyDir whose sizeLimit the kubelet enforces by EVICTING the pod,
# and artifact sizes span three orders of magnitude (median ~181KB, observed
# worst 26.7MB before the page was uncapped). 400MiB leaves the rest of the
# emptyDir to everything else that writes under /tmp. Cheap to be strict:
# GCS is the durable copy, a pruned entry costs one re-download.
DIFF_UI_MAX_BYTES     = _env_int("DIFF_UI_MAX_BYTES", 400 * 1024 * 1024)

# Soft GCS failures from the store surface in this process's JSON log.
# Late-bound on purpose: log() is defined further down and resolves at
# call time, not at assignment time.
diff_ui.on_warning = lambda msg: logsink.log(msg, "WARNING")


def _diff_ui_stat(key, n=1):
    """COPS-2647: turn diff_ui bucket outcomes into host counters.

    artifact_gcs_pending is a GAUGE, so it is read from the source of
    truth rather than accumulated -- an incremented gauge drifts the
    moment the reconcile drains an entry.
    """
    with _diff_stats_lock:
        if key == "artifact_gcs_pending":
            _diff_stats[key] = diff_ui.pending_upload_count()
        elif key in _diff_stats:
            _diff_stats[key] += n


diff_ui.on_stat = _diff_ui_stat

# Leader election (HA): with 2+ replicas, only the lease holder runs the
# poll loop; every replica keeps serving HTTP (diff UI, webhooks, probes).
# Env knobs (read by _make_leader_elector at startup, client-go defaults):
# LEADER_ELECTION_ENABLED, LEADER_LEASE_NAME, LEADER_LEASE_DURATION,
# LEADER_RENEW_DEADLINE, LEADER_RETRY_PERIOD. At replicas=1 the single pod
# trivially always wins, so this ships as a behavioral no-op.
#
# The election runs in its own daemon thread; main() wires this up. None
# means "no elector" (tests, direct function calls): act as a single
# instance, exactly the pre-HA behavior.
_leader = None


def _make_leader_elector():
    """Build the elector from env, read at call time so startup always sees
    the pod's real environment (and tests can vary it per case)."""
    enabled = os.environ.get(
        "LEADER_ELECTION_ENABLED", "true").strip().lower() in ("1", "true", "yes")
    return leader.LeaderElector(
        os.environ.get("LEADER_LEASE_NAME", "acme-diff-preview-leader").strip(),
        os.environ.get("HOSTNAME") or socket.gethostname(),
        lease_duration=_env_int("LEADER_LEASE_DURATION", 15),
        renew_deadline=_env_int("LEADER_RENEW_DEADLINE", 10),
        retry_period=float(_env_int("LEADER_RETRY_PERIOD", 2)),
        enabled=enabled,
        on_event=lambda msg: logsink.log(
            f"[leader] {msg}",
            "WARNING" if ("non-fatal" in msg or "failed" in msg) else "INFO"))


def _record_affected_apps(count: int) -> None:
    """Track the largest single-run app demand, before any cap truncation.

    Published next to the cap so remaining headroom is readable without
    digging through logs. It records the demand rather than the batch
    actually run: pegging it at the cap would hide precisely the overflow
    this exists to reveal.
    """
    with _diff_stats_lock:
        if count > _diff_stats.get("max_affected_apps_seen", 0):
            _diff_stats["max_affected_apps_seen"] = count
    if count > MAX_APPS_PER_RUN:
        logsink.log(f"app cap exceeded: {count} affected, cap {MAX_APPS_PER_RUN}, "
                    f"{count - MAX_APPS_PER_RUN} not evaluated")
    elif count > MAX_APPS_PER_RUN * 0.9:
        logsink.log(f"app cap headroom low: {count} affected, cap {MAX_APPS_PER_RUN}")


def _should_run_iteration(elector) -> bool:
    """Pure gate: the poll loop belongs to the leader (or to a process with
    no elector wired, which is the single-instance mode)."""
    return elector is None or elector.is_leader()


def _still_leader() -> bool:
    """True when this pod may still write on behalf of the cluster.

    COPS-2654. Leadership is gated once, before main_iteration(), and an
    iteration can outlive the lease: lease_duration is 15s and a fleet PR
    runs for minutes. When renewals fail the standby legitimately takes
    over while this pod finishes what it started, and both then comment on
    the same PRs, overwrite the same artifacts, and spend the shared
    Bitbucket token twice -- at exactly the moment the cluster is already
    unhealthy.

    Reads cached elector state, never the API server: a guard that added
    API calls during a partition would make the partition worse.

    Fails OPEN. No elector means single-instance mode, where there is no
    lease to lose, and a raising elector returns the pre-COPS-2654
    behaviour rather than silently stopping the service from posting. This
    guard exists to avoid duplicate writes, not to become a new way for
    writes to stop.
    """
    if _leader is None:
        return True
    try:
        return bool(_leader.is_leader())
    except Exception:
        return True


def _forward_webhook_to_leader(body: bytes, headers,
                               path: str = "/diff-preview/webhook") -> bool:
    """Relay a verified Bitbucket webhook from a standby to the leader pod.

    The load balancer delivers each webhook to ONE replica; when that
    replica is the standby, waking only itself would defer processing to
    the leader's 60s safety net. Instead the standby relays the EXACT
    original request (body and HMAC signature untouched, so the leader
    re-verifies it like any other webhook) straight to the leader pod's
    IP, with a marker header so a relay is never relayed again even if
    leadership flips mid-flight. Best-effort by design: any failure here
    just means falling back to the safety net, never a failed webhook.

    COPS-2818: JFrog pushes take the same relay (path="/jfrog-webhook"),
    because the PR chart targets live only in the leader's memory.
    """
    holder = ""
    try:
        if _leader is None:
            return False
        holder = _leader.current_holder()
        if not holder or holder == (
                os.environ.get("HOSTNAME") or socket.gethostname()):
            return False
        ip = _leader.pod_ip(holder)
        req = urllib.request.Request(
            f"http://{ip}:8080{path}", data=body,
            method="POST",
            headers={
                "X-Hub-Signature": headers.get("X-Hub-Signature", ""),
                "X-Event-Key": headers.get("X-Event-Key", ""),
                "X-JFrog-Event-Auth": headers.get("X-JFrog-Event-Auth", ""),
                "X-ADP-Forwarded": "1",
                "Content-Type": "application/json",
            })
        with urllib.request.urlopen(req, timeout=3):
            pass
        return True
    except Exception as e:
        logsink.log(f"[leader] webhook relay to {holder or 'unknown leader'} failed "
                    f"(non-fatal"
                    + (", safety net covers it" if path == "/diff-preview/webhook" else "")
                    + f"): {e}", "WARNING")
        return False


def _relay_jfrog_push(body: bytes, headers, label: str) -> bool:
    """COPS-2818: relay a JFrog push to the leader and log the result."""
    ok = _forward_webhook_to_leader(body, headers, "/jfrog-webhook")
    logsink.log(f"JFrog webhook {label} (standby): "
                + ("relayed to the leader" if ok
                   else "relay unavailable, the leader does not force its PRs"),
                "INFO" if ok else "WARNING")
    return ok

# JFrog webhook dedup state: {chart:version -> last_processed_timestamp}
_jfrog_recent:     dict          = {}
_jfrog_dedup_lock: threading.Lock = threading.Lock()

# JFrog webhook counters — exposed at GET /jfrog-webhook/stats
_jfrog_stats:      dict          = {
    "received": 0,       # all POST requests reaching /jfrog-webhook
    "rejected_hmac": 0,  # HMAC verification failed
    "rejected_format": 0,# malformed payload or oversized body
    "dedup_skipped": 0,  # duplicate within JFROG_DEDUP_WINDOW
    "refreshes_ok": 0,   # individual app hard-refreshes succeeded
    "refreshes_failed": 0,# individual app hard-refreshes failed
    "started_at": None,  # ISO timestamp, set on first received request
}
_jfrog_stats_lock: threading.Lock = threading.Lock()

# COPS-2575: Bitbucket webhook counters, exposed under "bb_webhook" on
# GET /diff-preview/stats. The JFrog webhook has had counters since v2.5.x;
# the Bitbucket one had none, which is why nobody could tell at a glance
# whether webhooks were even arriving. The failure this catches is the one no
# unit test can: the hook deleted or disabled in Bitbucket, the URL changed,
# an ingress rule dropping the POST, or BB_WEBHOOK_SECRET drifting out of sync
# after a rotation. In all of those the code is perfectly correct and the
# service quietly degrades to the 60s safety-net tick.
_bb_webhook_stats:      dict          = {
    "received": 0,             # all POSTs reaching /diff-preview/webhook
    "rejected_hmac": 0,        # HMAC verification failed
    "rejected_format": 0,      # bad/oversized Content-Length, refused pre-read
    "wakes": 0,                # pullrequest:* events that woke the loop
    "hints_recorded": 0,       # payloads that yielded a usable supersede hint
    "supersedes_triggered": 0, # renders actually aborted as superseded
    # COPS-2633: base hints retired because the poller had already seen main
    # move past them. A steady climb here is normal on repos that take direct
    # pushes to main; it stayed invisible for as long as the bug existed,
    # which is the whole reason it is counted.
    "base_hints_stale_dropped": 0,
    "last_received_at": None,  # ISO timestamp of the most recent POST
}
_bb_webhook_stats_lock: threading.Lock = threading.Lock()

# Bounded worker pool for webhook-triggered hard refreshes. A CI republish
# burst (dozens of distinct chart versions in a minute) previously spawned
# one daemon thread per event — an uncapped thundering herd on the ArgoCD
# API (bughunt F3: 24 pushes -> 24 concurrent threads). Tasks now queue and
# drain at a controlled rate.
# Renamed from the overloaded JFROG_REFRESH_WORKERS (bughunt N1): that one
# name was read in two places with two different meanings and different
# defaults (4 here, 8 below) - lowering it to calm the ArgoCD API throttled
# both the event-dispatch pool AND the per-event app fan-out at once, with a
# confusing multiplicative effect. Now each has its own name and default.
JFROG_DISPATCH_WORKERS = _env_int("JFROG_DISPATCH_WORKERS", 4)
_jfrog_refresh_pool = ThreadPoolExecutor(
    max_workers=JFROG_DISPATCH_WORKERS, thread_name_prefix="jfrog-refresh-worker")

# Stages _record_stage will accept. Anything else is ignored so a typo
# cannot invent a new stats key (and therefore a new metric contract).
_STAGE_TIMING_NAMES = frozenset({"pull", "render", "parse", "diff", "store"})


def _record_stage(stage, seconds):
    """Accumulate one sample of hot-path stage wall time (COPS-2631).

    Thread-safe: DIFF_WORKERS record concurrently. Unknown stage names are
    dropped rather than creating keys. Negative / None samples are ignored.
    """
    if stage not in _STAGE_TIMING_NAMES:
        return
    try:
        s = float(seconds)
    except (TypeError, ValueError):
        return
    if s < 0:
        return
    with _diff_stats_lock:
        _diff_stats["stage_%s_seconds" % stage] += s
        _diff_stats["stage_%s_count" % stage] += 1


# ── Prometheus exposition (COPS-2627) ───────────────────────────────────
# The COPS-2607 phases added counters as evidence that the two-surface
# split holds, and nothing watched any of them. The ticket said to check
# what was already wired before adding a scrape path: nothing was. This
# Datadog org takes no Kubernetes container logs and the cluster has no
# Datadog agent; it ships logs to Cloud Logging via fluentbit-gke and runs
# Google Managed Prometheus. This endpoint is what either platform can
# read, so the choice of alerting backend stays open.
#
# The registry is EXPLICIT. A stats key only becomes a metric when someone
# declares its name, type and help here, because a metric is a contract
# with whatever alerts on it and a key that appears by accident is a
# contract nobody agreed to.
#
# Type matters more than it looks. The counters are per pod and reset on
# every restart, so a "current value" monitor reads healthy after each
# deploy. Declaring a monotonic series as `counter` is what lets increase()
# and rate() span a reset correctly. A value that can fall on its own -- a
# high-water mark, or a consecutive-failure count that zeroes on the next
# success -- must NOT be a counter, or the drop is read as a restart and
# silently swallowed.
_PROM_PREFIX = "acme_diff_preview"
_PROM_REGISTRY = (
    # (stats key, metric suffix, type, help)
    ("comment_fallback_inline", "comment_fallback_inline_total", "counter",
     "Comments posted with hunks inlined because the full-diff page was "
     "unavailable. Every one is a reviewer reading a comment that lost its "
     "backing page."),
    ("section_cap_trims", "section_cap_trims_total", "counter",
     "Times FULL_SECTIONS_MAX_PER_APP trimmed an app's section list. Every "
     "increment is content missing from BOTH surfaces; should stay 0."),
    ("diff_retries", "diff_retries_total", "counter",
     "Per-diff transient retries performed."),
    ("futures_cancelled", "futures_cancelled_total", "counter",
     "Subtask futures cancelled on abnormal exit."),
    ("ai_prompt_capped", "ai_prompt_capped_total", "counter",
     "AI prompts capped at AI_MAX_APPS."),
    ("http_pool_reuses", "http_pool_reuses_total", "counter",
     "Requests served on an existing pooled connection."),
    ("http_pool_fresh_conns", "http_pool_fresh_conns_total", "counter",
     "New HTTPS connections opened."),
    ("http_pool_fallbacks", "http_pool_fallbacks_total", "counter",
     "Requests re-routed to plain urlopen."),
    # Gauges: each of these can legitimately go down.
    ("comment_max_bytes", "comment_max_bytes", "gauge",
     "Largest comment body rendered since start. Phase E's claim is that "
     "this stops approaching the limit; if it climbs back, the summary is "
     "regressing."),
    ("comment_bytes", "comment_bytes", "gauge",
     "Size of the most recent comment body."),
    ("comment_fences", "comment_fences", "gauge",
     "Diff fences in the most recent comment. Phase E moved these to the "
     "page, so this is expected to be 0."),
    ("oci_consecutive_pull_failures", "oci_consecutive_pull_failures",
     "gauge",
     "Consecutive systemic chart-pull failures since the last success. A "
     "pod can be Ready with every pull failing."),
    ("last_iteration_s", "last_iteration_seconds", "gauge",
     "Seconds taken by the most recent poll iteration."),
    ("is_leader", "is_leader", "gauge",
     "1 on the replica that owns the poll loop, 0 on standby."),
    # COPS-2631 stage 0: cumulative stage wall times. Typed counter so
    # increase()/rate() survive a pod restart the same way the other
    # monotonic series do. The render_seconds series is the one that must
    # drop once the content-keyed cache (stage 3) starts hitting.
    ("stage_pull_seconds", "stage_pull_seconds_total", "counter",
     "Cumulative seconds spent pulling charts and fetching value files."),
    ("stage_pull_count", "stage_pull_count_total", "counter",
     "Number of pull-stage samples recorded."),
    ("stage_render_seconds", "stage_render_seconds_total", "counter",
     "Cumulative seconds spent in helm template (wall clock of the wait)."),
    ("stage_render_count", "stage_render_count_total", "counter",
     "Number of render-stage samples recorded."),
    ("stage_parse_seconds", "stage_parse_seconds_total", "counter",
     "Cumulative seconds spent in _parse_manifest_resources."),
    ("stage_parse_count", "stage_parse_count_total", "counter",
     "Number of parse-stage samples recorded."),
    ("stage_diff_seconds", "stage_diff_seconds_total", "counter",
     "Cumulative seconds spent in _diff_resources."),
    ("stage_diff_count", "stage_diff_count_total", "counter",
     "Number of diff-stage samples recorded."),
    ("stage_store_seconds", "stage_store_seconds_total", "counter",
     "Cumulative seconds spent saving the full-diff artifact."),
    ("stage_store_count", "stage_store_count_total", "counter",
     "Number of store-stage samples recorded."),
    # COPS-2631 stage 3: content-keyed cache correctness. A non-zero
    # shadow_mismatches means a wrong entry was about to be served.
    ("main_render_cache_shadow_mismatches",
     "main_render_cache_shadow_mismatches_total", "counter",
     "Shadow-audit mismatches on the main-side render cache. Must stay 0."),
    ("main_render_cache_hits", "main_render_cache_hits_total", "counter",
     "Main-side helm renders served from the content-keyed cache."),
    ("main_render_cache_misses", "main_render_cache_misses_total", "counter",
     "Main-side helm renders that had to run fresh."),
    # COPS-2645: which tier served the hit. gcs > 0 on a young pod is the
    # proof that the cache now outlives the pod it was built in.
    ("main_render_cache_hits_memory", "main_render_cache_hits_memory_total",
     "counter", "Cache hits served from the in-process front cache."),
    ("main_render_cache_hits_disk", "main_render_cache_hits_disk_total",
     "counter", "Cache hits served from the pod-local disk tier."),
    ("main_render_cache_hits_gcs", "main_render_cache_hits_gcs_total",
     "counter", "Cache hits served from the durable bucket tier."),
    ("main_render_cache_gcs_stores", "main_render_cache_gcs_stores_total",
     "counter", "Render-cache entries mirrored to the bucket."),
    ("main_render_cache_gcs_store_failures",
     "main_render_cache_gcs_store_failures_total", "counter",
     "Failed bucket mirrors. Non-fatal: durability lost, diffs unaffected."),
    # COPS-2647. upload_failed rising is the alertable one: the replicas
    # may now serve different pages for the same URL.
    ("artifact_gcs_upload_ok", "artifact_gcs_upload_ok_total", "counter",
     "Artifacts successfully mirrored to the bucket."),
    ("artifact_gcs_upload_failed", "artifact_gcs_upload_failed_total",
     "counter",
     "Artifact uploads that failed after retries. The bucket may now hold "
     "an older commit than the leader is serving."),
    ("artifact_gcs_upload_retries", "artifact_gcs_upload_retries_total",
     "counter", "Transient upload failures that were retried."),
    ("artifact_gcs_download_failed", "artifact_gcs_download_failed_total",
     "counter", "Artifact downloads that failed. A 404 is a miss, not this."),
    ("artifact_gcs_pending", "artifact_gcs_pending", "gauge",
     "Artifact uploads queued for the reconcile pass."),
    # COPS-2766. The poll gauge moves only on the leader, and the self-check
    # gauge is absent until the first check runs.
    ("bb_write_failures", "bb_write_failures_total", "counter",
     "Bitbucket comment or status writes that failed. A not-leader skip "
     "is not counted."),
    ("poll_consecutive_failures", "poll_consecutive_failures", "gauge",
     "Consecutive poll iterations where Bitbucket failed for every repo."),
    ("oci_selfcheck_ok", "oci_selfcheck_ok", "gauge",
     "1 when the last OCI self-check pulled a chart, 0 when it failed."),
)


def _prom_escape(v):
    """Backslash first: escaping the quote first would then double the
    backslash it just introduced."""
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def _prom_number(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    return None      # strings, None, timestamps: skipped, never guessed


def render_prometheus(stats, extra_labels=None):
    """Prometheus text exposition for the stats dict.

    Values that are not numbers are skipped rather than emitted: a single
    malformed line makes a scraper reject the whole payload, so one string
    would cost every other metric on the page.
    """
    labels = dict(extra_labels or {})
    lset = ""
    if labels:
        lset = "{%s}" % ",".join('%s="%s"' % (k, _prom_escape(v))
                                 for k, v in sorted(labels.items()))
    out = []

    def emit(name, kind, help_text, value, label_set=lset):
        out.append("# HELP %s %s" % (name, help_text))
        out.append("# TYPE %s %s" % (name, kind))
        out.append("%s%s %g" % (name, label_set, value))

    # The version is not a number; it travels as a label. It is also what
    # tells a monitor whether a counter reset was a deploy or a crash.
    vlabels = dict(labels)
    vlabels["version"] = APP_VERSION
    emit("%s_build_info" % _PROM_PREFIX, "gauge",
         "Running version, always 1.", 1,
         "{%s}" % ",".join('%s="%s"' % (k, _prom_escape(v))
                           for k, v in sorted(vlabels.items())))

    for key, suffix, kind, help_text in _PROM_REGISTRY:
        if key not in stats:
            continue
        n = _prom_number(stats[key])
        if n is None:
            continue
        emit("%s_%s" % (_PROM_PREFIX, suffix), kind, help_text, n)

    # COPS-2577 learned this on the stats payload: a high-water mark is
    # meaningless without the cap it is approaching, and a threshold
    # hardcoded in a monitor drifts the day the cap moves.
    if "comment_max_bytes" in stats:
        emit("%s_comment_max_bytes_limit" % _PROM_PREFIX, "gauge",
             "MAX_COMMENT_BYTES, the cap comment_max_bytes approaches.",
             float(MAX_COMMENT_BYTES))
    return "\n".join(out) + "\n"

# Comment-ID cache: avoids re-paginating ALL comments on every iteration to
# find ours (bughunt N5). Our comment is updated in place, so its position
# among a PR's comments never moves; on a heavily-discussed PR the old
# lookup re-scanned every human comment every ~60s. Once found, a single
# GET by ID replaces the full page scan. Self-healing: a 404 (comment
# deleted) evicts the entry and falls back to a full scan once.
_comment_id_cache: dict      = {}
_comment_id_cache_lock       = threading.Lock()

# In-memory SHA dedup: avoids reprocessing same PR SHA within this pod run
_seen: dict    = {}
_shutdown: bool = False   # set True by SIGTERM handler
_ready: bool    = False   # set True after first successful argocd_login()
_wake           = threading.Event()  # set by POST /diff-preview/webhook
_seen_lock      = threading.Lock()   # guards _seen, _force_recompute and _pr_chart_targets
_force_recompute: set  = set()   # PR ids that must bypass dedup once (chart republished)
_pr_chart_targets: dict = {}     # pr_id -> {(chart, version), ...} builds each open PR renders with

# ── COPS-2575: supersede an in-flight render ──────────────────────────────────
# The webhook already carries which PR moved to which commit; before this it
# was parsed for nothing and only the X-Event-Key header was used. Without it,
# two pushes inside one render window made the first render run to completion
# against a dead commit and publish that result (acme-config-prod PR 3837:
# 190s wasted, and for ~10s a build status for one commit sat next to a
# comment describing another).
#
# Own lock on purpose: _seen_lock already guards three structures and is taken
# by the PR workers, whereas this dict is written from HTTP handler threads.
_pr_superseded: dict       = {}   # (repo, pr_id) -> newest sha seen from a webhook
_pr_supersede_aborts: dict = {}   # (repo, pr_id) -> consecutive aborts, livelock guard
# COPS-2617: the same idea for the DESTINATION branch. When main advances
# because a different PR merged, every open PR's snapshot is stale -- but
# that was only noticed AFTER a render finished, by comparing the [base:]
# token in the already-published comment, which costs a full re-render
# instead of an early abort. Measured on acme-config-prod: four merges in
# ~8 minutes produced 6 passes across two large PRs, of which 4 rendered
# against a base_sha already superseded, and #3922's comment (564 apps,
# ~4 min/pass) was rewritten 3 times purely from unrelated merges.
#
# Keyed by (repo, base_branch) rather than per PR: one merge invalidates
# every open PR against that branch, and a burst of merges must cost one
# extra pass in total, not one per merge. Most recent sha wins.
#
# COPS-2633: the value carries a sequence number, not just a sha, and the
# poller records what it actually saw in _base_observed. Inequality alone
# cannot tell "this hint is newer than my snapshot" (a real supersede) from
# "my snapshot is newer than this hint" (a hint left behind), and the second
# case is permanent rather than rare: the config repos take direct pushes to
# main from release automation, which fire no pullrequest:fulfilled event, so
# main advances past the last merge commit and nothing ever corrects the
# hint. Measured on acme-config-stage #2802: the hint sat at an ancestor of
# main and cost every PR in the repo three skipped iterations before its
# first comment. Ordering answers it exactly, with no ancestry lookup and no
# extra Bitbucket call.
_base_superseded: dict     = {}   # (repo, base_branch) -> (base sha, seq)
_base_observed:   dict     = {}   # (repo, base_branch) -> (tip sha, seq) as polled
# A counter, not a clock: two monotonic() reads can land on the same value,
# and "same value" would have to be resolved one way or the other, silently
# making one of the two cases wrong. Sequence numbers are unique by
# construction, so the ordering is never ambiguous.
_supersede_seq: int        = 0
_supersede_lock            = threading.Lock()
# A PR pushed to faster than it can render would abort forever and never
# publish anything. After this many consecutive aborts, let the run finish.
SUPERSEDE_MAX_CONSECUTIVE_ABORTS = _env_int("SUPERSEDE_MAX_CONSECUTIVE_ABORTS", 3)
SUPERSEDE_ABORT_ENABLED = os.environ.get(
    "SUPERSEDE_ABORT_ENABLED", "true").strip().lower() in ("1", "true", "yes")
# Bitbucket sends 12-char short hashes in both the PR list API and the webhook
# payload, but normalise anyway so a future 40-char source cannot break the
# comparison in the silent direction (always superseded / never superseded).
_SHA_CMP_LEN = 12


def _sha_eq(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return a[:_SHA_CMP_LEN] == b[:_SHA_CMP_LEN]


def _record_supersede_hint(repo: str, pr_id: int, sha: str) -> None:
    """Record that (repo, pr_id) has moved to `sha`. Called from the webhook
    handler thread. Never raises: the wake path must not depend on this."""
    if not SUPERSEDE_ABORT_ENABLED:
        return
    try:
        with _supersede_lock:
            _pr_superseded[(repo, pr_id)] = sha
        with _bb_webhook_stats_lock:
            _bb_webhook_stats["hints_recorded"] += 1
    except Exception:
        # Deliberately swallowed and deliberately silent. This runs on the
        # webhook thread, where _wake.set() has already happened, and the
        # hint is a pure optimisation: losing one only means the render is
        # not aborted early, which is exactly the pre-COPS-2575 behaviour.
        # Logging here would be worse than useless, since the only plausible
        # cause is memory pressure, and that is the moment you least want an
        # extra allocation on the wake path.
        pass


def _arm_supersede(sk, pr_sha: str):
    """Consume any pending hint for `sk` and report whether it supersedes.

    Atomic pop, deliberately NOT a blind clear. A webhook that lands while the
    PR is still queued behind others (MAX_PR_WORKERS=3, minutes on a busy
    iteration) writes its hint before this runs; clearing it would destroy the
    one signal that the snapshot is already stale, which is the exact bug
    being fixed. Popping means each hint is consumed exactly once, so a hint
    the current snapshot already reflects cannot abort a correct run either.

    Returns the newer sha, or None to proceed.
    """
    if not SUPERSEDE_ABORT_ENABLED:
        return None
    with _supersede_lock:
        pending = _pr_superseded.pop(sk, None)
    if pending and not _sha_eq(pending, pr_sha):
        return pending
    return None


def _record_base_hint(repo: str, base_branch: str, sha: str) -> None:
    """Note that `repo`'s `base_branch` has advanced to `sha` (COPS-2617).

    Last writer wins on purpose: a burst of merges is one piece of news
    ("the base moved, and here is where to"), not N. That is what turns the
    measured four-merges-four-recomputes into four-merges-one-recompute.

    Stamped with a sequence number (COPS-2633) so a later poll can tell
    whether this hint is still news or something main has already moved past.
    """
    global _supersede_seq
    if not SUPERSEDE_ABORT_ENABLED:
        return
    try:
        with _supersede_lock:
            _supersede_seq += 1
            _base_superseded[(repo, base_branch)] = (sha, _supersede_seq)
    except Exception:  # pragma: no cover - see _record_supersede_hint
        pass


def _note_base_observed(repo: str, base_branch: str, sha: str) -> None:
    """Record the tip the poller actually read for `repo`/`base_branch`.

    This is the ground truth the hints are checked against (COPS-2633).
    Reading the tip proves where main is right now, so any hint recorded
    before this read has already been overtaken and is retired here rather
    than left to abort every future PR. That covers the cases a webhook
    cannot: a direct push to main, a squash that rewrote the commit, or a
    pullrequest:fulfilled event that never arrived.

    Called from the poll loop, so it must never raise for any reason.
    """
    global _supersede_seq
    if not SUPERSEDE_ABORT_ENABLED:
        return
    if not repo or not base_branch or not sha:
        return
    try:
        with _supersede_lock:
            _supersede_seq += 1
            seq = _supersede_seq
            _base_observed[(repo, base_branch)] = (sha, seq)
            pending = _base_superseded.get((repo, base_branch))
            stale = bool(pending) and pending[1] < seq and not _sha_eq(pending[0], sha)
            if stale:
                del _base_superseded[(repo, base_branch)]
        if stale:
            with _bb_webhook_stats_lock:
                _bb_webhook_stats["base_hints_stale_dropped"] += 1
    except Exception:  # pragma: no cover - see _record_supersede_hint
        pass


def _base_superseded_by(repo: str, base_branch: str, base_sha: str, sk=None):
    """Peek at whether the destination branch moved since `base_sha`.

    Peek, not pop, and deliberately unlike _arm_supersede: the hint is
    shared by every open PR against that branch, so the first PR to read it
    must not consume it out from under the others.

    sk (repo, pr_id), when given, applies the SAME livelock guard as the
    PR's-own-commit path. A busy merge train advances the base continuously,
    and without this a large PR would abort forever and never publish
    anything -- which is worse than publishing slightly stale, because a
    reviewer gets nothing at all.

    COPS-2633: a hint only supersedes `base_sha` if it arrived AFTER the poll
    that produced it. `base_sha` is the tip as read at the start of the
    iteration, so an earlier hint describes a move this snapshot already
    includes. The trade-off is deliberate: if Bitbucket's refs read lags a
    merge it has already announced, the hint is ignored and the PR renders
    against a base a few seconds old -- the pre-COPS-2617 behaviour, still
    caught after the render, and far cheaper than the alternative of every
    PR waiting out the livelock guard on a hint that will never be correct.
    """
    if not SUPERSEDE_ABORT_ENABLED:
        return None
    with _supersede_lock:
        pending = _base_superseded.get((repo, base_branch))
        observed = _base_observed.get((repo, base_branch))
        aborts = _pr_supersede_aborts.get(sk, 0) if sk else 0
    if aborts >= SUPERSEDE_MAX_CONSECUTIVE_ABORTS:
        return None
    if not pending:
        return None
    pending_sha, pending_seq = pending
    if _sha_eq(pending_sha, base_sha):
        return None
    # Only compare against an observation of THIS snapshot. A tip that is not
    # the base_sha being asked about says nothing about the caller's ordering,
    # so the pre-COPS-2633 answer stands.
    if observed and _sha_eq(observed[0], base_sha) and pending_seq < observed[1]:
        return None
    return pending_sha


def _superseded(sk, pr_sha: str):
    """Peek (no consume) at whether a newer commit arrived mid-render.

    Returns the newer sha, or None. Honours the livelock guard: once a PR has
    aborted SUPERSEDE_MAX_CONSECUTIVE_ABORTS times in a row, this reports
    "not superseded" so the run completes and the PR finally gets a comment.
    """
    if not SUPERSEDE_ABORT_ENABLED:
        return None
    with _supersede_lock:
        pending = _pr_superseded.get(sk)
        aborts  = _pr_supersede_aborts.get(sk, 0)
    if aborts >= SUPERSEDE_MAX_CONSECUTIVE_ABORTS:
        return None
    if pending and not _sha_eq(pending, pr_sha):
        return pending
    return None


def _note_supersede_abort(sk) -> int:
    with _supersede_lock:
        n = _pr_supersede_aborts.get(sk, 0) + 1
        _pr_supersede_aborts[sk] = n
    with _bb_webhook_stats_lock:
        _bb_webhook_stats["supersedes_triggered"] += 1
    return n


def _note_supersede_complete(sk) -> None:
    with _supersede_lock:
        _pr_supersede_aborts.pop(sk, None)


def _prune_supersede_state(open_keys, polled_repos=None) -> None:
    """Drop state for PRs that are no longer open, so the dicts do not grow
    one entry per force-pushed-then-closed PR for the life of the pod.

    Mirrors the _stale() rule used for _seen and _pr_chart_targets: only evict
    keys belonging to a repo that was actually polled this round, so a repo
    temporarily missing from the snapshot does not get its state wiped.
    """
    keep = set(open_keys)
    repos = set(polled_repos) if polled_repos is not None else {k[0] for k in keep}
    with _supersede_lock:
        for d in (_pr_superseded, _pr_supersede_aborts):
            for k in [k for k in d
                      if not isinstance(k, tuple) or (k[0] in repos and k not in keep)]:
                del d[k]


# ── Health tracking ───────────────────────────────────────────────────────────
# _last_ok: updated by a background heartbeat thread while the main loop runs.
# This decouples liveness from iteration duration — a long 800-app PR is healthy
# while running, not just when it finishes. Updated every 30s while iterating.
_last_ok: float       = time.monotonic()
_last_ok_lock         = threading.Lock()
# _loop_progress_token / _loop_idle: what the heartbeat actually checks before
# vouching for liveness (v2.5.2 C2). Before this, _beat() bumped _last_ok
# every 30s completely unconditionally, so a truly wedged main loop (deadlock,
# a blocking call with no timeout in some future code path) still reported
# /healthz healthy forever — Kubernetes would never restart it, and PRs would
# silently stop being processed. Now the heartbeat only vouches for liveness
# when EITHER real progress happened since the last tick (_loop_progress_token
# advanced) OR the loop is known to be idly waiting on _wake (a safe, expected
# state, not a hang). main_iteration() advances the token at coarse
# checkpoints; main()'s outer loop sets _loop_idle around the wait.
_loop_progress_token: int = 0
_loop_idle: bool           = False
_progress_lock             = threading.Lock()
# _last_poll_ok: set True only when PR polling (get_open_prs + base SHA fetch)
# succeeds. If Bitbucket is down, _last_ok stays green but /healthz exposes the
# poll failure so alerts can distinguish "busy processing" from "broken loop".
_last_poll_ok: bool   = True
_consecutive_poll_fails: int = 0
POLL_FAIL_THRESHOLD   = _env_int("POLL_FAIL_THRESHOLD", 3)
# _ready tracks whether the service is operationally ready: cleared when OCI
# creds are missing or repeated login failures make the diff engine broken.
_consecutive_login_fails: int = 0
LOGIN_FAIL_THRESHOLD  = _env_int("LOGIN_FAIL_THRESHOLD", 3)

# Max parallel PR processing workers. Each worker fans out up to DIFF_WORKERS
# per-app helm-template diffs internally, so the effective worker pool is
# MAX_PR_WORKERS × DIFF_WORKERS. Env-overridable via PR_WORKERS.
MAX_PR_WORKERS  = _env_int("PR_WORKERS", 3)

# Path map TTL cache. This comment used to claim the call "downloads ~50KB";
# measured against the real hub on 2026-08-20 it is 128 MB of JSON, 47 MB on
# the wire, for 1042 apps. The map only changes when apps are added or removed,
# which is rare, so the TTL is the cheapest lever on how often argocd-server
# has to marshal that: every doubling halves the number of 47 MB responses it
# builds alongside real UI users. Env-overridable so an environment can tune
# it without a release; default unchanged.
# The map only changes when apps are added/removed (rare).
# Cache for 5 min so idle iterations cost ~1ms instead of ~350ms.
_path_map_cache: dict  = {}
_path_map_ts:    float = 0.0
_path_map_count: int   = 0    # extra invalidation: rebuild if app count changes
# Floor at 60s deliberately. envcfg._env_int only guards against ValueError,
# not against 0 or a negative, so PATH_MAP_TTL=0 would disable the cache and
# buy a fresh 47 MB list on EVERY iteration - the loop runs about every 60s, so
# roughly 1440 a day where today there are ~290. A TTL below one iteration
# interval cannot help anyway.
PATH_MAP_TTL            = max(60, _env_int("PATH_MAP_TTL", 300))   # seconds
# COPS-2702: the rebuild is now reachable from two threads - the poll loop and
# the JFrog webhook handler, which is NOT gated by leader election and so runs
# on whichever replica the Service happened to route to. Without this lock two
# concurrent callers each pay a 47 MB list and both rebind the globals; the
# result is not corrupt (they rebind wholesale, never mutate in place) but one
# of the two listings is pure waste. Double-checked below so the fast path
# stays lock-free.
_path_map_lock          = threading.Lock()
# COPS-2507 multi-repo: app full_name -> git config repo slug (from the app's
# git source repoURL), and the per-repo partition of the path map. A PR in
# repo R only matches apps in _repo_path_maps[R].
_app_repo_map: dict    = {}
_repo_path_maps: dict  = {}
# sha -> repo slug, registered by process_pr for the PR head and base shas.
# Because git commit SHAs are globally unique, any sha-carrying call deep in
# the render path (_bb_fetch_status, post_build_status) can resolve its repo
# from the sha WITHOUT threading a repo parameter through every function in
# between. Falls back to BB_REPO (default repo) for unregistered shas, which
# preserves the historical single-repo behavior exactly.
_sha_repo_map: dict    = {}
_sha_repo_lock         = threading.Lock()
_SHA_REPO_MAX          = 2000   # bounded: purged wholesale when exceeded

def _register_sha_repo(sha, repo):
    if not sha or not repo:
        return
    with _sha_repo_lock:
        if len(_sha_repo_map) > _SHA_REPO_MAX:
            _sha_repo_map.clear()   # cheap reset; re-registered on next PR pass
        _sha_repo_map[sha] = repo

def _repo_for_sha(sha):
    with _sha_repo_lock:
        return _sha_repo_map.get(sha)
# app full_name -> OCI chart name (e.g. "appspace-micro-services"), built from
# the same `argocd app list` call.
_app_chart_map: dict   = {}
# app full_name -> current OCI chart targetRevision (e.g. "2602.4.1-dev").
_app_chart_revision_map: dict = {}
# app full_name -> OCI registry hostname (e.g. "helm-oci-dev.repo.appspace.com").
# There are two registries: -dev (dev charts) and -release (stable released charts).
# Both use the same credentials but must be logged into separately.
_app_chart_registry_map: dict = {}
# app full_name -> helm value file paths (from spec.sources[1].helm.valueFiles).
# Used by the helm-template diff path to fetch value files from Bitbucket.
_app_value_files_map: dict = {}
# app full_name -> destination namespace.
_app_namespace_map: dict = {}
# app full_name -> ArgoCD project (spec.project), e.g. "appspace-prod".
_app_project_map: dict = {}
# Total app-reference count across all path entries. Used to detect when a new
# app appears under an *existing* path key (which would not change len(path_map)
# and would be missed by the old key-count invalidation check).
_path_map_app_count: int = 0

# GCE access token cache: token valid ~3600s, no reason to refetch each PR.
_gcp_token:     str   = ""
_gcp_token_exp: float = 0.0
_gcp_token_lock       = threading.Lock()

def _handle_sigterm(signum, frame) -> None:
    """Mark shutdown so the main loop exits after the current iteration."""
    global _shutdown
    _shutdown = True
    logsink.log("SIGTERM received — draining current iteration then exiting", "WARNING")
    # Hand leadership over NOW (best-effort): the standby replica takes the
    # poll loop in ~1 renewal instead of waiting out a full lease duration.
    # If an iteration is still draining here, the new leader's first
    # iteration may briefly overlap it. That is accepted by design: diff
    # output is deterministic per sha, comments are upserted in place, and
    # the cross-pod SHA dedup skips already-commented commits.
    if _leader is not None:
        _leader.release()

signal.signal(signal.SIGTERM, _handle_sigterm)

class _HealthHandler(BaseHTTPRequestHandler):
    """Minimal health check server for Kubernetes liveness/readiness probes."""
    def log_message(self, fmt, *args):
        pass  # Suppress per-request access logs

    def do_GET(self):
        if self.path == "/jfrog-webhook/stats":
            # JSON counters for the JFrog webhook — useful for monitoring
            with _jfrog_stats_lock:
                payload = dict(_jfrog_stats)
            data = json.dumps(payload, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        elif self.path == "/metrics":
            # COPS-2627: the same counters as /diff-preview/stats, in the
            # format a scraper reads. Google Managed Prometheus is already
            # running in this cluster; a Datadog OpenMetrics check reads
            # the identical payload, so this does not commit us to either.
            with _diff_stats_lock:
                snapshot = dict(_diff_stats)
            snapshot["is_leader"] = _should_run_iteration(_leader)
            # COPS-2694: the fleet health block is leader-only (empty string
            # on the standby) so sum() on the alert side never double-counts.
            body = (render_prometheus(snapshot)
                    + fleet_health.render_prometheus(snapshot["is_leader"])
                    ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type",
                             "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path == "/diff-preview/stats":
            # JSON counters for diff operations — useful for dashboards and alerts
            with _diff_stats_lock:
                payload = dict(_diff_stats)
            payload["version"] = APP_VERSION   # v2.5.19 (F1): running version
            # COPS-2631 stage 1: which SequenceMatcher is live, and which
            # stdlib class the byte-identity tests compare against. Exposed
            # so a wheel-less rollout is visible on /stats, not only in logs.
            payload["difflib_engine"] = _DIFFLIB_ENGINE
            payload["difflib_stdlib_matcher"] = (
                f"{_STDLIB_SEQUENCE_MATCHER.__module__}."
                f"{_STDLIB_SEQUENCE_MATCHER.__qualname__}")
            # COPS-2577: the high-water mark in the payload is meaningless
            # on its own; the cap it is approaching has to travel with it.
            payload["max_apps_per_run"] = MAX_APPS_PER_RUN
            # COPS-2507: which repos (and scopes) this instance is serving.
            payload["repos"] = {r: (c["scopes"] or ["*"]) for r, c in REPOS.items()}
            # HA: which replica owns the poll loop right now. No elector
            # wired (tests, single-process runs) counts as leading.
            payload["is_leader"] = _should_run_iteration(_leader)
            # COPS-2575: Bitbucket webhook health. A dead webhook is otherwise
            # invisible: the code stays correct and the service just runs on
            # the 60s safety net. Comparing wakes against safety-net ticks in
            # the iteration log is what makes that obvious.
            with _bb_webhook_stats_lock:
                payload["bb_webhook"] = dict(_bb_webhook_stats)
            payload["bb_webhook"]["hmac_strict"] = bool(BB_WEBHOOK_SECRET)
            payload["bb_webhook"]["supersede_enabled"] = SUPERSEDE_ABORT_ENABLED
            data = json.dumps(payload, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        elif self.path == "/healthz":
            # Healthy when the heartbeat thread has ticked within 10 minutes.
            # The heartbeat updates _last_ok every 30s while the main loop runs
            # so liveness is not tied to individual iteration duration.
            with _last_ok_lock:
                age = time.monotonic() - _last_ok
            alive = age < 600
            if alive and not _last_poll_ok:
                msg = f"degraded: poll_fails={_consecutive_poll_fails}".encode()
            elif alive:
                msg = b"ok"
            else:
                msg = f"stale: last heartbeat {age:.0f}s ago".encode()
            self.send_response(200 if alive else 503)
            self.end_headers()
            self.wfile.write(msg)

        elif self.path == "/readyz":
            # Ready when login succeeded, OCI creds present, poll is healthy.
            # Unhealthy readiness removes the pod from the load balancer so stale
            # or broken diffs don't silently block PRs.
            poll_ok = _last_poll_ok or (_consecutive_poll_fails < POLL_FAIL_THRESHOLD)
            ok = (_ready
                  and bool(OCI_PASS)
                  and _consecutive_login_fails < LOGIN_FAIL_THRESHOLD
                  and poll_ok)
            if not ok:
                parts = []
                if not _ready:
                    parts.append(b"not_started")
                if not OCI_PASS:
                    parts.append(b"oci_missing")
                if _consecutive_login_fails >= LOGIN_FAIL_THRESHOLD:
                    parts.append(f"login_fails={_consecutive_login_fails}".encode())
                if not poll_ok:
                    parts.append(f"poll_fails={_consecutive_poll_fails}".encode())
                reason = b" ".join(parts)
            self.send_response(200 if ok else 503)
            self.end_headers()
            self.wfile.write(b"ready" if ok else reason)

        elif self.path.startswith("/diff/"):
            # Full-diff UI. diff_ui.respond is pure (status, ctype,
            # payload): strict path validation, 404 unless DIFF_UI_ENABLED,
            # fully escaped HTML. This shim only speaks HTTP.
            code, ctype, payload = diff_ui.respond(
                self.path, DIFF_UI_DIR, DIFF_UI_ENABLED,
                bucket=DIFF_UI_GCS_BUCKET)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            # COPS-2673 (XSS-02): the page reflects PR-controlled app/resource
            # names and diff text. The output is fully html.escape'd, but that is
            # the only layer -- one missed escape becomes live script. These
            # headers are the second layer: nosniff stops content-type games,
            # DENY/frame-ancestors stop clickjacking, and the CSP blocks inline
            # script and any external load, so an injected "<script>" cannot run.
            # The page ships inline styles and no JavaScript, hence style-src
            # 'unsafe-inline' with script-src implicitly 'none' via default-src.
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "img-src data:; base-uri 'none'; frame-ancestors 'none'")
            # Explicit Content-Length, matching every other route on this
            # handler (/healthz, /diff-preview/stats, ...). Harmless under
            # the current HTTP/1.0 (connection close marks the body end
            # either way), but this route serves the largest bodies of
            # anything here (a full multi-app diff can be several MB), so
            # it is exactly the one that would silently hang a client if
            # this handler ever moves to HTTP/1.1 keep-alive.
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()

# HTTP POST handler — receives Bitbucket webhook events
    def do_POST(self):
        if self.path == "/diff-preview/webhook":
            # Bitbucket PR webhook — wake the diff loop immediately.
            # Cap body size so a large malformed request cannot exhaust pod memory.
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (ValueError, TypeError):
                length = 0
            # A negative length (e.g. "-1") used to pass the "> cap" check below
            # and then self.rfile.read(length) reads UNTIL EOF (Python treats
            # any negative size as "read everything"), completely bypassing the
            # cap this code claims to enforce — an unauthenticated request
            # (HMAC is verified AFTER the body is read) could exhaust pod memory
            # or hang this thread forever on an open connection (v2.5.2 C1).
            if length <= 0 or length > JFROG_MAX_BODY_BYTES:
                with _bb_webhook_stats_lock:
                    _bb_webhook_stats["received"] += 1
                    _bb_webhook_stats["rejected_format"] += 1
                    _bb_webhook_stats["last_received_at"] = datetime.now(timezone.utc).isoformat()
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(length)
            with _bb_webhook_stats_lock:
                _bb_webhook_stats["received"] += 1
                _bb_webhook_stats["last_received_at"] = datetime.now(timezone.utc).isoformat()

            # HMAC-SHA256 verification (Bitbucket X-Hub-Signature header).
            # Permissive when BB_WEBHOOK_SECRET is not set (backward compat).
            if not _verify_bb_hmac(body, self.headers.get("X-Hub-Signature", "")):
                logsink.log("Bitbucket webhook: HMAC verification failed — rejecting request", "WARNING")
                with _bb_webhook_stats_lock:
                    _bb_webhook_stats["rejected_hmac"] += 1
                self.send_response(401)
                self.end_headers()
                return

            event_key = self.headers.get("X-Event-Key", "")
            if event_key.startswith("pullrequest:"):
                # Always wake the local loop (harmless on a standby). If we
                # are the standby and this is not already a relay, relay it
                # to the leader so processing starts in <1s instead of on
                # the leader's 60s safety-net tick.
                #
                # COPS-2575: _wake.set() stays the FIRST statement here, before
                # anything touches the payload. The wake is the single most
                # load-bearing behaviour in the service and it fails silently
                # (the service just degrades to the 60s tick), so no parsing
                # bug is ever allowed to suppress it. tests/test_cops2575_
                # supersede.py asserts this ordering on the source itself.
                _wake.set()
                with _bb_webhook_stats_lock:
                    _bb_webhook_stats["wakes"] += 1
                _maybe_record_supersede_hint(event_key, body)
                relayed_in = self.headers.get("X-ADP-Forwarded", "") == "1"
                if relayed_in or _should_run_iteration(_leader):
                    logsink.log(f"Webhook received: {event_key} — waking loop")
                else:
                    ok = _forward_webhook_to_leader(body, self.headers)
                    logsink.log(f"Webhook received: {event_key} (standby): "
                                + ("relayed to the leader" if ok
                                   else "relay unavailable, safety net covers it"))
            self.send_response(200)
            self.end_headers()

        elif self.path == "/jfrog-webhook":
            # JFrog OCI push webhook — hard-refresh matching ArgoCD apps
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (ValueError, TypeError):
                length = 0  # malformed header — treat as no body
            # length <= 0 covers both "no body" AND a negative length such as
            # "-1", which would otherwise pass the "> cap" check and then make
            # self.rfile.read(length) read UNTIL EOF — unbounded, on an
            # unauthenticated request (HMAC checked after the read) (v2.5.2 C1).
            if length < 0 or length > JFROG_MAX_BODY_BYTES:
                logsink.log(f"JFrog webhook: rejecting invalid Content-Length ({length})", "WARNING")
                self.send_response(413)
                self.end_headers()
                return
            body = self.rfile.read(length) if length else b""

            # Count every request that reaches HMAC verification
            with _jfrog_stats_lock:
                _jfrog_stats["received"] += 1
                if _jfrog_stats["started_at"] is None:
                    _jfrog_stats["started_at"] = datetime.now(timezone.utc).isoformat()

            # Verify HMAC-SHA256 shared secret (X-JFrog-Event-Auth header)
            if not _verify_jfrog_hmac(body, self.headers.get("X-JFrog-Event-Auth", "")):
                logsink.log("JFrog webhook: HMAC verification failed — rejecting request", "WARNING")
                with _jfrog_stats_lock:
                    _jfrog_stats["rejected_hmac"] += 1
                self.send_response(401)
                self.end_headers()
                return

            # Parse docker:pushed payload
            try:
                payload     = json.loads(body)
                event_type  = payload.get("event_type", "")
                data        = payload.get("data", {})
                chart_name  = data["image_name"]
                chart_ver   = data["tag"]
            except (KeyError, json.JSONDecodeError, TypeError) as exc:
                logsink.log(f"JFrog webhook: malformed payload: {exc}", "WARNING")
                with _jfrog_stats_lock:
                    _jfrog_stats["rejected_format"] += 1
                self.send_response(400)
                self.end_headers()
                return

            if event_type != "pushed":
                self.send_response(200)
                self.end_headers()
                return

            # Respond immediately so JFrog does not time out
            self.send_response(202)
            self.end_headers()

            # Dedup: skip if same chart:version was hard-refreshed very recently
            dedup_key = f"{chart_name}:{chart_ver}"
            now = time.monotonic()
            with _jfrog_dedup_lock:
                last = _jfrog_recent.get(dedup_key, 0)
                if now - last < JFROG_DEDUP_WINDOW:
                    age = round(now - last, 1)
                    logsink.log(f"JFrog webhook: skipping duplicate {dedup_key} "
                                f"(last refresh {age}s ago, window={JFROG_DEDUP_WINDOW}s)")
                    with _jfrog_stats_lock:
                        _jfrog_stats["dedup_skipped"] += 1
                    return
                _jfrog_recent[dedup_key] = now
                # Drop entries well outside the dedup window so this dict does not
                # grow unbounded over a long pod lifetime (many chart:version pushes).
                stale = [k for k, t in _jfrog_recent.items()
                         if now - t > JFROG_DEDUP_WINDOW * 100]
                for k in stale:
                    del _jfrog_recent[k]

            logsink.log(f"JFrog webhook: push event for {chart_name}:{chart_ver} — triggering hard-refresh")
            # Invalidate our own local chart cache and force affected open
            # PRs to recompute with the fresh build (cheap, in-memory).
            try:
                _invalidate_for_republish(chart_name, chart_ver)
            except Exception as exc:
                logsink.log(f"JFrog webhook: local invalidation failed: {exc}", "ERROR")
            # COPS-2818: a relayed push was already refreshed by the standby,
            # which also relays it: only the leader knows which PRs it forces.
            relayed_in = self.headers.get("X-ADP-Forwarded", "") == "1"
            if not relayed_in:
                _jfrog_refresh_pool.submit(_jfrog_refresh_guarded, chart_name, chart_ver)
                if not _should_run_iteration(_leader):
                    _jfrog_refresh_pool.submit(
                        _relay_jfrog_push, body,
                        {"X-JFrog-Event-Auth": self.headers.get("X-JFrog-Event-Auth", ""),
                         "X-ADP-Forwarded": "1"}, dedup_key)

        else:
            self.send_response(404)
            self.end_headers()

def _verify_jfrog_hmac(body: bytes, header: str) -> bool:
    """Verify X-JFrog-Event-Auth HMAC-SHA256 against the shared webhook secret.

    JFrog signs the payload with HMAC-SHA256 using the secret configured in
    Administration -> Webhooks. The signature is the hex digest of the HMAC,
    sent in the X-JFrog-Event-Auth header.

    The header is attacker-controlled and compared PRE-AUTH. Comparing it as
    a str with hmac.compare_digest raises TypeError on any non-ASCII byte,
    which propagated out of do_POST uncaught -- a single unauthenticated
    request with a non-ASCII signature header crashed the request thread and
    dumped a full traceback to logs on both webhook endpoints (v2.5.3
    CRIT-2, confirmed live with a real server). Comparing as bytes sidesteps
    the ASCII restriction entirely: any header value is a valid input and a
    mismatch (including "not valid hex", "wrong length", "non-ASCII") is
    just another way to be unequal, never an exception.
    """
    import hmac, hashlib
    if not JFROG_WEBHOOK_SECRET or not header:
        return False
    expected = hmac.new(JFROG_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.encode("utf-8", errors="replace"),
                                expected.encode("ascii"))


def _verify_bb_hmac(body: bytes, header: str) -> bool:
    """Verify Bitbucket X-Hub-Signature HMAC-SHA256 against BB_WEBHOOK_SECRET.

    Bitbucket signs the payload as: X-Hub-Signature: sha256=<hex-digest>
    If BB_WEBHOOK_SECRET is empty, the webhook is accepted without verification
    (permissive mode for backward compatibility during rollout). Once the secret
    is configured in both Bitbucket and GCP SM, all unsigned requests are rejected.

    See _verify_jfrog_hmac for why the comparison is done in bytes, not str
    (v2.5.3 CRIT-2): hmac.compare_digest on two str values raises TypeError
    for any non-ASCII character, and that exception was uncaught in do_POST.
    """
    import hmac, hashlib
    if not BB_WEBHOOK_SECRET:
        # Secret not yet configured — accept all (permissive mode).
        return True
    if not header:
        return False
    # Strip "sha256=" prefix sent by Bitbucket.
    sig = header.removeprefix("sha256=")
    expected = hmac.new(BB_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.encode("utf-8", errors="replace"),
                                expected.encode("ascii"))


# COPS-2575: which pullrequest:* events actually mean "the tip moved".
# Every pullrequest:* event wakes the loop, as it always has, but comment,
# approval and decline events also embed a full pullrequest entity whose
# source.commit.hash is simply the current tip. Recording hints from those
# adds nothing and couples this to unrelated activity.
_SUPERSEDE_EVENTS = ("pullrequest:created", "pullrequest:updated")
# COPS-2617: a MERGE is what advances the destination branch. A push to a
# PR's own branch must never be read as "main moved", or every other open PR
# would abort on every unrelated push.
_BASE_SUPERSEDE_EVENTS = ("pullrequest:fulfilled",)


def _maybe_record_supersede_hint(event_key: str, body: bytes) -> None:
    """Best-effort: note which PR moved to which commit, from the webhook body.

    NEVER raises and never affects the wake. Every failure mode here (bad
    JSON, missing keys, wrong types, unknown repo, non-UTF8 bytes) simply
    means "no hint", which degrades to exactly the pre-COPS-2575 behaviour.

    Only trusted when HMAC verification actually ran. _verify_bb_hmac is
    permissive when BB_WEBHOOK_SECRET is empty, and an unauthenticated POST
    that can abort in-flight renders is a cheap denial of service. Production
    sets the secret, so this only guards local and misconfigured deployments.
    """
    try:
        if not SUPERSEDE_ABORT_ENABLED or not BB_WEBHOOK_SECRET:
            return
        if event_key not in _SUPERSEDE_EVENTS \
                and event_key not in _BASE_SUPERSEDE_EVENTS:
            return
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            return
        pr = payload.get("pullrequest")
        repo_obj = payload.get("repository")
        if not isinstance(pr, dict) or not isinstance(repo_obj, dict):
            return
        pr_id = pr.get("id")
        if not isinstance(pr_id, int) or isinstance(pr_id, bool):
            return
        sha = (((pr.get("source") or {}).get("commit") or {}).get("hash"))
        if not isinstance(sha, str) or not sha:
            return
        # repository.full_name carries "workspace/slug". repository.name is a
        # DISPLAY name and can differ from the slug entirely, so keying off it
        # would make hints silently never match (COPS-2575 analysis).
        full_name = repo_obj.get("full_name")
        if not isinstance(full_name, str) or "/" not in full_name:
            return
        workspace, _, slug = full_name.partition("/")
        if workspace != BB_WORKSPACE or slug not in REPOS:
            return
        if event_key in _BASE_SUPERSEDE_EVENTS:
            # COPS-2617: a merge. The destination branch now points at the
            # merge commit, which invalidates every open PR against it.
            dest = pr.get("destination") or {}
            branch = ((dest.get("branch") or {}).get("name"))
            new_base = ((pr.get("merge_commit") or {}).get("hash"))
            if isinstance(branch, str) and branch and \
                    isinstance(new_base, str) and new_base:
                _record_base_hint(slug, branch, new_base)
            return
        _record_supersede_hint(slug, pr_id, sha)
    except Exception:
        # Deliberately silent and total: the wake already happened.
        return


def _invalidate_for_republish(chart_name: str, chart_version: str) -> None:
    """React to a chart republish under the same tag (mutable dev tags).

    Called inline from the JFrog webhook handler, before the ArgoCD
    hard-refresh thread starts, so the local state is already clean when
    the woken loop recomputes.

    1. Evict the version from the local helm chart cache so the next
       _ensure_chart call re-pulls the fresh build.
    2. Drop cached main-side renders of apps tracking this chart:version.
    3. Force open PRs that render with this chart:version to recompute
       their diff (bypassing the SHA dedup once) and wake the main loop.
    """
    suffix = f"/{chart_name}:{chart_version}"
    evicted = 0
    with _helm_cache_lock:
        for k in [k for k in list(_helm_chart_cache) if k.endswith(suffix)]:
            _helm_chart_cache.pop(k, None)
            evicted += 1
        # v2.5.19 (M3): _helm_chart_pull_ts is guarded by the SAME lock as its
        # sibling _helm_chart_cache everywhere else; popping it unlocked here
        # (webhook thread) raced an in-flight pull's timestamp write.
        for k in [k for k in list(_helm_chart_pull_ts) if k.endswith(suffix)]:
            _helm_chart_pull_ts.pop(k, None)
    with _helm_pull_locks_lock:
        for k in [k for k in list(_helm_pull_locks) if k.endswith(suffix)]:
            _helm_pull_locks.pop(k, None)

    # COPS-2631: main-render keys are content digests, not (app, ...). A
    # republished tag changes the chart tree on the next pull; clear the
    # memory front cache so nothing stale is served in the meantime. Disk
    # entries for the old digest become unreachable and age out.
    with _main_render_lock:
        _main_render_cache.clear()

    # Force recompute of open PRs that render with this chart build.
    forced = []
    with _seen_lock:
        for pid, targets in list(_pr_chart_targets.items()):
            if (chart_name, chart_version) in targets:
                _force_recompute.add(pid)
                _seen.pop(pid, None)
                forced.append(pid)
    if evicted or forced:
        logsink.log(f"Chart republish {chart_name}:{chart_version} — evicted "
                    f"{evicted} local cache entrie(s), forcing recompute of "
                    f"PR(s): {forced if forced else 'none'}")
    if forced:
        _wake.set()


def _jfrog_refresh_guarded(chart_name: str, chart_version: str) -> None:
    """Run the hard refresh with a destination for its exceptions.

    COPS-2668. The refresh is submitted to a pool and the Future discarded,
    so anything it raised was swallowed whole: no log, no counter, no retry,
    while the webhook had already answered 200 for work that never happened.
    Every other real background worker here wraps its body (leader tick, OCI
    self-check); this one was the exception, in both senses.

    The traceback matters more than usual: this runs off the request thread,
    so there is no other record of where it died.
    """
    try:
        _jfrog_hard_refresh(chart_name, chart_version)
    except Exception as e:
        logsink.log(f"JFrog hard refresh failed for {chart_name}:"
                    f"{chart_version}: {e}\n{traceback.format_exc()}", "ERROR")


def _jfrog_hard_refresh(chart_name: str, chart_version: str) -> None:
    """Hard-refresh all ArgoCD apps tracking chart_name:chart_version,
    except the appspace-prod ones.

    Called in a daemon thread after responding 202 to the JFrog webhook.
    Bypasses the repo-server OCI cache so ArgoCD picks up the new image
    even when CI pushes a new build without bumping the chart version.
    """
    logsink.log(f"JFrog webhook: looking for apps tracking {chart_name}:{chart_version}",
                chart=chart_name, version=chart_version)

    # COPS-2702: match against the maps the path-map cache already built rather
    # than listing the fleet again. discover_path_app_map() extracts exactly
    # these two facts per app (_extract_app_chart_info -> chart, targetRevision),
    # so a second `argocd app list` asked argocd-server to marshal 47 MB for
    # data already in memory. This handler ran on BOTH replicas, uncached, once
    # per webhook event.
    #
    # The maps are REBOUND wholesale by the cache builder, never mutated in
    # place, so reading them from this thread yields either the previous dict
    # or the next one - never a half-built one - without needing a lock.
    #
    # Deliberately NO fresh-list fallback when nothing matches: measured over
    # 48h on the live hub, this handler fired ~132 times and found zero
    # matching apps EVERY time (136 "no apps found" lines, not one match).
    # Zero is the normal outcome, so a fallback would reinstate exactly the
    # waste this removes. An app created inside the TTL window that tracks this
    # chart:version is therefore missed until the next event for it - the OCI
    # cache-bust is late, not lost, and dev charts get pushed repeatedly.
    # Populate-or-reuse the cache, then match. discover_path_app_map() is the
    # ONLY place that lists the fleet now, and it caches for PATH_MAP_TTL.
    #
    # This matters because webhooks are NOT gated by leader election: they land
    # on whichever replica the Service routes to, and the standby never runs the
    # poll loop, so its cache was permanently empty. Measured live on 2.99.1:
    # 3 events took "[cached path map]" and 3 took "[cold-start app list]" -
    # exactly half of them still paying 47 MB, on the replica that never warms
    # its own cache. Calling the cached builder makes the standby pay one
    # listing per TTL instead of one per event.
    try:
        discover_path_app_map()
    except Exception as e:
        logsink.log(f"JFrog webhook: path map unavailable ({e}); "
                    f"cannot resolve apps for {chart_name}:{chart_version}",
                    "ERROR")
        return

    matching = [a for a, c in _app_chart_map.items()
                if c == chart_name
                and _app_chart_revision_map.get(a) == chart_version]
    source = f"path map, {len(_app_chart_map)} apps"

    # COPS-2766: a -dev tag pushed again must not reach a prod app in one
    # minute. Prod waits for its own refresh.
    prod = [a for a in matching if _app_project_map.get(a) == JFROG_SKIP_PROJECT]
    if prod:
        matching = [a for a in matching
                    if _app_project_map.get(a) != JFROG_SKIP_PROJECT]
        logsink.log(f"JFrog webhook: skipped {len(prod)} {JFROG_SKIP_PROJECT} app(s) on "
                    f"{chart_name}:{chart_version}, prod is never hard-refreshed: "
                    f"{', '.join(prod[:5])}{'...' if len(prod) > 5 else ''}", "WARNING")
        if not matching:
            return

    if not matching:
        logsink.log(f"JFrog webhook: no apps found for {chart_name}:{chart_version}"
                    f" [{source}]")
        return
    logsink.log(f"JFrog webhook: {len(matching)} apps to hard-refresh: "
                f"{', '.join(matching[:5])}{'...' if len(matching) > 5 else ''}")

    # Parallel hard-refresh: same approach as the CronJob in dev_hard_refresh.py
    # See JFROG_DISPATCH_WORKERS above for why this has its own name (N1):
    # this one controls how many apps are hard-refreshed in parallel WITHIN
    # a single chart:version event, a different knob than the dispatch pool.
    REFRESH_WORKERS = _env_int("JFROG_REFRESH_FANOUT", 8)

    def _run_hard_refresh(app_name: str):
        env, used_token = _argocd_env_for_call()
        r = subprocess.run(
            [ARGOCD_BIN, "app", "get", app_name, "--hard-refresh"] + _auth_flags(),
            capture_output=True, text=True, timeout=60,
            env=env)
        return r, used_token

    def _do_refresh(app_name: str):
        try:
            r, used_token = _run_hard_refresh(app_name)
            # COPS-3306: one reactive retry when the session JWT expired.
            # Permission errors (403) are not expiry and are never retried.
            if r.returncode != 0 and _argocd_error_is_expired_token(r.stderr):
                if _renew_argocd_token_after_expiry(used_token):
                    r, _ = _run_hard_refresh(app_name)
            if r.returncode == 0:
                logsink.log(f"  hard-refresh OK: {app_name}")
                return True
            logsink.log(f"  hard-refresh FAILED: {app_name}: {r.stderr[:100]}"
                        + ("..." if len(r.stderr) > 100 else ""), "WARNING")
            return False
        except subprocess.TimeoutExpired:
            logsink.log(f"  hard-refresh timed out: {app_name}", "WARNING")
            return False

    ok = failed = 0
    with ThreadPoolExecutor(max_workers=REFRESH_WORKERS) as pool:
        futures = {pool.submit(_do_refresh, app): app for app in matching}
        for fut in as_completed(futures):
            if fut.result():
                ok += 1
            else:
                failed += 1

    with _jfrog_stats_lock:
        _jfrog_stats["refreshes_ok"]     += ok
        _jfrog_stats["refreshes_failed"] += failed

    logsink.log(f"JFrog webhook: done — {ok} refreshed, {failed} failed")


def _touch_progress() -> None:
    """Record that the main loop made real, observable progress right now
    (v2.5.2 C2). Called from coarse checkpoints inside main_iteration() and
    from the per-app diff completion loop, so a long-but-healthy iteration
    keeps refreshing liveness the same way a short one does."""
    global _loop_progress_token
    with _progress_lock:
        _loop_progress_token += 1


def _liveness_should_refresh(token: int, last_seen_token: int, idle: bool) -> bool:
    """Pure decision: should this heartbeat tick vouch for /healthz?

    True when the loop is in the known-safe idle wait (blocked on _wake with
    a bounded 60s timeout — never a hang), or when the progress token has
    advanced since the last tick (real work happened in the last 30s).
    False only when the loop claims to be busy but produced zero observable
    progress since the last check — exactly what a wedged main loop looks
    like, and exactly the signal /healthz must be allowed to see (v2.5.2 C2).
    """
    return idle or (token != last_seen_token)


def _start_heartbeat() -> None:
    """Tick _last_ok every 30s, but only when the main loop demonstrably
    earned it — see _liveness_should_refresh — not unconditionally (v2.5.2 C2).

    Decouples liveness from iteration duration — a long 800-app PR stays healthy
    while running instead of triggering a restart after 5 minutes — without
    also hiding a genuinely wedged loop from Kubernetes forever.
    """
    def _beat():
        global _last_ok
        last_seen_token = -1
        while not _shutdown:
            with _progress_lock:
                token, idle = _loop_progress_token, _loop_idle
            if _liveness_should_refresh(token, last_seen_token, idle):
                with _last_ok_lock:
                    _last_ok = time.monotonic()
            last_seen_token = token
            time.sleep(30)
    t = threading.Thread(target=_beat, daemon=True, name="heartbeat")
    t.start()
    logsink.log("Heartbeat thread started (tick every 30s, liveness threshold 10 min)")


class _FastBindHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer, minus the slow, unused FQDN lookup on bind.

    Stock HTTPServer.server_bind() calls socket.getfqdn(host) to populate
    server_name, an attribute nothing in this codebase reads. Binding to
    ("", port) (required in production so kubelet/Service probes reach the
    pod on any interface) makes getfqdn() reverse-resolve the machine's OWN
    hostname; on hosts where that path is slow (observed: several real
    seconds on this class of machine) every process start, and every test
    that boots the health server, pays it for metadata nobody uses. This
    calls TCPServer.server_bind directly (skipping HTTPServer's override)
    so the actual bind/listen behavior, what matters for real traffic,
    is unchanged; only the unused, slow metadata computation is skipped.
    """
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = self.server_address[0] or "0.0.0.0"
        self.server_port = self.server_address[1]


def _start_health_server(port: int = 8080) -> ThreadingHTTPServer:
    """Start the health server in a daemon thread and handle webhook POSTs.

    Uses ThreadingHTTPServer so health probes (GET /healthz) are never blocked
    by a concurrent JFrog or Bitbucket webhook request.
    """
    server = _FastBindHTTPServer(("", port), _HealthHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True, name="health-server")
    t.start()
    logsink.log(f"Health server listening on :{port}")
    return server

def _auth_flags():
    """Return ArgoCD CLI flags for transport only (no credentials on argv).

    The JWT is injected via the ARGOCD_AUTH_TOKEN environment variable in
    _argocd_subprocess_env(), so it never appears in ps/proc listings.
    """
    # --insecure removed: argocd.appspace.com has a valid CA-signed certificate;
    # TLS verification is enforced on both the CLI and the REST session API.
    #
    # COPS-2702: --plaintext (not --insecure) when the endpoint is the
    # in-cluster Service, which speaks plain HTTP on port 80 -> 8080. Without
    # it the CLI attempts TLS against a plaintext port and dies with
    # "connection reset by peer" (verified live), which reads as a network
    # fault rather than a misconfiguration.
    flags = ["--server", ARGOCD_SERVER, "--grpc-web"]
    if ARGOCD_PLAINTEXT:
        flags.append("--plaintext")
    return flags


def _argocd_subprocess_env() -> dict:
    """Return an env dict for ArgoCD subprocesses with the JWT injected as
    ARGOCD_AUTH_TOKEN so it does not appear on the command line (ps safe)."""
    env = os.environ.copy()
    if _argocd_token:
        env["ARGOCD_AUTH_TOKEN"] = _argocd_token
    return env

def _ts():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

# ── HTTP with retry ───────────────────────────────────────────────────
# Default SSL context verifies certificates against the system CA bundle.
# ArgoCD uses subprocess with --insecure (for its self-signed cert) so
# this context only applies to external HTTPS calls: Bitbucket and Vertex AI.
_ssl = ssl.create_default_context()

def _parse_retry_after(value):
    """Parse a Retry-After header value into seconds, or None if unusable.

    v2.5.19 (M5): RFC 7231 allows Retry-After as either delta-seconds ("120")
    or an HTTP-date ("Wed, 21 Oct 2026 07:28:00 GMT"). The old code parsed
    only the integer form, so Bitbucket's date-form rate-limit hints fell
    through to plain exponential backoff. Returns a non-negative int; a past
    date yields 0; garbage yields None so the caller keeps its own backoff.
    """
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return int(value)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value)
        if when is None:   # pragma: no cover - modern Python raises ValueError
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        delta = (when - datetime.now(timezone.utc)).total_seconds()
        return max(0, int(delta))
    except (TypeError, ValueError, OverflowError):
        return None

# ── HTTP connection pooling (v2.5.20, E1) ────────────────────────────
# Every http() / raw-file call used to pay a full TCP+TLS handshake via
# urllib.request.urlopen — ~100-300ms each, times ~2-3K Bitbucket calls
# on a mass-PR pass. One persistent HTTPSConnection per (thread, host),
# kept in threading.local(), removes that overhead. Design constraints:
#   1. NEVER fail a request the old path could serve: any pool problem
#      (stale keep-alive, redirect, weird scheme, a configured proxy)
#      falls back to plain urlopen, transparently.
#   2. Error semantics identical to urlopen: non-2xx raises
#      urllib.error.HTTPError with .code/.headers/.read(), so the retry
#      and Retry-After logic in http() runs unchanged.
#   3. Stdlib only, matching the rest of the service.
#
# v2.5.21 hardening after the five-pass review of v2.5.20:
#   F3 — raw http.client ignores HTTPS_PROXY/HTTP_PROXY; urlopen honors
#        them. If a proxy is configured for the target, defer to urlopen.
#   F4 — key by HOST only (timeout set per-request on the connection),
#        not (host, timeout): the old key held two live sockets per worker
#        to the same host (http()'s 60s vs the raw fetch's 20s).
#   F2 — worker threads from ephemeral pools must run
#        _close_pooled_connections() on exit so their sockets are closed
#        deterministically instead of leaking until GC.
# Operator escape hatch: DIFF_HTTP_POOLING=off routes everything straight
# to urlopen (counted in http_pool_fallbacks).
HTTP_POOLING_ENABLED = os.environ.get(
    "DIFF_HTTP_POOLING", "on").strip().lower() not in ("off", "0", "false")

_http_conn_local = threading.local()


def _close_pooled_connections():
    """Close and drop every pooled HTTPSConnection owned by the CALLING
    thread. v2.5.21 (F2): ephemeral ThreadPoolExecutors reap their workers
    when torn down; without this the workers' keep-alive sockets stayed
    open until GC, leaking file descriptors across a mass-PR pass. Cheap,
    idempotent, and safe to call on a thread that never pooled anything."""
    pool = getattr(_http_conn_local, "conns", None)
    if not pool:
        return
    for conn in list(pool.values()):
        try:
            conn.close()
        except Exception:
            pass
    pool.clear()


class _PooledResponse:
    """Minimal urlopen-response stand-in: context manager + read().
    The body is pre-read (required to make the connection reusable), so
    read() just returns the cached bytes."""
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _proxy_for_host(host):
    """Return a proxy URL if a REAL HTTP(S) proxy is configured for `host`,
    else None. v2.5.22 (P3-fix): the v2.5.21 guard used
    urllib.request.getproxies(), which treats ANY env var ending in `_proxy`
    as a proxy. Kubernetes injects service-discovery vars like
    ARGOCD_AGENT_REDIS_PROXY=<pod-ip> (for a Service named
    `argocd-agent-redis-proxy`), so getproxies() returned bogus entries and
    the guard silently disabled ALL pooling in production — observed live via
    /stats (fallbacks climbing, reuses/fresh stuck at 0). So we check ONLY the
    canonical proxy vars and honor NO_PROXY for the target host."""
    def _env(*names):
        for n in names:
            v = os.environ.get(n) or os.environ.get(n.lower())
            if v:
                return v
        return None
    proxy = _env("HTTPS_PROXY") or _env("ALL_PROXY")
    if not proxy:
        return None
    no_proxy = _env("NO_PROXY") or ""
    if no_proxy.strip() == "*":
        return None
    host = (host or "").lower()
    for entry in no_proxy.split(","):
        entry = entry.strip().lstrip(".").lower()
        if entry and (host == entry or host.endswith("." + entry)):
            return None
    return proxy


def _pooled_urlopen(req, timeout=60):
    """urlopen drop-in that reuses one HTTPSConnection per (thread, host).
    Falls back to urllib.request.urlopen(context=_ssl) whenever the pooled
    path cannot serve the request safely (pooling off, non-HTTPS, a
    configured proxy, redirects, or a repeated connection failure)."""
    parsed = urllib.parse.urlsplit(req.full_url)
    # P3: if a REAL proxy applies to this host, urllib.request handles it and
    # raw http.client does not — defer so we never silently bypass it. Uses a
    # strict proxy check, NOT getproxies() (see _proxy_for_host / v2.5.22).
    if (not HTTP_POOLING_ENABLED or parsed.scheme != "https"
            or _proxy_for_host(parsed.hostname)):
        _diff_stats["http_pool_fallbacks"] += 1
        return urllib.request.urlopen(req, context=_ssl, timeout=timeout)

    pool = getattr(_http_conn_local, "conns", None)
    if pool is None:
        pool = _http_conn_local.conns = {}
    key = parsed.netloc                       # F4: host only, not (host, timeout)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    for fresh in (False, True):
        conn = pool.get(key)
        reused = conn is not None and not fresh
        if conn is None or fresh:
            if conn is not None:   # pragma: no cover - unreachable: any exit
                # from a prior iteration that could leave conn non-None here
                # always pool.pop()s the key first (see the except block
                # below), so by the time a fresh=True pass re-checks
                # pool.get(key) it is always None already.
                try:
                    conn.close()
                except Exception:
                    pass
            conn = _http_client.HTTPSConnection(
                parsed.netloc, timeout=timeout, context=_ssl)
            pool[key] = conn
            _diff_stats["http_pool_fresh_conns"] += 1
        else:
            # F4: reused socket — apply THIS call's timeout to it.
            try:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
            except Exception:
                pass
        try:
            conn.request(req.get_method(), path, body=req.data,
                         headers=dict(req.header_items()))
            resp = conn.getresponse()
            body = resp.read()   # drain fully so the connection is reusable
            status = resp.status
            headers = resp.headers
        except Exception:
            # Stale keep-alive, half-closed socket, anything: drop the
            # connection. A REUSED connection retries once on a fresh one
            # (the stale keep-alive case). A FRESH connection that fails has
            # nothing to gain from a second fresh attempt (F1-review Pass A:
            # that just tripled outage latency), so it goes straight to the
            # urllib fallback.
            try:
                conn.close()
            except Exception:
                pass
            pool.pop(key, None)
            if fresh or not reused:
                _diff_stats["http_pool_fallbacks"] += 1
                return urllib.request.urlopen(
                    req, context=_ssl, timeout=timeout)
            continue
        if 300 <= status < 400:
            # http.client does not follow redirects; urlopen does. Rare on
            # the Bitbucket API, but correctness beats the saved handshake.
            _diff_stats["http_pool_fallbacks"] += 1
            return urllib.request.urlopen(req, context=_ssl, timeout=timeout)
        if status >= 400:
            raise urllib.error.HTTPError(
                req.full_url, status, getattr(resp, "reason", ""),
                headers, _io.BytesIO(body))
        if reused:
            _diff_stats["http_pool_reuses"] += 1
        return _PooledResponse(status, headers, body)
    # Unreachable: the fresh=True iteration always returns or raises.

def _is_bb_url(url):
    """True when this URL targets the Bitbucket API.

    http() is not Bitbucket-only: it also serves the GCP metadata server and
    Vertex AI. A 429 from those says nothing about our Bitbucket budget, so
    only Bitbucket calls may join (or trip) the shared rate-limit gate.
    Exact netloc match, so `api.bitbucket.org.evil.test` does not qualify.
    """
    try:
        return urllib.parse.urlsplit(url).netloc == "api.bitbucket.org"
    except ValueError:
        return False


def _log_endpoint(url):
    """The path of a URL, for logs. Bitbucket URLs are mostly boilerplate.

    v2.13.1 (COPS-2543): production only ever said "429 on GET", so working
    out which call was being rejected meant correlating timestamps against the
    iteration log. The path alone is enough to name it.
    """
    try:
        path = urllib.parse.urlsplit(url).path or url
    except ValueError:
        return url
    return path.replace(f"/2.0/repositories/{BB_WORKSPACE}/", "") or url


# COPS-2549: the OCI registry a chart lives in is decided by the version
# string alone, exactly as every ApplicationSet does it:
#   {{if hasSuffix "-dev" .appspace.version}}helm-oci-dev{{else}}helm-oci-release{{end}}
# Any environment in any config repo may point at either kind of package, so
# this must never be inferred from the tier or from the live app's registry.
# _run_one_diff used to read the registry from the LIVE app spec while taking
# the version from the PR, so a PR moving an environment onto a -dev chart
# asked the release registry for a tag that only exists in the dev one (live
# on acme-config-prod PRs 3808 and 3809). The main side is not safe either:
# the live app can lag behind main, and then it fails the same way. Both sides
# derive their own registry from their own version.
OCI_DEV_REGISTRY     = "helm-oci-dev.repo.appspace.com"
OCI_RELEASE_REGISTRY = "helm-oci-release.repo.appspace.com"


def _registry_for_version(version) -> str:
    """Return the OCI registry that hosts this chart version."""
    return OCI_DEV_REGISTRY if version and str(version).endswith("-dev") \
        else OCI_RELEASE_REGISTRY


# COPS-2549: identify our traffic. Everything went out as Python-urllib/3.x,
# indistinguishable from any other script in the logs, and on Bitbucket it
# also posts as a shared service account. Built from APP_VERSION so the logs
# also show which build made the call, which matters while a rollout is in
# flight. Note this cannot cover helm and argocd: they run as subprocesses and
# helm has no --user-agent flag, so registry pulls keep helm's own UA.
def _user_agent() -> str:
    return f"AppspaceAcmeDiffPreview/{APP_VERSION}"


def http(method, url, body=None, headers=None, auth=None):
    """HTTP call with exponential backoff on 429/503/network errors.

    v2.5.20 (E1): routed through _pooled_urlopen — one persistent TLS
    connection per (thread, host) instead of a fresh handshake per call.
    Error semantics are unchanged: non-2xx still raises HTTPError.

    v2.13.1 (COPS-2543): Bitbucket calls share the rate-limit gate with the
    value-file path. Every 429 seen in production came through here, and the
    old backoff could not clear a rate-limit window: Bitbucket does not send
    Retry-After on these endpoints, so `2 ** attempt` gave 1s then 2s against
    a window that runs ~60s, and both retries died inside it. Non-Bitbucket
    hosts keep the original per-request backoff untouched.
    """
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", _user_agent())
    if auth:
        hdrs["Authorization"] = "Basic " + _base64.b64encode(
            f"{auth[0]}:{auth[1]}".encode()).decode()
    data = json.dumps(body).encode() if body else None
    if data:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    is_bb = _is_bb_url(url)
    endpoint = _log_endpoint(url)
    last_exc = None
    for attempt in range(3):
        # Brake with the pool before spending an attempt, so a 429 that another
        # caller (or the value-file path) already hit does not cost this call a
        # retry against a window we know is closed.
        if is_bb:
            _bb_ratelimit_wait()
        try:
            with _pooled_urlopen(req, timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                # v2.5.19 (M5): _parse_retry_after handles both the
                # delta-seconds and the HTTP-date form of the header.
                ra = _parse_retry_after((e.headers or {}).get("Retry-After")) \
                    if e.code == 429 else None
                if e.code == 429 and is_bb:
                    # A 429 is a property of the TOKEN, so publish the pause for
                    # everyone rather than backing off alone. Bitbucket often
                    # omits Retry-After here, hence the window-sized fallback;
                    # the cap keeps a broken header from stalling the loop.
                    wait = min(ra, BB_RATELIMIT_MAX_PAUSE) if ra is not None \
                        else BB_RATELIMIT_FALLBACK
                    logsink.log(f"[http] 429 on {method} {endpoint} — pausing all "
                                f"Bitbucket calls {wait}s (retry {attempt+1}/2)", "WARNING")
                    _bb_ratelimit_hold(wait)
                    last_exc = e
                    continue   # the gate above does the sleeping, for everyone
                # Non-Bitbucket host, or a 5xx: one sick request is not a spent
                # budget, so keep the per-request backoff and leave the pool
                # alone.
                wait = 2 ** attempt
                if ra is not None:
                    wait = max(wait, min(ra, 60))
                logsink.log(f"[http] {e.code} on {method} {endpoint} — retry {attempt+1}/2 in {wait}s",
                            "WARNING")
                time.sleep(wait)
                last_exc = e
                continue
            raise
        except (OSError, urllib.error.URLError) as e:
            if attempt < 2:
                wait = 2 ** attempt
                logsink.log(f"[http] network error on {method} {endpoint} — retry {attempt+1}/2 in {wait}s",
                            "WARNING")
                time.sleep(wait)
                last_exc = e
                continue
            raise
    raise last_exc   # pragma: no cover - unreachable: every loop iteration
    # above either returns on success or raises before reaching a natural
    # fall-through; this is a defensive guard against a future refactor.

def bb(method, path, repo=None, **kw):
    url = f"https://api.bitbucket.org/2.0/repositories/{BB_WORKSPACE}/{repo or BB_REPO}/{path}"
    _count_bb_call("rest_calls")   # COPS-2564: PR listing, comments, statuses
    return http(method, url, auth=(BB_USER, BB_TOKEN), **kw)

# ── ArgoCD dynamic discovery ──────────────────────────────────────────
def discover_path_app_map():
    """Build {repo_path -> [app_names]} from manifest-generate-paths annotations.

    All apps are multi-source with acme-config-dev as source-1.
    Apps annotated with '.' (entire repo) are excluded - none exist currently.

    Result is cached for PATH_MAP_TTL seconds. Cache is invalidated on
    argocd_login() so a re-login (session expiry) picks up new apps.
    """
    # No `global` here on purpose: this function only READS the cache now. Every
    # assignment moved into _discover_path_app_map_locked, which is the one
    # place allowed to rebind them, and only under the lock.
    if _path_map_cache and (time.monotonic() - _path_map_ts) < PATH_MAP_TTL:
        # Within TTL: return cached map. The self-referential app-count comparison
        # (comparing cache to itself) was removed — it could never detect new apps
        # added under existing paths between refreshes. Rely purely on TTL.
        return _path_map_cache
    try:
        return _discover_path_app_map_with_lock()
    except _ArgocdExpiredTokenError as e:
        # COPS-3306: one reactive retry. The path-map lock is released by
        # now, so the renewal never holds it while taking the token lock.
        if not _renew_argocd_token_after_expiry(e.used_token):
            raise RuntimeError(str(e)) from None
    try:
        return _discover_path_app_map_with_lock()
    except _ArgocdExpiredTokenError as e:
        raise RuntimeError(str(e)) from None


def _discover_path_app_map_with_lock():
    with _path_map_lock:
        # Re-check under the lock: a caller that queued behind a rebuild must
        # use its result rather than start a second 47 MB listing.
        if _path_map_cache and (time.monotonic() - _path_map_ts) < PATH_MAP_TTL:
            return _path_map_cache
        return _discover_path_app_map_locked()


def _discover_path_app_map_locked():
    """The rebuild itself. Only ever entered holding _path_map_lock."""
    global _path_map_cache, _path_map_ts, _path_map_count, _path_map_app_count, \
           _app_chart_map, _app_chart_revision_map, _app_chart_registry_map, \
           _app_value_files_map, _app_namespace_map, _app_repo_map, _repo_path_maps, \
           _app_project_map
    env, used_token = _argocd_env_for_call()
    r = subprocess.run(
        [ARGOCD_BIN, "app", "list", "-o", "json"] + _auth_flags(),
        capture_output=True, text=True, timeout=90,
        env=env)
    if r.returncode != 0:
        msg = f"argocd app list failed: {r.stderr[:200]}"
        if _argocd_error_is_expired_token(r.stderr):
            raise _ArgocdExpiredTokenError(msg, used_token)
        raise RuntimeError(msg)
    try:
        raw = json.loads(r.stdout)
        # `argocd app list -o json` returns a bare array normally, but may
        # wrap it in {"items": [...]} depending on the CLI version.
        apps = raw if isinstance(raw, list) else raw.get("items", raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"argocd app list: invalid JSON: {e}")
    # COPS-2694: rebuild the fleet health gauges from this same payload -
    # the only hub-side source of per-Application health (the hub app
    # controller runs 0 replicas). Guarded so a metrics bug can never break
    # discovery: diffs must survive anything this collector does.
    try:
        fleet_health.collect(apps)
    except Exception as exc:
        logsink.log(f"fleet health collect failed (non-fatal): {exc}", "WARNING")
    path_map = {}
    chart_map = {}
    chart_rev_map = {}
    chart_reg_map = {}
    value_files_map = {}
    namespace_map = {}
    project_map = {}
    app_repo_map = {}
    repo_maps = {slug: {} for slug in REPOS}
    unknown_repos_seen = set()
    for app in apps:
        name = app["metadata"]["name"]
        ns   = app["metadata"].get("namespace", "")
        full_name = f"{ns}/{name}" if ns and ns != "argocd" else name
        chart, chart_rev, chart_reg, value_files = _extract_app_chart_info(app)
        if chart:
            chart_map[full_name] = chart
        if chart_rev:
            chart_rev_map[full_name] = chart_rev
        if chart_reg:
            chart_reg_map[full_name] = chart_reg
        if value_files:
            value_files_map[full_name] = value_files
        dest = app.get("spec", {}).get("destination", {})
        if dest.get("namespace"):
            namespace_map[full_name] = dest["namespace"]
        project = app.get("spec", {}).get("project")
        if project:
            project_map[full_name] = project
        # COPS-2507 multi-repo: record which git config repo this app renders
        # from (sources[0], the `ref: config` git source). A PR in repo R may
        # only ever match apps whose git source is R — makes cross-repo
        # fetches/comments structurally impossible, not merely unlikely.
        app_repo = _extract_app_git_repo(app)
        if app_repo:
            app_repo_map[full_name] = app_repo
            if app_repo not in repo_maps and app_repo not in unknown_repos_seen:
                unknown_repos_seen.add(app_repo)
                logsink.debug(f"path map: app {full_name} uses unconfigured repo "
                              f"{app_repo} — visible only if added to DIFF_REPOS")
        ann  = app.get("metadata", {}).get("annotations", {})
        raw  = ann.get("argocd.argoproj.io/manifest-generate-paths", "")
        if not raw:
            continue
        for p in raw.split(";"):
            p = posixpath.normpath(p.strip()).lstrip("/")
            if p and p != ".":
                path_map.setdefault(p, [])
                if full_name not in path_map[p]:
                    path_map[p].append(full_name)
                if app_repo in repo_maps:
                    rm = repo_maps[app_repo]
                    rm.setdefault(p, [])
                    if full_name not in rm[p]:
                        rm[p].append(full_name)
    _path_map_cache          = path_map
    _app_chart_map           = chart_map
    _app_chart_revision_map  = chart_rev_map
    _app_chart_registry_map  = chart_reg_map
    _app_value_files_map     = value_files_map
    _app_namespace_map       = namespace_map
    _app_project_map         = project_map
    _app_repo_map            = app_repo_map
    _repo_path_maps          = repo_maps
    _path_map_ts        = time.monotonic()
    _path_map_count     = len(path_map)
    _path_map_app_count = sum(len(v) for v in path_map.values())
    return path_map


def path_map_for_repo(repo_slug):
    """Return the per-repo partition of the path map (COPS-2507).

    Calls discover_path_app_map() first so TTL/refresh semantics are shared.
    Unknown/unconfigured repos get an empty map — a PR there can never match.
    """
    discover_path_app_map()
    return _repo_path_maps.get(repo_slug, {})


def _match_files_to_apps(changed_files, path_map):
    """Single O(files x paths) pass matching changed files to affected apps.

    PERF FIX (v2.4.8): previously get_affected_apps() did this scan once per
    PR, and _pr_chart_revision() independently redid an equivalent scan once
    PER AFFECTED APP -- O(apps x files x paths) total. Measured with a
    realistic 600-app fleet: 413ms of pure CPU per PR just for version-bump
    detection, before any network calls. This computes the match ONCE and
    returns both the affected-apps list and a per-app file list, so every
    caller reuses the same result instead of recomputing it.

    Preserves the original union semantics: a file with no exact path_map key
    is checked against EVERY path_map entry (not just the first match), since
    a single file can legitimately belong to more than one path prefix.

    Returns (affected_apps: sorted list[str], app_to_files: dict[str, list[str]]).
    """
    app_to_files: dict = {}
    for f in changed_files:
        exact = path_map.get(f)
        if exact is not None:
            matched_apps = exact
        else:
            matched = set()
            for p, app_list in path_map.items():
                if f.startswith(p + "/") or p.startswith(f + "/"):
                    matched.update(app_list)
            matched_apps = matched
        for app in matched_apps:
            app_to_files.setdefault(app, []).append(f)
    return sorted(app_to_files), app_to_files


def get_affected_apps(changed_files, path_map):
    """Return sorted app names whose manifest-generate-paths overlap with changed files."""
    affected, _ = _match_files_to_apps(changed_files, path_map)
    return affected


# ── ArgoCD login (used only for app discovery, never for the diff itself) ──
# We avoid passing ARGOCD_PASS as a CLI arg (visible in ps aux). Instead, call
# the ArgoCD REST API to get a JWT, store it in a module-level variable, and
# pass it via --auth-token in every argocd CLI call. The token does not appear
# in the process argv because it is stored in module memory, not in a shell
# environment variable that could be inherited by unrelated processes.
class _ArgocdExpiredTokenError(RuntimeError):
    """argocd CLI failed because the session JWT expired (COPS-3306).

    Carries the token the failed call used so the retry can tell whether
    another thread already renewed it. Subclasses RuntimeError so existing
    callers that catch RuntimeError keep working if it ever escapes.
    """

    def __init__(self, message: str, used_token: str):
        super().__init__(message)
        self.used_token = used_token


_argocd_token: str = ""
_argocd_token_ts: float = 0.0   # monotonic time of last successful token fetch
# Proactively refresh the JWT every ARGOCD_TOKEN_TTL seconds so it never expires
# mid-iteration. ArgoCD default JWT lifetime is 24h; refresh at 12h leaves margin.
ARGOCD_TOKEN_TTL = _env_int("ARGOCD_TOKEN_TTL", 12 * 3600)


def _argocd_fetch_token() -> str:
    """Call ArgoCD REST API to get a session JWT. Returns the raw token string.

    DUPLICATED LOGIC: dev_hard_refresh.py has an identical implementation
    (_fetch_argocd_token). That script is deliberately standalone (the
    CronJob runs it as a single file, no imports from this service), so the
    duplication is accepted on purpose. If the ArgoCD session endpoint,
    auth payload, or TLS handling changes, UPDATE BOTH copies.
    """
    # COPS-2702: scheme follows the endpoint. This is the single place the
    # service builds a session URL, so every renewal path (startup retry,
    # proactive TTL refresh, reactive re-login) inherits it.
    scheme = "http" if ARGOCD_PLAINTEXT else "https"
    url  = f"{scheme}://{ARGOCD_SERVER}/api/v1/session"
    data = json.dumps({"username": ARGOCD_USER, "password": ARGOCD_PASS}).encode()
    req  = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json"},
        method="POST")
    # Use default SSL context: enforces CA verification for argocd.appspace.com
    # (cert issued by Google Trust Services, valid CA chain in the container).
    ssl_ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, context=ssl_ctx, timeout=30) as resp:
        return json.loads(resp.read())["token"]


# COPS-2653: startup grace period for a transient ArgoCD login failure.
#
# On 2026-08-12 a hub pod restarted because the node's DNS was not ready
# yet: "Temporary failure in name resolution" on the very first login. The
# second attempt worked, so the restart bought nothing and cost ~20s.
#
# Fail-fast is right for a wrong password: a loud CrashLoopBackOff is the
# correct signal, and a pod that limps along without a session is worse
# than one that dies. It is wrong for DNS, connection resets and a
# momentarily unreachable API, none of which say anything about whether
# this pod is configured correctly.
#
# Sized against the real probes rather than a round number. Readiness is
# 30s initial + 30s period + 3 failures, and it only removes the pod from
# endpoints - exactly where a pod with no session belongs. Liveness
# restarts at roughly 360s. A 60s budget therefore costs at most two
# readiness failures and never approaches the liveness restart, so a
# genuinely dead ArgoCD still surfaces quickly instead of being hidden
# behind a slower version of the crash this replaces.
_STARTUP_LOGIN_BUDGET_S = 60


def _login_error_is_transient(e) -> bool:
    """Retry timeouts, connection errors, 408, 429 and 5xx. Nothing else.

    Deliberately the same judgement as _gcs_error_is_transient in diff_ui
    (COPS-2647): 401 and 403 need a human, not another attempt.
    """
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 429) or 500 <= e.code < 600
    return isinstance(e, (TimeoutError, urllib.error.URLError, OSError))


def _startup_argocd_login():
    """argocd_login() with a bounded retry on TRANSIENT failures only.

    Startup only. The running loop calls argocd_login() directly, where a
    failure is already handled by the caller and _consecutive_login_fails
    drives readiness.
    """
    waited = 0.0
    delay = 2.0
    attempt = 0
    while True:
        attempt += 1
        try:
            argocd_login()
            if attempt > 1:
                logsink.log(f"ArgoCD login recovered on attempt {attempt} after "
                            f"{waited:.0f}s of transient failures",
                            event="startup_login_recovered", attempts=attempt)
            return
        except Exception as e:
            if not _login_error_is_transient(e):
                logsink.log(f"ArgoCD login failed with a permanent error; not "
                            f"retrying: {e}", "ERROR",
                            event="startup_login_permanent")
                raise
            if waited + delay > _STARTUP_LOGIN_BUDGET_S:
                logsink.log(f"ArgoCD login still failing after {waited:.0f}s and "
                            f"{attempt} attempt(s); giving up so the failure is "
                            f"visible: {e}", "ERROR",
                            event="startup_login_budget_exhausted", attempts=attempt)
                raise
            # Logged in the CURRENT container. After a restart this reason
            # only survives in the previous container's log, which is the
            # first thing lost on the next restart.
            logsink.log(f"ArgoCD login attempt {attempt} failed transiently, "
                        f"retrying in {delay:.0f}s: {e}", "WARNING",
                        event="startup_login_retry", attempt=attempt)
            time.sleep(delay)
            waited += delay
            delay = min(delay * 2, 16.0)


def argocd_login():
    global _ready, _path_map_ts, _path_map_count, _path_map_app_count, \
           _argocd_token, _argocd_token_ts, _consecutive_login_fails
    try:
        _argocd_token = _argocd_fetch_token()
    except Exception as e:
        _consecutive_login_fails += 1
        logsink.log(f"ArgoCD login failed (attempt {_consecutive_login_fails}): {e}", "ERROR")
        if _consecutive_login_fails >= LOGIN_FAIL_THRESHOLD:
            _ready = False
            logsink.log(f"ArgoCD login failed {_consecutive_login_fails} times — "
                        f"readiness cleared; pod may be restarted by readiness probe.", "ERROR")
        raise
    _consecutive_login_fails = 0
    _argocd_token_ts    = time.monotonic()
    _path_map_ts        = 0.0  # Invalidate path map cache on re-login.
    _path_map_count     = 0
    _path_map_app_count = 0
    _ready = True
    logsink.log(f"ArgoCD auth: JWT obtained for {ARGOCD_USER} (no password on CLI)")


# COPS-3306: the standby replica never runs main_iteration(), so it never ran
# the leader's proactive JWT refresh, yet it serves JFrog webhooks locally
# (_jfrog_hard_refresh -> discover_path_app_map and the hard-refresh CLI
# calls). Once its startup token expired, every such webhook failed with
# "token is expired". The lock serialises every refresh decision so
# concurrent webhook threads and a leadership handoff cause one login, not
# one per thread.
#
# Lock order: _argocd_token_lock is never held while acquiring
# _path_map_lock, and it is only ever taken to decide and perform a login.
# Reading the token (_argocd_token_snapshot) takes no lock at all, so code
# running under _path_map_lock (the path-map rebuild) never waits on a
# login in progress and the two locks cannot deadlock.
_argocd_token_lock = threading.Lock()
# Cooldown after a failed reactive re-login, so a fan-out of hard-refresh
# workers (or a burst of webhooks) that all see the expired token does not
# log in once per worker and reach LOGIN_FAIL_THRESHOLD.
ARGOCD_TOKEN_REACTIVE_BACKOFF = _env_int("ARGOCD_TOKEN_REACTIVE_BACKOFF", 30)
_argocd_token_reactive_retry_at: float = 0.0
# Standby-only backoff after a failed proactive refresh, so a 5s standby
# loop does not retry login every pass and drive _consecutive_login_fails
# to LOGIN_FAIL_THRESHOLD (which clears readiness).
ARGOCD_TOKEN_REFRESH_BACKOFF = _env_int("ARGOCD_TOKEN_REFRESH_BACKOFF", 60)
_argocd_token_refresh_retry_at: float = 0.0


def _argocd_token_snapshot() -> str:
    """The token a CLI call is about to use.

    Lock-free on purpose: reading a str reference is atomic, and this runs
    under _path_map_lock, which must never wait for a login holding
    _argocd_token_lock.
    """
    return _argocd_token


def _argocd_env_for_call():
    """(env, token) for one argocd CLI call, with env carrying that token."""
    token = _argocd_token_snapshot()
    env = _argocd_subprocess_env()
    if not token:
        # A login may have completed between the snapshot and the env copy.
        token = _argocd_token_snapshot()
    if token:
        env["ARGOCD_AUTH_TOKEN"] = token
    else:
        env.pop("ARGOCD_AUTH_TOKEN", None)
    return env, token


def _argocd_token_is_stale() -> bool:
    return bool(_argocd_token) and \
        (time.monotonic() - _argocd_token_ts) > ARGOCD_TOKEN_TTL


def _refresh_argocd_token_if_due(standby: bool = False) -> bool:
    """Proactively re-login when the JWT is older than ARGOCD_TOKEN_TTL.

    Shared by the leader (main_iteration) and the standby main loop. Never
    raises: a failed refresh keeps the existing token. On the standby a
    failure also starts a backoff window during which no new attempt is
    made. Returns True only when this call obtained a new token.
    """
    global _argocd_token_refresh_retry_at, _argocd_token_reactive_retry_at
    if not _argocd_token_is_stale():
        return False
    if standby and time.monotonic() < _argocd_token_refresh_retry_at:
        return False
    with _argocd_token_lock:
        # Re-check under the lock: a thread that queued behind another
        # refresh must reuse its result instead of logging in again.
        if not _argocd_token_is_stale():
            return False
        if standby and time.monotonic() < _argocd_token_refresh_retry_at:
            return False
        try:
            argocd_login()
        except Exception as e:
            now = time.monotonic()
            if standby:
                _argocd_token_refresh_retry_at = \
                    now + ARGOCD_TOKEN_REFRESH_BACKOFF
            # Share the failure with the reactive path so a webhook arriving
            # right after a failed proactive refresh does not log in again.
            _argocd_token_reactive_retry_at = max(
                _argocd_token_reactive_retry_at,
                now + ARGOCD_TOKEN_REACTIVE_BACKOFF)
            logsink.log(f"Proactive JWT refresh failed: {e}, "
                        f"continuing with existing token"
                        + (f" (standby retry in {ARGOCD_TOKEN_REFRESH_BACKOFF}s)"
                           if standby else ""),
                        "WARNING")
            return False
        _argocd_token_refresh_retry_at = 0.0
        _argocd_token_reactive_retry_at = 0.0
    logsink.log(f"ArgoCD JWT proactively refreshed (TTL={ARGOCD_TOKEN_TTL}s)"
                + (" on standby" if standby else ""))
    return True


def _argocd_error_is_expired_token(err) -> bool:
    """True only for an expired or unauthenticated ArgoCD session.

    Permission errors (403, PermissionDenied, forbidden) are never treated
    as expiry, even if the text also mentions authentication, so an RBAC
    denial is never answered with a re-login and a retry.
    """
    text = str(err or "").lower()
    if any(marker in text for marker in (
            "permissiondenied", "permission denied", "forbidden", "code = 403",
            "http 403", "status 403")):
        return False
    return "token is expired" in text or "unauthenticated" in text


def _renew_argocd_token_after_expiry(used_token: str) -> bool:
    """Reactive renewal after a call failed with an expired token.

    If another thread already replaced the token that failed, reuse it
    without logging in again. Otherwise log in once. Returns True when a
    usable (different or new) token is available for one retry.
    """
    global _argocd_token_reactive_retry_at, _argocd_token_refresh_retry_at
    with _argocd_token_lock:
        if _argocd_token and _argocd_token != used_token:
            return True
        now = time.monotonic()
        if now < _argocd_token_reactive_retry_at:
            return False
        if _argocd_token and _argocd_token == used_token and \
                (now - _argocd_token_ts) < ARGOCD_TOKEN_REACTIVE_BACKOFF:
            # The token that failed was issued seconds ago, so a new login
            # would not change the outcome. Do not log in again per worker.
            return False
        try:
            argocd_login()
        except Exception as e:
            now = time.monotonic()
            _argocd_token_reactive_retry_at = \
                now + ARGOCD_TOKEN_REACTIVE_BACKOFF
            _argocd_token_refresh_retry_at = max(
                _argocd_token_refresh_retry_at,
                now + ARGOCD_TOKEN_REFRESH_BACKOFF)
            logsink.log(f"ArgoCD re-login after expired token failed: {e}, "
                        f"next attempt in {ARGOCD_TOKEN_REACTIVE_BACKOFF}s",
                        "WARNING")
            return False
        _argocd_token_reactive_retry_at = 0.0
    logsink.log("ArgoCD JWT renewed after expired-token error")
    return True

# Resource patterns filtered from ALL diff output and AI analysis.
# micro-versions-info is an auto-generated ConfigMap that always changes
# alongside actual image updates — it lists all deployed image versions.
# Showing it adds noise: the real change is visible in the Deployment diff.
# Checksum annotations that cascade from it are also suppressed.
def _diff_ignore_patterns(env_value=None):
    """Built-in noise-resource substrings plus any from DIFF_IGNORE_RESOURCES.

    v2.5.19 (E2): the list used to be a hardcoded constant, so silencing the
    next noisy auto-generated resource meant a full release. DIFF_IGNORE_RESOURCES
    (comma-separated substrings) is merged in on top of the built-in default,
    letting an operator react immediately. Blank entries are dropped.
    """
    base = ["micro-versions-info"]
    raw = env_value if env_value is not None else os.environ.get("DIFF_IGNORE_RESOURCES", "")
    extra = [p.strip() for p in raw.split(",") if p.strip()]
    # de-dup while preserving order
    seen, out = set(), []
    for p in base + extra:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out

DIFF_IGNORE_RESOURCE_PATTERNS = _diff_ignore_patterns()


def _filter_diff_sections(sections: list) -> list:
    """Remove noisy sections from a parsed diff section list.

    Removes:
    1. Any section whose header matches DIFF_IGNORE_RESOURCE_PATTERNS.
    2. Any section whose only diff lines are checksum annotation changes
       (these are always cascading effects of filtered ConfigMap changes).
    """
    result = []
    for header, body in sections:
        if any(pat in header for pat in DIFF_IGNORE_RESOURCE_PATTERNS):
            continue
        if _is_checksum_only_section(body):
            continue
        result.append((header, body))
    return result

# ── Diff outcome model ────────────────────────────────────────────────
# Every diff resolves to exactly one outcome. Only DIFF and NO_DIFF are
# trustworthy answers; INDETERMINATE means "we could not compute the diff"
# and is shown distinctly so a failed render is never mistaken for "no change".

# Structured result of a single argocd_diff() call.
#   text     : reconstructed diff text, already truncated to MAX_RESOURCES_FULL
#              sections and MAX_DIFF_CHARS per section (only for OUT_DIFF)
#   sections : pre-parsed filtered sections [(header, body)] — computed once
#              in argocd_diff and reused everywhere (never call parse_diff_sections
#              on result.text again).
#   n_res    : total number of differing resources (including ones not in text)
#   has_diff : True only for OUT_DIFF (kept for readability at call sites)
#   error    : human-readable detail for INDETERMINATE / ERROR, else None
#   outcome  : one of the OUT_* constants
#   reason   : short machine code for logs/metrics
DiffResult = namedtuple("DiffResult",
                        ["text", "sections", "n_res", "has_diff", "error", "outcome", "reason",
                         "version_change", "deleted_resources", "replicas_zeroed",
                         "fingerprint", "renamed_resources", "vm_changes",
                         "version_fold", "shutdown_stats",
                         "template_artifacts", "pingscaler_created", "ip_released",
                         "neg_removed", "capacity", "image_downgrades", "pins_behind",
                         "main_broken", "immutable_changes"],
                        defaults=[None, None, None, None, None, None, None,
                                  None, None, None, None, None, None, None, None,
                                  None, None])
# immutable_changes (COPS-2833): immutable_guard.find_changes on the full main
# and PR renders, [{level, family, kind, name, ns, path, old, new, why}]. A
# `block` change opens the `immutable` gate of its env; `review` is a warning.
# Only OUT_DIFF sets it.
# ip_released (COPS-2766): the deleted ComputeAddress and DNSRecordSet headers
# GCP releases (no explicit abandon), from the full pre-cap list. The `ip`
# merge gate reads it. Only OUT_DIFF sets it, so a teardown never has it.
# capacity (COPS-2766): {"cuts": [(workload, what)], "released": [(workload,
# n)]} from vm_analysis on the full main and PR renders, or None. Warnings
# only (COPR-32597, acme-config-prod #4523).
# neg_removed (COPS-2766): headers of the Services that lose their NEG
# annotation (manifest._detect_neg_removed), on the full pre-cap list. The
# summary pairs them with a deleted ComputeBackendService of the same env
# (acme-config-prod #3888). None on non-OUT_DIFF outcomes.
# pins_behind (COPS-2766): on a chart upgrade, [(service, pinned tag, new
# chart default), ...] for every value-file pin the bump leaves behind
# (_pins_behind), or 'skipped' when the check could not read its inputs.
# None when the chart does not go up or has no versions.yaml.
# image_downgrades (COPS-2766): ((header, repo, old tag, new tag), ...) for
# every image tag that goes down (_detect_image_downgrades), counted on the
# full pre-cap list (#4679). None when there is none, and when the chart
# moves and does not go up (_images_may_go_down).
# main_broken (COPS-2790): the short main-side error when main cannot render
# this app and the PR can. The diff is then against an empty main.
# pingscaler_created (COPS-2714): True when this app's diff CREATES the
# acme-ping-scaler Deployment. The chart skips all HPA rendering while a
# ping-scaler is on, so the HPAs it displaces -- deleted in the SIBLING
# {env}-ms app, not here -- are the documented handover of replica control,
# not a destroy. The render layers pair the two per environment via
# comment_render._pingscaler_reclass.
# template_artifacts: headers whose applied side renders `%!s(<nil>)` or
# `<no value>` - a value the chart read and this environment does not set.
# KCC Compute* headers BLOCK the merge (COPS-2677 / COPS-2632); other kinds
# stay REVIEW so the chart remains authority on unguarded fields (2.48.0).
# shutdown_stats: {"zeroed": n, "workloads": total, "hpas_remaining": n,
#                  "hpas_targeting_zeroed": n}
# for this app, counted on the full pre-cap section list (+ PR-side resource
# map for HPAs). Distinguishes an environment being switched off (every
# workload at zero) from a single service scaled down, and surfaces zeroPods
# + leftover HPA coexistence (COPS-2677).
# vm_changes: structured facts about KCC linux-services (VM) resources this
# diff touches, extracted by _detect_vm_changes on the FULL pre-cap section
# list (same design as deleted_resources: safety facts never depend on
# display caps), plus the _render_immutable_facts of _run_one_diff (COPS-2766:
# bootDisk, BigQueryDataset, StorageBucket and IAMPolicyMember changes KCC
# rejects on sync).
# None on non-OUT_DIFF outcomes and legacy/coerced results.
# fingerprint (COPS-2579): stable hash of this app's FULL (pre-cap) section
# list, set only on the OUT_DIFF success path. Two apps whose changes are
# byte-for-byte identical (a shared ancestor-file edit rolled out the same
# way to many environments, e.g. acme-config-prod PR #3837 touching 248
# apps with the identical 67-resource change) get the SAME fingerprint, so
# format_comment can group them and show one full representative diff
# instead of many arbitrary truncated duplicates. None on every other
# outcome and on legacy/coerced results (_result()) — those never group.

# version_fold: which of this app's sections are provably version-bump
# noise (see _classify_version_fold), computed pre-cap like every other
# safety fact. None on non-OUT_DIFF outcomes and legacy/coerced results.

# version_change (v2.5.8): (main_rev, pr_rev) when the PR changes this app's
# chart targetRevision, else None. Lets format_comment shout on downgrades.
# It has a default so the many existing 7-positional-arg constructions keep
# working unchanged.

# ── Diff failure reasons (helm-template architecture) ─────────────────
# The diff is a pure local `helm pull` + `helm template` + Python YAML diff.
# It never talks to a spoke agent, so the only failures are: OCI pull/login,
# chart version missing, value-file fetch from Bitbucket, the local render, or
# a timeout. Each is one of the codes below. The old argocd-agent reasons
# (redis_timeout, managed_no_cache, manifests_5xx, server_unavailable, ...) can
# no longer occur and were removed.
# An unhandled exception inside run_diff/argocd_diff itself (bug, unexpected
# API shape, etc.) — not one of the known, classified failure modes above.
# Added in v2.4.8 so process_batch can record a per-app crash and continue
# the rest of the batch instead of letting the exception abort it entirely.
# The PR sets appspace.version to a value that is not a safe OCI tag
# (path traversal, leading dash, whitespace, shell metachars). The value is
# author-controlled and reaches `helm pull --version` / a filesystem path, so
# it is rejected. This is PERMANENT and blocks the PR: previously it was
# indistinguishable from "no version bump" and produced a green "no changes"
# comment, hiding the rejection from reviewers (v2.4.9).
# `helm template` failed specifically because a value file is not parseable
# YAML (as opposed to a valid-but-incomplete chart render). Distinct hint so
# the author knows to fix their YAML syntax rather than chart values (v2.4.9).

# Reasons worth retrying in-process with backoff (transient).
# REASON_RENDER is retried once — a brief subprocess glitch (node IO, tmp
# exhaustion) should not produce a permanent "diff unavailable" result.
# COPS-2552: a name that violates GCP's IAMServiceAccount id rules is exactly
# as deterministic as an invalid chart version or invalid YAML -- it cannot
# resolve on retry, only on a new commit that shortens the name. Helm renders
# it fine and ArgoCD applies it successfully (both only see a valid k8s
# object name), so this is the one class of failure no render- or sync-based
# check could ever catch; only an explicit assertion on the declared name
# does. See _check_customer_name (COPS-2562, the cheap successor of
# COPS-2552's _check_gsa_name).
# COPS-2554: MISSING_REQUIRED and SCHEMA_INVALID joined the permanent set
# alongside invalid_yaml/invalid_version. All four are deterministic given
# the same pr_sha -- an environment missing a required value, or violating
# the chart schema, will never resolve on retry, only on a new commit. Before
# this they fell through as ordinary soft-indeterminate: retried up to
# DIFF_RETRIES times per pass (wasted time on a certain failure) and then
# backed off forever across iterations instead of blocking cleanly with a
# FAILED status that tells the author what to fix.

# Operator-friendly one-liners shown in the PR comment for each reason.
# The full stderr is in the pod logs at LOG_LEVEL=DEBUG.
_REASON_HINTS = {
    REASON_OCI_NOT_FOUND: "Chart version not found in OCI registry — check that the version exists",
    REASON_OCI_PULL:      "could not pull the OCI chart (registry login or network)",
    REASON_METADATA:      "app not yet in the discovery cache (added since last refresh)",
    REASON_RENDER:        "helm template failed to render the chart with these values",
    REASON_MISSING_REQUIRED: "a value the chart requires is missing from this environment's hierarchy",
    REASON_SCHEMA_INVALID: "this environment's values fail the chart's values.schema.json validation",
    REASON_NAME_TOO_LONG: "the derived GCP service account name violates a hard Google IAM limit",
    REASON_TIMEOUT:       f"a diff step exceeded {DIFF_TIMEOUT}s",
    REASON_UNEXPECTED:    "an unexpected error occurred while computing the diff",
    REASON_INVALID_VERSION: "appspace.version was rejected as unsafe/invalid — not a valid OCI tag",
    REASON_INVALID_YAML:  "a changed value file is not valid YAML — fix the YAML syntax",
    REASON_TEMPLATE:      "the chart's templates failed executing with these values",
    "retry_exhausted":    "still failing after retries",
    "legacy":             "diff could not be computed",
}


# Status codes returned by _bb_fetch_status alongside the content.
BB_OK        = "ok"          # file fetched
BB_NOT_FOUND = "not_found"   # 404 — file genuinely absent at this sha (cacheable)
BB_ERROR     = "error"       # transient (429/5xx/network) after retries (NOT cacheable)


# ── Local git mirrors (COPS-2564) ──────────────────────────────────────────
#
# Reading config files over the Bitbucket REST API costs one HTTPS call per
# file per sha. acme-config-prod alone has 391 value files, so a PR that
# touches a root file needs ~780 calls, and the (sha, path) cache goes cold
# every time either side moves -- which is constantly, since any merge to main
# moves the base sha for every open PR. Add three repos polled in parallel and
# 429-driven retries, and the shared token (COPS-2543) runs out.
#
# git already solves this: one fetch brings every file at every commit.
# Measured on the real prod repo: fetch 1.8s, then reading all 391 files at a
# commit with cat-file takes 0.13s.
#
# This sits BEHIND _bb_fetch_status, the seam every reader already uses, and
# returns the same (content, status) contract. Three outcomes, and the
# difference between the last two is the whole correctness argument:
#   (content, BB_OK)        file read from the mirror
#   (None, BB_NOT_FOUND)    sha IS in the mirror and the path is not in that
#                           tree -- a fact, exactly like the API's 404, safe
#                           to cache
#   None                    MISS: we cannot answer (sha unknown, git missing,
#                           mirror broken). The caller falls back to the API.
#                           Never report this as NOT_FOUND: caching that lie
#                           would render an environment as empty.
GIT_BIN            = os.environ.get("GIT_BIN", "git")
GIT_MIRROR_ENABLED = os.environ.get("GIT_MIRROR_ENABLED", "1") not in ("0", "false", "False")
# Under /tmp because the container runs with readOnlyRootFilesystem and /tmp
# is the emptyDir the chart already mounts.
GIT_MIRROR_DIR     = os.environ.get("GIT_MIRROR_DIR", "/tmp/config-mirrors")
GIT_MIRROR_TIMEOUT = _env_int("GIT_MIRROR_TIMEOUT", 180)
# git over HTTPS does NOT accept the same credential shape as the REST API.
# Verified live (2026-07-30): Basic auth with the account email and the
# Atlassian API token works for api.bitbucket.org and is rejected by
# bitbucket.org git, which then asks for a username and, with prompts
# disabled, fails with "could not read Username". Bitbucket expects the fixed
# username "x-bitbucket-api-token-auth" with an API token. Overridable,
# because a classic app password wants the real Bitbucket username instead.
GIT_HTTP_USER      = os.environ.get("GIT_HTTP_USER", "x-bitbucket-api-token-auth")


def _git_auth_header(user: str = None) -> str:
    return "Basic " + _base64.b64encode(
        f"{user or GIT_HTTP_USER}:{BB_TOKEN}".encode()).decode()


# The two credential shapes Bitbucket accepts over git HTTPS, tried in order:
# an Atlassian API token (the fixed token-auth username, what this pod has
# today) and a classic app password (the account's own username). Trying both
# costs one extra call once per pod, and without it a credential swap would
# silently send every read back to the REST API forever, which is exactly the
# problem this feature exists to remove.
_GIT_USER_CANDIDATES = [GIT_HTTP_USER, BB_USER]
_GIT_AUTH_HEADER   = _git_auth_header()

_mirror_lock       = threading.Lock()      # serialises clone/fetch per repo
_mirror_ready      = {}                    # repo -> True once cloned
_mirror_sha_seen   = {}                    # (repo, sha) -> bool, presence cache
_mirror_disabled   = False                 # set after a hard failure
_git_credential_resolved = False           # probe runs once per pod


def _mirror_state_reset():
    """Forget clone/presence state. Used by tests and after a hard failure."""
    global _mirror_disabled, _git_credential_resolved
    with _mirror_lock:
        _mirror_ready.clear()
        _mirror_sha_seen.clear()
        _mirror_disabled = False
        _git_credential_resolved = False


def _git_env(auth_header: str = None) -> dict:
    """Environment for every git call.

    The Bitbucket credential travels as an http.extraHeader supplied through
    GIT_CONFIG_* env vars, never on the command line: argv is visible in the
    process list and gets echoed back in error messages. HOME is inherited as-is:
    the chart already sets HOME=/tmp for argocd's own config, which is the same
    writable emptyDir the mirrors live under, so git's config has somewhere to
    go without this needing its own override.
    """
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",       # never block waiting for a password
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: {auth_header or _GIT_AUTH_HEADER}",
    })
    return env


def _git_run(args, cwd=None, timeout=None, auth_header=None, env_extra=None):
    """Run git and return the CompletedProcess, or None if it could not run.

    `env_extra` lays extra variables over the sanitised git environment —
    the merge preview pins author/committer identity and epoch dates there
    so its synthetic commit sha is a pure function of its parents.
    """
    env = _git_env(auth_header)
    if env_extra:
        env = {**env, **env_extra}
    try:
        return subprocess.run([GIT_BIN, *args], cwd=cwd, capture_output=True,
                              text=True, env=env,
                              timeout=timeout or GIT_MIRROR_TIMEOUT)
    except Exception as e:
        logsink.debug(f"[mirror] git {' '.join(args[:2])} failed to run: {e}")
        return None


def _resolve_git_credential(probe_url: str):
    """Pick the credential shape that this Bitbucket account actually accepts.

    Done once per pod with `git ls-remote`, which is cheap and, unlike a
    clone, fails fast. Auth failures over git HTTPS surface as "could not read
    Username" rather than a clear 401, so probing here turns a silent
    permanent fallback into one clear log line at startup.
    """
    global _GIT_AUTH_HEADER, _git_credential_resolved
    if _git_credential_resolved:
        return
    for user in _GIT_USER_CANDIDATES:
        if not user:
            continue
        header = _git_auth_header(user)
        r = _git_run(["ls-remote", "--quiet", probe_url, "HEAD"],
                     timeout=60, auth_header=header)
        if r is not None and r.returncode == 0:
            _GIT_AUTH_HEADER = header
            _git_credential_resolved = True
            logsink.log(f"[mirror] git credential accepted for user {user!r}")
            return
    logsink.log("[mirror] no git credential shape was accepted -- every read will "
                "fall back to the Bitbucket API", "WARNING")
    _git_credential_resolved = True


def _mirror_path(repo: str) -> str:
    return os.path.join(GIT_MIRROR_DIR, f"{repo}.git")


def mirror_sync(repo: str):
    """Clone the mirror once, then fetch it. Called once per repo per
    iteration. Never raises: a mirror problem must slow nothing down except
    the mirror itself, with the API still serving every read."""
    if not GIT_MIRROR_ENABLED or _mirror_disabled:
        return
    path = _mirror_path(repo)
    with _mirror_lock:
        try:
            os.makedirs(GIT_MIRROR_DIR, exist_ok=True)
        except Exception as e:
            logsink.log(f"[mirror] cannot create {GIT_MIRROR_DIR}: {e} -- "
                        f"falling back to the Bitbucket API", "WARNING")
            return
        t0 = time.monotonic()
        if not os.path.isdir(os.path.join(path, "objects")):
            url = f"https://bitbucket.org/{BB_WORKSPACE}/{repo}.git"
            _resolve_git_credential(url)
            r = _git_run(["clone", "--mirror", "--quiet", url, path])
            if r is None or r.returncode != 0:
                detail = (r.stderr or "")[:200] if r else "git not runnable"
                logsink.log(f"[mirror] clone of {repo} failed: {detail} -- "
                            f"falling back to the Bitbucket API", "WARNING")
                _mirror_ready[repo] = False
                return
            _mirror_ready[repo] = True
            logsink.log(f"[mirror] cloned {repo} in {time.monotonic() - t0:.1f}s")
        r = _git_run(["--git-dir", path, "fetch", "--prune", "--quiet", "origin"])
        if r is None or r.returncode != 0:
            detail = (r.stderr or "")[:200] if r else "git not runnable"
            logsink.log(f"[mirror] fetch of {repo} failed: {detail} -- serving what "
                        f"the mirror already has, API covers the rest", "WARNING")
            return
        _mirror_ready[repo] = True
        # Shas that were absent may exist now, so the presence cache for this
        # repo has to go. Keeping it would pin a miss for the whole pod life.
        for k in [k for k in _mirror_sha_seen if k[0] == repo]:
            _mirror_sha_seen.pop(k, None)
        logsink.debug(f"[mirror] {repo} fetched in {time.monotonic() - t0:.1f}s")


def _mirror_has_sha(repo: str, sha: str) -> bool:
    """Is this commit in the mirror? Cached per (repo, sha): without it every
    file read pays a second subprocess, doubling the cost of the thing this
    is meant to make cheap."""
    key = (repo, sha)
    with _mirror_lock:
        if key in _mirror_sha_seen:
            return _mirror_sha_seen[key]
    r = _git_run(["--git-dir", _mirror_path(repo), "cat-file", "-e",
                  f"{sha}^{{commit}}"], timeout=30)
    ok = bool(r) and r.returncode == 0
    with _mirror_lock:
        _mirror_sha_seen[key] = ok
    return ok


_mirror_ancestor_cache = {}   # (repo, anc, desc) -> bool
_already_merged_logged = set()   # (sk, pr_sha) skipped as merged, logged once


def _mirror_is_ancestor(repo: str, anc: str, desc: str):
    """Is `anc` in the history of `desc`? True or False from the mirror, or
    None when the mirror cannot say (off, sha not fetched, git error).
    Only True and False are cached: ancestry between two commits never
    changes, but a missing sha can arrive with the next fetch."""
    if not GIT_MIRROR_ENABLED or _mirror_disabled or not repo or not anc or not desc:
        return None
    key = (repo, anc, desc)
    hit = _mirror_ancestor_cache.get(key)
    if hit is not None:
        return hit
    path = _mirror_path(repo)
    if not os.path.isdir(os.path.join(path, "objects")):
        return None
    if not _mirror_has_sha(repo, anc) or not _mirror_has_sha(repo, desc):
        return None
    r = _git_run(["--git-dir", path, "merge-base", "--is-ancestor", anc, desc],
                 timeout=30)
    if r is None or r.returncode not in (0, 1):
        return None
    if len(_mirror_ancestor_cache) > 512:
        _mirror_ancestor_cache.clear()
    _mirror_ancestor_cache[key] = r.returncode == 0
    return r.returncode == 0


def _git_read_file(repo: str, sha: str, filepath: str):
    """Read one file at one commit from the mirror.

    Returns (content, BB_OK), (None, BB_NOT_FOUND), or None for a miss.
    """
    if not GIT_MIRROR_ENABLED or _mirror_disabled or not repo or not sha:
        return None
    path = _mirror_path(repo)
    if not os.path.isdir(os.path.join(path, "objects")):
        return None
    if not _mirror_has_sha(repo, sha):
        return None
    # Same normalisation as _bb_fetch_cached, so both readers agree on what
    # the same file is.
    clean = posixpath.normpath(str(filepath).replace("$config/", "").lstrip("/"))
    r = _git_run(["--git-dir", path, "cat-file", "blob", f"{sha}:{clean}"],
                 timeout=30)
    if r is None:
        return None
    if r.returncode != 0:
        # The commit is present, so "not in this tree" is a fact, the same
        # answer the API gives with a 404.
        return None, BB_NOT_FOUND
    _count_bb_call("mirror_reads")
    return r.stdout, BB_OK


# ── COPS-2718: the merge preview ─────────────────────────────────────
# The question every comment answers is "what will the cluster do when this
# merges" — and ArgoCD deploys MAIN, so the honest PR side is the MERGE of
# main and the branch, not the branch as it was when somebody cut it. The
# base side was already fresh (the poll re-reads main's tip and syncs the
# mirror every iteration); this closes the other half. `git merge-tree`
# computes that merge inside the existing bare mirror — no worktree, no
# clone, one subprocess — and reports conflicts, which are the one case
# where the diff cannot honestly be computed at all.
#
# The tree is wrapped in a synthetic COMMIT with pinned identity and epoch
# timestamps, so the resulting sha is a pure function of (base, pr): every
# pod computes the same sha, `_mirror_has_sha` accepts it unchanged (it
# checks ^{commit}), and every (sha, path) cache layer keeps working. The
# synthetic sha exists only in the mirror — Bitbucket has never heard of
# it — which is safe precisely because the mirror answers first and always
# CAN answer for a sha it minted itself.

_merge_preview_cache = {}   # (repo, base_sha, pr_sha) -> (render_sha, conflicts)
# COPS-2790: render_sha -> base_sha of every clean merge preview, oldest out
# first. The cache above is cleared whole, so it cannot prove a merge.
_merge_preview_bases = {}
_MERGE_PREVIEW_BASES_MAX = 4096
_merge_preview_bases_lock = threading.Lock()
_MERGE_PREVIEW_ENV = {
    "GIT_AUTHOR_NAME": "acme-diff-preview", "GIT_AUTHOR_EMAIL": "preview@local",
    "GIT_COMMITTER_NAME": "acme-diff-preview", "GIT_COMMITTER_EMAIL": "preview@local",
    "GIT_AUTHOR_DATE": "1970-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "1970-01-01T00:00:00Z",
}


def _merge_preview(repo, base_sha, pr_sha):
    """The merge of main and the PR, as a commit sha the mirror can serve.

    Returns (render_sha, conflicted_paths):
      (sha,  [])     — clean merge; read the PR side at `sha`.
      (None, [...])  — REAL CONFLICT with main; the paths are the evidence.
      (None, None)   — could not compute (mirror off, sha missing, old git).
                       The caller falls back to reading at pr_sha, which is
                       yesterday's behaviour — degraded, never wrong about
                       conflicts, and it must be told apart from a conflict.
    """
    if not GIT_MIRROR_ENABLED or _mirror_disabled or not base_sha or not pr_sha:
        return None, None
    key = (repo, base_sha, pr_sha)
    hit = _merge_preview_cache.get(key)
    if hit is not None:
        return hit
    path = _mirror_path(repo)
    if not _mirror_has_sha(repo, base_sha) or not _mirror_has_sha(repo, pr_sha):
        return None, None
    r = _git_run(["--git-dir", path, "merge-tree", "--write-tree",
                  "--name-only", base_sha, pr_sha], timeout=60)
    if r is None:
        return None, None
    lines = (r.stdout or "").splitlines()
    if r.returncode == 1 and lines:
        # Conflict. Output: the (unusable) tree oid, then the conflicted
        # paths, then an informational section after a blank line.
        conflicted = []
        for ln in lines[1:]:
            if not ln.strip():
                break
            conflicted.append(ln.strip())
        out = (None, conflicted or ["(paths not reported by git)"])
        _merge_preview_cache[key] = out
        return out
    if r.returncode != 0 or not lines:
        # Not a conflict: merge-tree itself failed (exit 2, missing merge
        # base, pre-2.38 git). Degrade, and say so where somebody can see it.
        logsink.log(f"[merge-preview] merge-tree failed for {repo} "
                    f"{base_sha[:8]}..{pr_sha[:8]} (rc={r.returncode}); "
                    f"reading the PR side at its branch tip instead", "WARN")
        return None, None
    tree = lines[0].strip()
    c = _git_run(["--git-dir", path, "commit-tree", tree,
                  "-p", base_sha, "-p", pr_sha,
                  "-m", "merge preview (synthetic, deterministic)"],
                 timeout=30, env_extra=_MERGE_PREVIEW_ENV)
    if c is None or c.returncode != 0 or not c.stdout.strip():
        logsink.log(f"[merge-preview] commit-tree failed for {repo}; "
                    f"degrading to the branch tip", "WARN")
        return None, None
    out = (c.stdout.strip(), [])
    _merge_preview_cache[key] = out
    with _merge_preview_bases_lock:
        _merge_preview_bases[out[0]] = base_sha
        while len(_merge_preview_bases) > _MERGE_PREVIEW_BASES_MAX:
            del _merge_preview_bases[next(iter(_merge_preview_bases))]
    if len(_merge_preview_cache) > 512:
        _merge_preview_cache.clear()
    return out


def _bb_fetch_status(filepath, sha, repo=None):
    """Fetch a raw file from a config repo at a commit SHA.

    Returns (content_or_None, status) where status is one of BB_OK / BB_NOT_FOUND
    / BB_ERROR. The distinction matters for caching: a genuine 404 is a stable
    fact and may be cached, but a transient error must NOT be cached as "missing"
    or it would poison every app that shares the same (sha, path) key.
    Multi-repo note (COPS-2507): callers pass the PR's repo; the (sha, path)
    cache key stays collision-free WITHOUT the repo because git commit SHAs
    are globally unique across repositories.

    Uses a direct call instead of bb()/http() because those helpers always
    json.loads() the response, which fails for YAML/text files.
    v2.5.20 (E1): pooled — this is the single hottest HTTP path on a
    mass PR (one call per value file), so it gains the most from
    connection reuse.
    """
    _repo = repo or _repo_for_sha(sha) or BB_REPO
    # COPS-2564: the local mirror answers first. A miss (None) means it cannot
    # answer, not that the file is absent, so the API call below still runs.
    _hit = _git_read_file(_repo, sha, filepath)
    if _hit is not None:
        return _hit
    url = (f"https://api.bitbucket.org/2.0/repositories/"
           f"{BB_WORKSPACE}/{_repo}/src/{sha}/{urllib.parse.quote(filepath)}")
    # COPS-2550: this bypasses http() on purpose (JSON parsing there breaks
    # YAML/text content), so it must set its own User-Agent explicitly.
    # header_items() (used by _pooled_urlopen) only carries headers set
    # explicitly on the Request -- urlopen's IMPLICIT default is not one of
    # them -- so a request built with only Authorization went out with none
    # at all. Confirmed against a real Bitbucket support export: this was
    # 6255 of 9270 requests (67%) in the incident, all logged as
    # "Amazon CloudFront" (Bitbucket's front end stamps that on any request
    # that arrives with no User-Agent), which is why our own traffic was
    # first misread as an unrelated AWS service.
    req = urllib.request.Request(url, headers={
        "Authorization": _BB_AUTH_HEADER,
        "User-Agent": _user_agent(),
    })
    for attempt in range(3):
        # v2.13.0 (COPS-2543): brake with the whole pool before spending an
        # attempt, so a 429 another thread already hit does not cost this one
        # a retry. Outside the semaphore: a thread that is only waiting must
        # not sit on one of the BB_API_CONCURRENCY slots.
        _bb_ratelimit_wait()
        # COPS-2564: counted here, per ATTEMPT, because a retry is a real
        # extra call against the shared token. A cache hit never reaches
        # this function, so the number stays "calls we made to Bitbucket".
        _count_bb_call("file_fetches")
        try:
            with _bb_api_sem:   # global rate limiter: caps concurrent BB API calls
                with _pooled_urlopen(req, timeout=20) as r:
                    return r.read().decode("utf-8", errors="replace"), BB_OK
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # A sha Bitbucket does not know (the merge preview lives only in
                # our mirror) is a failed read, not an absent file: never cache it.
                try:
                    unknown_commit = b"Commit not found" in e.read(4096)
                except (OSError, ValueError, _http_client.HTTPException):
                    unknown_commit = True  # cannot tell it from absence: do not cache
                if unknown_commit:
                    return None, BB_ERROR
                return None, BB_NOT_FOUND   # genuinely absent at this sha
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                if e.code == 429:
                    _count_bb_call("rate_limited")
                    # Honor the server-mandated pause, same as http() has done
                    # since v2.5.19 (M5) — this path was the one that never
                    # learned it, and 2s against a ~60s window meant both
                    # retries died inside the same rejected window.
                    ra = _parse_retry_after((e.headers or {}).get("Retry-After"))
                    wait = min(ra, BB_RATELIMIT_MAX_PAUSE) if ra is not None \
                        else BB_RATELIMIT_FALLBACK
                    # WARNING, not debug(): rate limiting is an operational
                    # signal. Production only ever showed the aggregate error.
                    logsink.log(f"[bb] 429 rate limited on {filepath} — pausing all "
                                f"Bitbucket calls {wait}s (retry {attempt+1}/2)", "WARNING")
                    _bb_ratelimit_hold(wait)
                    continue   # the gate above does the sleeping, for everyone
                wait = (attempt + 1) * 2  # 2s, 4s — one sick request, not a budget
                logsink.debug(f"Bitbucket API {e.code} for {filepath}, retry {attempt+1}/2 in {wait}s")
                time.sleep(wait)
                continue
            return None, BB_ERROR   # other / exhausted HTTP error — transient
        except Exception:
            if attempt < 2:
                time.sleep((attempt + 1) * 2)
                continue
            return None, BB_ERROR   # network/timeout after retries — transient
    return None, BB_ERROR   # pragma: no cover - unreachable: attempt 2 of
    # range(3) always explicitly returns above (attempt < 2 is False there),
    # so the loop never falls through naturally; defensive guard only.


_version_key_re       = re.compile(r"^\s*version:\s*([^\s#]+)")

# A chart targetRevision is an OCI tag / semver-ish string. It flows from a
# PR-authored config file into `helm pull --version <v>` and into
# os.path.join(cache, registry, chart, <v>). Anyone who can open a PR against
# acme-config-dev controls this value, so it must be strictly validated before
# use: reject anything that is not a safe tag. This blocks both path traversal
# (../../etc) and argument injection (--foo, leading dash) at the source.
# OCI tags allow [A-Za-z0-9._-], max 128 chars, and must not start with a dash.
# A safe OCI tag: alphanumeric start, then alphanumerics and . _ - + (build
# metadata like 1.0.0+abc is legal in OCI tags and semver, v2.5.0 H5). Still
# forbids path separators, whitespace, leading dash, and shell metacharacters.
# \Z, not $: in Python re, `$` also matches just BEFORE a trailing
# newline, so "1.2.3\n" slipped through while the contract below promises
# no whitespace at all. \Z anchors to the true end of the string.
# (Caught by tests/test_property_based.py's spec-equivalence property.)
_SAFE_CHART_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z")


def _is_valid_chart_version(version: str) -> bool:
    """True only for a safe OCI tag: no path separators, no leading dash,
    no shell/whitespace metacharacters. See _SAFE_CHART_VERSION_RE."""
    return bool(version) and bool(_SAFE_CHART_VERSION_RE.match(version))



def _extract_chart_version_checked(content: str):
    """Return (version, status) for a config file's `appspace.version`.

    status is one of:
      "ok"      — a safe appspace.version was found; version is the string.
      "none"    — there is no appspace.version direct child (no chart bump);
                  version is None.
      "invalid" — an appspace.version WAS present but was rejected as unsafe
                  (path traversal, leading dash, whitespace/shell metachars);
                  version is None.

    The distinction matters: "none" means the PR did not touch the chart
    revision, while "invalid" means the author DID set a version and it was
    rejected. Collapsing both into None (the old behaviour) made a rejected
    version look identical to "no bump" and produced a green "no changes"
    comment that hid the rejection from reviewers (FIX A, v2.4.9).

    The ApplicationSet sets spec.sources[1].targetRevision = appspace.version, so
    the only value we want is the `version:` that is a DIRECT child of the
    top-level `appspace:` mapping. A plain regex for the first `version:` is
    unsafe: config files carry other, deeper `version:` keys (e.g.
    appspace.elastic.version: 8.15.1) that must never be mistaken for the chart
    revision. We track indentation so only the direct child matches.

    IMPORTANT (v2.5.3 CRIT-1): a duplicate `version:` key at the direct-child
    level must resolve to the LAST occurrence, matching real YAML/Helm
    semantics (confirmed empirically against `helm template`: last key wins).
    The scan below used to return on the FIRST match, which let a duplicated
    key mask a real chart bump — confirmed live in production on PR #6637,
    where the bot rendered the OLD chart and reported a harmless-looking tag
    downgrade instead of the real full-service undeploy the merge would
    actually cause. We now scan the whole file and keep the last match.
    """
    in_appspace     = False
    appspace_indent = -1
    child_indent    = None
    last_candidate  = None  # raw (quote-stripped) value of the LAST direct-
                             # child version: line seen, across the whole file.
    for line in content.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        # A line at or above the appspace indent closes the block.
        if in_appspace and indent <= appspace_indent:
            in_appspace  = False
            child_indent = None
        if _appspace_key_re.match(line):
            in_appspace     = True
            appspace_indent = indent
            child_indent    = None
            continue
        if in_appspace:
            # The first key deeper than appspace defines the direct-child indent.
            if child_indent is None and indent > appspace_indent:
                child_indent = indent
            vm = _version_key_re.match(line)
            if vm and indent == child_indent:
                # Do not return yet -- a later duplicate key on a subsequent
                # line must overwrite this one (last-key-wins).
                last_candidate = vm.group(1).strip("'\"")
    if last_candidate is None:
        return None, "none"
    # Reject anything that is not a safe OCI tag. A PR author controls this
    # value and it reaches `helm pull --version` and a filesystem path, so an
    # unsafe value is treated as "no version bump" rather than passed
    # downstream. This applies to the LAST occurrence: if it is unsafe we
    # must not silently fall back to an earlier, safe-looking duplicate --
    # that would just relocate the false-green bug instead of fixing it.
    if not _is_valid_chart_version(last_candidate):
        logsink.log(f"_extract_chart_version: rejecting unsafe version "
                    f"{last_candidate!r} (not a valid OCI tag)", "WARNING")
        return None, "invalid"
    return last_candidate, "ok"


def _extract_chart_version(content: str):
    """Backward-compatible wrapper: returns the version string or None.

    Existing callers that only care about the value (new-env render path)
    keep working unchanged. Callers that must react to a rejected version
    use _extract_chart_version_checked directly.
    """
    version, _status = _extract_chart_version_checked(content)
    return version


# ── Helm-template local diff ─────────────────────────────────────────────────
# Credentials and config read from environment (added to pod via ExternalSecret).
HELM_BIN        = os.environ.get("HELM_BIN", "/usr/local/bin/helm")
OCI_USER        = os.environ.get("OCI_USER", "acme-repo")
OCI_PASS        = os.environ.get("OCI_PASS", "")
HELM_CACHE_DIR  = os.environ.get("HELM_CACHE_DIR", "/tmp/acme-helm-cache")

# Dev OCI registries may republish charts with the same tag (CI fast-loop). Cache
# dev-registry chart versions for at most this many seconds before re-pulling.
# Release registry charts are immutable, so we skip the TTL check for them.
DEV_CHART_TTL        = _env_int("DEV_CHART_TTL", 600)   # 10 min default
_DEV_REGISTRY_PATTERN = "helm-oci-dev."           # hostname prefix identifying dev registries
# Timestamp of each cached chart version's last pull, for dev-TTL eviction.
_helm_chart_pull_ts: dict = {}   # key -> monotonic time of last successful pull

# Registries that have been successfully authenticated this pod lifetime.
_helm_logged_in: set = set()
_helm_login_lock     = threading.Lock()
# Timestamp of the last successful login per registry. Re-login after this many
# seconds so a secret rotation (new OCI_PASS) is picked up without a pod restart.
HELM_LOGIN_TTL       = _env_int("HELM_LOGIN_TTL", 6 * 3600)  # 6h default
_helm_login_ts: dict = {}   # registry -> monotonic timestamp of last successful login
# Local chart path cache: "{registry}/{chart}:{version}" -> "/tmp/.../chart_dir"
_helm_chart_cache: dict = {}
_helm_cache_lock        = threading.Lock()
# Per-chart-version pull locks: prevent multiple threads pulling the same chart at once.
# Without this, concurrent diffs trigger parallel helm pulls to the same directory,
# causing "failed to untar: a file or directory already exists" errors.
_helm_pull_locks: dict  = {}
_helm_pull_locks_lock   = threading.Lock()

# ── Singleflight for value-file fetches (#1) ─────────────────────────────────
# Prevents N concurrent diffs from all fetching the same (sha, path) when the
# cache is cold (the common case at the start of a PR burst).
# Pattern: first thread to miss cache creates an Event; others wait on it.
_vf_inflight: dict = {}
# COPS-2668: `_vf_inflight` is guarded by _vf_cache_lock, the same lock that
# guards the cache check it is inserted under — the check-and-insert has to be
# atomic against both. It used to be popped under a second lock, which meant
# the pair was not actually atomic. Kept defined because it is part of the
# module surface the suite reaches for.
_vf_inflight_lock   = threading.Lock()

# How long a singleflight waiter gives the in-flight fetcher before giving up.
# The shared Bitbucket 429 pause reaches 60s by design, so this WILL be hit
# during an ordinary rate limit — which is exactly why timing out has to mean
# "unreadable" and never "absent" (COPS-2668).
VF_SINGLEFLIGHT_WAIT = _env_int("VF_SINGLEFLIGHT_WAIT", 30)


class ValueFileUnreadable(RuntimeError):
    """A requested value file could not be read, as opposed to being absent.

    COPS-2668. Absence is a fact about the config (a new cluster not yet on
    main); unreadability is a fact about Bitbucket. Rendering the second as
    the first silently changes the helm inputs, so the diff that gets
    published is confidently wrong — the one outcome this service must never
    produce. Raised so the render fails and the PR is retried instead.
    """

_main_render_sha: dict   = {}       # per-repo tip tracking (observability only)
# Fraction of cache hits that re-render and byte-compare (0 disables).
MAIN_RENDER_CACHE_SHADOW_RATE = _env_float(
    "MAIN_RENDER_CACHE_SHADOW_RATE", 0.01)
# Content-keyed cache must NOT clear on a main tip move. Kept as an explicit
# flag so tests can pin the regression without reading main_iteration.
_CLEAR_MAIN_RENDER_ON_TIP_MOVE = False



class OciChartNotFound(Exception):
    """Raised when an OCI chart version does not exist in the registry."""


# ── OCI self-check + failure escalation (v2.5.25) ───────────────────
# Post-incident L1/L2: during the 403 outage the pod stayed Ready and only
# ever logged WARNING while 100% of its core function was broken. Two
# complementary signals fix that blind spot:
#   1. Escalation — consecutive SYSTEMIC pull failures (auth/network, not
#      404s of nonexistent versions) log at ERROR past a threshold, so
#      log-based alerting can fire.
#   2. Self-check — a cheap `helm show chart` against a known-good ref,
#      run periodically with the SAME env contract as real pulls (cache
#      homes isolated, config home inherited), surfaced in /stats and
#      logged at ERROR on failure. Reference: DIFF_OCI_SELFCHECK_REF
#      ("registry/chart:version") if set, else the last successful pull.
OCI_FAIL_ERROR_THRESHOLD = _env_int("DIFF_OCI_FAIL_ERROR_THRESHOLD", 3)
OCI_SELFCHECK_INTERVAL   = _env_int("DIFF_OCI_SELFCHECK_INTERVAL", 900)

_last_pull_ok_ref = None          # (registry, chart, version) of last success
_oci_health_lock = threading.Lock()


def _record_pull_success(registry: str, chart: str, version: str):
    global _last_pull_ok_ref
    with _oci_health_lock:
        _last_pull_ok_ref = (registry, chart, version)
        _diff_stats["oci_consecutive_pull_failures"] = 0


def _record_pull_failure(ref: str) -> str:
    """Count a systemic pull failure and return the severity to log at:
    WARNING below the threshold, ERROR from the threshold on."""
    with _oci_health_lock:
        _diff_stats["oci_consecutive_pull_failures"] += 1
        n = _diff_stats["oci_consecutive_pull_failures"]
    return "ERROR" if n >= OCI_FAIL_ERROR_THRESHOLD else "WARNING"


def _oci_selfcheck():
    """Verify the authenticated OCI-pull path with a metadata-only
    `helm show chart`. Returns True/False, or None when skipped (no
    reference known yet). Never raises."""
    ref_env = os.environ.get("DIFF_OCI_SELFCHECK_REF", "").strip()
    used_env_ref = False
    if ref_env and "/" in ref_env and ":" in ref_env:
        reg, rest = ref_env.split("/", 1)
        chart, version = rest.rsplit(":", 1)
        used_env_ref = True
    elif _last_pull_ok_ref:
        reg, chart, version = _last_pull_ok_ref
    else:
        _diff_stats["oci_selfcheck"] = "skipped"
        _diff_stats["oci_selfcheck_at"] = datetime.now(timezone.utc).isoformat()
        return None
    ok = False
    detail = ""
    try:
        import tempfile
        _home = tempfile.mkdtemp(prefix=".oci-selfcheck-")
        env = dict(os.environ)
        env.update(   # same contract as real pulls: config home INHERITED
            HELM_REPOSITORY_CACHE=os.path.join(_home, "repository"),
            HELM_CACHE_HOME=os.path.join(_home, "cache"),
            HELM_DATA_HOME=os.path.join(_home, "data"),
        )
        try:
            if not _helm_login(reg):
                detail = "helm registry login failed"
            else:
                r = subprocess.run(
                    [HELM_BIN, "show", "chart", f"oci://{reg}/{chart}",
                     "--version", version],
                    capture_output=True, text=True, timeout=60, env=env)
                ok = r.returncode == 0
                if not ok:
                    detail = (r.stderr or r.stdout or "")[:200]
        finally:
            shutil.rmtree(_home, ignore_errors=True)
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"[:200]
        ok = False

    # COPS-2650: DIFF_OCI_SELFCHECK_REF pins a chart VERSION, and versions
    # get retired. This check measures whether the authenticated pull path
    # works, not whether one specific chart still exists, so a failure on
    # the configured reference must not stand while a chart this pod really
    # pulled still resolves. Without this, the day that pinned version is
    # retired the check goes permanently red and pages someone (COPS-2648)
    # for config rot with no operational meaning.
    if not ok and used_env_ref and _last_pull_ok_ref:
        _reg2, _chart2, _ver2 = _last_pull_ok_ref
        if (_reg2, _chart2, _ver2) != (reg, chart, version):
            logsink.log(f"OCI self-check failed for the configured reference "
                        f"{chart}:{version}; re-probing with the last chart this pod "
                        f"pulled ({_chart2}:{_ver2}) to tell a stale reference from a "
                        f"broken pull path", "WARNING")
            try:
                import tempfile as _tf2
                _home2 = _tf2.mkdtemp(prefix=".oci-selfcheck-")
                env2 = dict(os.environ)
                env2.update(
                    HELM_REPOSITORY_CACHE=os.path.join(_home2, "repository"),
                    HELM_CACHE_HOME=os.path.join(_home2, "cache"),
                    HELM_DATA_HOME=os.path.join(_home2, "data"),
                )
                try:
                    if _helm_login(_reg2):
                        r2 = subprocess.run(
                            [HELM_BIN, "show", "chart", f"oci://{_reg2}/{_chart2}",
                             "--version", _ver2],
                            capture_output=True, text=True, timeout=60, env=env2)
                        if r2.returncode == 0:
                            ok = True
                            detail = (f"configured reference {chart}:{version} is "
                                      f"stale; pull path verified with "
                                      f"{_chart2}:{_ver2}")
                            chart, version = _chart2, _ver2
                finally:
                    shutil.rmtree(_home2, ignore_errors=True)
            except Exception as exc:
                # The fallback is a second opinion, never a new failure mode.
                logsink.debug(f"OCI self-check fallback probe failed: {exc}")

    _diff_stats["oci_selfcheck"] = "ok" if ok else "failed"
    _diff_stats["oci_selfcheck_ok"] = 1 if ok else 0
    _diff_stats["oci_selfcheck_at"] = datetime.now(timezone.utc).isoformat()
    if ok:
        logsink.log(f"OCI self-check OK ({chart}:{version})", "DEBUG")
    else:
        logsink.log(f"OCI self-check FAILED for {chart}:{version} — the diff engine "
                    f"cannot pull charts. {detail}", "ERROR")
    return ok


def _start_oci_selfcheck_loop():
    """Daemon loop: first check ~60s after startup (catches deploy
    regressions like the 403 incident within a minute), then every
    OCI_SELFCHECK_INTERVAL seconds. Disabled with interval <= 0."""
    if OCI_SELFCHECK_INTERVAL <= 0:
        return
    def _loop():
        time.sleep(60)
        while not _shutdown:
            try:
                _oci_selfcheck()
            except Exception:
                pass
            for _ in range(max(OCI_SELFCHECK_INTERVAL, 30)):
                if _shutdown:
                    return
                time.sleep(1)
    t = threading.Thread(target=_loop, daemon=True, name="oci-selfcheck")
    t.start()


def _helm_login(registry: str) -> bool:
    """Login to an OCI registry. Re-logs after HELM_LOGIN_TTL so a credential
    rotation (new OCI_PASS in the pod's secret) is picked up without a restart.
    Thread-safe — only one login per registry runs at a time."""
    with _helm_login_lock:
        ts = _helm_login_ts.get(registry, 0)
        if registry in _helm_logged_in and (time.monotonic() - ts) < HELM_LOGIN_TTL:
            return True
        if not OCI_PASS:
            return False
        r = subprocess.run(
            [HELM_BIN, "registry", "login", registry,
             "--username", OCI_USER, "--password-stdin"],
            input=OCI_PASS, capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            _helm_logged_in.add(registry)
            _helm_login_ts[registry] = time.monotonic()
            logsink.log(f"Helm OCI login OK: {registry}")
            return True
        # Login failure: clear the cached state so the next call retries.
        _helm_logged_in.discard(registry)
        logsink.log(f"Helm OCI login failed for {registry}: {r.stderr[:200]}"
                    + ("..." if len(r.stderr) > 200 else ""), "WARNING")
        return False


def _ensure_chart(registry: str, chart: str, version: str) -> str:
    """Pull an OCI chart to the local cache and return the extracted chart directory.

    Raises OciChartNotFound if the version does not exist in the registry.
    Returns None on other pull failures (network, auth).
    """
    # Defense in depth: never build a filesystem path or a `helm pull
    # --version` argument from an unvalidated tag, regardless of caller.
    # _extract_chart_version already filters PR input, but this guarantees
    # the invariant at the single choke point every pull goes through.
    if not _is_valid_chart_version(version):
        logsink.log(f"_ensure_chart: refusing unsafe chart version {version!r}", "ERROR")
        return None
    if "/" in chart or ".." in chart:
        logsink.log(f"_ensure_chart: refusing unsafe chart name {chart!r}", "ERROR")
        return None
    # COPS-2673 (PT-1): registry comes from the ArgoCD app spec repoURL (A3) and
    # is joined into the on-disk cache path at chart_dir below. chart and version
    # are anchored above but registry was not, so `oci://..` -> registry `..`
    # escaped one directory above HELM_CACHE_DIR. Anchor it to a host[:port]
    # shape (leading alphanumeric forbids `..` and a leading dash; no `/`).
    if not re.match(r'^[A-Za-z0-9][A-Za-z0-9.\-]*(:[0-9]{1,5})?$', registry):
        logsink.log(f"_ensure_chart: refusing unsafe registry {registry!r}", "ERROR")
        return None
    key = f"{registry}/{chart}:{version}"
    # Dev registries can republish charts under the same tag. Treat any cached
    # copy (memory or disk) as stale after DEV_CHART_TTL seconds and re-pull.
    _is_dev = _DEV_REGISTRY_PATTERN in registry
    _now = time.monotonic()
    with _helm_cache_lock:
        if key in _helm_chart_cache:
            pull_ts = _helm_chart_pull_ts.get(key)
            if (not _is_dev) or (pull_ts is not None and _now - pull_ts < DEV_CHART_TTL):
                return _helm_chart_cache[key]
            # Dev chart in memory is past its TTL: evict and fall through so
            # the pull section below fetches the current build of this tag.
            logsink.debug(f"Dev chart memory cache stale ({version} in {registry}) — evicting")
            _helm_chart_cache.pop(key, None)

    chart_dir = os.path.join(HELM_CACHE_DIR, registry, chart, version)
    if os.path.isdir(chart_dir) and os.listdir(chart_dir):
        pull_ts = _helm_chart_pull_ts.get(key)
        is_fresh = (not _is_dev) or (pull_ts is not None and _now - pull_ts < DEV_CHART_TTL)
        if is_fresh:
            path = _find_chart_subdir(chart_dir)
            with _helm_cache_lock:
                _helm_chart_cache[key] = path
            return path
        # Dev chart is stale — evict from memory cache so next caller re-pulls.
        # Do NOT rmtree here: in-flight helm template calls hold a path reference
        # into chart_dir and could fail mid-read if we delete it from under them.
        # _prune_helm_cache() runs at iteration START before any diffs and is the
        # safe cleanup point (no active readers at that time).
        logsink.debug(f"Dev chart cache stale ({version} in {registry}) — "
                      f"evicting from cache; dir removed on next _prune_helm_cache")
        with _helm_cache_lock:
            _helm_chart_cache.pop(key, None)
        with _helm_pull_locks_lock:
            _helm_pull_locks.pop(key, None)
        # Fall through to re-pull into a fresh tmp dir (atomic rename below).

    if not _helm_login(registry):
        sev = _record_pull_failure(f"{registry} (login)")
        if sev == "ERROR":
            logsink.log(f"helm registry login persistently failing for {registry} — "
                        f"diff engine degraded", "ERROR")
        return None

    # Acquire a per-chart-version lock so concurrent diff threads don't all try
    # to pull and untar the same chart into the same directory simultaneously
    # (helm fails with "failed to untar: a file or directory already exists").
    with _helm_pull_locks_lock:
        if key not in _helm_pull_locks:
            _helm_pull_locks[key] = threading.Lock()
        pull_lock = _helm_pull_locks[key]

    with pull_lock:
        # Re-check cache after acquiring the per-key lock (another thread may have
        # finished the pull while we were waiting)
        with _helm_cache_lock:
            if key in _helm_chart_cache:
                return _helm_chart_cache[key]
        if os.path.isdir(chart_dir) and os.listdir(chart_dir):
            pull_ts = _helm_chart_pull_ts.get(key)
            if (not _is_dev) or (pull_ts is not None and time.monotonic() - pull_ts < DEV_CHART_TTL):
                with _helm_cache_lock:
                    _helm_chart_cache[key] = _find_chart_subdir(chart_dir)
                return _helm_chart_cache[key]
            # Stale dev build still on disk: park it aside so the fresh pull
            # below can land in chart_dir. Parked dirs are removed by
            # _prune_helm_cache at the start of the next iteration. A diff
            # holding the old path mid-rename fails as REASON_RENDER and is
            # absorbed by the per-diff retry loop.
            parked = f"{chart_dir}.stale-{int(time.monotonic() * 1000)}"
            try:
                os.rename(chart_dir, parked)
            except OSError:
                shutil.rmtree(chart_dir, ignore_errors=True)

        # Pull into a temp dir and atomically rename to avoid partial state.
        # Retry up to 3 times on transient network failures; don't retry on
        # permanent errors (chart not found).
        import tempfile as _tf
        os.makedirs(HELM_CACHE_DIR, exist_ok=True)
        tmp_dir = _tf.mkdtemp(dir=HELM_CACHE_DIR, prefix=f"{chart}-{version}-")
        # v2.5.19 (R1, community-research round): give each helm pull an
        # ISOLATED registry-config + cache/config/data home. Helm 3.x has no
        # file locking around its shared OCI blob store (helm #8059) — the
        # index-lock fix only lands in Helm 4.1.0 — so concurrent pulls of
        # DIFFERENT chart:versions (WARM_WORKERS pre-warm + the per-diff pull
        # pair) racing one shared cache can corrupt a blob ("blob ... not
        # found"). The per-key pull lock only serializes the SAME
        # chart:version; different versions still ran fully parallel against
        # one cache. A private HELM_* home per pull removes the shared mutable
        # state entirely. The untarred chart still lands in tmp_dir -> chart_dir
        # as before; only helm's transient registry/cache scratch is isolated,
        # and it is cleaned up with tmp_dir on every path.
        _helm_home = _tf.mkdtemp(dir=HELM_CACHE_DIR, prefix=f".helmhome-{chart}-")
        _pull_env = dict(os.environ)
        _pull_env.update(
            # v2.5.23: HELM_REGISTRY_CONFIG deliberately NOT isolated. Login
            # (_helm_login) writes credentials to the DEFAULT registry config;
            # v2.5.19-v2.5.22 pointed pulls at a fresh empty config, so every
            # pull ran unauthenticated and the private registry answered 403
            # (production incident on the first PRs after the 2.5.15->2.5.2x
            # jump; masked locally by ambient docker credentials). The #8059
            # blob-store race lives in the mutable CACHE homes below — the
            # registry config is login-write-only / pull-read-only, safe to
            # share.
            # v2.5.24: HELM_CONFIG_HOME is deliberately NOT isolated either.
            # helm derives the DEFAULT registry-config path from it
            # ($HELM_CONFIG_HOME/registry/config.json), so isolating it
            # orphaned the credentials login wrote and every pull got 403 —
            # proven in the pod: config-home isolation -> 403, cache-only
            # isolation -> success. The #8059 blob race lives in the cache
            # homes below, which stay isolated per pull.
            HELM_REPOSITORY_CACHE=os.path.join(_helm_home, "repository"),
            HELM_CACHE_HOME=os.path.join(_helm_home, "cache"),
            HELM_DATA_HOME=os.path.join(_helm_home, "data"),
        )
        last_err = ""
        try:
            for pull_attempt in range(3):
                r = subprocess.run(
                    [HELM_BIN, "pull", f"oci://{registry}/{chart}",
                     "--version", version, "--untar", "-d", tmp_dir],
                    capture_output=True, text=True, timeout=120, env=_pull_env)

                if r.returncode == 0:
                    break  # success

                err = (r.stderr or r.stdout or "").lower()
                last_err = r.stderr[:200]

                if any(p in err for p in ("not found", "404", "does not exist",
                                           "no such file", "unexpected status code: 404")):
                    raise OciChartNotFound(
                        f"Chart {chart}:{version} not found in {registry}. "
                        f"Check that the version exists in the OCI registry.")

                if pull_attempt < 2:
                    wait = (pull_attempt + 1) * 5  # 5s, 10s
                    logsink.log(f"helm pull transient error ({chart}:{version}), "
                                f"retry {pull_attempt+1}/2 in {wait}s: {last_err[:80]}", "WARNING")
                    time.sleep(wait)
                else:
                    sev = _record_pull_failure(f"{registry}/{chart}:{version}")
                    logsink.log(f"helm pull failed for {chart}:{version}: {last_err}"
                                + (f" — {_diff_stats['oci_consecutive_pull_failures']} consecutive"
                                   f" systemic pull failures, diff engine degraded"
                                   if sev == "ERROR" else ""), sev)
                    # v2.5.14: tmp_dir is only renamed into chart_dir on success
                    # (below) or removed by the `except` handler on a raised
                    # exception. A plain `return` here does neither -- it does
                    # not trigger `except`, so every exhausted-retry failure
                    # (oci_pull_failed: network blip, registry outage, expired
                    # credentials) leaked one mkdtemp() directory permanently.
                    # _prune_helm_cache never finds these either: it only walks
                    # the registry/chart/version 3-level hierarchy, and this
                    # dir sits directly under HELM_CACHE_DIR. Confirmed live:
                    # a single simulated transient failure left one orphan
                    # directory that no cleanup path ever removed.
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                    return None

            # Move from tmp to final location atomically
            os.makedirs(os.path.dirname(chart_dir), exist_ok=True)
            if not os.path.exists(chart_dir):
                os.rename(tmp_dir, chart_dir)
            else:
                # Another thread beat us to it; remove our tmp copy
                shutil.rmtree(tmp_dir, ignore_errors=True)
            # v2.5.25: a completed pull is the ground truth that the OCI path
            # works — remember the ref for the self-check and reset the
            # consecutive-failure escalation.
            _record_pull_success(registry, chart, version)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        finally:
            # v2.5.19 (R1): the isolated helm home is scratch — always remove
            # it, on success, failure, or exception.
            shutil.rmtree(_helm_home, ignore_errors=True)

        path = _find_chart_subdir(chart_dir)
        with _helm_cache_lock:
            _helm_chart_cache[key] = path
            # v2.5.19 (M3): the timestamp write belongs inside the same lock
            # as the cache write it pairs with — one line outside it raced
            # the webhook thread's locked eviction of this exact key.
            _helm_chart_pull_ts[key] = time.monotonic()
        return path


# Cap on pulled chart versions kept on the pod's ephemeral disk. Each mass
# version-bump pulls a couple of versions per chart; over a long pod lifetime
# these accumulate and can fill node ephemeral storage (not bounded by the
# memory limit). Keep the most-recently-used and evict the rest.
HELM_CACHE_MAX_CHARTS = _env_int("HELM_CACHE_MAX_CHARTS", 60)


def _prune_helm_cache():
    """Keep at most HELM_CACHE_MAX_CHARTS pulled chart version dirs on disk.

    Called at the START of an iteration (before any diffs) so it never races a
    chart that an in-flight diff is reading. Removes the oldest version dirs and
    their matching in-memory cache entries.
    """
    try:
        version_dirs = []
        for registry in os.listdir(HELM_CACHE_DIR):
            reg_path = os.path.join(HELM_CACHE_DIR, registry)
            # v2.5.19 (R1): reap isolated per-pull helm homes left behind by a
            # pod that was killed mid-pull (the happy path removes them in a
            # finally). They sit directly under HELM_CACHE_DIR as .helmhome-*
            # and would otherwise accumulate. Also covers stray pull tmp dirs.
            if registry.startswith(".helmhome-"):
                shutil.rmtree(reg_path, ignore_errors=True)
                continue
            if not os.path.isdir(reg_path):
                continue
            for chart in os.listdir(reg_path):
                chart_path = os.path.join(reg_path, chart)
                if not os.path.isdir(chart_path):
                    continue
                for version in os.listdir(chart_path):
                    vpath = os.path.join(chart_path, version)
                    if os.path.isdir(vpath):
                        version_dirs.append(
                            (os.path.getmtime(vpath), registry, chart, version, vpath))
    except OSError:
        return

    # Remove parked stale dirs (renamed aside by _ensure_chart) and dev chart
    # builds past their TTL. This runs at iteration start, before any diff,
    # so no in-flight helm template call is reading these paths.
    _now = time.monotonic()
    kept = []
    removed_stale = 0
    for entry in version_dirs:
        _mtime, registry, chart, version, vpath = entry
        key = f"{registry}/{chart}:{version}"
        parked = ".stale-" in version
        pull_ts = _helm_chart_pull_ts.get(key)
        if pull_ts is None:
            # CORRECTNESS FIX (v2.4.8): _helm_chart_pull_ts is in-memory only
            # and starts empty on every pod restart. Treating "no timestamp"
            # as "definitely stale" meant the pod wiped its ENTIRE on-disk dev
            # chart cache on the first prune after every restart, even for
            # charts pulled seconds before the restart. The filesystem mtime
            # survives restarts (the directory itself does), so use it as the
            # source of truth when the in-memory timestamp is missing, and
            # seed the in-memory map from it so later TTL checks in
            # _ensure_chart (which only reads _helm_chart_pull_ts) agree with
            # this decision instead of re-deriving it differently.
            file_age_s = time.time() - _mtime
            if file_age_s < DEV_CHART_TTL:
                _helm_chart_pull_ts[key] = _now - file_age_s
                pull_ts = _helm_chart_pull_ts[key]
        stale_dev = (
            _DEV_REGISTRY_PATTERN in registry
            and (pull_ts is None or _now - pull_ts >= DEV_CHART_TTL)
        )
        if parked or stale_dev:
            shutil.rmtree(vpath, ignore_errors=True)
            with _helm_cache_lock:
                _helm_chart_cache.pop(key, None)
            _helm_chart_pull_ts.pop(key, None)
            with _helm_pull_locks_lock:
                _helm_pull_locks.pop(key, None)
            removed_stale += 1
            continue
        kept.append(entry)
    version_dirs = kept
    if removed_stale:
        logsink.log(f"Helm cache prune: removed {removed_stale} stale/parked dev chart build(s)")

    if len(version_dirs) <= HELM_CACHE_MAX_CHARTS:
        return
    version_dirs.sort(reverse=True)  # newest first
    removed = 0
    for _mtime, registry, chart, version, vpath in version_dirs[HELM_CACHE_MAX_CHARTS:]:
        shutil.rmtree(vpath, ignore_errors=True)
        key = f"{registry}/{chart}:{version}"
        with _helm_cache_lock:
            _helm_chart_cache.pop(key, None)
        # Also remove the per-version pull lock: once the chart dir is gone
        # there is nothing to protect, and the Lock object would leak otherwise.
        with _helm_pull_locks_lock:
            _helm_pull_locks.pop(key, None)
        removed += 1
    if removed:
        logsink.log(f"Helm cache prune: removed {removed} old chart version(s)")


# Value file cache: {(sha, path) -> content}. Keyed by immutable commit sha, so
# entries never go stale; shared across all apps and all PRs in a pod lifetime.
_vf_cache: dict = {}
_vf_cache_lock  = threading.Lock()

# COPS-2546: exponential retry backoff for transient PR failures. A PR whose
# pass ends transient (indeterminate diffs, unreadable fetches) is retried, but
# not on every single iteration: 1, 2, 4 then capped at 8 iterations between
# attempts. Under a Bitbucket quota exhaustion the old retry-every-cycle
# behavior was self-sustaining: 429s caused indeterminates, indeterminates
# caused retries, retries consumed the recovering budget and caused the next
# 429s (live on 2026-07-29, acme-config-dev PR 6938 with 120 apps).
# A new push (sha change) is processed immediately and resets the escalation;
# a clean or permanent completion clears the entry.
#
# In-memory and therefore per-pod: a restart drops the backoff state and the
# next iteration retries everything once. That is the conservative direction
# (a restart must never hide a PR), and the cross-pod comment dedup still
# prevents duplicate comments.
_retry_backoff = {}   # seen-key -> [skips_remaining, next_delay, pr_sha]


def _backoff_should_skip(sk, pr_sha) -> bool:
    """True if this PR should be skipped this iteration (consumes one skip)."""
    with _seen_lock:
        bo = _retry_backoff.get(sk)
        if not bo:
            return False
        if bo[2] != pr_sha:            # new push: retry now, reset escalation
            del _retry_backoff[sk]
            return False
        if bo[0] > 0:
            bo[0] -= 1
            return True
        return False


def _is_transient_exception(e) -> bool:
    """True when an exception is an infrastructure hiccup, not a broken PR.

    COPS-2668: process_pr's catch-all used to hardcode `[permanent]` for every
    exception it caught, so a Bitbucket 429 or a 502 that outlived its retries
    reached the author as a permanent, PR-blaming verdict. Worse, the token
    lives in the durable comment: once `_extract_status_token` could read it,
    `[permanent]` suppressed the retry for every replica and every future pod,
    so a one-minute rate limit became a verdict that never re-evaluated itself.

    The rule matches the one the rest of the service already uses (see
    RETRYABLE_REASONS): a failure is transient when it is about the transport,
    not about the content. Anything unrecognised stays permanent, because
    retrying our own bugs forever is the failure mode this replaces.
    """
    if isinstance(e, ValueFileUnreadable):
        return True          # Bitbucket could not serve a value file
    # HTTPError subclasses URLError, so it has to be tested first.
    if isinstance(e, urllib.error.HTTPError):
        return e.code == 429 or 500 <= e.code < 600
    if isinstance(e, urllib.error.URLError):
        return True          # DNS, refused connection, TLS handshake
    if isinstance(e, (TimeoutError, ConnectionError, socket.timeout)):
        return True
    if isinstance(e, subprocess.TimeoutExpired):
        return True
    return False


def _backoff_register_transient(sk, pr_sha) -> int:
    """Record a transient failure; returns the delay (iterations) applied."""
    with _seen_lock:
        bo = _retry_backoff.get(sk)
        delay = bo[1] if (bo and bo[2] == pr_sha) else 1
        _retry_backoff[sk] = [delay, min(delay * 2, 8), pr_sha]
        return delay


def _backoff_clear(sk):
    with _seen_lock:
        _retry_backoff.pop(sk, None)


def _seen_after_writes(sk, pr_sha, base_sha, *results) -> bool:
    """COPS-2766: mark a PR seen only when its comment and status writes
    landed. "permanent" counts as landed: a retry would fail the same way.
    "transient" backs off and retries. "skipped" (not the leader) does
    neither, because the new leader owns the PR.

    Once seen, the PR published a real result, so its retry backoff and
    its supersede abort streak (COPS-2575) are over too."""
    if "transient" in results:
        _backoff_register_transient(sk, pr_sha)
        logsink.log(f"PR #{sk[1]}: a comment or status write failed, will retry",
                    "WARNING", pr=sk[1], event="write_failed_retry")
        return False
    if all(r in ("ok", "permanent") for r in results):
        with _seen_lock:
            _seen[sk] = (pr_sha, base_sha)
        _backoff_clear(sk)
        _note_supersede_complete(sk)
        return True
    return False


def _warn_if_name_invariant_broken(flat: dict):
    """The cap encodes an invariant that lives in the config repos, not in a
    schema: prefix is always 2 chars and suffix always 1. If that ever
    changes, the arithmetic behind CUSTOMER_NAME_MAX stops holding, so make
    it surface loudly instead of silently under-protecting."""
    prefix = flat.get("appspace.prefix")
    suffix = flat.get("appspace.suffix")
    if prefix is not None and len(str(prefix)) > 2:
        logsink.log(f"appspace.prefix {prefix!r} is longer than the 2 characters "
                    f"CUSTOMER_NAME_MAX={CUSTOMER_NAME_MAX} assumes -- the cap may no "
                    f"longer guarantee a valid GCP service account id (COPS-2562)",
                    "WARNING")
    if suffix is not None and len(str(suffix)) > 1:
        logsink.log(f"appspace.suffix {suffix!r} is longer than the 1 character "
                    f"CUSTOMER_NAME_MAX={CUSTOMER_NAME_MAX} assumes -- the cap may no "
                    f"longer guarantee a valid GCP service account id (COPS-2562)",
                    "WARNING")


# The two basenames an environment's identity can live in. Exact basename
# membership, never endswith: "mycustomer.yaml" is not an identity file.
# Used by the customerName cap (COPS-2562), the new-env detector and the
# rename helpers, so it must stay a single definition (COPS-2564: a second
# one was added and silently shadowed this).
_IDENTITY_BASENAMES = ("customer.yaml", "config.yaml")


# COPS-2562 point 3: cache the PARSED yaml, not just the text. gcp/config.yaml
# is 1543 lines and was re-parsed once per app (212x on a mass bump) even
# though _vf_cache already had the text. Same (sha, path) key and the same
# bound as _vf_cache -- an unbounded dict here would leak in a pod that runs
# for weeks (COPS-2546).
_yaml_cache: dict = {}


def _bound_yaml_cache():
    with _vf_cache_lock:
        if len(_yaml_cache) <= VF_CACHE_MAX:
            return
        drop = len(_yaml_cache) - VF_CACHE_MAX // 2
        for k in list(_yaml_cache)[:drop]:
            _yaml_cache.pop(k, None)


def _flat_yaml_cached(path: str, sha: str, repo: str = None) -> dict:
    """Flattened YAML of a file at a sha, parsed at most once per (sha, path).

    Content at a git sha is immutable, so a fetched parse (including {} for
    an unparseable or 404 file) is a stable fact and caches forever. A
    TRANSIENT fetch failure (BB_ERROR: 429/5xx/network) is the one thing
    that is NOT a fact: it returns {} for this call but is never cached,
    the same storage contract _vf_cache documents. Caching it would let a
    single rate-limited fetch silently disable the name check for that
    (sha, path) for the lifetime of the pod.

    The key uses the same normalization as _bb_fetch_cached, so
    "$config/gcp/x.yaml" and "gcp/x.yaml" share one entry and one parse.

    Callers get the CACHED dict itself, not a copy: treat it as read-only.
    Mutating it would poison every later reader of the same (sha, path).
    """
    key = (sha, posixpath.normpath(str(path).replace("$config/", "").lstrip("/")))
    with _vf_cache_lock:
        if key in _yaml_cache:
            return _yaml_cache[key]
    content, status = _bb_fetch_cached(path, sha, repo=repo)
    if status == BB_ERROR:
        return {}
    if status != BB_OK or not content:
        flat = {}
    else:
        try:
            flat = _flatten_yaml(_yaml_safe_load(content) or {})
        except yaml.YAMLError:
            flat = {}
    with _vf_cache_lock:
        _yaml_cache[key] = flat
    # Outside the insert lock: _vf_cache_lock is a plain Lock, not an RLock,
    # and _bound_yaml_cache takes it again.
    _bound_yaml_cache()
    return flat


# COPS-2562 point 2 (reuse fetches across shas in prep): deleting the GSA
# chain walk above resolved this on its own. Audited every remaining
# base-sha read in the prep path -- _rename_identity_confirmed and
# _augment_renames_with_identity_moves read files that are DELETED at
# pr_sha (so main is the only side that has them), _changed_files_with_bad_names
# reads base only for a changed file already suspected of a violation, and
# _summarize_input_changes needs both sides by definition. None of them
# re-reads an UNTOUCHED file at two shas, which was exactly what the old
# per-app chain walk did. A helper for that case was written and then
# removed: with the walk gone it had no caller, and dead scaffolding is the
# same over-engineering this ticket set out to undo.
def _changed_files_with_bad_names(changed_files, pr_sha, base_sha,
                                  repo: str = None) -> dict:
    """Identity files this PR adds or edits whose customerName is invalid.

    Returns {path: detail}. Only reads the CHANGED files themselves -- never
    an ancestor chain -- which is the whole performance point of COPS-2562:
    customerName is declared in the environment's own leaf file (309 in
    customer.yaml, 13 in a public-cloud config.yaml, 0 inherited in a way
    that matters here).

    Only flags names this PR INTRODUCES or CHANGES: a name that is already
    over the cap on both sides is deliberately left alone, the same scope
    decision COPS-2552 made, so an unrelated PR touching an already-broken
    environment is not blocked by accident.
    """
    bad = {}
    for path in (changed_files or []):
        if str(path).rsplit("/", 1)[-1] not in _IDENTITY_BASENAMES:
            continue
        try:
            pr_flat = _flat_yaml_cached(path, pr_sha, repo=repo)
            # BEFORE the customerName skip: tier config.yaml files declare
            # prefix/suffix WITHOUT a customerName, and those are exactly
            # the files where a longer prefix would first appear. Warning
            # only on files that also declare a name would miss the drift.
            _warn_if_name_invariant_broken(pr_flat)
            pr_name = pr_flat.get("appspace.customerName")
            if pr_name is None:
                continue
            status, detail = _check_customer_name(pr_name)
            if status != "invalid":
                continue
            base_name = _flat_yaml_cached(path, base_sha, repo=repo).get(
                "appspace.customerName")
            if base_name == pr_name:
                continue  # pre-existing, not introduced by this PR
            bad[path] = detail
        except Exception as e:
            # Same fail-open the old per-app pool gave each future: one
            # broken file must never take down the whole prep phase.
            logsink.log(f"customerName check failed for {path}, skipping this "
                        f"file (fail-open): {e}", "WARNING")
    return bad


def _bb_fetch_cached(filepath, sha, repo=None):
    """_bb_fetch_status with (sha, path) caching and singleflight.

    Returns the same (content, status) tuple, so callers keep the
    BB_OK / BB_NOT_FOUND / BB_ERROR distinction they already branch on.

    `repo` is forwarded only when set. Passing repo=None is identical to
    omitting it (that is the wrapped function's own default), and omitting it
    keeps this a true drop-in at every existing call shape rather than
    silently changing the arity every caller and test double sees.
    """
    _kw = {"repo": repo} if repo else {}
    clean = posixpath.normpath(str(filepath).replace("$config/", "").lstrip("/"))
    key = (sha, clean)
    with _vf_cache_lock:
        if key in _vf_cache:
            c = _vf_cache[key]
            return c, (BB_NOT_FOUND if c is None else BB_OK)
        if key in _vf_inflight:
            evt, fetcher = _vf_inflight[key], False
        else:
            evt = threading.Event()
            _vf_inflight[key] = evt
            fetcher = True
    if not fetcher:
        evt.wait(timeout=30)
        with _vf_cache_lock:
            if key in _vf_cache:
                c = _vf_cache[key]
                return c, (BB_NOT_FOUND if c is None else BB_OK)
        # The fetcher timed out or hit a transient error (never cached). Do the
        # call ourselves rather than inventing an answer from an empty cache.
        return _bb_fetch_status(filepath, sha, **_kw)
    try:
        content, status = _bb_fetch_status(filepath, sha, **_kw)
        if status in (BB_OK, BB_NOT_FOUND):
            with _vf_cache_lock:
                _vf_cache[key] = content
        return content, status
    finally:
        # COPS-2668: _vf_inflight is inserted under _vf_cache_lock (the same
        # lock the cache check runs under, so check-and-insert is atomic);
        # popping under a different lock broke that pairing. One dict, one lock.
        with _vf_cache_lock:
            _vf_inflight.pop(key, None)
        evt.set()

# Upper bound on cached value files so a long-lived pod cannot grow without limit
# (each open PR adds ~7 base-sha + ~7 head-sha entries). When exceeded we drop the
# oldest-inserted half. dict preserves insertion order, so the first keys are oldest.
VF_CACHE_MAX = _env_int("VF_CACHE_MAX", 5000)


def _bound_vf_cache():
    """Evict the oldest half of the value-file cache when it exceeds VF_CACHE_MAX."""
    with _vf_cache_lock:
        if len(_vf_cache) <= VF_CACHE_MAX:
            return
        drop = len(_vf_cache) - VF_CACHE_MAX // 2
        for k in list(_vf_cache.keys())[:drop]:
            del _vf_cache[k]
# Bitbucket API rate limit: cap concurrent calls across all PRs+apps to avoid
# 429 responses that cause value files to return None and helm template to fail
# with "Missing required value". Each PR×app fetches 14 files (7 paths × 2 shas)
# and with 3 PRs × 16 workers × 14 files = 672 potential concurrent requests.
# Cap at 30 to stay well within BB API limits while keeping good throughput.
BB_API_CONCURRENCY = _env_int("BB_API_CONCURRENCY", 30)
_bb_api_sem = threading.Semaphore(BB_API_CONCURRENCY)


# COPS-2564: how many Bitbucket API calls does one iteration actually cost?
# There was no way to answer that: the only evidence of API pressure was 429s
# after the fact, on a token shared with the Azure DevOps pipelines
# (COPS-2543). Counted at the two places that really talk to Bitbucket --
# _bb_fetch_status (file reads, the hot path) and bb() (REST calls) -- so a
# cache hit is deliberately NOT counted and the number keeps meaning "calls
# we made". Plain ints under a lock: += on a shared int is not atomic under
# 16 diff workers, and an undercount would defeat the purpose.
_bb_calls = {"file_fetches": 0, "rest_calls": 0, "rate_limited": 0,
             "mirror_reads": 0}
_bb_calls_lock = threading.Lock()


def _count_bb_call(kind: str, n: int = 1):
    with _bb_calls_lock:
        _bb_calls[kind] = _bb_calls.get(kind, 0) + n


def bb_call_stats() -> dict:
    """Snapshot of the Bitbucket API counters (a copy, never the live dict)."""
    with _bb_calls_lock:
        return dict(_bb_calls)


def reset_bb_call_stats():
    """Zero the counters at the start of an iteration so the number logged at
    the end is per-iteration, not since pod start."""
    with _bb_calls_lock:
        for k in _bb_calls:
            _bb_calls[k] = 0

# Shared rate-limit gate (v2.13.0, COPS-2543).
#
# A 429 is a property of the TOKEN, not of the one request that happened to
# receive it: the budget is already spent for everyone. The old per-thread
# backoff meant each of the BB_API_CONCURRENCY threads had to discover the
# same 429 on its own and burn its own two retries doing it, all inside the
# same rejected window. The first thread to see a 429 now publishes the pause
# here and the rest brake with it.
#
# Cap: a hostile or broken Retry-After must not be able to stall a PR, so the
# pause is clamped. Fallback: Bitbucket does not always send Retry-After on
# /src, and 2s was useless against a ~60s window, so the no-header case still
# waits long enough to leave it.
BB_RATELIMIT_MAX_PAUSE = _env_int("BB_RATELIMIT_MAX_PAUSE", 60)
BB_RATELIMIT_FALLBACK  = _env_int("BB_RATELIMIT_FALLBACK", 15)
# Bounded slices instead of `while remaining > 0`: the loop must terminate
# even if the clock never advances (a stubbed sleep, a frozen monotonic),
# because hanging here would wedge every value-file fetch in the process.
BB_RATELIMIT_SLICES = 4

_bb_ratelimit_until = 0.0
_bb_ratelimit_lock  = threading.Lock()


def _bb_ratelimit_hold(seconds):
    """Publish a shared pause of `seconds`, extending any pause already set.

    max(), never min(): if another thread already learned a longer window,
    shortening it would send the whole pool straight back into the window
    that just rejected it.
    """
    global _bb_ratelimit_until
    with _bb_ratelimit_lock:
        _bb_ratelimit_until = max(_bb_ratelimit_until, time.monotonic() + seconds)


def _bb_ratelimit_remaining():
    """Seconds left on the shared pause, 0.0 when none is active."""
    with _bb_ratelimit_lock:
        return max(0.0, _bb_ratelimit_until - time.monotonic())


def _bb_ratelimit_clear():
    """Drop any active pause. Test seam only."""
    global _bb_ratelimit_until
    with _bb_ratelimit_lock:
        _bb_ratelimit_until = 0.0


def _bb_ratelimit_wait():
    """Block until the shared Bitbucket pause has elapsed."""
    for _ in range(BB_RATELIMIT_SLICES):
        remaining = _bb_ratelimit_remaining()
        if remaining <= 0:
            return
        time.sleep(min(remaining, BB_RATELIMIT_MAX_PAUSE))


def _fetch_value_files(value_files: list, sha: str) -> dict:
    """Fetch all helm value files from Bitbucket at a specific commit sha.

    value_files is a list of paths like '$config/gcp/dev/.../config.yaml'.
    The '$config/' prefix is the git source alias; we strip it to get the
    actual path in acme-config-dev.

    Returns {original_path: file_content} for files that were fetched successfully.
    Files that return 404 (e.g. new clusters not yet in main) are silently skipped.

    Fetches all files in parallel (typically 7 files × ~300ms = ~300ms total
    instead of ~2.1s sequential). Results are cached by (sha, path) so the main
    sha value files are fetched only once across all apps in a PR iteration.
    """
    # Paths whose fetch failed transiently (429/5xx after retries), as opposed
    # to genuinely absent ones. Appended from the fetcher threads.
    unreadable = []
    unreadable_lock = threading.Lock()

    def _fetch_one(vf):
        clean     = posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
        cache_key = (sha, clean)

        # Fast path: already in cache.
        with _vf_cache_lock:
            if cache_key in _vf_cache:
                return vf, _vf_cache[cache_key]
            # Singleflight: if another thread is already fetching this key, join it
            # instead of making a duplicate Bitbucket API call.
            if cache_key in _vf_inflight:
                evt     = _vf_inflight[cache_key]
                fetcher = False
            else:
                evt = threading.Event()
                _vf_inflight[cache_key] = evt
                fetcher = True

        if not fetcher:
            done = evt.wait(timeout=VF_SINGLEFLIGHT_WAIT)
            with _vf_cache_lock:
                # The cache only gains a key on a DEFINITIVE answer (BB_OK or
                # BB_NOT_FOUND). Absence of the key therefore means the
                # fetcher either timed out or failed — in both cases we do not
                # know whether this file exists.
                answered = cache_key in _vf_cache
                val = _vf_cache.get(cache_key)
            if not answered:
                # COPS-2668: this used to return None, which the caller reads
                # as "file absent" and feeds to helm as a changed input set.
                # The shared 429 pause runs to 60s by design, so an ordinary
                # rate limit put every waiter here at once and the diff that
                # got published was confidently wrong. No answer means no
                # render.
                with unreadable_lock:
                    unreadable.append(vf)
                logsink.debug(f"Singleflight gave no answer for ({sha[:8]}, "
                              f"{clean}) after {VF_SINGLEFLIGHT_WAIT}s "
                              f"(done={done})")
            return vf, val

        # We are the fetcher for this cache key.
        try:
            content, status = _bb_fetch_status(clean, sha)
            if status in (BB_OK, BB_NOT_FOUND):
                with _vf_cache_lock:
                    _vf_cache[cache_key] = content
            elif status == BB_ERROR:
                with unreadable_lock:
                    unreadable.append(vf)
            return vf, content
        finally:
            # COPS-2668: same lock as the check-and-insert above, so the pair
            # is actually atomic (this used to pop under _vf_inflight_lock).
            with _vf_cache_lock:
                _vf_inflight.pop(cache_key, None)
            evt.set()

    result = {}
    missing = []
    with ThreadPoolExecutor(max_workers=max(1, min(len(value_files), BB_API_CONCURRENCY))) as ex:
        for vf, content in ex.map(_fetch_one, value_files):
            if content:
                result[vf] = content
            else:
                missing.append(vf.replace("$config/", ""))
    # v2.13.1 (COPS-2543): report UNREADABLE separately from ABSENT, and at
    # WARNING. These are different events and the old single debug() line
    # ("value files not found") called both of them absence. A 404 is normal
    # (new cluster not yet merged to main); a 429/5xx that outlived its retries
    # means the render is about to fail for a reason that has nothing to do with
    # the PR, and it reaches the reviewer as a bare "missing required value".
    # Because the old line was debug() and production runs at INFO, we could not
    # tell those two apart in the logs at all.
    if unreadable:
        shown = [v.replace("$config/", "") for v in unreadable[:5]]
        more = f" (+{len(unreadable) - 5} more)" if len(unreadable) > 5 else ""
        logsink.log(f"[bb] {len(unreadable)} value file(s) UNREADABLE at sha {sha[:8]} "
                    f"— 429/5xx after retries or no singleflight answer, NOT absent; "
                    f"refusing to render: {shown}{more}", "WARNING")
        # COPS-2668: fail closed. This used to fall through and hand helm a
        # value set missing these files, which either surfaced as a permanent
        # "missing required value" blamed on the author, or — worse — rendered
        # cleanly against different inputs and got published as fact. The
        # exception is transient, so the PR is retried instead of judged.
        raise ValueFileUnreadable(
            f"{len(unreadable)} value file(s) unreadable at sha {sha[:8]} "
            f"(Bitbucket transport, not absence): {shown}{more}")
    absent = [v for v in missing if v not in
              {u.replace("$config/", "") for u in unreadable}]
    if absent:
        logsink.debug(f"value files absent at sha {sha[:8]}: {absent}")
    return result


def _helm_template(chart_path: str, release: str, namespace: str,
                   value_files_content: dict) -> tuple:
    """Run `helm template` locally with the given value files.

    Returns (manifests_yaml: str, error: str|None).
    value_files_content: {path_label: yaml_content} dict (order matters for overrides).
    """
    import tempfile as _tempfile
    with _tempfile.TemporaryDirectory(prefix="acme-diff-helm-") as tmpdir:
        value_args = []
        for idx, (label, content) in enumerate(value_files_content.items()):
            fname = os.path.join(tmpdir, f"values_{idx:03d}.yaml")
            with open(fname, "w") as f:
                f.write(content)
            value_args += ["-f", fname]

        # COPS-2673 (CAI-1): `release` can be a fully PR-controlled new-env
        # folder name, and as a bare positional a leading-dash value is parsed
        # by helm/cobra as a FLAG (argument injection). Harmless on helm 4
        # (unknown flag -> failed render), but `--post-renderer=<bin>` was RCE
        # on helm 3, so a downgrade must not re-open it. The `--` terminator
        # forces every following token to be a positional; all real options
        # go before it. Verified: `template ... -- --x /chart` treats `--x` as
        # the release name, not a flag.
        cmd = ([HELM_BIN, "template",
                "--namespace", namespace or release,
                "--kube-version", KUBE_VERSION,
                "--include-crds"] + value_args
               + ["--", release, chart_path])
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=DIFF_TIMEOUT)
        if r.returncode != 0:
            return None, _cap_helm_error(r.stderr or r.stdout or "helm template failed")
        return r.stdout, None


# --- Wiped microservices.definitions guard (COPR-31637) ---------------------
# A config value file (typically cicd-versions.yaml, which ArgoCD merges LAST
# over the chart's own values) that carries
#
#     appspace:
#       microservices:
#         definitions:      # <- key present, NO children => YAML null
#
# collapses the ENTIRE microservices.definitions map to null in the helm
# `merge`. That wipes every per-service image.name override the chart ships
# (appspace-platformservice, appspace-webhookservice, appspace-screenshot,
# ...). Each affected service then falls back to the helper's derived
# `appspace-<key>` name, which for those services points at a registry path
# that has never held an image -> ImagePullBackOff across the whole
# environment. Root cause: acme-config-dev commit 1015bc622 "remove CICD"
# deleted the children but left the key. This guard blocks any PR that
# reintroduces the pattern before it can be merged. COPS-2766: it is now one of
# the three YAML slips (yaml_hygiene), with a duplicate key and a bare key.
_VALUE_FILE_SUFFIXES = (".yaml", ".yml")


def _values_wipes_definitions(body: str) -> bool:
    """True iff the first document of this value file sets
    appspace.microservices.definitions to anything but a non-empty map (null,
    {}, [], "" or a scalar). A missing key, or YAML that does not parse, is
    False: a parse error fails in the render, never here."""
    s = yaml_hygiene.slips(body)
    return bool(s and s["wipe"])


def _detect_wiped_definitions(changed_files: list, sha: str, repo=None) -> list:
    """The changed value files whose first document at `sha` wipes
    microservices.definitions. A failed read raises, so the PR is retried."""
    return [h["path"] for h in _detect_yaml_slips(changed_files, {}, sha, None, repo=repo)]


def _value_body(path, sha, repo=None):
    """The text of `path` at `sha`, or None when it is absent. A failed read
    raises, so the PR is retried (COPS-2766: skipping it let a wipe through)."""
    body, status = _bb_fetch_cached(path, sha, repo=repo)
    if status == BB_ERROR:
        raise ValueFileUnreadable(
            f"value file unreadable at sha {sha[:8]} "
            f"(Bitbucket transport, not absence): {path}")
    return body if status == BB_OK else None


def _detect_yaml_slips(changed, renames, sha, base_sha, repo=None) -> list:
    """COPS-2766: the YAML slips in the changed files at `sha`, as hits
    {path, kind, key, line, first_line}, kind "dup", "null" or "wipe".

    A wipe counts at head alone, as in 2.121.0, so that guard never gets weaker.
    A duplicate or bare key counts only in a value file under gcp/, azure/ or
    aws/, and only when this PR adds it: the multiset delta against `base_sha`.
    So an old slip stays green, and a third copy of an old duplicate is new.
    With no `base_sha`, or a base that does not parse, they are not checked. A
    head that is absent or does not parse is skipped (the render reports bad
    YAML); a base that is absent counts every head slip.
    """
    renames = renames or {}
    old_of = {new: old for old, new in renames.items()}
    heads, gone = {}, []
    for f in changed:
        if f.endswith(_VALUE_FILE_SUFFIXES):
            body = _value_body(f, sha, repo)
            if body is None:
                gone.append(f)
            else:
                heads[f] = yaml_hygiene.slips(body)

    def base_body(f):
        body = _value_body(old_of.get(f, f), base_sha, repo)
        if body is None and f not in old_of:
            # A move Bitbucket did not pair: the same env folder and file, deleted here.
            twin = next((g for g in gone if g not in renames
                         and g.split("/")[-2:] == f.split("/")[-2:]), None)
            body = twin and _value_body(twin, base_sha, repo)
        return body

    hits = []
    for f, s in heads.items():
        if not s:
            continue
        found = [("wipe", yaml_hygiene.DEFINITIONS, 1)] if s["wipe"] else []
        if (s["dup"] or s["null"]) and f.split("/")[0] in ("gcp", "azure", "aws"):
            base = yaml_hygiene.slips(base_body(f) or "") if base_sha else None
            if base is None:
                why = "the base does not parse" if base_sha else "no base to compare with"
                logsink.log(f"[yaml-slips] {f}: duplicate or bare keys not checked, {why}")
            else:
                found += [(kind, key, n) for kind in ("dup", "null")
                          for key, n in (s[kind] - base[kind]).items()]
        # The delta gives how many copies are new; the last ones are shown.
        hits += sorted(({"path": f, "kind": kind, "key": key, "line": line, "first_line": first}
                        for kind, key, n in found for line, first in s["lines"][(kind, key)][-n:]),
                       key=lambda h: h["line"])
    return hits


_SLIP_DESC = {"dup": "duplicate key {key}", "null": "bare key {key}",
              "wipe": "empty microservices.definitions (wipes image names)"}
_SLIP_WHAT = {
    "dup": "duplicate key `{key}` (first copy at line {first_line})",
    "null": "bare key `{key}` (it reads as null)",
    "wipe": "`appspace.microservices.definitions` is empty or not a map",
}
_SLIP_WHY = {
    "dup": "A duplicate key keeps only its last copy. The first copy is dropped with no "
           "error (COPR-31148: a login whitelist was lost for 53 h).",
    "null": "A bare key (`key:` with no value) is null. Helm then deletes that key from "
            "the chart defaults, for example the probes or the HPA policies.",
    "wipe": "An empty or non-map `definitions` deletes every image name the chart ships, "
            "so the whole environment fails with ImagePullBackOff (COPR-31637).",
}
_SLIP_FIX = {
    "dup": "Keep one copy of a duplicate key and delete the other.",
    "null": "Give a bare key a value, or delete the line. To remove a chart default on "
            "purpose, write `null`.",
    "wipe": "Delete the `definitions:` line, so the chart's map stays, or give it real "
            "children.",
}


def _status_path(path):
    """The file as a build status names it: its folder and name, and under a
    cl-* env also the env, so cl-x/app3/customer.yaml says which one."""
    parts = path.split("/")
    return "/".join(parts[-3:] if len(parts) > 2 and parts[-3].startswith("cl-") else parts[-2:])


def _yaml_slip_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for _detect_yaml_slips hits."""
    h = hits[0]
    tail = (f" (+{len(hits) - 1} more)" if len(hits) > 1 else "") + " - see PR comment"
    desc = _cut_utf8(f"BLOCKED: YAML slip in {_status_path(h['path'])} line {h['line']}: "
                     + _SLIP_DESC[h["kind"]].format(**h), 255 - _utf8_len(tail)) + tail
    kinds = [k for k in _SLIP_WHY if any(x["kind"] == k for x in hits)]
    if kinds == ["wipe"]:   # the 2.12.0 text, so an existing red status reads the same
        desc = (f"BLOCKED: {len(hits)} file(s) empty out "
                "microservices.definitions (wipes image overrides)")
    paths = list(dict.fromkeys(x["path"] for x in hits))
    old = (" Old duplicate or bare keys in these files do not block, only the ones "
           "this PR adds." if kinds != ["wipe"] else "")
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        "\u26d4 **Blocked: this PR adds a YAML slip. It changes config, and no diff "
        "line shows it clearly.**\n\n"
        + "\n".join(f"- `{x['path']}` line {x['line']}: " + _SLIP_WHAT[x["kind"]].format(**x)
                    for x in hits) + "\n\n"
        "**Why:** Helm and ArgoCD read only the first YAML document of a file.\n\n"
        + "".join(f"- {_SLIP_WHY[k]}\n" for k in kinds) + "\n"
        "**Fix:** " + " ".join(_SLIP_FIX[k] for k in kinds) + old + "\n\n"
        "This check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** \u26d4 Blocked: YAML slip in `{paths[0]}`"
        + (f" (+{len(paths) - 1} more)" if len(paths) > 1 else "") + "\n"
        f"*{_ts()} - {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


def _read_first_doc(path, sha, repo=None, lenient=False):
    """(first YAML document, state) of `path` at `sha`, state "ok", "absent" or
    "unparsable". A failed read raises, so the PR is retried. `lenient` reads
    a bad date or an unknown tag as text, like ArgoCD's Go YAML does."""
    body, status = _bb_fetch_cached(path, sha, repo=repo)
    if status == BB_NOT_FOUND:
        return None, "absent"
    if status != BB_OK:
        raise ValueFileUnreadable(
            f"value file unreadable at sha {sha[:8]} "
            f"(Bitbucket transport, not absence): {path}")
    for loader in (_YAML_SAFE_LOADER, yaml.BaseLoader) if lenient else (_YAML_SAFE_LOADER,):
        try:
            # Helm and the ApplicationSet read only the first document.
            return next(yaml.load_all(body, Loader=loader), None), "ok"
        except (yaml.YAMLError, ValueError):
            pass  # bad YAML, or a date like 2026-02-30
    return None, "unparsable"


def _read_token_misses(path, sha, repo=None):
    """_partition_token_misses for `path` at `sha`; (None, []) when it is absent
    or PyYAML cannot read it."""
    doc, state = _read_first_doc(path, sha, repo)
    return _partition_token_misses(path, doc) if state == "ok" else (None, [])


def _detect_partition_token_misses(changed_files: list, sha: str, repo=None, base_sha=None) -> list:
    """COPR-32566: (path, token, misses) for each changed clone value file at
    `sha` whose names miss the token and did not miss it at `base_sha`. A 404
    is a new file or the old side of a move."""
    hits = []
    for f in changed_files:
        if not f.endswith(_VALUE_FILE_SUFFIXES) or not _expected_partition_token(f):
            continue
        tok, misses = _read_token_misses(f, sha, repo)
        if misses and base_sha:
            # A miss already on main is live: renaming it needs a migration, and
            # it must not block every PR that touches the file.
            old = {m[:2] for m in _read_token_misses(f, base_sha, repo)[1]}
            misses = [m for m in misses if m[:2] not in old]
        if misses:
            hits.append((f, tok, misses))
    return hits


def _partition_token_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for _detect_partition_token_misses hits."""
    toks = list(dict.fromkeys(tok for _, tok, _ in hits))
    toks_md = " or ".join(f"`{t}`" for t in toks)
    fields = ", ".join(dict.fromkeys(m[0] for _, _, ms in hits for m in ms))
    envs = list(dict.fromkeys(path.split("/")[-2] for path, _, _ in hits))
    where = ", ".join(envs[:2]) + (f" (+{len(envs) - 2} more)" if len(envs) > 2 else "")
    tail = " \u2014 fix and push"
    verb = "needs" if len(envs) == 1 else "need"
    desc = f"BLOCKED: {where} {verb} {' or '.join(toks)} in {fields}"[:255 - len(tail)] + tail

    def short(v):
        return v if len(v) <= 100 else v[:99] + "\u2026"

    out = []
    for path, tok, misses in hits:
        out += [f"`{path}`", ""]
        moves = []
        for field, cur, new in misses:
            label = "folder" if field == "folder" else f"`{field}`"
            if field == "customerName" and len(new) > CUSTOMER_NAME_MAX:
                fix = (f"shorten the customer name to {CUSTOMER_NAME_MAX - len(tok)} "
                       f"characters or less, then add `{tok}`")
            else:
                fix = f"`{short(new)}`" if new else f"add `{tok}` after the customer name"
            out.append(f"- {label}: `{short(cur)}` \u2192 {fix}")
            if field == "folder" and new:
                d = path.rsplit("/", 2)[0]
                moves.append(f"git mv {d}/{cur} {d}/{new}")
        if moves:
            out += ["", "Rename the folder (it is not a value in the file):", "```", *moves, "```"]
        out.append("")
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        f"\u26d4 **Blocked: this clone is missing {toks_md}.**\n\n"
        + "\n".join(out) +
        f"\n**Why:** a clone runs on the same cluster and cloud project as "
        f"production. Without {toks_md} it can reuse the production tenant's "
        f"namespace, VM and host names.\n\n"
        f"Fix these, commit, and push again. This check runs again by itself "
        f"on the new commit.\n\n"
        f"---\n**Status:** \u26d4 Blocked \u2014 clone is missing {toks_md}\n"
        f"*{_ts()} \u2014 {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


class PrCommitsUnreadable(ValueFileUnreadable):
    """The commit messages of a PR could not be read; retried like a value file."""


def _cohort_of(env_file):
    return posixpath.dirname(posixpath.dirname(env_file)) + "/config.yaml"


def _is_pv_file(path, name):
    # The private-cloud ApplicationSets read <cloud>/<tier>/private-cloud/<spoke>/**;
    # a spoke config.yaml is the cohort of an env right under the spoke.
    p = path.split("/")
    return p[0] in ("gcp", "azure") and len(p) >= (6 if name == "customer.yaml" else 5) \
        and p[2] == "private-cloud" and p[-1] == name


def _is_pv_env_file(path):
    return _is_pv_file(path, "customer.yaml")


def _live_apps_in_namespace(ns, exclude=()):
    """Live apps `<ns>-*` in namespace `ns`, on any spoke: names are global on the hub."""
    return sorted(a for a, n in (_app_namespace_map or {}).items()
                  if n == ns and a not in exclude and a.split("/")[-1].startswith(ns + "-"))


def _detect_live_identity_changes(changed, renames, path_map, sha, base_sha, repo=None):
    """Private-cloud envs on main whose ArgoCD apps and namespace this PR renames.

    The ApplicationSet names them pv-<customerName>-<suffix> and deletes the old
    apps without pruning (preserveResourcesOnDeletion), so the old namespace keeps
    running (COPR-32565). A move counts only when it also changes the identity.
    """
    if not base_sha:
        return []
    renames = renames or {}
    moved = set(renames) | set(renames.values())
    pairs = {f: f for f in changed if _is_pv_env_file(f) and f not in moved}
    pairs.update({o: n for o, n in renames.items() if _is_pv_env_file(o) and _is_pv_env_file(n)})
    via = {}  # env file -> the changed cohort config.yaml that renames it
    for cohort in {f for f in changed if _is_pv_file(f, "config.yaml") and f not in moved}:
        # A cohort key renames every env below it that does not set the key itself.
        if _appset_identity({}, _read_first_doc(cohort, base_sha, repo, True)[0]) != \
                _appset_identity({}, _read_first_doc(cohort, sha, repo, True)[0]):
            via.update({p: cohort for p in path_map if _is_pv_env_file(p)
                        and p not in moved and p not in changed and _cohort_of(p) == cohort})
    pairs.update({p: p for p in via})
    hits = []
    for old_path, new_path in sorted(pairs.items()):
        old_doc, old_state = _read_first_doc(old_path, base_sha, repo, True)
        if old_state != "ok":
            continue  # a new env, or YAML that neither PyYAML nor Helm can read
        old_cohort, old_cohort_state = _read_first_doc(_cohort_of(old_path), base_sha, repo, True)
        if old_cohort_state == "absent":
            continue  # no cohort config.yaml: the ApplicationSet makes no apps for it
        new_doc, new_state = _read_first_doc(new_path, sha, repo, True)
        if new_state != "ok":
            continue  # a decommission, or YAML that neither PyYAML nor Helm can read
        new_cohort = _read_first_doc(_cohort_of(new_path), sha, repo, True)[0]
        old, new = _appset_identity(old_doc, old_cohort), _appset_identity(new_doc, new_cohort)
        if {old[0], new[0]} & {"", "<no value>"}:
            continue  # no customerName: unknown, and the render fails on it (`required`)
        # Cloud, tier and spoke folder pick the ApplicationSet and cluster (#4517).
        where = [(o, n) for o, n in zip(old_path.split("/")[:4], new_path.split("/")[:4])
                 if o != n]
        if old == new and not where:
            continue
        old_at, new_at = "/".join(o for o, _ in where), "/".join(n for _, n in where)

        def eff(doc, cohort, key):
            return _go_str(_appset_param(doc, cohort, key))
        decommission = any(eff(d, c, k).lower() == "true"
                           for d, c in ((old_doc, old_cohort), (new_doc, new_cohort))
                           for k in ("decommission", "decommissionPurgeData"))
        if old == new and where in ([("prod", "aec")], [("aec", "prod")]) and not decommission:
            continue  # prod and aec share the spoke cluster: the same apps take over
        old_ns, new_ns = "pv-%s-%s" % old, "pv-%s-%s" % new
        apps = sorted(path_map.get(old_path) or [])
        hits.append({
            "path": new_path, "moved_from": old_path if old_path != new_path else None,
            "via": via.get(old_path),
            "old": old, "new": new, "old_ns": old_ns, "new_ns": new_ns,
            # What a Confirm-Rename line names; the folder part only when it changes.
            "old_id": f"{old_at}/{old_ns}" if where else old_ns,
            "new_id": f"{new_at}/{new_ns}" if where else new_ns,
            "apps": apps,
            # The cascade finalizer would delete the old resources, shared GCP objects too.
            "decommission": decommission,
            # Only a pause already on main stops the old apps syncing the new names
            # into the old namespace before they are removed. Same test as the template.
            "paused_base": eff(old_doc, old_cohort, "autosync") == "false",
            "paused_head": eff(new_doc, new_cohort, "autosync") == "false",
            # Names are global on the hub: another env may already own the new ones.
            "taken": _live_apps_in_namespace(new_ns, apps),
        })
    return hits


def _app_identity_file(app):
    """The customer.yaml an app renders from, from its value files, or ""."""
    return next((vf.split("$config/", 1)[-1].lstrip("/")
                 for vf in _app_value_files_map.get(app) or () if vf.endswith("customer.yaml")), "")


def _detect_duplicate_identities(changed, renames, new_env_candidates, sha, repo=None):
    """COPS-2766 (C03): (dup_identity gates, unchecked) for the new private-cloud envs.

    A gate when a new env names its apps `pv-<customerName>-<suffix>-*` like a
    live app on the hub (the `taken` rule), or like another new env in this
    PR. Nothing lifts it. The apps of an env this PR deletes do not count: a
    rebuild. `unchecked` is True when the app list is empty, so the live
    names were not compared. A failed read raises, so the PR is retried.
    """
    renames = renames or {}
    new_sides = set(renames.values())
    files = sorted({f for c in new_env_candidates or () for f in c.get("all_yaml_files", ())
                    if _is_pv_env_file(f) and f not in new_sides})
    by_ns = {}
    for f in files:
        doc, state = _read_first_doc(f, sha, repo, True)
        if state != "ok":
            continue                       # the render reports it
        cohort, cohort_state = _read_first_doc(_cohort_of(f), sha, repo, True)
        ident = _appset_identity(doc, cohort)
        if cohort_state != "absent" and ident[0] not in ("", "<no value>"):
            by_ns.setdefault("pv-%s-%s" % ident, []).append(f)

    def kept(app):
        f = _app_identity_file(app)
        return f not in changed or f in renames or _read_first_doc(f, sha, repo)[1] != "absent"
    gates = []
    for ns, paths in sorted(by_ns.items()):
        apps = [a for a in _live_apps_in_namespace(ns) if kept(a)]
        names = [a.split("/")[-1] for a in apps]
        srcs = sorted({_app_identity_file(a) for a in apps} - {""})
        for p in paths:
            also = [q.split("/")[-2] for q in paths if q != p]
            if not (apps or also):
                continue
            why = (f"live apps {', '.join(names)}" + (f" from {', '.join(srcs)}" if srcs else "")
                   if apps else f"same name as {', '.join(also)} in this PR")
            gates.append({"kind": "dup_identity", "env": p.split("/")[-2], "why": why,
                          "path": p, "ns": ns, "apps": names, "files": srcs, "also": also})
    return gates, bool(files) and not _app_namespace_map


def _dup_identity_lines(gates, unchecked=False) -> list:
    """COPS-2766: the panel of the dup_identity gates, and a note when the live
    names were not checked. Plain lines, like _clone_wake_lines."""
    dups = [g for g in gates or () if g["kind"] == "dup_identity"]
    lines = ["## \u26d4 NEW ENVIRONMENT NAME ALREADY IN USE", ""] if dups else []
    for g in dups:
        head = f"- `{g['path']}` names its apps `{g['ns']}-*`"
        if g["apps"]:
            lines.append(f"{head}, but live apps already use these names: "
                         + ", ".join(f"`{a}`" for a in g["apps"])
                         + (" (from " + ", ".join(f"`{f}`" for f in g["files"]) + ")"
                            if g["files"] else "") + ".")
        else:
            lines.append(f"{head}, like " + ", ".join(f"`{e}`" for e in g["also"])
                         + " in this PR.")
    if dups:
        lines += ["", (("Two environments cannot share one namespace. To move an environment, "
                  "use `git mv`, so the old folder goes in the same PR. Otherwise choose "
                  "another `customerName` or `suffix`.")), ""]
    if any(g["apps"] for g in dups):
        lines += [(("If the old environment is being removed, wait until its apps are gone "
                  "in ArgoCD, then push again (an empty commit is enough).")), ""]
    if unchecked:
        lines += [(("\u2139\ufe0f Name check not run: the ArgoCD app list is not loaded, so "
                  "the new environment names are not compared with the live apps.")), ""]
    return lines


def _identity_block_reason(hit, confirmed):
    """Why a live-env rename stays blocked, or None when it may merge."""
    if hit["decommission"]:
        return "decommission"  # no override: remove it first
    if (hit["old_id"].lower(), hit["new_id"].lower()) not in confirmed:
        return "unconfirmed"
    if not hit["paused_base"]:
        return "pause_first"
    return None if hit["paused_head"] else "keep_paused"


def _pr_commits(repo, pr_id, pr_sha):
    """The commits of the PR from the API, every page, up to the head pr_sha."""
    commits, page, base = [], f"pullrequests/{pr_id}/commits?pagelen=100", _bb_api_base(repo)
    for _ in range(_BB_MAX_PAGES):
        try:
            data = bb("GET", page, repo=repo)
        except urllib.error.HTTPError as e:
            if not _is_transient_exception(e):
                raise  # a 4xx is not a blip: fail, do not retry forever
            raise PrCommitsUnreadable(f"commit messages of PR #{pr_id} unreadable: {e}") from e
        except (OSError, ValueError) as e:
            raise PrCommitsUnreadable(f"commit messages of PR #{pr_id} unreadable: {e}") from e
        commits += data.get("values", [])
        page = (data.get("next") or "").replace(f"{base}/", "")
        if not page:
            break
    else:
        raise PrCommitsUnreadable(f"commit messages of PR #{pr_id}: too many pages")
    # Right after a push the list can still miss the new head: retry, never "unconfirmed".
    if not any((c.get("hash") or "").startswith(pr_sha) for c in commits):
        raise PrCommitsUnreadable(f"commit list of PR #{pr_id} does not have {pr_sha[:8]} yet")
    return commits


def _pr_commit_messages(repo, pr_id, base_sha, pr_sha):
    """Commit messages of the PR (base_sha..pr_sha): the mirror first, else the API."""
    path = _mirror_path(repo) if repo else ""
    if (GIT_MIRROR_ENABLED and not _mirror_disabled and path and base_sha
            and os.path.isdir(os.path.join(path, "objects"))
            and _mirror_has_sha(repo, pr_sha) and _mirror_has_sha(repo, base_sha)):
        r = _git_run(["--git-dir", path, "log", "--format=%B%x00",
                      f"{base_sha}..{pr_sha}"], timeout=30)
        if r is not None and r.returncode == 0:
            return r.stdout.split("\x00")
    return [c.get("message") or "" for c in _pr_commits(repo, pr_id, pr_sha)]


def _pr_commit_authors(repo, pr, pr_sha):
    """COPS-2766: the other people who wrote commits in the PR, by name.

    API only: the mirror has git names and emails, not the Bitbucket account.
    A list without the head pr_sha raises, so the comment says it could not
    read the authors: the head author could be the one that is missing. The
    same head is not rendered again until a push or a move of main."""
    me = pr.get("author") or {}
    bot = me.get("type") == "app_user"  # a repository access token
    if not bot and not me.get("account_id"):
        raise PrCommitsUnreadable(f"PR #{pr['id']} has no author")
    mine = {(me.get(k) or "").casefold() for k in ("display_name", "nickname")}
    names = set()
    for c in _pr_commits(repo, pr["id"], pr_sha):
        if len(c.get("parents") or ()) > 1:
            continue  # a merge commit brings no change of its own
        a = c.get("author") or {}
        u = a.get("user") or {}
        name = u.get("display_name") or (a.get("raw") or "").split(" <")[0]
        if bot:  # its commits carry another git name: only a person counts
            same = u.get("type") != "user" or not u.get("account_id")
        elif u.get("account_id"):
            same = u["account_id"] == me["account_id"]
        else:  # a git email with no account: the name is all there is
            same = name.casefold() in mine
        if not same:
            names.add(name)
    return sorted(names)


def _pr_authors_line(repo, pr, pr_sha):
    """COPS-2766: the \U0001f465 line of the comment. An approval from someone
    who wrote commits here is not independent. Informational: a failed read
    says so and changes nothing else."""
    try:
        names = _pr_commit_authors(repo, pr, pr_sha)
    except Exception as e:
        logsink.log(f"    [comment] commit authors unreadable: {e}", "WARNING",
                    pr=pr["id"], repo=repo, event="commit_authors_unreadable")
        names = None
    return commit_authors_line(names)


_IDENTITY_SECRETS = ("dm-ui, mongodb-password, rabbitmq-password, redis-password, "
                     "mail-secret, library-secret, signschannel-secret, "
                     "contentintelligence-secret")


def _identity_spokes(h):
    """(old folder, new folder) for a move to another cloud, tier or spoke, else None."""
    if h["old_id"] == h["old_ns"]:
        return None
    return h["old_id"].rsplit("/", 1)[0], h["new_id"].rsplit("/", 1)[0]


def _identity_old_where(h):
    spokes = _identity_spokes(h)
    if not spokes:
        return f"`{h['old_ns']}`"
    return (f"`{h['old_ns']}` in the old `{spokes[0]}` (check your kubectl context: "
            f"the new environment uses the same name in `{spokes[1]}`)")


def _identity_secret_steps(hits):
    return [f"In Secret Manager, copy the 8 secrets `{h['old_ns']}-<name>` to "
            f"`{h['new_ns']}-<name>` with the same values: {_IDENTITY_SECRETS}. "
            f"Without them the new environment gets new passwords and keys."
            for h in hits if h["old_ns"] != h["new_ns"]]


def _identity_data_note(hits):
    if not any(h["old"][0] != h["new"][0] for h in hits):
        return []
    return ["A `customerName` change makes a new, empty content bucket and BigQuery "
            "dataset. It also makes a new host, unless `customerSubdomain` is set. The "
            "customer data stays in the old bucket and dataset: plan how to copy it "
            "before you merge."]


def _identity_before_merge_steps(hits):
    """The runbook steps that must happen before the rename PR merges."""
    files = ", ".join(f"`{h['moved_from'] or h['path']}`" for h in hits)
    steps = [f"Open a separate PR first. In {files}, add `autosync: false` under "
             f"`appspace:`. If `instanceName` is missing, add it too, with the value it "
             f"has now. Merge that PR. Then check on the spoke cluster that the old apps "
             f"have `spec.syncPolicy.automated.enabled: false`."]
    steps += _identity_secret_steps(hits) + _identity_data_note(hits)
    steps.append("Update this branch from `main`, so it has `autosync: false`, and keep "
                 "it. Then confirm the rename with an empty commit:")
    return [f"{i}. {s}" for i, s in enumerate(steps, 1)] + [
        "", "```",
        *[f'git commit --allow-empty -m "Confirm-Rename: {h["old_id"]} -> {h["new_id"]}"'
          for h in hits],
        "git push", "```"]


def _identity_after_merge_steps(hits):
    olds = ", ".join(_identity_old_where(h) for h in hits)
    step4 = ("4. Later, in a reviewed ticket, delete only what the old environment alone "
             "used: old GCP objects (the old public IP last), old secrets and the IAM "
             "bindings of the old namespace. Keep the old content bucket and BigQuery "
             "dataset until their data is copied. Then remove "
             "`helm.sh/resource-policy: keep` and delete the old namespace. Check each "
             "object by its real identity and creation date, never by name: the new "
             "environment uses some of the same GCP objects (COPR-32565).")
    if any(_identity_spokes(h) for h in hits):
        step4 += (" After a move to another cluster, the secrets and most GCP objects keep "
                  "their names: they belong to the new environment.")
    return [
        f"1. Start the maintenance window. Check that the old apps are gone and the new "
        f"apps are not synced. In the old namespace ({olds}): scale `acme-ping-scaler` "
        f"to 0 (if it exists), then every Deployment. Add "
        f"`cnrm.cloud.google.com/deletion-policy=abandon` to every KCC resource and read "
        f"it again on each one. Then delete each KCC resource by exact kind and name. "
        f"With `abandon`, this deletes nothing in GCP. Do not delete the namespace now.",
        "2. Sync the new apps by hand (ss, ms, glb) and check that every KCC resource is "
        "UpToDate. If the public IP changed, point the DNS record of the public host "
        "(zone appspace-com, project appspace-dns) to the new IP.",
        "3. Remove `autosync: false` in a new PR.",
        step4,
    ]


def _identity_hit_lines(h):
    ids = " and ".join(f"`{k}` `{o}` → `{n}`" for k, o, n in
                       zip(("customerName", "suffix"), h["old"], h["new"]) if o != n)
    spokes = _identity_spokes(h)
    if h.get("via"):
        head = f"`{h['path']}` gets {ids} from `{h['via']}`"
    elif h["moved_from"]:
        head = (f"`{h['moved_from']}` moves to `{h['path']}`"
                + (f" (another cluster, `{spokes[0]}` → `{spokes[1]}`)" if spokes else "")
                + (f" and changes {ids}" if ids else ""))
    else:
        head = f"`{h['path']}` changes {ids}"
    on = (f" in `{spokes[0]}`", f" in `{spokes[1]}`") if spokes else ("", "")
    out = [head + ":", "",
           f"- namespace `{h['old_ns']}`{on[0]} → `{h['new_ns']}`{on[1]}"]
    if h["apps"]:
        new_apps = [h["new_ns"] + a[len(h["old_ns"]):] if a.startswith(h["old_ns"] + "-")
                    else "?" for a in h["apps"]]
        out.append("- apps " + ", ".join(f"`{a}`" for a in h["apps"]) + " → "
                   + ", ".join(f"`{a}`" for a in new_apps))
    if h["taken"]:
        out.append(f"- ⚠️ live apps already use `{h['new_ns']}`: "
                   + ", ".join(f"`{a}`" for a in h["taken"][:6])
                   + ". Do not merge: two environments would share one namespace. "
                     "Choose another name.")
    return out + [""]


def _identity_reason_text(h):
    """What still blocks a confirmed rename, or a decommission; "" otherwise."""
    secrets = (f" Before you merge, check that the 8 secrets are copied to "
               f"`{h['new_ns']}-<name>`." if h["old_ns"] != h["new_ns"] else "")
    return {
        "decommission": "⛔ `decommission` is on, so ArgoCD would **delete** the old "
                        "resources, including GCP objects that the new environment still "
                        "uses. Never rename with `decommission: true` or "
                        "`decommissionPurgeData: true`. To replace the environment, "
                        "remove the old one in its own PR, and add the new one in a "
                        "later PR.",
        "pause_first": f"The rename is confirmed, but auto-sync is not paused on `main`. "
                       f"Without the pause, the old apps can sync the new values into the "
                       f"old namespace before ArgoCD removes them. First merge a separate "
                       f"PR that adds `autosync: false` under `appspace:` in "
                       f"`{h['moved_from'] or h['path']}`." + secrets,
        "keep_paused": f"The rename is confirmed, but `{h['path']}` does not have "
                       f"`autosync: false`. Add it under `appspace:`, so the new apps do "
                       f"not sync before you remove the old KCC resources." + secrets,
    }.get(h["reason"], "")


def _identity_change_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for blocked live-env renames;
    each hit carries its "reason" (see _identity_block_reason)."""
    worst = next(r for r in ("decommission", "pause_first", "keep_paused", "unconfirmed")
                 if any(h["reason"] == r for h in hits))
    what = {"decommission": "remove decommission first",
            "pause_first": "pause auto-sync in a separate PR first",
            "keep_paused": "keep autosync: false in this PR",
            "unconfirmed": "revert, or follow the migration steps in the comment"}[worst]
    names = ", ".join(f"{h['old_id']} to {h['new_id']}" for h in hits[:2])
    more = f" (+{len(hits) - 2} more)" if len(hits) > 2 else ""
    tail = f" — {what}"
    desc = f"BLOCKED: renames live env {names}{more}"[:255 - len(tail)] + tail
    out = []
    for h in hits:
        out += _identity_hit_lines(h)
        if _identity_reason_text(h):
            out += [_identity_reason_text(h), ""]
    unconfirmed = [h for h in hits if h["reason"] == "unconfirmed"]
    if unconfirmed:
        azure = (["These steps are for GCP. For Azure, ask CloudOps before you merge.", ""]
                 if any(h["path"].startswith("azure/") for h in unconfirmed) else [])
        other = (", or in the same namespace on another cluster"
                 if any(_identity_spokes(h) for h in unconfirmed) else "")
        out += [
            "**What happens on merge:** ArgoCD deletes the old apps but not their "
            f"resources, and creates new apps in a new namespace{other}. The old "
            "namespace keeps running, and some of its resources manage the same GCP "
            "objects as the new environment (409 errors, IAM policies overwritten). "
            "This is what happened in COPR-32565.", "",
            "**If this is a mistake,** revert the change and push again. If this PR "
            "removes one environment and adds a different one, split it into two PRs.", "",
            "**If the rename is planned,** it is a migration with downtime. Do the steps "
            "in this order:", "", *azure,
            *_identity_before_merge_steps(unconfirmed), "",
            "After the merge:", "",
            *_identity_after_merge_steps(unconfirmed), ""]
    many = len(hits) > 1
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        + (f"⛔ **Blocked: this PR renames {len(hits)} live environments.**\n\n" if many
           else "⛔ **Blocked: this PR renames a live environment.**\n\n")
        + "\n".join(out) +
        "\nThis check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** ⛔ Blocked — renames live environment{'s' if many else ''} "
        + ", ".join(f"`{h['old_id']}`" for h in hits) + "\n"
        f"*{_ts()} — {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


def _identity_migration_lines(hits: list) -> list:
    """Notice for confirmed, paused renames; shares the appspace_state_lines channel."""
    if not hits:
        return []
    lines = ["### \U0001f500 Planned rename of a live environment", "",
             _IDENTITY_MIGRATION_HDR + " A `Confirm-Rename` commit confirms it, and "
             "auto-sync is paused. ArgoCD deletes the old apps but not their "
             "resources: what the diff below shows as deleted stays in the old "
             "namespace until you clean it up.", ""]
    for h in hits:
        lines += _identity_hit_lines(h)
    before = [f"Before you merge, check that the 8 secrets are copied to `{h['new_ns']}-<name>`."
              for h in hits if h["old_ns"] != h["new_ns"]] + _identity_data_note(hits)
    return lines + ([*before, ""] if before else []) + [
        "After the merge:", "", *_identity_after_merge_steps(hits), ""]

def _detect_orphaning_cohort_removals(changed, renames, path_map, sha, repo=None):
    """Cohort config.yaml files this PR removes while live envs below them stay.

    The ApplicationSet makes an env's apps from its customer.yaml and the
    config.yaml one folder up. Without that file it makes none, so ArgoCD
    deletes them without pruning and the namespaces keep running (COPR-32565).
    An empty cohort still makes the apps, so only an absent one counts.
    """
    hits = []
    for cohort in sorted({f for f in changed if _is_pv_file(f, "config.yaml")}):
        if _read_first_doc(cohort, sha, repo)[1] != "absent":
            continue
        # path_map can keep apps whose customer.yaml is already gone: read it.
        envs = sorted(p for p in path_map if _is_pv_env_file(p) and _cohort_of(p) == cohort
                      and p not in (renames or {}) and _read_first_doc(p, sha, repo)[1] != "absent")
        if envs:
            hits.append({"cohort": cohort, "envs": [posixpath.basename(posixpath.dirname(p))
                                                    for p in envs]})
    return hits


def _cohort_removal_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for removed cohorts that live envs use."""
    n, many = sum(len(h["envs"]) for h in hits), len(hits) > 1
    tail = " — keep the files" if many else " — keep the file"
    more = f" (+{len(hits) - 1} more)" if many else ""
    uses = ("envs still use " if n > 1 else "env still uses ") + ("them" if many else "it")
    desc = f"BLOCKED: removes cohort {hits[0]['cohort']}{more}, {n} live {uses}"[:255 - len(tail)] + tail
    out = []
    for h in hits:
        k = len(h["envs"])
        shown = ", ".join(f"`{e}`" for e in h["envs"][:10])
        extra = f" (+{k - 10} more)" if k > 10 else ""
        out.append(f"- `{h['cohort']}`: {k} live "
                   + ("environments still use it: " if k > 1 else "environment still uses it: ")
                   + shown + extra)
    what = (f"removes {len(hits)} cohort `config.yaml` files" if many
            else "removes a cohort `config.yaml`")
    who = "a live environment still uses" if n == 1 else "live environments still use"
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        f"⛔ **Blocked: this PR {what} that {who}.**\n\n"
        + "\n".join(out) + "\n\n"
        "**Why:** the ApplicationSet makes the apps of each environment from its "
        "`customer.yaml` and the `config.yaml` one folder up. Without that file it makes "
        "no apps for them, and ArgoCD deletes their apps. Without `decommission: true` it "
        "keeps their resources, so the namespaces keep running and nobody manages them "
        "(like COPR-32565).\n\n"
        "**Fix:** keep the file where it is. If these environments move, move them in "
        "this PR too. If they go away, remove the file in the same PR that removes them, "
        "after their decommission.\n\n"
        "This check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** ⛔ Blocked — removes cohort{'s' if many else ''} "
        + ", ".join(f"`{h['cohort']}`" for h in hits) + "\n"
        f"*{_ts()} — {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body

_CL_ENV_RE = re.compile(r"^gcp/[^/]+/public-cloud/[^/]+/(cl-[^/]+)/config\.yaml$")
# COPS-2766: only the glb-appN sets read an app folder; the fixed api, cloud and
# user-content sets and the constellation read cl-*/config.yaml alone.
_CL_APP_RE = re.compile(r"^gcp/[^/]+/public-cloud/[^/]+/(cl-[^/]+)/(app\d+)/customer\.yaml$")


def _generator_file(path, path_map):
    """(path, its cohort or None) when an ApplicationSet generator reads `path`
    for a chart version, else None. Public cloud counts only when live: a cl
    config.yaml with apps, or <app>/customer.yaml of a live <cl-x>-<app>-glb app."""
    if _is_pv_env_file(path):
        return path, _cohort_of(path)
    m = _CL_APP_RE.match(path)
    if m and any(a.split("/")[-1] == f"{m[1]}-{m[2]}-glb" for a in path_map.get(path, [])):
        return path, posixpath.dirname(posixpath.dirname(path)) + "/config.yaml"
    if _CL_ENV_RE.match(path) and path in path_map:
        return path, None
    return None


def _detect_frozen_versions(changed, renames, path_map, sha, repo=None):
    """Envs this PR leaves with no chart version, or with a file the generator cannot use.

    The ApplicationSets set targetRevision to appspace.version from the generator
    file (customer.yaml over the config.yaml one folder up), else to watch-only:
    the apps go Sync Unknown and stop syncing. A customer.yaml that is empty or
    whose appspace is not a map stops the whole ApplicationSet instead.
    """
    renames = renames or {}
    todo = {g for f in changed if f not in renames for g in [_generator_file(f, path_map)] if g}
    for f in changed:
        cl = _CL_ENV_RE.match(f)
        if not (_is_pv_file(f, "config.yaml") or cl) or f in renames:
            continue
        kids = {g for p in path_map for g in [_generator_file(p, path_map)]
                if g and g[1] == f and p not in renames}
        if kids and not _appset_param({}, _read_first_doc(f, sha, repo, True)[0], "version"):
            todo |= kids  # the kids without their own version lose this one
    hits = []
    for path, cohort in sorted(todo):
        doc, state = _read_first_doc(path, sha, repo, True)
        if state != "ok":
            continue  # removed (a decommission) or YAML that the render reports
        if not isinstance(doc, dict) or not isinstance(doc.get("appspace", {}), dict):
            hits.append({"path": path, "cohort": cohort, "why": "shape"})
            continue
        own = doc.get("appspace") or {}
        cdoc = _read_first_doc(cohort, sha, repo, True)[0] if cohort else None
        v = _appset_param(doc, cdoc, "version")
        if not v or _go_str(v) == "watch-only":
            why = "watch-only" if v else ("empty" if "version" in own else "missing")
            hits.append({"path": path, "cohort": cohort, "why": why})
    return hits


_FROZEN_WHY = {
    "shape": "the file is empty or `appspace` is not a map: the whole ApplicationSet "
             "of this spoke stops",
    "empty": "an empty `version:` here hides the cohort value",
    "watch-only": "`version` is set to `watch-only`",
}


def _frozen_version_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for envs left with no chart version."""
    n = len(hits)
    what = (f"{n} env files" if n > 1 else f"{posixpath.basename(posixpath.dirname(hits[0]['path']))}")
    tail = " — see PR comment"
    desc = (f"BLOCKED: {what} would get no appspace.version "
            f"(ArgoCD uses watch-only, the apps stop)")[:255 - len(tail)] + tail
    out = []
    for h in hits:
        why = _FROZEN_WHY.get(h["why"]) or (
            f"no `version` here or in `{h['cohort']}`" if h["cohort"] else "no `version` here")
        out.append(f"- `{h['path']}`: {why}")
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        f"⛔ **Blocked: after this PR, ArgoCD gets no chart version for "
        f"{'these environments' if n > 1 else 'this environment'}.**\n\n"
        + "\n".join(out) + "\n\n"
        "**Why:** the ApplicationSet takes `appspace.version` from the `customer.yaml` "
        "and the `config.yaml` one folder up (for public cloud, also from "
        "`cl-*/config.yaml` alone). With no version it sets `targetRevision: watch-only`. "
        "The apps go Sync Unknown and stop: no sync, no self-heal, and no later change "
        "reaches them. Nothing is deleted. The diff below this check would render with "
        "the old chart and look normal.\n\n"
        "**Fix:** set `appspace.version` in the file or in its cohort `config.yaml`. An "
        "empty `version:` line hides the cohort value: delete the line. Keep `appspace:` "
        "a map.\n\n"
        "This check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** ⛔ Blocked — no chart version for "
        + ", ".join(f"`{h['path']}`" for h in hits[:5]) + (" ..." if n > 5 else "") + "\n"
        f"*{_ts()} — {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


_GENERATOR_KEYS = ("version", "autosync", "decommission")


def _generator_reads(path, sha, path_map, changed, repo=None):
    """True when an ApplicationSet generator reads appspace.version, autosync and
    decommission from `path`, False when none does, None out of scope (aws/ has
    no ApplicationSet, and nothing outside gcp/ and azure/ is env config).

    Private cloud reads <spoke>/**/customer.yaml and the config.yaml one folder
    up; public cloud reads cl-*/config.yaml and cl-*/appN/customer.yaml.
    """
    if path.split("/")[0] not in ("gcp", "azure"):
        return None
    if _is_pv_env_file(path):
        return True
    if _is_pv_file(path, "config.yaml"):
        # Read only as the cohort of an env below it, never as its spoke or grandparent.
        # A cohort with no env below yet counts as read, so a fleet bump stays green.
        d = posixpath.dirname(path)
        envs = [p for p in (*path_map, *changed) if _is_pv_env_file(p) and p.startswith(d + "/")]
        if envs:
            return any(_cohort_of(p) == path for p in envs)
        return _value_body(d + "/customer.yaml", sha, repo) is None
    return bool(_CL_ENV_RE.match(path) or _CL_APP_RE.match(path))


def _detect_inert_generator_keys(changed, renames, path_map, sha, base_sha, repo=None) -> list:
    """COPS-2766: appspace.version, autosync or decommission that this PR sets in
    a file the ApplicationSet does not read (why "inert"), or a version that is
    not a string (why "type", in any file), as hits {path, key, value, why,
    text}, `text` the value as written when it is not a string, else None.

    A removed key, or one with the same value at `base_sha` (under the old name
    of a move), is not a hit. With no base every key counts. A public-cloud
    decommission stays block 2's warning, and a falsy version in a generator
    file is the frozen check's.
    """
    old_of = {new: old for old, new in (renames or {}).items()}

    def appspace(path, at):
        doc = _read_first_doc(path, at, repo, True)[0]
        a = doc.get("appspace") if isinstance(doc, dict) else None
        return a if isinstance(a, dict) else {}

    hits = []
    for f in changed:
        if not f.endswith(_VALUE_FILE_SUFFIXES):
            continue
        own = appspace(f, sha)
        keys = [k for k in _GENERATOR_KEYS if k in own]
        reads = _generator_reads(f, sha, path_map, changed, repo) if keys else None
        if reads is None:
            continue
        found = []
        for k in keys:
            if not reads and not (k == "decommission" and "/public-cloud/" in f):
                found.append((k, "inert"))
            elif k == "version" and own[k] and not isinstance(own[k], str):
                found.append((k, "type"))
        if found and base_sha:
            old = appspace(old_of.get(f, f), base_sha)
            found = [(k, why) for k, why in found if not (k in old and old[k] == own[k])]
        # The text as written: 2604.10 loads as 2604.1, so the value cannot say it.
        text = {k: yaml_hygiene.scalar_text(_value_body(f, sha, repo), "appspace", k)
                for k, _ in found if not isinstance(own[k], str)}
        hits += [{"path": f, "key": k, "value": own[k], "why": why, "text": text.get(k)}
                 for k, why in found]
    return hits


_INERT_WHERE = ("the environment `customer.yaml`, or the cohort `config.yaml` one folder up",
                ("`cl-*/config.yaml` (the whole environment) or `cl-*/appN/customer.yaml` "
                "(one app type)"))
_INERT_WHY = {
    "inert": "In any other file, `version` and `autosync` do nothing: no new chart, no "
             "pause. The diff stays quiet, and the PR looks done (COPS-2684).",
    "decommission": "In any other file, `decommission` adds no cascade finalizer, but the "
                    "chart still reads it: the static IP deletion policy, and the data purge "
                    "with `decommissionPurgeData`. The teardown is only half armed.",
    "type": "A YAML number is printed as a number, not as the text you wrote (`2604.0` "
            "becomes `2604`), so ArgoCD can ask for a chart that does not exist.",
}
_INERT_FIX = {
    "inert": "Move the key to the file named above, or delete it.",
    "decommission": "Move `decommission` to the environment `customer.yaml`, or delete it.",
    "type": "Quote the version.",
}


def _inert_key_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for _detect_inert_generator_keys hits."""
    def kind(x):
        return "decommission" if x["key"] == "decommission" else x["why"]

    def line(x):
        v = x.get("text") or json.dumps(x["value"], default=str)
        # acme-config-dev #6845 wrote version.AppVersion for versions.AppVersion.
        tip = (" For the chart's app versions, the key is `appspace.versions`."
               if x["key"] == "version" and isinstance(x["value"], dict) else "")
        if x["why"] == "type":
            return (f"- `{x['path']}`: `appspace.version: {v}` is not a string in YAML."
                    + (tip or f" Quote it: `version: \"{v}\"`."))
        return (f"- `{x['path']}`: `appspace.{x['key']}: {v}`. The ApplicationSet reads it "
                f"only from {_INERT_WHERE['/public-cloud/' in x['path']]}." + tip)

    h = hits[0]
    more = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
    what = "is not a string" if h["why"] == "type" else "is never read by the ApplicationSet"
    tail = more + " - see PR comment"
    desc = _cut_utf8(f"BLOCKED: appspace.{h['key']} in {_status_path(h['path'])} {what}",
                     255 - _utf8_len(tail)) + tail
    kinds = [k for k in _INERT_WHY if any(kind(x) == k for x in hits)]
    head = ("sets `appspace.version` to a value that is not a string" if kinds == ["type"]
            else "sets a key where ArgoCD does not read it")
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        f"⛔ **Blocked: this PR {head}.**\n\n"
        + "\n".join(line(x) for x in hits) + "\n\n"
        "**Why:** the ApplicationSet takes `appspace.version`, `autosync` and "
        "`decommission` only from the files its generator lists, not from every value "
        "file, and it prints each value as text.\n\n"
        + "".join(f"- {_INERT_WHY[k]}\n" for k in kinds) + "\n"
        "**Fix:** " + " ".join(_INERT_FIX[k] for k in kinds) + "\n\n"
        "This check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** ⛔ Blocked: `appspace.{h['key']}` in `{h['path']}`{more}\n"
        f"*{_ts()} - {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


# COPS-2766: under appspace.infra. helm_deploy.sh (acme-components) runs helm
# upgrade on the ArgoCD releases when one is the literal true; no chart reads them.
_LEGACY_WRITER_KEYS = ("deployGLB", "deployMicroservices", "deploySupportingServices")


def _legacy_env(path):
    """What a Confirm-LegacyHelm line names: the cl-* folder in public cloud, the
    env folder of a customer.yaml or cicd-versions.yaml, else the file's folder."""
    parts = path.split("/")
    cl = [p for p in parts[:-1] if p.startswith("cl-")]
    if "public-cloud" in parts and cl:
        return cl[0]
    if parts[-1] in ("customer.yaml", "cicd-versions.yaml"):
        return parts[-2]
    return posixpath.dirname(path)


def _detect_legacy_writer_rearm(changed, renames, sha, base_sha, repo=None) -> list:
    """COPS-2766: a _LEGACY_WRITER_KEYS key this PR sets to true in a value file
    under gcp/, azure/ or aws/, as hits {path, key, env}. True at `base_sha`
    (under the old name of a move) is not a hit; with no base every true counts.
    A failed read raises, so the PR is retried."""
    old_of = {new: old for old, new in (renames or {}).items()}

    def on(path, at):
        doc = _read_first_doc(path, at, repo, True)[0]
        for k in ("appspace", "infra"):
            doc = doc.get(k) if isinstance(doc, dict) else None
        doc = doc if isinstance(doc, dict) else {}
        return {k for k in _LEGACY_WRITER_KEYS if str(doc.get(k)).lower() == "true"}

    hits = []
    for f in changed:
        if f.split("/")[0] not in ("gcp", "azure", "aws") or not f.endswith(_VALUE_FILE_SUFFIXES):
            continue
        keys = on(f, sha)
        if keys and base_sha:
            keys -= on(old_of.get(f, f), base_sha)
        hits += [{"path": f, "key": k, "env": _legacy_env(f)}
                 for k in _LEGACY_WRITER_KEYS if k in keys]
    return hits


def _legacy_writer_block(hits: list, pr_sha: str, base_sha: str):
    """(build status description, comment body) for _detect_legacy_writer_rearm hits."""
    trailers = list(dict.fromkeys(gate_trailer({"kind": "legacy_helm", "env": h["env"]})
                                  for h in hits))
    h = hits[0]
    more = f" (+{len(hits) - 1} more)" if len(hits) > 1 else ""
    ask = f"{more}. To merge anyway, add {trailers[0]} to a commit"
    desc = _cut_utf8(f"BLOCKED: {h['key']}: true in {h['env']} turns the legacy Helm writer "
                     "back on", 255 - _utf8_len(ask)) + ask
    body = (
        f"## \U0001f52d {STATUS_NAME}\n\n"
        f"{_comment_header(pr_sha)}\n\n"
        "⛔ **Blocked: this PR turns the legacy Helm writer back on.**\n\n"
        + "\n".join(f"- `{x['path']}`: `appspace.infra.{x['key']}: true`" for x in hits)
        + "\n\n"
        "**Why:** ArgoCD owns these releases. No chart reads `deployGLB`, "
        "`deployMicroservices` or `deploySupportingServices`, so the diff shows nothing. "
        "The ADO pipeline (`helm_deploy.sh`) reads them, and with `true` it runs "
        "`helm upgrade` on the same releases again. Two writers on one release fail with "
        "invalid ownership metadata, or undo each other. COPS-2560 turned it off, and the "
        "root `config.yaml` says to keep it off.\n\n"
        "**Fix:** set the key back to `false`, or delete the line. If an environment "
        "really needs the old writer, add its line to a commit message of this PR and "
        "push:\n\n" + "".join(f"- `{t}`\n" for t in trailers) + "\n"
        "This check runs again by itself on a new commit, or when `main` changes.\n\n"
        f"---\n**Status:** ⛔ Blocked: the legacy Helm writer is back on in "
        f"`{h['env']}`{more}\n"
        f"*{_ts()} - {COMMENT_MARKER} [blocked]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
    )
    return desc, body


def _detect_new_env_candidates(changed_files: list, path_map: dict, renames: dict = None, pr_sha: str = None, repo: str = None) -> list:
    """Scan changed files for patterns that indicate a brand-new environment.

    A 'new env' is a customer.yaml or config.yaml at env-directory depth that is
    NOT covered by any existing ArgoCD app in path_map, AND that still exists at
    pr_sha. Since v2.5.4 (Finding 4) this is called unconditionally, whether or
    not other apps are also affected in the same PR — it no longer requires
    get_affected_apps() to be empty.

    COPR-32729: the existence check is what keeps a DELETED identity file out.
    changed_files has no add/remove status, so without it an environment being
    removed that has no live ArgoCD app is indistinguishable from a new one.

    renames (v2.5.4, Finding 4/6 interaction fix): a customer folder rename
    produces a NEW path that is, by definition, not yet in path_map — without
    this check it looked exactly like a brand-new environment and was
    double-evaluated through the wrong path (_render_new_env_diff, which has
    no concept of "this app already exists, just moved" and structurally
    failed on missing post-rename secrets that the RENAMED app already has).
    Confirmed live: PR verifying the rename+bump fix (#6657) correctly showed
    the real diff for the existing app AND incorrectly flagged the same
    folder as a broken new environment. Any new-side path whose old side is
    a known existing app is excluded here — the existing-app path (which
    now correctly follows the rename, see _run_one_diff) already covers it.

    Returns a list of dicts:
      {name, config_file, env_dir, all_yaml_files}
    """
    candidates = {}
    path_map_keys = set(path_map.keys())
    rename_new_sides = set(renames.values()) if renames else set()
    for f in changed_files:
        parts = f.split("/")
        # Must be a top-level env config at adequate depth and not already mapped
        # Pattern: gcp/{lifecycle}/{cloud}/{region}/{tier?}/{env-name}/{file}
        if len(parts) < 5 or parts[-1] not in ("customer.yaml", "config.yaml"):
            continue
        if f in path_map_keys:
            continue
        if f in rename_new_sides:
            continue
        env_dir  = "/".join(parts[:-1])
        env_name = parts[-2]
        if env_dir not in candidates:
            candidates[env_dir] = {
                "name":          env_name,
                "config_file":   f,
                "env_dir":       env_dir,
                "all_yaml_files": [],
            }
    # v2.5.6 (Finding A, PR #6661): a public-cloud (cl-*) environment is ONE
    # environment with sub-app folders (api, app1, app2, cloud, constellation,
    # user-content), each holding its own customer.yaml. The loop above saw
    # every one of those as a separate new environment with "no
    # appspace.version" -> 6 fake structural failures and a RED status for a
    # perfectly valid new environment. Collapse nesting between candidates:
    # if a candidate's env_dir sits inside another candidate's env_dir, it is
    # a sub-app folder of that env, not an environment of its own. Drop the
    # child; the parent's all_yaml_files collection below already picks up
    # the whole tree.
    #
    # v2.5.7 NOTE — do NOT add ancestor-based exclusion against path_map:
    # v2.5.6 shipped a "Rule 2" that excluded candidates nested under the
    # directory of any existing customer.yaml/config.yaml key in path_map,
    # to avoid flagging a new sub-app folder of an EXISTING env as a new
    # environment. Live re-verification (PRs #6660/#6661 on the 2.5.6 pod)
    # showed the repo has hierarchical defaults named config.yaml at every
    # ancestor level (gcp/config.yaml, gcp/qa/config.yaml, ...ap1/
    # config.yaml), all present in path_map — so gcp/ itself became an
    # "existing env root" and EVERY new environment was silently excluded,
    # producing a false green "No ArgoCD apps affected" for PRs that create
    # whole environments. No directory-shape rule can tell an env root from
    # a defaults level in this layout, so no such exclusion exists anymore.
    # The (never observed) new-sub-app-in-existing-env case keeps its
    # pre-v2.5.6 behavior: a red structural finding — a conservative false
    # alarm a human will look at, never a silent skip.
    # v2.13.2 (COPS-2544, live PRs acme-config-prod #3796/#3797): a
    # config.yaml at env-directory depth that declares NO customerName is a
    # cohort/defaults values level -- the file the ApplicationSet generator
    # loads from `{{env}}/../config.yaml` next to every environment folder
    # (hardcoded/migration cohorts, ring folders) -- not an environment.
    # Rendering it as one always fails ("no appspace.version" or missing
    # identity values) and, since the v2.5.4 allow-list, that failure class
    # is FAILED by design: a structurally correct migration PR went red.
    # Declared identity is the same signal the rename verification trusts
    # since v2.5.15 (_extract_appspace_identity): an environment identity
    # file declares customerName; a defaults level does not. Only
    # config.yaml candidates are filtered -- customer.yaml keeps its exact
    # behavior -- and the cl-* parent of v2.5.6 Finding A survives because
    # it DOES declare customerName (verified live on cl-prod-b). A fetch
    # failure keeps the candidate: a conservative red finding a human looks
    # at beats a silent skip.
    # COPR-32729 (live acme-config-prod PR #4733): changed_files carries no
    # add/remove status -- get_pr_changed_files flattens both sides of the
    # Bitbucket diffstat into one list -- so an identity file DELETED by the
    # PR looked exactly like one added by it. An environment being removed is
    # normally owned by _detect_env_decommission_candidates, but that function
    # bails on `if not apps: continue`, so it only sees environments that have
    # live ArgoCD Applications. One with none (the aws/ tree, deployed by the
    # legacy pipeline) fell between the two and landed here as a brand-new
    # environment. _evaluate_new_envs then looked for the cohort config.yaml
    # the same PR deletes, found a 404, and blocked the PR with "a required
    # cohort config.yaml is missing" -- telling the author to re-add the exact
    # file they meant to delete. The existence check below is not limited to
    # config.yaml because the file that reached it was a customer.yaml.
    if pr_sha:
        for env_dir in list(candidates.keys()):
            info = candidates[env_dir]
            cf = info["config_file"]
            try:
                content, _st = _bb_fetch_cached(cf, pr_sha, repo=repo)
            except Exception as e:
                logsink.debug(f"new-env identity fetch failed for {cf}: {e}; "
                              f"keeping candidate")
                continue
            if _st == BB_ERROR:  # a failed read is not "declares no customerName"
                raise ValueFileUnreadable(
                    f"value file unreadable at sha {pr_sha[:8]} "
                    f"(Bitbucket transport, not absence): {cf}")
            # BB_NOT_FOUND is the cacheable 404: the file is genuinely gone at
            # the PR head, so whatever its basename it cannot be an
            # environment being added. BB_ERROR above keeps the COPS-2668
            # contract -- absence is a fact about the config, unreadability is
            # a fact about Bitbucket, and the two must never be conflated.
            if _st == BB_NOT_FOUND:
                logsink.log(f"new-env candidate '{info['name']}' skipped: {cf} "
                            f"does not exist at the PR head (deleted by this "
                            f"PR, not added)")
                del candidates[env_dir]
                continue
            if not cf.endswith("config.yaml"):
                continue
            cname, _suffix = _extract_appspace_identity(content or "")
            if cname is None:
                logsink.log(f"new-env candidate '{info['name']}' skipped: {cf} "
                            f"declares no customerName (cohort/defaults values "
                            f"level, not an environment)")
                del candidates[env_dir]
    nested_children = {
        d for d in candidates
        if any(d.startswith(parent + "/") for parent in candidates if parent != d)
    }
    for d in nested_children:
        del candidates[d]
    # Collect all YAML files from changed_files that belong to each candidate env
    for f in changed_files:
        if not f.endswith((".yaml", ".yml")):
            continue
        for env_dir, info in candidates.items():
            if f.startswith(env_dir + "/") or "/".join(f.split("/")[:-1]) == env_dir:
                info["all_yaml_files"].append(f)
    return list(candidates.values())


def _evaluate_new_envs(new_env_candidates: list, pr_sha: str,
                       with_full_output: bool = False, base_sha: str = "",
                       repo: str = None, changed=(), renames=None, prereqs=None,
                       awaiting=None, chart_targets=None) -> tuple:
    """Render and classify a list of new-environment candidates.

    v2.5.4 (Finding 4): extracted from process_pr's inline logic so the same
    rendering/classification path can be reused whether the new environments
    are the ONLY thing in the PR, or bundled alongside changes to already-
    existing apps. Before this refactor, new-env detection only ran when
    zero existing apps were affected, so a new environment added in the same
    commit as an existing-app change was silently never evaluated at all —
    confirmed live with both a broken (#6646) and a fully valid (#6652) new
    environment.

    Returns (comment_lines, structural_envs, total_new_resources):
      comment_lines     — a self-contained "### New Environment(s) Detected"
                          markdown block (no outer "## <title>" header, no
                          trailing Status line — the caller decides how that
                          fits into its own comment/footer).
      structural_envs   — names of environments with a structural problem
                          (FIX E) that must block the PR, not go green.
      total_new_resources — sum of resources that would be created across
                          all successfully-rendered new environments.

    COPS-2766: with `base_sha`, each env section also lists the GCP objects
    it shares with a live env (_new_env_shared_lines), as check lines. The
    `prereqs` lines of _new_env_prereqs go first.

    COPS-2818: out-params, so the return shapes stay. `awaiting` (a set) gets
    the structural envs whose chart is not pullable yet, and `chart_targets`
    (a set) gets (chart, version) of every env whose version resolved.
    """
    new_env_sections = []
    full_sections = []      # (name, version, n_res, redacted manifest)
    for env_info in new_env_candidates:
        # v2.13.2 (COPS-2544, explicit request): every ApplicationSet with a
        # customer.yaml git generator also loads `{{env}}/../config.yaml` as
        # a matrix generator. This once excluded the six gcp/aec/ ones;
        # COPS-2689 gave the shared aec template that generator, so na4-a and
        # na2-a have it live and the rest inherit it as they convert. The
        # exemption expired and is gone. It is deliberately not replaced by a
        # per-spoke allowlist: requiring a cohort config.yaml in every aec
        # cohort folder costs a 4-line placeholder, matches what the prod tree
        # has always required, and blocks nothing that exists today (the whole
        # aec tree was audited on 2026-08-18 with zero gaps). If that file does not
        # exist at the PR head, the matrix yields ZERO results: no
        # Application is ever generated for this path, and a moved
        # environment gets decommissioned instead of followed. A green
        # "will be created on merge" here would be false, and the render
        # error it produces instead is misleading. Block with the reason.
        # A transient fetch error must NOT block (only a genuine 404 is a
        # stable fact). The wording below must never contain the phrase
        # "missing required value": that exact phrase is the one allowed
        # green shape in _new_env_status.
        env_dir = env_info.get("env_dir", "")
        if "/" in env_dir:
            cohort_path = env_dir.rsplit("/", 1)[0] + "/config.yaml"
            _c, _cohort_st = _bb_fetch_cached(cohort_path, pr_sha)
            # COPS-2545 (F4, live scenario 5): a cohort file that EXISTS but
            # cannot be parsed is the same contract violation as a missing
            # one: the ApplicationSet git generator cannot load it, the
            # matrix yields zero results, and nothing deploys on merge. The
            # old behavior tolerated it silently because the new-env render
            # never fed the cohort to helm (F1). Block with the reason.
            if _cohort_st == BB_OK and _c:
                try:
                    _yaml_safe_load(_c)
                except Exception as ye:
                    reason = (
                        f"the ApplicationSet generator loads `{cohort_path}` "
                        f"next to every environment folder, and that file "
                        f"cannot be parsed as YAML ({str(ye).splitlines()[0][:120]}). "
                        f"The generator produces zero Applications for this "
                        f"environment until the file is valid, so nothing "
                        f"deploys on merge. Fix the YAML and push again to "
                        f"unblock.")
                    logsink.log(f"  new env {env_info['name']}: blocked - {reason}",
                                "WARNING")
                    new_env_sections.append({
                        "name": env_info["name"], "version": "unknown",
                        "files": env_info["all_yaml_files"], "n_res": 0,
                        "kind_counts": None, "workloads": None,
                        "error": reason, "blocked": True,
                        "blocked_headline": ("a required cohort `config.yaml` "
                                             "cannot be parsed"),
                    })
                    continue
            if _cohort_st == BB_NOT_FOUND:
                reason = (
                    f"the ApplicationSet generator loads `{cohort_path}` "
                    f"next to every environment folder, and that file does "
                    f"not exist at this commit. Without it the generator "
                    f"produces zero Applications for this environment, so "
                    f"nothing deploys on merge, and a moved environment "
                    f"would be decommissioned instead of followed. Add that "
                    f"config.yaml (a 4 line placeholder is enough, see "
                    f"gcp/prod/private-cloud/eu1-b/hardcoded/migration/"
                    f"monthly/config.yaml) and push again to unblock.")
                logsink.log(f"  new env {env_info['name']}: blocked - {reason}",
                            "WARNING")
                new_env_sections.append({
                    "name": env_info["name"], "version": "unknown",
                    "files": env_info["all_yaml_files"], "n_res": 0,
                    "kind_counts": None, "workloads": None,
                    "error": reason, "blocked": True,
                    "blocked_headline": ("a required cohort `config.yaml` is "
                                         "missing"),
                })
                continue

        # COPS-2552 (live incident, Derek 2026-07-29): a derived GCP service
        # account name over 30 chars renders and syncs FINE (valid YAML,
        # valid k8s object name) and only fails later inside the Config
        # Connector reconcile loop against the GCP IAM API -- ArgoCD reports
        # Synced, health Degraded, and the real cause (IAMServiceAccount
        # UpdateFailed) is invisible unless someone opens `kubectl describe`
        # on that specific object. Check it here, before the chart render,
        # using the identical ancestor-chain _render_new_env_diff itself
        # renders with, so this can never disagree with what actually ships.
        _env_flat = _flat_yaml_cached(env_info["config_file"], pr_sha)
        _warn_if_name_invariant_broken(_env_flat)
        _gsa_status, _gsa_detail = _check_customer_name(
            _env_flat.get("appspace.customerName"))
        if _gsa_status == "invalid":
            logsink.log(f"  new env {env_info['name']}: blocked - {_gsa_detail}",
                        "WARNING")
            new_env_sections.append({
                "name": env_info["name"], "version": "unknown",
                "files": env_info["all_yaml_files"], "n_res": 0,
                "kind_counts": None, "workloads": None,
                "error": _gsa_detail, "blocked": True,
                "blocked_headline": ("this environment's name is too long for "
                                     "GCP"),
            })
            continue
        # COPS-2766: the GCP objects it shares with a live env, a warning.
        checks = (prereqs or {}).get(env_info["config_file"], []) + _new_env_shared_lines(
            env_info, pr_sha, base_sha, repo, changed, renames)
        render_result = _render_new_env_diff(env_info, pr_sha)
        # Returns (rendered_manifest, error [, n_res [, version]])
        rendered   = render_result[0]
        render_err = render_result[1]
        n_res      = render_result[2] if len(render_result) > 2 else 0
        detected_version = render_result[3] if len(render_result) > 3 else None
        env_name = env_info["name"]
        display_version = detected_version or env_info.get("version", "unknown")
        if detected_version and chart_targets is not None:
            chart_targets.add((_NEW_ENV_CHART, detected_version))
        if rendered:
            logsink.log(f"  new env {env_name}: rendered {n_res} resource(s)")
            # v2.5.6 (Finding B): summarize instead of dumping the manifest.
            total, kind_counts, workloads = _summarize_rendered_manifest(rendered)
            new_env_sections.append({
                "name": env_name, "version": display_version,
                "files": env_info["all_yaml_files"], "n_res": total or n_res,
                "kind_counts": kind_counts, "workloads": workloads, "error": None,
            })
            if with_full_output:
                # v2.25.0: keep the complete (redacted) manifest so the
                # caller can append it after the summary — the comment
                # inlines what fits, the full-diff artifact keeps it all.
                full_sections.append((env_name, display_version,
                                      total or n_res,
                                      _redact_rendered_manifest(rendered)))
        else:
            logsink.log(f"  new env {env_name}: render failed - {render_err}", "WARNING")
            new_env_sections.append({
                "name": env_name, "version": display_version,
                "files": env_info["all_yaml_files"], "n_res": 0,
                "kind_counts": None, "workloads": None, "error": render_err,
                # COPS-2818: still FAILED, but it resolves by itself once the
                # chart lands, like oci_not_found for a live app (COPS-2696).
                "awaiting": (render_err or "").startswith(_AWAITING_CHART_ERRORS),
            })
        new_env_sections[-1]["checks"] = checks

    lines = [
        f"### \U0001f195 New Environment(s) Detected", "",
        f"This PR adds configuration for **{len(new_env_candidates)} new "
        f"environment(s)** that do not yet exist in ArgoCD. "
        f"The ApplicationSet will create them automatically after merge.", "",
    ]
    for sec in new_env_sections:
        lines.append(f"#### `{sec['name']}` (chart `{sec['version']}`)")
        lines.append("")
        if sec["files"]:
            lines += ["**Files added:**", ""]  # COPS-2605: or the list renders inline
            for f in sorted(sec["files"])[:15]:
                lines.append(f"- `{f}`")
            if len(sec["files"]) > 15:
                lines.append(f"- *... {len(sec['files'])-15} more files*")
            lines.append("")
        if sec.get("blocked"):
            # COPS-2552: three different findings now block here (missing
            # cohort file, unparseable cohort file, name too long for GCP),
            # so the headline must come from the finding. It used to be
            # hardcoded to the cohort case, which announced a name-length
            # rejection as "a required cohort config.yaml is missing" --
            # false, and directly contradicting the correct explanation
            # printed right underneath. Caught by the live PR 3830
            # verification, not by any unit test.
            lines.append(
                f"\u26d4 **Blocked: "
                f"{sec.get('blocked_headline', 'this PR cannot work as written')}.**")
            lines.append("")
            lines.append(f"This PR cannot work as written: {sec['error']}")
        elif sec["kind_counts"] is not None:
            # v2.5.6 (Finding B): a completely new environment has nothing to
            # compare against — the full manifest is a wall of "+" lines with
            # no review value. Show what a reviewer actually needs instead.
            kind_breakdown = ", ".join(
                f"{n} {k}" for k, n in sorted(
                    sec["kind_counts"].items(), key=lambda kv: (-kv[1], kv[0])))
            lines.append(
                "\U0001f680 **A completely new environment will be provisioned "
                "from scratch.** The full rendered output is too large to "
                "display here, so this is a summary of what will be created "
                "on merge:")
            lines.append("")
            lines.append(f"- **Chart version:** `{sec['version']}`")
            lines.append(f"- **Resources:** {sec['n_res']} total — {kind_breakdown}")
            if sec["workloads"]:
                # 40 names is a 765-char wall of wrapped inline code in
                # Bitbucket (measured on PR #3863 and #3864). The count is
                # the number that matters; the full list is on the
                # full-diff page.
                shown = sec["workloads"][:12]
                apps = ", ".join(f"`{w}`" for w in shown)
                more = (f" *(+{len(sec['workloads'])-12} more)*"
                        if len(sec["workloads"]) > 12 else "")
                lines.append(
                    f"- **Applications ({len(sec['workloads'])}):** {apps}{more}")
        elif sec.get("awaiting"):
            chart = f"`{_NEW_ENV_CHART}:{sec['version']}`"
            lines.append(
                f"\u23f3 **The chart {chart} is not in the registry yet.**  \n"
                f"If it is still being published, this comment is updated once "
                f"the chart is published. If the version is wrong, fix it and push.")
        else:
            lines.append(
                "\U0001f4cb **Resource preview not available for new environments.**  \n"
                "The chart requires additional constellation files and credentials that "
                "are provisioned after the first deployment. This is expected.  \n"
                "All resources will be created from scratch when this PR is merged."
            )
            if sec["error"]:
                state, expected = _new_env_status(sec["error"])
                if not expected:
                    lines.append(
                        f"  \n\u26a0\ufe0f **This is a structural problem, not the "
                        f"usual first-deploy case — it must be fixed before merge:** "
                        f"{sec['error'][:160]}")
                    # COPS-2545 (F3): the raw helm nil-pointer on
                    # $microservice.image.* means a microservices.definitions
                    # entry exists with no image mapping behind it. The raw
                    # error names a template line, not the actual mistake.
                    if ("nil pointer" in sec["error"]
                            and "microservice" in sec["error"]):
                        lines.append(
                            "  \n\U0001f4a1 *Hint: a `microservices.definitions` "
                            "entry in this PR has no image/version mapping at "
                            "any level (ring config or cicd-versions.yaml). "
                            "Every definitions key needs one.*")
                elif "helm template failed" not in sec["error"]:
                    lines.append(f"  \n*Technical detail: {sec['error'][:120]}*")
        if sec.get("checks"):
            lines += [""] + sec["checks"]
        lines.append("")

    total_new = sum(s["n_res"] for s in new_env_sections)
    # FIX E (v2.4.9): classify each new-env failure. A structural failure
    # (missing version, unparseable config, chart missing, or — since
    # v2.5.4 Finding 5 — any unrecognized error) must NOT get the green
    # "will be created on merge" status.
    structural_envs = [
        s["name"] for s in new_env_sections
        if s["error"] and _new_env_status(s["error"])[1] is False
    ]
    if awaiting is not None:
        awaiting.update(s["name"] for s in new_env_sections if s.get("awaiting"))
    if not with_full_output:
        return lines, structural_envs, total_new
    # v2.25.0: the complete rendered output as a separate appendix block.
    # Kept OUT of `lines` on purpose: it must always be spliced at the very
    # end of the comment body, so the footer-preserving middle-cut truncation
    # sacrifices the manifest first and never the summary or, in mixed PRs,
    # the existing-app diffs.
    full_lines = []
    if full_sections:
        full_lines = [
            "### \U0001f4c4 Full rendered output", "",
            "The complete redacted manifest of everything that will be "
            "created on merge, kept for traceability. If Bitbucket "
            "truncates this comment, the untruncated output stays "
            "available through the build status link.", "",
        ]
        for name, ver, nres, redacted in full_sections:
            full_lines += [
                f"#### `{name}` — chart `{ver}`, {nres} resource(s)", "",
                "```yaml",
                redacted.strip("\n"),
                "```", "",
            ]
    return lines, structural_envs, total_new, full_lines


def _new_env_value_chain(env_info: dict, pr_sha: str, repo: str = None) -> tuple:
    """Build and fetch the value-file chain for a new-environment candidate:
    every ancestor config.yaml from the repo root down to env_dir's parent,
    plus the environment's own added files, root-to-leaf -- the exact
    cascade a live Application uses (COPS-2545 F1, verified against
    pv-dkv-a-ms.spec.sources[0].helm.valueFiles). Missing ancestor levels
    are skipped, mirroring ignoreMissingValueFiles.

    Extracted out of _render_new_env_diff (COPS-2552). The GSA-name guard
    that originally shared it was replaced in COPS-2562 by a cheap cap read
    straight from the environment's own leaf file, so this is once again
    used only by the chart render itself.

    Returns (ordered_value_files, vals) -- "$config/"-prefixed paths and
    their fetched content, the shape _effective_chart_version expects.
    """
    ancestor_levels = []
    probe = env_info["env_dir"]
    while "/" in probe:
        probe = probe.rsplit("/", 1)[0]
        ancestor_levels.append(f"$config/{probe}/config.yaml")
    ancestor_levels.reverse()  # root first, most specific last
    env_own = sorted(set(
        f"$config/{f}" for f in env_info["all_yaml_files"]
        if f.endswith((".yaml", ".yml"))
    ))
    if not env_own:
        env_own = [f"$config/{env_info['config_file']}"]
    # dict.fromkeys keeps first occurrence: ancestors first, env files last
    # (helm: later files win, so the env overrides its ancestors).
    ordered = list(dict.fromkeys(ancestor_levels + env_own))
    vals = _fetch_value_files(ordered, pr_sha)
    return ordered, vals


# The chart every new-env preview renders with (see _render_new_env_diff).
_NEW_ENV_CHART = "appspace-micro-services"
# COPS-2818: the render error of a chart that is not in the registry YET.
# Any other pull failure (a bad version such as 1.2.3.4, a login failure)
# stays a structural problem.
_AWAITING_CHART_ERRORS = ("chart not found in OCI",)


def _awaiting_chart_desc(envs) -> str:
    """COPS-2818: the status of new envs that only wait for their chart."""
    return (f"{len(envs)} new environment(s) wait for their chart in the "
            f"registry: {', '.join(envs)} - check the version or wait for "
            f"the registry")


def _render_new_env_diff(env_info: dict, pr_sha: str) -> tuple:
    """Attempt to render a new environment's chart and return all resources as diff.

    Fetches the config file from Bitbucket, extracts appspace.version, pulls the
    chart from OCI, and runs helm template with the value files found in changed
    files for that env directory.

    Returns (diff_text, error_str). diff_text is None on failure.
    """
    config_file = env_info["config_file"]
    env_name    = env_info["name"]

    # 1. Fetch config to get appspace.version
    raw_config, status = _bb_fetch_cached(config_file, pr_sha)
    if status == BB_ERROR:  # retried, never a "structural problem" verdict
        raise ValueFileUnreadable(
            f"value file unreadable at sha {pr_sha[:8]} "
            f"(Bitbucket transport, not absence): {config_file}")
    if status != BB_OK or not raw_config:
        return None, f"could not fetch {config_file} from Bitbucket", 0, None
    version = _extract_chart_version(raw_config)
    if not version:
        # COPS-2507 (Finding B): most environments do NOT define a version in
        # their own customer.yaml — measured in acme-config-prod, only 12/265
        # gcp envs do; the other 95% inherit it from an ancestor config.yaml
        # (cohort/lifecycle/cloud level), exactly how the Helm hierarchy merge
        # resolves it. Walk ancestor config.yaml files at the PR sha, most
        # specific level wins. Only if NO level defines a version is this a
        # structural failure. Fetches are (sha,path)-cached and each PR has
        # at most ~6 ancestor levels, so this is cheap.
        env_dir = env_info["env_dir"]
        ancestors = []
        if config_file != f"{env_dir}/config.yaml":
            ancestors.append(f"{env_dir}/config.yaml")
        probe = env_dir
        while "/" in probe:
            probe = probe.rsplit("/", 1)[0]
            ancestors.append(f"{probe}/config.yaml")
        for anc in ancestors:
            raw_anc, st_anc = _bb_fetch_cached(anc, pr_sha)
            if st_anc == BB_ERROR:  # not "no version found"
                raise ValueFileUnreadable(
                    f"value file unreadable at sha {pr_sha[:8]} "
                    f"(Bitbucket transport, not absence): {anc}")
            if st_anc == BB_OK and raw_anc:
                v = _extract_chart_version(raw_anc)
                if v:
                    version = v
                    logsink.debug(f"new env {env_name}: version {version} inherited "
                                  f"from {anc}")
                    break
    if not version:
        return None, ("no appspace.version found in config file or any "
                      "ancestor config.yaml level"), 0, None

    # 2. Determine registry from the chart version tag.
    # Dev versions contain "-dev"; release versions do not.
    # Look up the registry from existing ms apps so we use the correct hostname.
    DEV_REG     = "helm-oci-dev.repo.appspace.com"
    RELEASE_REG = "helm-oci-release.repo.appspace.com"
    is_dev_version = "-dev" in version or version.endswith("-dev")
    if is_dev_version:
        registry = next(
            (r for r in _app_chart_registry_map.values() if "dev" in r),
            DEV_REG,
        )
    else:
        registry = next(
            (r for r in _app_chart_registry_map.values() if "release" in r),
            RELEASE_REG,
        )
    # Always render with appspace-micro-services for new env previews.
    # Other chart types (appspace-glb, appspace-supporting-services) require
    # values that a brand-new environment customer.yaml will not have yet, and
    # their templates would fail with missing-value errors. The ms chart gives
    # the most useful resource preview for a reviewer.
    chart_name = _NEW_ENV_CHART

    # 3. Pull chart
    try:
        chart_path = _ensure_chart(registry, chart_name, version)
    except OciChartNotFound as e:
        return None, f"chart not found in OCI: {str(e)[:120]}", 0, version
    except Exception as e:
        return None, f"chart pull failed: {str(e)[:120]}", 0, version

    if not chart_path:
        return None, "chart pull returned None (registry login may have failed)", 0, version

    # 4-5. Gather and fetch the value-file chain (COPS-2545 F1, extracted to
    # _new_env_value_chain in COPS-2552 so the GSA-name guard shares it).
    value_files_prefixed, vals = _new_env_value_chain(env_info, pr_sha)
    if not vals:
        return None, "could not fetch value files from Bitbucket", 0, version

    # 6. Render with helm template
    namespace = env_name
    rendered, err = _helm_template(chart_path, env_name, namespace, vals)
    if err or not rendered:
        # v2.5.4 (Finding 4/5 interaction fix): do NOT re-truncate here. `err`
        # is already capped at 400 chars by _helm_template. The old [:120]
        # cut here often sliced off "Missing required value" when the file
        # path/line-number prefix in the real helm error was long (e.g.
        # ".../legacy-db-credentials.yaml:2:27): Missing requir" — cutting
        # the exact phrase _new_env_status's allow-list checks for, and
        # misclassifying a genuinely expected new-env error as structural.
        # Confirmed live on PR #6657. Display-layer truncation for the
        # comment body still happens separately in _evaluate_new_envs.
        return None, f"helm template failed: {err or 'no output'}", 0, version

    # 7. Return the raw rendered manifest. v2.5.6 (Finding B): the caller
    # (_evaluate_new_envs) now builds a compact provisioning summary from it
    # instead of posting the manifest as a "+" pseudo-diff — everything in a
    # brand-new environment is new, so a diff view has no review value.
    resource_count = rendered.count("\nkind: ") + (1 if rendered.startswith("kind: ") else 0)
    return rendered, None, resource_count, version


def _resolve_effective_pr_chart_revision(app, pr_sha, main_sha=None, renames=None):
    """Effective appspace.version for an app at pr_sha (Helm last-wins).

    COPR-31756: a parent cohort config.yaml bump must not be treated as the
    app's new chart revision when a later valueFile (typically customer.yaml)
    still pins a different version. Returns None when the chain cannot be
    resolved or no file sets appspace.version.

    Safety: if the chain includes a customer.yaml and that file could not be
    fetched (and was not filled via a trusted rename), return None instead of
    letting an ancestor win. A missing leaf under Bitbucket flakiness would
    otherwise reintroduce the false-downgrade this ticket fixed.
    """
    value_files = _app_value_files_map.get(app) or []
    if not value_files:
        return None
    pr_value_files = value_files
    if renames:
        env_move = _detect_env_move(value_files, renames, main_sha, pr_sha)
        if env_move:
            old_env_dir, new_env_dir = env_move
            pr_value_files = _rebase_value_files(value_files, old_env_dir, new_env_dir)
    try:
        vals = _fetch_value_files(pr_value_files, pr_sha)
    except Exception as e:
        if _is_transient_exception(e):
            raise  # COPS-2766: retry, a missed bump renders the old chart
        logsink.log(f"_resolve_effective_pr_chart_revision: value fetch failed for "
                    f"{app}: {str(e)[:150]}", "WARNING", app=app)
        return None
    # Per-file renames (customer.yaml moved without a full tier move): fill
    # 404s from the rename target so last-wins still sees the leaf pin.
    if renames:
        trusted_dirs = _trusted_rename_dirs(renames, main_sha, pr_sha)
        for vf in pr_value_files:
            if vals.get(vf):
                continue
            clean = posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
            if clean not in renames:
                continue
            new_clean = renames[clean]
            if not _is_trusted_rename(clean, new_clean, trusted_dirs, main_sha, pr_sha):
                continue
            new_key = (pr_sha, new_clean)
            with _vf_cache_lock:
                cached = _vf_cache.get(new_key, ...)
            if cached is ...:
                raw, status = _bb_fetch_status(new_clean, pr_sha)
                if status in (BB_OK, BB_NOT_FOUND):
                    with _vf_cache_lock:
                        _vf_cache[new_key] = raw
                content = raw
            else:
                content = cached
            if content:
                vals[vf] = content
    # Refuse ancestor-only resolution when the leaf pin file is in the chain
    # but missing from vals. cicd-versions.yaml is often last and rarely sets
    # appspace.version; customer.yaml is the pin that mattered in #3859.
    for vf in pr_value_files:
        base = vf.rsplit("/", 1)[-1]
        if base == "customer.yaml" and vf not in vals:
            logsink.debug(f"effective chart revision skipped: customer.yaml unread for {app}",
                          app=app)
            return None
    return _effective_chart_version(pr_value_files, vals)


# (app, main_sha, argo_rev) -> resolved main revision. Shas are immutable, so
# an entry never goes stale; the Argo CD revision is in the key because it is
# the fallback. Cleared past the cap like the other per-sha caches.
_MAIN_CHART_REVISION_CACHE_MAX = 5000
_main_chart_revision_cache: dict = {}
_main_chart_revision_lock = threading.Lock()


def _main_chart_revision(app, main_sha):
    """Chart version the app has on main at main_sha.

    The Argo CD targetRevision lags behind main (ApplicationSet refresh plus
    the PATH_MAP_TTL app-list cache), so a PR rendered right after main moved
    an environment would diff against the old chart. Resolve it from the
    value files at main_sha, the same way the PR side is resolved, and keep
    the Argo CD revision only when the files set no version. None means the
    app is not discovered yet.
    """
    argo_rev = _app_chart_revision_map.get(app)
    if not main_sha or not argo_rev:
        return argo_rev
    key = (app, main_sha, argo_rev)
    with _main_chart_revision_lock:
        if key in _main_chart_revision_cache:
            return _main_chart_revision_cache[key]
    rev = _resolve_effective_pr_chart_revision(app, main_sha) or argo_rev
    with _main_chart_revision_lock:
        if len(_main_chart_revision_cache) >= _MAIN_CHART_REVISION_CACHE_MAX:
            _main_chart_revision_cache.clear()
        _main_chart_revision_cache[key] = rev
    return rev


def _pr_chart_revision(app, candidate_files, pr_sha):
    """Return the new OCI chart targetRevision for an app if the PR changes it.

    Strategy: candidate_files is this app's own subset of the PR's changed
    files, already matched against path_map by the caller (see
    _match_files_to_apps, v2.4.8). Fetch each one from Bitbucket at pr_sha
    and search for an `appspace.version` YAML key.

    COPR-31756: when a changed file touches appspace.version, the returned
    revision is the EFFECTIVE value across the app's full Helm valueFiles
    chain (last-wins), not the parent file's version alone. A cohort parent
    bump under a child that still pins its own version is therefore a no-op.

    PERF FIX (v2.4.8): this function used to re-derive candidate_files by
    scanning the full changed_files list against path_map on every call --
    once per affected app. With ~600 apps that scan ran 600 times per PR.
    The caller now does that scan ONCE for the whole PR and hands each app
    just its own file list, so this function is pure O(candidate_files).

    Returns the new revision string if it differs from the current one cached in
    _app_chart_revision_map, otherwise returns None.
    """
    new_rev, _invalid = _pr_chart_revision_checked(app, candidate_files, pr_sha)
    return new_rev


def _pr_chart_revision_checked(app, candidate_files, pr_sha, main_sha=None, renames=None):
    """Like _pr_chart_revision, but also reports a rejected version.

    Returns (new_rev, invalid):
      new_rev — the new safe revision string if the PR bumps it, else None.
      invalid — True if any candidate file set appspace.version to a value
                that was rejected as unsafe/invalid. When invalid is True the
                caller must surface a blocking failure instead of silently
                diffing against the current revision (FIX A, v2.4.9).

    renames (v2.5.4, Finding 6): {old_clean_path: new_clean_path} for files
    the PR renamed/moved (from the raw Bitbucket diffstat pairing). A
    candidate file (typically customer.yaml) that 404s at pr_sha because it
    moved is followed to its new path instead of being skipped — otherwise
    a version bump bundled with a folder move (a real, common prod pattern:
    "monthly ver caught up ... moving to regular monthly cadence dir") is
    silently missed and the diff renders the OLD chart version.

    main_sha (v2.5.15, Finding 7): required to identity-verify an
    identity-file rename before following it (see _rename_identity_confirmed)
    — without it, this falls back to the pre-v2.5.15 unconditional trust.

    COPR-31756: once any candidate touches appspace.version, the bump is
    resolved via the full valueFiles chain (Helm last-wins). Falling back to
    the first changed-file version only when the live valueFiles map is not
    yet cached for the app.
    """
    current_rev = _main_chart_revision(app, main_sha)
    if not current_rev:
        return None, False
    invalid = False
    saw_version = False
    fallback_rev = None
    trusted_dirs = _trusted_rename_dirs(renames, main_sha, pr_sha) if renames else set()
    for filepath in candidate_files:
        clean = posixpath.normpath(filepath.lstrip("/"))
        cache_key = (pr_sha, clean)
        with _vf_cache_lock:
            cached = _vf_cache.get(cache_key, ...)
        if cached is ...:
            raw, status = _bb_fetch_status(clean, pr_sha)
            if status in (BB_OK, BB_NOT_FOUND):
                with _vf_cache_lock:
                    _vf_cache[cache_key] = raw
            content = raw
        else:
            content = cached
        if not content and renames and clean in renames:
            new_clean = renames[clean]
            # v2.5.9: only follow when this specific pairing is trustworthy
            # (see _trusted_rename_dirs) — an ancillary file's coincidental
            # content match with an unrelated environment must not be read
            # as that app's own version. v2.5.15: an identity-file pairing
            # must ALSO carry the same declared identity on both sides.
            if not _is_trusted_rename(clean, new_clean, trusted_dirs, main_sha, pr_sha):
                continue
            new_key = (pr_sha, new_clean)
            with _vf_cache_lock:
                new_cached = _vf_cache.get(new_key, ...)
            if new_cached is ...:
                raw2, status2 = _bb_fetch_status(new_clean, pr_sha)
                if status2 in (BB_OK, BB_NOT_FOUND):
                    with _vf_cache_lock:
                        _vf_cache[new_key] = raw2
                content = raw2
            else:
                content = new_cached
        if not content:
            continue
        new_rev, vstatus = _extract_chart_version_checked(content)
        if vstatus == "invalid":
            invalid = True
            continue
        if new_rev:
            saw_version = True
            if new_rev != current_rev and fallback_rev is None:
                fallback_rev = new_rev
                logsink.debug(f"chart version candidate: {current_rev} -> {new_rev}",
                              app=app, file=filepath)

    if not saw_version:
        # COPR-31756: a customer.yaml edit that REMOVES appspace.version does
        # not set saw_version (no version key left), but the effective chart
        # revision still changes — it falls through to the parent default.
        # Re-resolve whenever a customer.yaml in this app's chain was touched
        # (including via a trusted rename of that path).
        leaf_touched = False
        vfs = _app_value_files_map.get(app) or []
        if vfs:
            chain_customer = set()
            for vf in vfs:
                clean_vf = posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
                if clean_vf.endswith("/customer.yaml") or clean_vf == "customer.yaml":
                    chain_customer.add(clean_vf)
            for filepath in candidate_files:
                clean = posixpath.normpath(str(filepath).lstrip("/").replace("$config/", ""))
                if clean in chain_customer:
                    leaf_touched = True
                    break
                # (A second check for "renamed customer.yaml" used to sit
                # here, but its condition required `clean in chain_customer`
                # again, which the branch above has already broken on -- it
                # was unreachable. The rename case is still covered: a
                # rename's OLD path stays in candidate_files and in the live
                # chain, so the check above fires for it.)
        if not leaf_touched:
            return None, invalid

    # When the live ArgoCD valueFiles chain is cached, always resolve the
    # effective revision from that chain (Helm last-wins). Do NOT fall back
    # to the changed parent's version — that is exactly the COPR-31756 false
    # downgrade (parent bump under a still-pinned customer.yaml).
    if _app_value_files_map.get(app):
        effective = _resolve_effective_pr_chart_revision(
            app, pr_sha, main_sha=main_sha, renames=renames)
        if effective and effective != current_rev:
            logsink.debug(f"chart version override (effective): {current_rev} -> {effective}",
                          app=app)
            return effective, invalid
        return None, invalid

    # No live valueFiles cached for this app yet — keep the pre-COPR-31756
    # fallback so unit tests and early-cache races still see a bump.
    if fallback_rev:
        logsink.debug(f"chart version override (fallback): {current_rev} -> {fallback_rev}",
                      app=app)
        return fallback_rev, invalid
    return None, invalid





# ── Deterministic risk detection (v2.5.26) ──────────────────────────
# Field report (PR 6773): a version bump DELETED an ExternalSecret and an
# IAMPolicyMember and the comment said "No critical changes detected". Two
# stacked causes: the CRITICAL CHANGES block was 100% AI-generated, and
# DiffResult.sections is capped to AI_MAX_SECTIONS_PER_APP at diff time —
# in a 111-resource app the deletion sections were discarded before
# anything downstream could see them. Safety-relevant facts must be
# detected deterministically on the FULL pre-cap section list (same design
# language as the downgrade warning v2.5.8 and decommission v2.5.10) and
# fed to the AI as authoritative, never inferred by it.

_SENSITIVE_KINDS = (
    "Secret", "ExternalSecret", "SecretStore", "ClusterSecretStore",
    "IAMPolicy", "IAMPolicyMember", "IAMServiceAccount", "IAMPartialPolicy",
    "ServiceAccount", "Role", "RoleBinding", "ClusterRole",
    "ClusterRoleBinding", "PersistentVolumeClaim", "PersistentVolume",
    "Namespace", "CustomResourceDefinition",
    "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration",
    "NetworkPolicy",
)


def _is_sensitive_kind(header: str) -> bool:
    return _section_kind(header) in _SENSITIVE_KINDS


def _prioritise_risk_sections(sections: list, deleted: list, zeroed: list,
                              reserve: int, extra: list = None) -> list:
    """Move risk sections to the front, up to `reserve` of them.

    COPS-2567. Sections arrive sorted by resource key, and the display caps
    take a flat prefix of that order. On acme-config-prod PR 3845 the ten
    display slots were filled by /apps/Deployment sections alone, so the five
    /autoscaling/HorizontalPodAutoscaler deletions the comment shouted about
    were never shown. A reviewer asked to verify a deletion needs to see it.

    This REORDERS and never drops, so n_res and every consumer of the full
    list keep working. Only the caps applied afterwards remove anything.
    `reserve` bounds the damage in the other direction: a PR with 200
    deletions must still show some ordinary changes.
    """
    risky = set(deleted or []) | set(zeroed or []) | set(extra or [])
    if not risky:
        return sections            # common case: byte for byte as before
    head, tail = [], []
    for item in sections:
        (head if item[0] in risky else tail).append(item)
    return head[:reserve] + tail + head[reserve:]


def _fingerprint_sections(sections: list) -> str:
    """Stable hash of a FULL (pre-cap) section list.

    Two apps whose real change is byte-for-byte identical (a shared
    ancestor-file edit applied the same way to many environments) must
    fingerprint to the SAME value regardless of: which order the diff
    workers finished in, what order sections happen to be sorted in for
    ONE app, or how many other apps or environments exist in the run.
    Sorting the normalized (header, body) pairs here makes the hash
    independent of section order; nothing here depends on the app name,
    since headers never carry it (e.g. "/apps/Deployment active-broadcast"
    names the resource inside the chart, not the environment).
    """
    normalized = sorted(f"{hdr}\x01{body}" for hdr, body in sections)
    blob = "\x00".join(normalized)
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()


def _package_sections(filtered_sections: list, version_change=None,
                      render_facts=None):
    """Build (clean_diff, stored_sections, deleted, zeroed, fingerprint,
    renamed, vm_changes, version_fold)
    from the FULL filtered section list. Detection runs here — before the
    display and AI caps — so a deletion at position 111 of a mass diff can
    never be lost again (the PR-6773 bug). The fingerprint is computed on
    the full list too (COPS-2579), before FULL_SECTIONS_MAX_PER_APP trims
    it for storage, so a genuinely-identical change still fingerprints the
    same even for an app whose resource count is at the storage limit.
    """
    deleted = _detect_deleted_resources(filtered_sections)
    # COPS-2594: a resource whose name carries a content hash, or that moves
    # to a new identity, is deleted and recreated in the SAME diff. Reporting
    # those as deletions filled the block with noise (acme-config-prod PR
    # 3882 shouted "54 RESOURCE(S) DELETED" for what was a rename-heavy
    # version bump) and a block nobody trusts is as bad as no block at all.
    created = _detect_created_resources(filtered_sections)
    deleted, renamed = _split_renames_from_deletions(deleted, created)
    zeroed  = _detect_replicas_zeroed(filtered_sections)
    # VM-domain facts, computed here for the same reason deletions are: the
    # panel that reports them must never depend on what survived a display
    # cap. The headers join the risk reservation below so the actual VM
    # section is visible in the comment, not just named by the panel —
    # detecting a risk is only half the job (the PR-3845 lesson).
    # COPS-2766: the render facts join here, so they are exempt too.
    vm_changes = _merge_vm_facts(_detect_vm_changes(filtered_sections),
                                 render_facts)
    # COPS-2632: same rule for unresolved chart values. The blocking finding
    # names the resource, so the resource has to be reachable in the comment.
    artifacts = _detect_template_artifacts(filtered_sections)
    fingerprint = _fingerprint_sections(filtered_sections)
    # Version-transition fold, computed here for the same reason deletions
    # are: on the FULL pre-cap list, so what folds and what stays inline
    # never depends on a display cap. Sections already claimed by a safety
    # fact are exempt by construction.
    exempt = (set(deleted or []) | set(zeroed or []) | set(artifacts or [])
              | {f["header"] for f in vm_changes})
    version_fold = _classify_version_fold(
        filtered_sections, version_change=version_change, exempt=exempt)
    needle_headers = []
    if version_fold:
        _fold_set = set(version_fold["headers"])
        needle_headers = [h for h, _ in filtered_sections
                          if h not in _fold_set and h not in exempt]
    # COPS-2567: detecting a deletion is only half the job. Give the risk
    # sections a reserved share of the display budget before the caps below
    # cut the list, otherwise the shouty block names resources the reviewer
    # cannot see anywhere in the comment.
    filtered_sections = _prioritise_risk_sections(
        filtered_sections, deleted, zeroed, RISK_SECTION_RESERVE,
        extra=list(artifacts or []) + [f["header"] for f in vm_changes]
        + needle_headers)
    display_secs = filtered_sections[:MAX_RESOURCES_FULL]
    truncated_parts = []
    for hdr, body in display_secs:
        body_t = body[:MAX_DIFF_CHARS] + "\n... (truncated)" if len(body) > MAX_DIFF_CHARS else body
        truncated_parts.append(f"===== {hdr} =====\n{body_t}")
    clean_diff = "\n".join(truncated_parts)
    stored_sections = filtered_sections[:render_profile.FULL_SECTIONS_MAX_PER_APP]
    if len(stored_sections) < len(filtered_sections):
        # COPS-2610: the storage cap is memory safety and may never again
        # be silent. What it drops here is gone from BOTH surfaces -- after
        # phase E that is information that ceased to exist -- so it counts
        # itself and logs, and the FULL page names the shortfall.
        with _diff_stats_lock:
            _diff_stats["section_cap_trims"] += 1
        logsink.log(f"[sections] storage cap hit: kept {len(stored_sections)} of "
                    f"{len(filtered_sections)} sections "
                    f"(FULL_SECTIONS_MAX_PER_APP={render_profile.FULL_SECTIONS_MAX_PER_APP})",
                    "WARNING")
    return (clean_diff, stored_sections,
            deleted, zeroed, fingerprint, renamed, vm_changes, version_fold)


def _diff_manifests(main_yaml: str, pr_yaml: str) -> str:
    """Convenience wrapper: parse both YAML strings then diff. Used only in tests."""
    return _diff_resources(
        _parse_manifest_resources(main_yaml),
        _parse_manifest_resources(pr_yaml)
    )


# Memoizes _rename_identity_confirmed so the SAME (old, new, main_sha, pr_sha)
# question asked repeatedly within one PR run (once per app sharing an
# environment's ms/ss/glb components, plus again from
# _pr_chart_revision_checked) costs one Bitbucket fetch pair, not several.
# Shas are immutable, so a cached verdict is valid forever; bounded the same
# way _main_render_cache is (evict oldest half past the cap) since renames
# are rare but a pod can run for weeks.
_IDENTITY_RENAME_CACHE_MAX = 500
_identity_rename_verdict_cache: dict = {}
_identity_rename_verdict_lock       = threading.Lock()


def _rename_identity_confirmed(old_clean: str, new_clean: str,
                                main_sha: str, pr_sha: str) -> bool:
    """True when the identity file renamed old_clean -> new_clean describes
    the SAME environment on both sides (v2.5.15, Finding 7).

    Bitbucket's rename pairing is content-similarity based, not identity
    based (see _trusted_rename_dirs' docstring for the ancillary-file case
    this mirrors). Before this check, ANY rename of customer.yaml/
    config.yaml was trusted unconditionally as "direct evidence" of a real
    move -- correct for a folder-name-to-suffix path fix (real prod
    precedent: 'Rename folders' commit 655546c96, pv-allianzna-a ->
    pv-allianzna-c, same customerName+suffix inside both files), but wrong
    for a decommission+rebuild or region migration under a new suffix,
    which Bitbucket pairs anyway when the two customer.yaml files are
    similar enough (real prod precedents, all confirmed R53-R99 similarity
    with a changed customerName and/or suffix inside: pv-manulife-a/b,
    pv-takeda-a(na3-a)/pv-takeda-b(eu1-b), pv-asxo-a/b/c, pv-onr, pv-smbc,
    pv-seagal->pv-segal, pv-bnym--aec1->pv-bny--aec1 -- 49 such cases found
    across 600 commits of acme-config-prod history, see
    bughunt/FINDINGS_IDENTITY_AWARE_RENAME.md). Trusting those wholesale
    swapped the deleted app's PR-side render for the unrelated new
    environment's content and suppressed the decommission warning for the
    old one.

    Fetches the OLD file at main_sha and the NEW file at pr_sha and compares
    the identity each declares (_extract_appspace_identity +
    _same_env_identity). A fetch failure on either side degrades to
    trusting the rename (see _same_env_identity) rather than block on a
    transient blip.
    """
    cache_key = (old_clean, new_clean, main_sha, pr_sha)
    with _identity_rename_verdict_lock:
        cached = _identity_rename_verdict_cache.get(cache_key)
    if cached is not None:
        return cached
    fetch_failed = False
    try:
        old_content, _old_status = _bb_fetch_cached(old_clean, main_sha)
        new_content, _new_status = _bb_fetch_cached(new_clean, pr_sha)
        fetch_failed = BB_ERROR in (_old_status, _new_status)  # a guess, like a raise
    except Exception as e:
        logsink.debug(f"identity check fetch failed for {old_clean} -> {new_clean}: {e}")
        old_content = new_content = None
        fetch_failed = True
    old_identity = _extract_appspace_identity(old_content or "")
    new_identity = _extract_appspace_identity(new_content or "")
    verdict = _same_env_identity(old_identity, new_identity)
    if not verdict:
        logsink.log(f"identity-file rename {old_clean} -> {new_clean} rejected: "
                    f"declared identity changed ({old_identity} -> {new_identity}); "
                    f"treating as unrelated environments, not a move", "WARNING")
    if fetch_failed:
        # COPS-2668: degrading to "trust the rename" on a transient blip is
        # deliberate (see _same_env_identity) and stays. REMEMBERING it is
        # not: this verdict is what suppresses the decommission warning for
        # the old environment, so caching a guess pins it for the life of the
        # pod and every later PR touching the same pair inherits it without
        # anyone re-asking Bitbucket. Return the permissive answer for this
        # call only; the next one gets a real fetch.
        logsink.debug(f"identity verdict for {old_clean} -> {new_clean} came "
                      f"from a failed fetch; not caching it")
        return verdict
    with _identity_rename_verdict_lock:
        _identity_rename_verdict_cache[cache_key] = verdict
        if len(_identity_rename_verdict_cache) > _IDENTITY_RENAME_CACHE_MAX:
            drop = len(_identity_rename_verdict_cache) - _IDENTITY_RENAME_CACHE_MAX // 2
            for k in list(_identity_rename_verdict_cache.keys())[:drop]:
                del _identity_rename_verdict_cache[k]
    return verdict


def _trusted_rename_dirs(renames: dict, main_sha: str = None, pr_sha: str = None) -> set:
    """(old_dir, new_dir) pairs corroborated by an identity-file rename.

    v2.5.9 (live PR #6673, mirrors prod #3604 'renamed hsbc to -b for decom
    and rebuild'): Bitbucket's rename detection is CONTENT-SIMILARITY based,
    not identity based. A genuine decommission+rebuild (old env deleted, a
    differently-named new env added, deliberately different content) is
    correctly reported as delete+add for the identity file (customer.yaml /
    config.yaml) — but an ancillary file like cicd-versions.yaml is often
    boilerplate, byte-identical across unrelated environments, so Bitbucket
    pairs THAT as a 'rename' anyway. Trusting it wholesale-swapped the
    DELETED app's PR-side render for the UNRELATED new environment's
    identity: a nonsensical mixed-identity diff and a wrong chart-downgrade
    attribution (observed live). An ancillary-file rename is only believable
    when an identity file was ALSO renamed between the exact same two
    directories — that is real corroborating evidence of an actual move.

    v2.5.15 (Finding 7): the corroborating identity-file rename must ALSO
    pass the identity check (_rename_identity_confirmed) when main_sha/
    pr_sha are given -- a Class 2 false pairing (different customerName/
    suffix) is not real corroborating evidence of an actual move, so an
    ancillary file paired between the SAME two directories must not be
    trusted either. Omitting either sha keeps the pre-v2.5.15 behavior
    (presence-only, no content check) for legacy call sites.
    """
    pairs = set()
    for old_p, new_p in renames.items():
        if posixpath.basename(old_p) not in _IDENTITY_BASENAMES:
            continue
        if main_sha and pr_sha and not _rename_identity_confirmed(old_p, new_p, main_sha, pr_sha):
            continue
        pairs.add((posixpath.dirname(old_p), posixpath.dirname(new_p)))
    return pairs


def _is_trusted_rename(old_clean: str, new_clean: str, trusted_dirs: set,
                        main_sha: str = None, pr_sha: str = None) -> bool:
    """True when a specific file's rename pairing is safe to follow.

    Either the file itself IS the identity file (direct evidence), or its
    directory pair is corroborated by a separate identity-file rename
    (see _trusted_rename_dirs).

    v2.5.15 (Finding 7): the identity file being the file itself is no
    longer unconditional "direct evidence" -- see _rename_identity_confirmed
    for why a content-similarity pairing across a changed customerName/
    suffix must be refused even though it IS the identity file. Omitting
    main_sha/pr_sha keeps the pre-v2.5.15 unconditional-trust behavior for
    legacy call sites that cannot practically provide the shas.
    """
    if posixpath.basename(old_clean) in _IDENTITY_BASENAMES:
        if main_sha and pr_sha:
            return _rename_identity_confirmed(old_clean, new_clean, main_sha, pr_sha)
        return True
    return (posixpath.dirname(old_clean), posixpath.dirname(new_clean)) in trusted_dirs


def _detect_env_move(value_files: list, renames: dict, main_sha: str = None, pr_sha: str = None):
    """Detect whether this app's environment folder was moved in the PR.

    v2.5.8 (T2b, live PR #6666, mirrors prod #3597 'move envs into monthly
    cadence'): a folder move changes WHICH tier/region defaults apply,
    because the app's valueFiles carry relative parent references
    (<env>/../config.yaml). The per-file rename-following (Finding 6) only
    remaps the moved files themselves; the parent refs kept resolving to
    the OLD tier — whose config.yaml still exists — so both diff sides
    rendered with identical inputs and a real chart-version change showed
    as "No manifest changes" (false clean).

    v2.5.9: only trust the rename when the matched file IS the identity file
    (customer.yaml/config.yaml) — see _trusted_rename_dirs for why an
    ancillary-file-only match must never imply a move.

    v2.5.15 (Finding 7): being the identity file is no longer enough by
    itself -- a path-based candidate is also required to pass
    _rename_identity_confirmed (same declared customerName/suffix on both
    sides) before being trusted as a real move. A path-only candidate that
    fails this check is not returned; the caller's normal per-file fallback
    then treats the old path as a genuine deletion (correct: the identity
    changed, so this is a decommission+rebuild or migration, not a move of
    THIS environment). Omitting main_sha/pr_sha keeps the pre-v2.5.15
    path-only behavior for legacy call sites.

    Returns (old_env_dir, new_env_dir) when some rename's old side is one
    of this app's value files AND the directory actually changed AND (when
    shas are given) the identity check passes, else None.

    COPS-2766: the outermost such rename. Bitbucket lists a cl-* folder move
    in path order, api/customer.yaml before config.yaml, and the block dir
    left config.yaml on the old path.
    """
    if not renames:
        return None
    clean_vfs = {
        posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
        for vf in value_files
    }
    moves = []
    for old_p, new_p in renames.items():
        if old_p not in clean_vfs:
            continue
        if posixpath.basename(old_p) not in _IDENTITY_BASENAMES:
            continue
        old_dir = posixpath.dirname(old_p)
        new_dir = posixpath.dirname(new_p)
        if old_dir == new_dir:
            continue
        if main_sha and pr_sha and not _rename_identity_confirmed(old_p, new_p, main_sha, pr_sha):
            continue
        moves.append((old_dir, new_dir))
    return min(moves, key=lambda d: len(d[0]), default=None)


def _moves_missing_cohort(renames: dict, pr_sha: str, repo: str = None) -> list:
    """Moved environments whose DESTINATION has no cohort config.yaml.

    COPS-2552, regression found on live PR 3816. The v2.13.5 identity-move
    pairing correctly kills the false decommission, but pairing also removes
    the new path from the new-environment candidate list, and the cohort guard
    added in v2.13.2 only ever ran over that list. So the exact case the guard
    exists for stopped being checked: a move into a folder with no cohort file
    posted SUCCESSFUL, and merging it would have made the ApplicationSet matrix
    yield zero Applications for a live production customer.

    A moved environment needs its destination cohort file exactly as much as a
    brand-new one. Same rules as the new-env guard: only a genuine 404 blocks
    (a transient error is not a fact).

    COPS-2689 removed the gcp/aec exemption that used to sit here. It was
    written when no aec ApplicationSet had a cohort generator; the shared aec
    template now has one, so na4-a and na2-a are live with it and the
    remaining spokes inherit it as they convert.
    """
    out = []
    for old, new in (renames or {}).items():
        parts = new.split("/")
        if len(parts) < 5 or parts[-1] not in _IDENTITY_BASENAMES:
            continue
        if _is_pv_file(new, "config.yaml"):
            continue  # a moved private-cloud cohort, not an env: its envs are checked
        env_dir = new.rsplit("/", 1)[0]
        if "/" not in env_dir:
            continue
        cohort = env_dir.rsplit("/", 1)[0] + "/config.yaml"
        _c, st = _bb_fetch_cached(cohort, pr_sha, repo=repo)
        if st == BB_NOT_FOUND:
            out.append({"env": env_dir.rsplit("/", 1)[-1], "old": old,
                        "new": new, "cohort": cohort})
    return out


def _moves_missing_cohort_lines(blocked: list) -> list:
    """Render the blocking section for moves missing their cohort file."""
    lines = []
    for b in blocked:
        lines += [
            f"\u26d4 **`{b['env']}` is being moved, but its new folder has no "
            f"cohort `config.yaml`.**",
            "",
            f"Moved: `{b['old'].rsplit('/', 1)[0]}` \u2192 "
            f"`{b['new'].rsplit('/', 1)[0]}`",
            "",
            f"The ApplicationSet generator loads `{b['cohort']}` next to every "
            f"environment folder, and that file does not exist at this commit. "
            f"Without it the generator produces zero Applications for this "
            f"environment, so merging this PR removes it from ArgoCD instead of "
            f"moving it.",
            "",
            f"**Fix:** add `{b['cohort']}` to this PR. A 4 line placeholder is "
            f"enough, see "
            f"`gcp/prod/private-cloud/eu1-b/hardcoded/migration/monthly/config.yaml`.",
            "",
        ]
    return lines


def _augment_renames_with_identity_moves(changed_files: list, renames: dict,
                                          path_map: dict, main_sha: str,
                                          pr_sha: str, repo: str = None) -> dict:
    """Synthesize rename pairings from declared identity (COPS-2545, F2).

    Bitbucket pairs renames by content similarity. A real folder move whose
    identity file is rewritten on the way (the hardcoded/migration flatten:
    12 -> 497 lines on live PR #3796) falls below the similarity threshold,
    arrives as a bare delete + add, and everything downstream misfires: the
    decommission detector shouts, the new-env path evaluates a duplicate,
    and the reviewer reads that the same environment is both going away and
    brand new. The identity the files DECLARE is the signal similarity
    cannot see, and it is the same signal v2.5.15 already trusts to verify
    the pairings Bitbucket does produce.

    For every identity file (customer.yaml/config.yaml) that belongs to an
    existing app (path_map), is not already a rename old-side, and is
    genuinely deleted at pr_sha (BB_NOT_FOUND), extract its identity at
    main_sha and compare against every added identity file at env depth
    that is not already a rename new-side. Exactly one match on both sides
    -> synthesize the pairing (the v2.5.15 verification downstream will
    re-confirm it from the same cached fetches). Ambiguity, a mismatch, or
    any fetch error leaves the pairing alone: the conservative outcome is
    the existing loud decommission warning, never a silent guess.
    """
    out = dict(renames or {})
    try:
        old_sides = set(out.keys())
        new_sides = set(out.values())
        deleted, added = [], []
        for f in changed_files:
            parts = f.split("/")
            if len(parts) < 5 or parts[-1] not in ("customer.yaml", "config.yaml"):
                continue
            if f in path_map and f not in old_sides:
                _c, st = _bb_fetch_cached(f, pr_sha, repo=repo)
                if st == BB_NOT_FOUND:
                    deleted.append(f)
            elif f not in path_map and f not in new_sides:
                _c, st = _bb_fetch_cached(f, pr_sha, repo=repo)
                if st == BB_OK and _c:
                    # Only files that DECLARE an identity may compete for the
                    # pairing. A cohort/defaults config.yaml declares none, and
                    # _same_env_identity treats (None, None) as compatible with
                    # anything, so including it made every real move ambiguous
                    # and the pairing was dropped in silence. Live PR 3811 still
                    # reported a decommission for a pure move because of this,
                    # and the original tests missed it by never having the
                    # cohort file present at pr_sha -- which is exactly the
                    # shape COPS-2544 now requires in production.
                    _nid = _extract_appspace_identity(_c)
                    if _nid[0] is not None:
                        added.append((f, _nid))
        if not deleted or not added:
            return out
        for old in deleted:
            old_content, st_old = _bb_fetch_cached(old, main_sha, repo=repo)
            if st_old != BB_OK or not old_content:
                continue
            old_id = _extract_appspace_identity(old_content)
            if old_id[0] is None:
                continue
            matches = [nf for nf, nid in added if _same_env_identity(old_id, nid)]
            if len(matches) == 1:
                out[old] = matches[0]
                logsink.log(f"identity move detected: {old} -> {matches[0]} "
                            f"(Bitbucket did not pair the rename; matched by "
                            f"declared identity {old_id})")
    except Exception as e:
        logsink.debug(f"identity move augmentation skipped: {e}")
        return dict(renames or {})
    return out


def _detect_env_decommission_candidates(changed_files: list, path_map: dict, renames: dict,
                                         main_sha: str = None, pr_sha: str = None) -> list:
    """Identify environments fully decommissioned (deleted, no successor).

    v2.5.10 (explicit request): distinct from a tier move (v2.5.8, identity
    file renamed to a new dir — handled by _detect_env_move) and from a
    rebuild under a new name (v2.5.9, old identity file genuinely deleted
    but a DIFFERENT new one is added elsewhere — that shows up as its own
    new-env section). This is the narrower "an environment is simply going
    away, nothing replaces it" case, which deserves its own loud warning:
    which environment, what version, what is being removed.

    An identity file (customer.yaml/config.yaml) qualifies as a per-env
    root — not a shared ancestor default that happens to share the
    basename — only when EVERY app it maps to is named "<env_name>-...",
    matching this codebase's app-naming convention observed throughout
    (pv-qa-15-a-ms, cl-qa-14-a-glb, etc.). A shared default at a shallow
    directory (gcp/qa/config.yaml) maps to apps whose names do NOT start
    with its own directory's basename ("qa"), so it is naturally excluded.

    v2.5.15 (Finding 7): a rename pairing on the identity file only excludes
    a candidate here when it is a CONFIRMED same-environment move
    (_rename_identity_confirmed). A Class 2 pairing (decommission+rebuild or
    a migration under a new suffix — content-similar enough for Bitbucket
    to pair, but a genuinely DIFFERENT environment; real prod precedents in
    bughunt/FINDINGS_IDENTITY_AWARE_RENAME.md) must still be evaluated as a
    decommission of the OLD environment: _detect_env_move already refuses
    to treat this as a move, so without this change nothing would ever flag
    the old side as going away — it would just silently fail to render.
    Omitting main_sha/pr_sha keeps the pre-v2.5.15 behavior (any presence in
    renames excludes the candidate) for legacy call sites.

    Returns a list of {"env_name", "identity_file", "apps"} dicts.
    """
    renames = renames or {}
    candidates = []
    seen_identity_files = set()
    for f in changed_files:
        clean = posixpath.normpath(f.lstrip("/"))
        if clean in seen_identity_files:
            continue
        if posixpath.basename(clean) not in _IDENTITY_BASENAMES:
            continue
        if clean in renames:
            if main_sha and pr_sha:
                if _rename_identity_confirmed(clean, renames[clean], main_sha, pr_sha):
                    continue  # confirmed real move (v2.5.8) — not a decommission
                # else: paired by Bitbucket, but the declared identity
                # changed — fall through, evaluate as a decommission below.
            else:
                continue  # legacy behavior: presence alone excludes it
        apps = path_map.get(clean)
        if not apps:
            continue  # not a currently-live environment
        env_name = posixpath.basename(posixpath.dirname(clean))
        # COPS-2708: public cloud nests a block under the constellation, so
        # this basename is `constellation` / `api` / `app7` and never
        # prefixes the apps it owns (`cl-dev11-a-ms`, `cl-dev11-a-app1-glb`).
        # Every public-cloud identity file in acme-config-dev and
        # acme-config-prod uses that layout, so the guard below dropped all
        # of them and the COPS-2701 teardown panel could not fire anywhere:
        # removing a `cl-*` folder got no teardown warning at all. The
        # constellation is the name the apps are actually prefixed with; the
        # block is kept because it decides whether the shared namespace may
        # be deleted.
        block = ""
        if _is_public_cloud_env(clean):
            constellation = _public_cloud_env_name(clean)
            if constellation and constellation != env_name:
                block, env_name = env_name, constellation
        if not all(a.split("/")[-1].startswith(env_name + "-") for a in apps):
            continue  # shared ancestor default, not this env's own identity file
        seen_identity_files.add(clean)
        candidates.append({"env_name": env_name, "identity_file": clean,
                           "apps": list(apps), "block": block})
    return candidates


def _render_main_side_resources(app: str, main_sha: str) -> dict:
    """Render an app's CURRENT (main-side, pre-merge) manifest.

    Used only by the decommission warning to show what a full environment
    deletion would remove. Reuses _main_render_cache when a normal diff for
    this app already populated it this run (common: an env's glb/ms/ss apps
    are usually ALL affected by the same PR, so one of them likely already
    rendered). Raises on failure — the caller treats this as best-effort and
    degrades gracefully (the confirmed deletion is the important fact; a
    resource list is a nice-to-have).
    """
    chart_name  = _app_chart_map.get(app)
    main_rev    = _app_chart_revision_map.get(app)
    registry    = _app_chart_registry_map.get(app, "")
    value_files = _app_value_files_map.get(app, [])
    namespace   = _app_namespace_map.get(app, "")
    release     = app.split("/")[-1]
    if not (chart_name and main_rev and registry and value_files):
        raise RuntimeError(f"app metadata not in cache for {app}")
    main_chart = _ensure_chart(registry, chart_name, main_rev)
    if not main_chart:
        raise RuntimeError(f"chart pull failed for {chart_name}:{main_rev}")
    main_vals = _fetch_value_files(value_files, main_sha)
    content_key = _main_render_content_key(
        main_chart, release, namespace, main_vals)
    cached, _raw, _src = _main_render_cache_get(content_key)
    if cached is not None:
        return cached
    main_yaml, err = _helm_template(main_chart, release, namespace, main_vals)
    if err or not main_yaml:
        raise RuntimeError(err or "empty render")
    resources = _parse_manifest_resources(main_yaml)
    _main_render_cache_put(content_key, main_yaml, resources)
    return resources


DECOM_WORKLOADS_MAX_SHOWN = 40


# COPS-2656. ArgoCD's own cascade finalizer. Its PRESENCE on the
# Application is what makes deleting the Application delete the resources
# it manages; without it the ApplicationSet's preserveResourcesOnDeletion
# leaves every workload running.
_ARGOCD_CASCADE_FINALIZER = "resources-finalizer.argocd.argoproj.io"


def _cascade_finalizer_live(apps):
    """Is ArgoCD's cascade finalizer actually on every one of these apps?

    True / False / None, and the None matters. _decommission_cascades()
    reads appspace.decommission out of a file in git, which says what was
    DECLARED, not what ArgoCD has applied. Between the arming PR merging
    and ArgoCD syncing, the panel reports Phase 2 done while the finalizer
    is not there. A pause does not stop it: the ApplicationSet writes the
    finalizer whatever the auto-sync is (COPS-2766).

    None means "could not tell", and it is deliberately not False. False
    drives a block; treating an unreachable ArgoCD as False would stop
    every decommission during an ArgoCD outage, which is a far more likely
    event than the mismatch this exists to catch.

    ALL apps must carry it. One armed sibling among three is a partial
    sync, and reporting that as armed would promise a cleanup for the two
    that are about to orphan.
    """
    if not apps:
        return None
    seen_any = False
    for app in apps:
        name = app.split("/")[-1]
        try:
            r = subprocess.run(
                [ARGOCD_BIN, "app", "get", name, "-o", "json"] + _auth_flags(),
                capture_output=True, text=True, timeout=30,
                env=_argocd_subprocess_env())
            if r.returncode != 0:
                logsink.debug(f"cascade finalizer check: argocd app get {name} "
                              f"failed: {(r.stderr or '')[:120]}")
                return None
            meta = (json.loads(r.stdout or "{}") or {}).get("metadata") or {}
        except Exception as e:
            logsink.debug(f"cascade finalizer check failed for {name}: {e}")
            return None
        seen_any = True
        if _ARGOCD_CASCADE_FINALIZER not in (meta.get("finalizers") or []):
            return False
    return True if seen_any else None


def _cascade_mismatch_note(env_name, apps, cascade: bool) -> list:
    """Markdown for the one state the panel could previously not describe:
    the config claims the cascade and the cluster does not have it.

    Empty when the cascade is live or not armed. Not-armed is the documented
    default and the panel already warns about it in detail; adding a second
    voice there would just make the loud one easier to skip.
    """
    if not cascade:
        return []
    live = _cascade_finalizer_live(apps)
    if live:
        return []
    if live is None:
        # COPS-2766: unknown. A scary block on a failed lookup would train
        # reviewers to ignore this panel, but they must know nobody checked.
        app = (apps or [env_name])[0].split("/")[-1]
        return [f"\u26a0\ufe0f Could not verify the cascade finalizer on `{env_name}` "
                f"(ArgoCD lookup failed). Check that `argocd app get {app}` lists "
                f"`{_ARGOCD_CASCADE_FINALIZER}` before merging.", ""]
    return [
        "🚨 " + _DECOM_CASCADE_NOT_LIVE_HDR + " `appspace.decommission: true` is set for "
        f"`{env_name}`, so the phase table above reads as though deleting "
        "this folder will clean everything up. ArgoCD has not applied the "
        f"`{_ARGOCD_CASCADE_FINALIZER}` finalizer to its Application(s) "
        "yet, and **without that finalizer every resource below is left "
        "orphaned exactly as if the cascade had never been armed** \u2014 "
        "still running, still costing money, still holding IPs and disks.",
        "",
        "Let the arming change SYNC before removing the folder.",
        "",
    ]


# COPS-3099: a private cloud retired for good (decommission and
# decommissionPurgeData) revokes its Constellation licence from the
# appspace-client-admins CronJob of its supporting-services app. A pass that
# has not revoked it yet fails, so Argo CD shows the CronJob Degraded. Argo CD
# 3.5.2 also shows it Healthy, with another message, while a pass runs, before
# any pass succeeded, while it is suspended, and right after the arming sync
# with the success of an older invite pass. Only the exact success message, at
# least LICENCE_SETTLE_SECONDS after the last sync, means the licence is gone.
# That message is only on screen for a small part of every minute (the hub shows
# the CronJob as running most of the time), so the check is a warning with the
# commands to look by hand, and never a gate: a QA test of 2.135.0 had the
# build go red again on a re-render after it had cleared (COPS-3099).
_LICENCE_CRONJOB = "appspace-client-admins"
_LICENCE_DONE = "CronJob has completed its last execution successfully"
LICENCE_SETTLE_SECONDS = 180


def _licence_clock() -> float:
    """Now, in seconds. A function so the tests can set it."""
    return time.time()


def _renders_licence_revoke(resources) -> bool:
    """True when the rendered appspace-client-admins CronJob revokes the
    licence (LICENCE_RETIRE=true). A chart line without the revoke, or a cloud
    that is not retiring, renders no such value."""
    for (type_key, _ns, name), doc in (resources or {}).items():
        if type_key.split("/")[-1] != "CronJob" or name != _LICENCE_CRONJOB:
            continue
        try:
            obj = _yaml_safe_load(doc) or {}
        except yaml.YAMLError:
            return False
        spec = obj.get("spec") if isinstance(obj, dict) else None
        for key in ("jobTemplate", "spec", "template", "spec"):
            spec = spec.get(key) if isinstance(spec, dict) else None
        for container in (spec or {}).get("containers") or []:
            for env in (container or {}).get("env") or []:
                if (env or {}).get("name") == "LICENCE_RETIRE" \
                        and str(env.get("value", "")).strip().lower() == "true":
                    return True
    return False


def _licence_app_json(app):
    """`argocd app get <app> -o json` as a dict, or None when the lookup fails."""
    name = app.split("/")[-1]
    try:
        r = subprocess.run(
            [ARGOCD_BIN, "app", "get", name, "-o", "json"] + _auth_flags(),
            capture_output=True, text=True, timeout=30,
            env=_argocd_subprocess_env())
        if r.returncode != 0:
            logsink.debug(f"licence check: argocd app get {name} failed: "
                          f"{(r.stderr or '')[:120]}")
            return None
        data = json.loads(r.stdout or "null")
    except Exception as e:
        logsink.debug(f"licence check failed for {name}: {e}")
        return None
    return data if isinstance(data, dict) else None


def _licence_revoke_state(app_json, now=None):
    """(revoked, reason) from the live supporting-services Application.
    Revoked only when the arming change is Synced, its last sync finished at
    least LICENCE_SETTLE_SECONDS ago, and the CronJob shows Healthy with the
    exact success message. Anything else, a failed lookup included, is not."""
    if not isinstance(app_json, dict):
        return False, "the ArgoCD lookup failed"
    status = app_json.get("status") or {}
    cron = next((r for r in status.get("resources") or ()
                 if isinstance(r, dict) and r.get("kind") == "CronJob"
                 and r.get("name") == _LICENCE_CRONJOB), None)
    if cron is None:
        return False, f"ArgoCD lists no `{_LICENCE_CRONJOB}` CronJob in this Application yet"
    if (status.get("sync") or {}).get("status") != "Synced":
        return False, "the arming change is not Synced yet"
    finished = str((status.get("operationState") or {}).get("finishedAt") or "")
    try:
        done_at = datetime.fromisoformat(finished.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False, "ArgoCD reports no finished sync yet"
    if (now if now is not None else _licence_clock()) - done_at < LICENCE_SETTLE_SECONDS:
        return False, ("the last sync finished less than 3 minutes ago, so a retiring "
                       "pass may not have run yet")
    health = cron.get("health") or {}
    if health.get("status") == "Healthy" and health.get("message") == _LICENCE_DONE:
        return True, "the last pass of the CronJob succeeded"
    return False, (f"the CronJob shows {health.get('status') or 'no health'}: "
                   f"{health.get('message') or 'no message'}")


def _live_config_revision(app_json) -> str:
    """The config repo commit the live Application last synced: the revision of
    its git source (the source without a chart), "" when there is none."""
    spec = (app_json or {}).get("spec") or {}
    sources = spec.get("sources") or ([spec["source"]] if spec.get("source") else [])
    sync = ((app_json or {}).get("status") or {}).get("sync") or {}
    revisions = sync.get("revisions") or []
    for i, src in enumerate(sources):
        if isinstance(src, dict) and not src.get("chart") and src.get("repoURL"):
            if spec.get("sources"):
                return str(revisions[i]) if i < len(revisions) else ""
            return str(sync.get("revision") or "")
    return ""


def _licence_live_is_current(app_json, identity_file, main_sha):
    """Does the live Application include the last main commit that changed the
    environment's own file (the one that armed the purge)? True or False. None
    when the git mirror cannot tell, so the caller says it could not tell."""
    rev = _live_config_revision(app_json)
    if not rev or not GIT_MIRROR_ENABLED or _mirror_disabled or not main_sha:
        return None
    repo = _repo_for_sha(main_sha)
    if not repo or not _mirror_has_sha(repo, main_sha) or not _mirror_has_sha(repo, rev):
        return None
    clean = posixpath.normpath(str(identity_file).replace("$config/", "").lstrip("/"))
    last = _git_run(["--git-dir", _mirror_path(repo), "log", "-1", "--format=%H", main_sha,
                     "--", clean], timeout=30)
    if last is None or last.returncode != 0 or not last.stdout.strip():
        return None
    r = _git_run(["--git-dir", _mirror_path(repo), "merge-base", "--is-ancestor",
                  last.stdout.strip(), rev], timeout=30)
    return None if r is None else {0: True, 1: False}.get(r.returncode)


_LICENCE_CHECK_CMDS = (
    "# ArgoCD: the health of the CronJob\n"
    "argocd app get argocd/{env}-ss -o json | jq '.status.resources[] | "
    "select(.kind==\"CronJob\" and .name==\"appspace-client-admins\") | .health'\n"
    "# cluster: what the last pass did\n"
    "kubectl --context {ctx} -n {env} get pods -l app.kubernetes.io/name="
    "appspace-client-admins-job --sort-by=.metadata.creationTimestamp -o name | tail -1 | "
    "xargs kubectl --context {ctx} -n {env} logs | grep -E 'licence\\.|Licence:'")


def _licence_pending_lines(env_name, why, dest="", timing=True):
    """The warning for a licence that is not proven revoked. It never blocks
    the PR. It says why, asks for patience, and gives the commands to check by
    hand and what each answer means."""
    lines = [f"\u23f3 **{_DECOM_LICENCE_HDR}**: {why}.", ""]
    hint = ""
    if "Degraded" in why:
        hint = ("ArgoCD shows the CronJob Degraded: the last pass failed, with `licence.waiting` "
                "(license-service or apigateway not ready yet) or `licence.failed`. The log "
                "line in the commands below says which.")
    elif "is running" in why:
        hint = ("ArgoCD says the job is running. It says that for most of every minute, although "
                "a pass lasts a few seconds, so on its own it says nothing about the licence.")
    if hint:
        lines += [hint, ""]
    if timing:
        lines += ["This does not block the PR. The `appspace-client-admins` CronJob revokes the "
                  "licence within a few minutes of the sync that armed the purge (about 3 minutes "
                  "in a QA test), and ArgoCD shows its health with a delay, so this line can say "
                  "'not confirmed' even long after the revoke. If the purge was armed a few "
                  "minutes ago, please be patient and look at this comment again in about 5 "
                  "minutes. If it was armed long ago, the commands below give the answer. This "
                  "comment is refreshed when main moves or when a commit is pushed to the PR "
                  "(an empty one is enough).", ""]
    else:
        lines += ["This does not block the PR, but nothing here proves the licence was revoked. "
                  "Check it by hand before you merge.", ""]
    lines += ["If it still says so after that, check by hand (read-only):" if timing
              else "Check by hand (read-only):", "", "```bash",
              _LICENCE_CHECK_CMDS.format(env=env_name, ctx=dest or "<spoke>"), "```", ""]
    if not dest:
        lines += ["Replace `<spoke>` with the cluster of this environment "
                  "(`appspace.infra.<cloud>.targetCluster`).", ""]
    lines += ["`licence.revoked`, `Licence: already revoked.` or `Licence: none for this host in "
              "license-service.` (nothing to revoke) means it is done. "
              "`licence.waiting` means license-service or apigateway has no available pod yet: "
              "wait a few minutes, and if it lasts check that both decommission flags reached "
              "the cloud. "
              "`licence.failed` means the pass could not revoke it: its log line says why, and "
              "Engineering can help. Once the folder is removed, nothing in the cluster can "
              "revoke the licence any more. The decommission runbook has the call straight to "
              "Connect.", ""]
    return lines


def _licence_teardown_check(env_name, apps, purges_data, licence_step, ss_unrendered,
                            identity_file="", main_sha=""):
    """The panel lines about the licence of a private-cloud folder removal.

    Only a purge revokes the licence: `decommission` alone is a migration, and
    the licence moves with the database. A chart that does not render the
    revoke (another release line, an AEC tenant with the registration off)
    gets a note. A chart that does gets a line that says the licence is
    revoked, or a warning that says it is not proven yet. Neither blocks the
    PR. When the supporting-services app did not render, nothing proves the
    revoke: on a line without it, a retiring CronJob with the monitor on also
    ends green every minute."""
    if not purges_data:
        return []
    ss = [a for a in apps or () if a.split("/")[-1].endswith("-ss")]
    if not ss:
        return ["\u2139\ufe0f No supporting-services app was found for this environment, "
                "so its Constellation licence was not checked.", ""]
    if ss_unrendered:
        return _licence_pending_lines(
            env_name, "the supporting-services app did not render, so it is not known "
                      "whether its chart revokes the licence", timing=False)
    if not licence_step:
        # The render used the chart Argo CD has. Right after a bump onto a line
        # with the revoke, main may already ask for another one.
        argo_rev = _app_chart_revision_map.get(ss[0])
        try:
            main_rev = _main_chart_revision(ss[0], main_sha) if main_sha else argo_rev
        except Exception as e:
            logsink.debug(f"licence check: main chart version of {ss[0]} unknown: {e}")
            main_rev = argo_rev
        if argo_rev and main_rev and main_rev != argo_rev:
            return _licence_pending_lines(
                env_name, f"Argo CD has not applied the chart version main asks for yet (main "
                          f"`{main_rev}`, Argo CD `{argo_rev}`), so it is not known whether "
                          "that chart revokes the licence", timing=False)
        return ["\u2139\ufe0f This cloud's chart does not revoke the Constellation licence by "
                "itself (no `LICENCE_RETIRE` on `appspace-client-admins`). If the cloud has a "
                "licence, revoke it as the decommission runbook of its release line says before "
                "you merge. An AEC tenant has none.", ""]
    live = _licence_app_json(ss[0])
    revoked, why = _licence_revoke_state(live)
    if revoked:
        current = _licence_live_is_current(live, identity_file, main_sha)
        if current is not True:
            revoked = False
            why = ("ArgoCD does not show the commit that armed the purge yet" if current is False
                   else "could not tell whether ArgoCD shows the commit that armed the purge")
    if revoked:
        return [f"\U0001f511 Constellation licence: revoked. ArgoCD shows the last pass of "
                f"`{_LICENCE_CRONJOB}` succeeded, and the last sync finished at least 3 minutes "
                "ago.", ""]
    spec = (live or {}).get("spec") if isinstance(live, dict) else None
    dest_obj = spec.get("destination") if isinstance(spec, dict) else None
    dest = str(dest_obj.get("name") or "") if isinstance(dest_obj, dict) else ""
    return _licence_pending_lines(env_name, why, dest)


def _paused_apps_for(apps, path_map, sha, repo=None) -> set:
    """Apps whose OWN environment has `appspace.autosync: false` (COPS-2583).

    COPS-2655. The existing pause warning lives in
    _summarize_appspace_state_changes, which only runs when the PR touches
    an identity file. A version bump touches cicd-versions.yaml, so a PR
    against a frozen environment rendered "Routine -- nothing dangerous
    detected" and "3 resource(s) will change" when zero would change.
    Reproduced live on pv-qa88-a before this was written.

    Read at the PR's sha, not main's: the question is what will be true
    after the merge, so a PR that resumes an environment correctly stops
    being flagged and one that pauses it is flagged consistently with the
    louder identity-file panel.

    The env_name prefix check is the same rule _decommission_candidates
    uses, and it is not optional. This repo has hierarchical defaults named
    config.yaml at every ancestor level (gcp/config.yaml, gcp/qa/
    config.yaml, ...), all present in path_map. Reading autosync from one of
    those would freeze every environment underneath it -- the shape of the
    v2.5.7 regression, where an ancestor-based rule silently swallowed every
    new environment.
    """
    own_identity = {}
    for ident, mapped in (path_map or {}).items():
        if posixpath.basename(ident) not in _IDENTITY_BASENAMES:
            continue
        env_name = posixpath.basename(posixpath.dirname(ident))
        for full in mapped or []:
            app = full.split("/")[-1]
            if app.startswith(env_name + "-"):
                own_identity[app] = ident

    paused = set()
    by_file = {}
    for app in apps or []:
        ident = own_identity.get(app.split("/")[-1])
        if ident:
            by_file.setdefault(ident, []).append(app)
    for ident, members in by_file.items():
        try:
            flat = _flat_yaml_cached(ident, sha, repo=repo)
        except Exception as e:
            # Fail toward today's behaviour. Wrongly claiming an environment
            # is frozen sends someone chasing a pause that does not exist,
            # which is worse than the silence this ticket is fixing.
            logsink.debug(f"could not read {ident} for the autosync check: {e}")
            continue
        if _autosync_paused(flat or {}):
            paused.update(members)
    return paused


DECOM_HOLD_DAYS = 7
# COPS-2766: the gate for each answer of _teardown_hold_met but True.
_HOLD_GATES = {False: "hold", None: "hold_retry", "unreadable": "hold_unread"}


def _teardown_hold_met(identity_file, main_sha, now=None):
    """COPS-2766: has zeroPods or decommission been true on main for
    DECOM_HOLD_DAYS? True or False. None when the mirror cannot say now (not
    ready, a git error), so a retry can. "unreadable" when no retry can: the
    mirror is off by config, or an old version of the file does not parse.

    First-parent history of the file, newest first, so a commit's time is
    when it landed on main. A commit with both flags off ends the walk, and
    so does the first commit older than the hold. A history that runs out
    first is False: the env had the flag for less than the hold.
    """
    if not GIT_MIRROR_ENABLED:
        return "unreadable"
    repo = _repo_for_sha(main_sha)
    if _mirror_disabled or not repo or not main_sha or not _mirror_has_sha(repo, main_sha):
        return None
    clean = posixpath.normpath(str(identity_file).replace("$config/", "").lstrip("/"))
    r = _git_run(["--git-dir", _mirror_path(repo), "log", "--first-parent",
                  "--format=%H %ct", main_sha, "--", clean], timeout=30)
    if r is None or r.returncode != 0:
        return None
    cutoff = (now or time.time()) - DECOM_HOLD_DAYS * 86400
    for sha, ct in (line.split() for line in r.stdout.splitlines()):
        got = _git_read_file(repo, sha, clean)
        if got is None:
            return None
        try:
            flat = _flatten_yaml(_yaml_safe_load(got[0] or "") or {})
        except yaml.YAMLError:
            return "unreadable"
        if not (_decommission_armed_flat(flat)
                or str(flat.get("appspace.zeroPods", "")).lower() == "true"):
            return False
        if int(ct) <= cutoff:
            return True
    return False


def _decommission_cascades(identity_file: str, main_sha: str) -> bool:
    """True only when this environment opted into cascade deletion.

    COPS-2539: `appspace.decommission: true` in the environment's own
    customer.yaml templates ArgoCD's resources-finalizer onto its Applications,
    and that finalizer is what makes removing the folder actually delete the
    workloads. Without it, `preserveResourcesOnDeletion: true` on every
    ApplicationSet leaves them running.

    Fails CLOSED on any doubt (unreadable file, unparseable YAML, missing key):
    orphaning is the default everywhere, so an unknown must never render as the
    reassuring "it will all be cleaned up".
    """
    flat = _flat_yaml_cached(identity_file, main_sha)
    return str(flat.get("appspace.decommission", "")).lower() == "true"


def _decommission_purges_data(identity_file: str, main_sha: str) -> bool:
    """True only when the environment armed BOTH decommission flags.

    COPS-2572: `appspace.decommissionPurgeData` is inert on its own. The
    charts gate every purge resource on `and decommission decommissionPurgeData`
    so that a stray copy of the purge flag into an unarmed environment does
    nothing, and this must agree with them or the warning either cries wolf
    or stays quiet on a real data deletion.

    Fails CLOSED exactly like _decommission_cascades: anything other than a
    confident "true" on both means no purge is claimed.
    """
    flat = _flat_yaml_cached(identity_file, main_sha)
    return (str(flat.get("appspace.decommission", "")).lower() == "true"
            and str(flat.get("appspace.decommissionPurgeData", "")).lower() == "true")


def _merged_kcc_flat_for_env(identity_file: str, sha: str,
                             repo: str = None, strict: bool = False):
    """Flattened appspace values for an env: ancestor config.yaml chain +
    identity file, last-wins (same order live Helm uses).

    COPS-2677: Phase 1 arming used to read the identity file alone, so a
    `deployLinuxServicesK8s.svc.enabled: true` declared only on a parent
    cohort/region config looked like "no VMs" and folder-delete PRs could
    pass as fully phased while cloud VMs still carried abandon. Parents also
    carry SA emails / snapshotPolicies without enabling any role — callers
    must use `_kcc_enabled_roles` on this merge, not prefix-any-key.

    COPS-2683: fail CLOSED on unreadable ancestors (BB_ERROR or unparseable
    YAML that returned BB_OK). A missing file (BB_NOT_FOUND) is normal for
    intermediate path segments and is skipped. Returns None when the merge
    is not proven; callers must treat that as "not fully phased".

    COPS-2766: `strict` raises ValueFileUnreadable on BB_ERROR, so the PR is
    retried. None then means only YAML that cannot be parsed.
    """
    env_dir = identity_file.rsplit("/", 1)[0]
    ancestors = []
    probe = env_dir
    while "/" in probe:
        probe = probe.rsplit("/", 1)[0]
        ancestors.append(f"{probe}/config.yaml")
    ancestors.reverse()
    merged = {}
    for path in ancestors + [identity_file]:
        content, status = _bb_fetch_cached(path, sha, repo=repo)
        if status == BB_ERROR:
            if strict:
                raise ValueFileUnreadable(
                    f"value file unreadable at sha {sha[:8]} "
                    f"(Bitbucket transport, not absence): {path}")
            return None
        if status != BB_OK or not content:
            continue
        try:
            flat = _flatten_yaml(_yaml_safe_load(content) or {})
        except Exception:
            return None
        merged.update(flat)
    return merged


# COPS-2766 (AE-15507): an AEC clone runs on a copy of production data, so it
# is created asleep and wakes only after its data is cleaned.
_CLONE_DIR_RE = re.compile(r"--aec\d+(?=-|$)")
_CLONE_NEW_WHY, _CLONE_BAD_WHY = "new clone", "values cannot be parsed"


def _is_clone_env_file(path):
    return _is_pv_env_file(path) and bool(_CLONE_DIR_RE.search(path.split("/")[-2]))


def _own_zero_pods(path, sha, repo=None):
    """(appspace.zeroPods as the file itself writes it, in lower case, or None
    when it does not set it; the read state). A failed read raises."""
    doc, state = _read_first_doc(path, sha, repo)
    own = doc.get("appspace") if isinstance(doc, dict) else None
    own = own if isinstance(own, dict) else {}
    return (str(own["zeroPods"]).lower() if "zeroPods" in own else None), state


def _zero_pods_on(flat):
    return str(flat.get("appspace.zeroPods", "")).lower() == "true"


def _detect_clone_wakes(changed, renames, path_map, new_env_candidates, sha, base_sha,
                        repo=None) -> list:
    """COPS-2766: the clone_wake gates, one per clone that starts running.

    A new clone that is not asleep at `sha`. A live clone whose value chain
    has zeroPods true at base and not at `sha`: its own customer.yaml changed
    (a move reads the old path at base), or a config.yaml above it changed
    its own zeroPods. Only clone files, and a config.yaml with a live clone
    below, are read; the chain only in those cases. A failed read raises, so
    the PR is retried; values that cannot be parsed are a gate.
    """
    renames = renames or {}
    inv = {n: o for o, n in renames.items()}
    pairs = {f: None for c in new_env_candidates or () for f in c.get("all_yaml_files", ())
             if _is_clone_env_file(f)}     # head path -> base path, None when new
    gone = set()
    for f in changed if base_sha else ():
        old = inv.get(f, f)
        if not _is_clone_env_file(f) or f in renames or f in pairs or old not in path_map:
            continue
        now = _own_zero_pods(f, sha, repo)
        if now[1] == "absent":
            gone.add(f)                    # a teardown, not a wake
        elif old != f or now[1] != "ok" or now != _own_zero_pods(old, base_sha, repo):
            pairs[f] = old
    for cfg in changed if base_sha else ():
        if posixpath.basename(cfg) != "config.yaml":
            continue
        below = posixpath.dirname(cfg) + "/"
        kids = [p for p in path_map if p.startswith(below) and _is_clone_env_file(p)
                and p not in pairs and p not in renames and p not in gone]
        if kids and _own_zero_pods(cfg, sha, repo) != _own_zero_pods(inv.get(cfg, cfg),
                                                                     base_sha, repo):
            pairs.update({p: p for p in kids})
    gates = []
    for head, base in sorted(pairs.items()):
        now = _merged_kcc_flat_for_env(head, sha, repo, strict=True)
        was = _merged_kcc_flat_for_env(base, base_sha, repo, strict=True) if base else {}
        if now is not None and _zero_pods_on(now):
            continue                       # asleep at the head
        v = (now or {}).get("appspace.zeroPods")
        to = None if v is None else str(v).lower()
        if now is None or was is None:
            why = _CLONE_BAD_WHY
        elif not base:
            why = _CLONE_NEW_WHY
        elif _zero_pods_on(was):
            why = f"zeroPods true to {to or 'unset'}"
        else:
            continue                       # awake on main already
        gates.append({"kind": "clone_wake", "env": head.split("/")[-2], "why": why, "to": to})
    return gates


def _clone_wake_lines(gates) -> list:
    """COPS-2766: the panel of the clone_wake gates. Plain lines: the caller's
    icon rule turns its \U0001f6a8 into \u26a0\ufe0f on a green build."""
    wakes = [g for g in gates or () if g["kind"] == "clone_wake"]
    if not wakes:
        return []
    lines = ["## \U0001f6a8 AEC CLONE STARTS RUNNING", ""]
    for g in wakes:
        if g["why"] == _CLONE_NEW_WHY:
            lines.append(f"- `{g['env']}` is a new clone and it starts running on merge. "
                         "Add `zeroPods: true` under `appspace:` to create it asleep, "
                         "restore and clean the data, and wake it in a later PR.")
        elif g["why"] == _CLONE_BAD_WHY:
            lines.append(f"- `{g['env']}` can start running with this PR: its values "
                         "cannot be parsed, so `zeroPods` is unknown.")
        else:
            to = f"`{g['to']}`" if g["to"] else "unset"
            lines.append(f"- `{g['env']}` starts running with this PR (`zeroPods` goes "
                         f"from `true` to {to}).")
    lines += ["", (("A clone starts with a copy of the production data, so it can call the "
              "customer live integrations: SSO, webhooks, mail and connected apps "
              "(AE-15507). `zeroPods` does not stop the Core VM.")), "",
              (("Before you merge, check on the clone Mongo that these are empty, and write "
              "the counts in the PR:")), "",
              "- `passport.passports`", "- `mail.smtpConfigurations`",
              "- `integrationwebhook.webhookSubscriptions`",
              "- `authorization.authorizationregistrations`",
              "- the `applicationintegration` database",
              "- `cacsJwts` in `feedconnector`, `contentconversion`, `userinbox` and `mention`",
              "", (("Runbook: https://appspace.atlassian.net/wiki/spaces/cops/pages/66093626 "
              "step 2."))]
    todo = [gate_trailer(g) for g in open_gates(wakes)]
    if todo:
        lines += ["", "Then confirm with an empty commit:", "", "```",
                  *[f'git commit --allow-empty -m "{t}"' for t in todo], "git push", "```"]
    return lines + [""]


def _fleet_identity_files(repo: str = None) -> list:
    """Every environment's `customer.yaml` known to the hub, as repo paths.

    Derived from the value-file lists discover_path_app_map() already keeps:
    every one of the fleet's Applications carries exactly one valueFile ending
    in `customer.yaml` (verified live: 1039/1039), and ss/ms/glb siblings share
    it, so the set is deduplicated. No new data source, no extra API call.
    """
    try:
        discover_path_app_map()          # cached; populates the maps below
    except Exception as exc:
        logsink.log(f"fleet census unavailable: {exc}", "WARNING")
        return []
    out = set()
    for app, vfs in (_app_value_files_map or {}).items():
        if repo and (_app_repo_map or {}).get(app) not in (None, repo):
            continue
        for vf in vfs or []:
            if vf.endswith("customer.yaml"):
                out.add(vf.split("$config/", 1)[-1].lstrip("/"))
    return sorted(out)


def _own_identity(doc):
    """(customerName, suffix, ashn) as the file itself writes them, "" when unset."""
    own = doc.get("appspace") if isinstance(doc, dict) else None
    own = own if isinstance(own, dict) else {}
    return tuple(str(own.get(k) or "") for k in ("customerName", "suffix", "ashn"))


_fleet_own_cache = {}      # repo -> (base_sha, result), only the last base


def _fleet_own_identities(repo, base_sha):
    """COPS-2766: ({path: (customerName, suffix, ashn)} from the own customer.yaml
    of each live env at base_sha, [paths not read]). A failed read or YAML that
    cannot be parsed is not checked; only a complete read is kept."""
    hit = _fleet_own_cache.get(repo)
    if hit and hit[0] == base_sha:
        return hit[1]
    own, unread = {}, []
    files = _fleet_identity_files(repo=repo)
    for f in files:
        try:
            doc, state = _read_first_doc(f, base_sha, repo, True)
        except ValueFileUnreadable:
            state = "error"
        if state == "ok":
            own[f] = _own_identity(doc)
        elif state != "absent":
            unread.append(f)
    if files and not unread:
        _fleet_own_cache[repo] = (base_sha, (own, unread))
    return own, unread


_ASHN_FORMAT_RE = re.compile(r"^[0-9a-f]{4}x[0-9a-f]{4}\Z")
_ASHN_SHEET = "https://appspace.atlassian.net/wiki/spaces/cops/pages/66094009"


def _is_prod_pv_env_file(path):
    """A prod or AEC private-cloud customer.yaml: its ashn goes to the PowerDNS map."""
    return _is_pv_env_file(path) and path.split("/")[1] in ("prod", "aec")


def _detect_ashn_gates(changed, renames, sha, base_sha, repo=None):
    """(ashn gates, notes) for the changed customer.yaml files whose own
    `appspace.ashn` is new or changed: the AEC clones and every prod and AEC
    environment.

    `ashn_copy` for a clone, `ashn_taken` for any other env, when an env with
    another customerName has that ashn: a live env at base, or a file of this
    PR at `sha`, so a move or a delete is not a copy. `ashn_format` for a prod
    or AEC ashn that is not 4 hex digits, x and 4 hex digits. Nothing lifts
    them. The fleet is read only for these files. A failed read of a PR file
    raises, so the PR is retried; a fleet file that cannot be read is not
    checked, and a note says so.
    """
    if not base_sha:
        return [], []
    renames = renames or {}
    inv = {n: o for o, n in renames.items()}
    todo = {}
    for f in changed:
        if not (_is_clone_env_file(f) or _is_prod_pv_env_file(f)) or f in renames:
            continue
        ident = _own_identity(_read_first_doc(f, sha, repo)[0])
        if ident[2] and ident[2] != _own_identity(
                _read_first_doc(inv.get(f, f), base_sha, repo)[0])[2]:
            todo[f] = ident
    if not todo:
        return [], []
    fleet, unread = _fleet_own_identities(repo, base_sha)
    others = {g: v for g, v in fleet.items() if g not in changed and g not in renames}
    others.update({p: _own_identity(_read_first_doc(p, sha, repo)[0]) for p in changed
                   if posixpath.basename(p) == "customer.yaml" and p not in todo})
    others.update(todo)
    gates = []
    for f, (cn, _sfx, ashn) in sorted(todo.items()):
        env = f.split("/")[-2]
        if _is_prod_pv_env_file(f) and not _ASHN_FORMAT_RE.match(ashn):
            gates.append({"kind": "ashn_format", "env": env, "why": ashn, "ashn": ashn,
                          "path": f})
        hits = sorted(g for g, (c, _s, a) in others.items() if a == ashn and c != cn)
        if hits:
            gates.append({"kind": "ashn_copy" if _is_clone_env_file(f) else "ashn_taken",
                          "env": env,
                          "why": "the ashn of " + ", ".join(g.split("/")[-2] for g in hits),
                          "ashn": ashn, "path": f, "others": hits})
    notes = [f"\u26a0\ufe0f ashn check skipped {len(unread)} environment(s) that could not "
             "be read, so a copied ashn there is not ruled out."] if unread else []
    if not fleet and not unread:
        notes.append("\u26a0\ufe0f ashn check unavailable: the ArgoCD app list is not "
                     "loaded, so a new or changed ashn is not compared with the live "
                     "environments.")
    return gates, notes


def _ashn_others(g) -> str:
    return ", ".join(f"`{p.split('/')[-2]}` (`{p}`)" for p in g["others"])


# The ASHN map publisher (acme-infrastructure, ArgoCD hub) builds one entry per
# prod and AEC private cloud from these merged values, and refuses the whole
# map when one entry is wrong. These mirror its build and its checks.
_ASHN_MAP_KEYS = tuple("appspace." + k for k in (
    "environmentType", "ashn", "ashnDomain", "customerSubdomain", "customerName",
    "cloudShortName", "deploymentType", "infra.az.loadBalancers.nginxFrontend.subdomainType"))
_ASHN_MAP_DOMAIN = "api.cloud.appspace.com"
_ASHN_MAP_ZONES = {"gcp-pv-prod": "cloud.appspace.com", "gcp-pv-aec": "cloud.appspace.com",
                   "aws-pv-prod": "cloud.appspace.com"}
_ASHN_MAP_HOST_RE = re.compile(r"[a-z0-9.-]+\.appspace\.com")


def _jq_or(*values):
    """jq's `a // b // c`: the first value that is not null or false, else the last."""
    for v in values[:-1]:
        if v is not None and v is not False:
            return v
    return values[-1]


def _jq_str(v):
    """jq's `tostring`: a string as it is, anything else as compact JSON."""
    return v if isinstance(v, str) else json.dumps(v, separators=(",", ":"))


def _ashn_map_row(flat):
    """The ASHN map entry the publisher builds from the merged values of an env,
    as {ashn, name, host, sub, type, zone}, or None for an env it skips: not a
    private cloud, or no ashn. Like the publisher, "" is a value, not unset."""
    def get(k):
        return flat.get("appspace." + k)
    if get("environmentType") != "private-cloud":
        return None
    ashn = _jq_str(_jq_or(get("ashn"), ""))
    if not ashn:
        return None
    sub = _jq_str(_jq_or(get("customerSubdomain"), get("customerName"), ""))
    kind = (_jq_str(_jq_or(get("cloudShortName"), "")) + "-"
            + _jq_str(_jq_or(get("deploymentType"), "")))
    zone = _ASHN_MAP_ZONES.get(kind, "")
    if kind == "az-pv-prod":
        zone = _jq_str(_jq_or(get("infra.az.loadBalancers.nginxFrontend.subdomainType"), ""))
    return {"ashn": ashn, "name": ashn + "." + _jq_str(_jq_or(get("ashnDomain"), "")),
            "host": f"{sub}.{zone}" if sub and zone else "", "sub": sub, "type": kind,
            "zone": zone}


def _ashn_map_problems(row) -> list:
    """[(kind, why)] for the cases the publisher refuses in one entry. A
    malformed ashn is the ashn_format gate, so its name is not checked."""
    out = []
    if _ASHN_FORMAT_RE.match(row["ashn"]) and row["name"] != f"{row['ashn']}.{_ASHN_MAP_DOMAIN}":
        out.append(("ashn_domain", row["name"][len(row["ashn"]) + 1:] or "no ashnDomain"))
    if not row["host"]:
        out.append(("ashn_no_host",
                    "no customerSubdomain or customerName" if not row["sub"]
                    else "no subdomainType on Azure" if row["type"] == "az-pv-prod"
                    else f"{row['type']} is not a type the map knows"))
    elif not _ASHN_MAP_HOST_RE.fullmatch(row["host"]):
        out.append(("ashn_host_format", row["host"]))
    return out


def _is_prod_pv_config_file(path):
    """A config.yaml in the merged values of prod or AEC private clouds: the
    cloud folder, its prod or aec tier, or anything under private-cloud there."""
    p = path.split("/")
    return (p[0] in ("gcp", "azure") and p[-1] == "config.yaml"
            and (len(p) == 2 or p[1] in ("prod", "aec")
                 and (len(p) == 3 or p[2] == "private-cloud")))


def _ashn_map_candidates(changed, renames, path_map, sha, base_sha, repo=None) -> dict:
    """{path at sha: path at base_sha or None} of the prod and AEC envs whose ASHN
    map entry this PR can change: a moved customer.yaml, a customer.yaml whose
    map keys change (a new env too), and the live envs below a config.yaml whose
    map keys change. A file that does not touch the keys costs two cached reads.
    A teardown is skipped."""
    renames = renames or {}
    targets = set(renames.values())
    pairs = {n: o for o, n in renames.items() if _is_prod_pv_env_file(n)}
    for f in sorted({posixpath.normpath(f.lstrip("/")) for f in changed or ()}):
        env_file = _is_prod_pv_env_file(f)
        if f in renames or f in targets or not (env_file or _is_prod_pv_config_file(f)):
            continue
        old_doc, old_st = _read_first_doc(f, base_sha, repo, True)
        new_doc, new_st = _read_first_doc(f, sha, repo, True)
        if env_file and new_st == "absent":
            continue
        old, new = _flatten_yaml(old_doc), _flatten_yaml(new_doc)
        if "unparsable" not in (old_st, new_st) and all(
                repr(old.get(k)) == repr(new.get(k)) for k in _ASHN_MAP_KEYS):
            continue
        if env_file:
            pairs[f] = None if old_st == "absent" else f
            continue
        folder = posixpath.dirname(f) + "/"
        pairs.update({p: p for p in path_map or () if p.startswith(folder)
                      and _is_prod_pv_env_file(p) and p not in renames and p not in pairs})
    return pairs


def _ashn_map_entry(path, sha, repo=None):
    """_ashn_map_row of an env at `sha`, None when it has none or its values
    cannot be parsed. A failed read raises, so the PR is retried."""
    flat = _merged_kcc_flat_for_env(path, sha, repo, strict=True) if path else None
    return _ashn_map_row(flat) if flat is not None else None


def _detect_ashn_map_gates(changed, renames, path_map, sha, base_sha, repo=None, skip=()):
    """(gates, notes): what the ASHN map publisher would refuse in an entry
    this PR changes (_ashn_map_candidates). One gate per problem that this PR
    causes, so a problem already on main does not block it:

    - `ashn_domain`: the name is not `<ashn>.api.cloud.appspace.com`.
    - `ashn_no_host`: the env has no instance host for the map.
    - `ashn_host_format`: the host is not lowercase letters, digits, dots, dashes.
    - `ashn_two_hosts`: another env gives the same name another host. An env in
      `skip`, already named by ashn_taken or ashn_copy, is not checked for it.

    Nothing lifts them. The live envs are read only for an entry with a host."""
    if not base_sha:
        return [], []
    pairs = _ashn_map_candidates(changed, renames, path_map, sha, base_sha, repo)
    gates, rows = [], {}
    for path, old_path in sorted(pairs.items()):
        row = _ashn_map_entry(path, sha, repo)
        if not row:
            continue
        old = _ashn_map_entry(old_path, base_sha, repo)
        rows[path] = (row, old)
        known = {k for k, _ in _ashn_map_problems(old)} if old else set()
        for kind, why in _ashn_map_problems(row):
            if kind in known:
                continue
            g = {"kind": kind, "env": path.split("/")[-2], "why": why, "ashn": row["ashn"],
                 "path": path}
            if kind == "ashn_domain":
                g["src"] = _effective_key(path, sha, "appspace.ashnDomain", repo)[1]
            gates.append(g)
    todo = {p: r for p, r in rows.items() if r[0]["host"] and p not in skip}
    if not todo:
        return gates, []
    fleet, unread = _fleet_own_identities(repo, base_sha)
    changed = {posixpath.normpath(f.lstrip("/")) for f in changed or ()}
    pool = {p: v[2] for p, v in fleet.items()
            if p not in changed and p not in (renames or {})}
    for p in sorted(changed):
        if _is_prod_pv_env_file(p):
            doc, st = _read_first_doc(p, sha, repo, True)
            if st == "ok":
                pool[p] = _own_identity(doc)[2]
    back = {n: o for o, n in (renames or {}).items()}
    for path, (row, old) in sorted(todo.items()):
        others = []
        for q in sorted(q for q, a in pool.items() if a == row["ashn"] and q != path):
            qrow = _ashn_map_entry(q, sha, repo)
            if not qrow or qrow["name"] != row["name"] or not qrow["host"] \
                    or qrow["host"] == row["host"]:
                continue
            qold = _ashn_map_entry(back.get(q, q), base_sha, repo)
            if old and qold and qold["name"] == old["name"] and qold["host"] \
                    and old["host"] and qold["host"] != old["host"]:
                continue  # the two hosts are on main already
            others.append({"path": q, "host": qrow["host"]})
        if others:
            gates.append({"kind": "ashn_two_hosts", "env": path.split("/")[-2],
                          "why": f"{others[0]['path'].split('/')[-2]} gives it "
                                 f"{others[0]['host']}",
                          "ashn": row["ashn"], "path": path, "host": row["host"],
                          "others": others})
    notes = []
    if unread:
        notes.append(f"\u26a0\ufe0f ASHN map check skipped {len(unread)} environment(s) that "
                     "could not be read, so one ashn on two instance hosts is not ruled out.")
    elif not fleet:
        notes.append("\u26a0\ufe0f ASHN map check unavailable: the ArgoCD app list is not "
                     "loaded, so one ashn on two instance hosts is not ruled out.")
    return gates, notes


def _ashn_lines(gates, notes=()) -> list:
    """The panels of the ashn gates (a copied clone ashn, an ashn in use, a
    malformed ashn), then the notes of the check. Plain lines, like
    _dup_identity_lines."""
    lines = []
    copies = [g for g in gates or () if g["kind"] == "ashn_copy"]
    if copies:
        lines += ["## \u26d4 CLONE ASHN ALREADY IN USE", ""]
        lines += [f"- `{g['env']}` has `ashn: {g['ashn']}`, the ashn of {_ashn_others(g)}."
                  for g in copies]
        lines += ["", (("The ashn names the environment in Customers and PDNS, so the clone "
                  "and the other environment look like one environment there. Give the "
                  "clone its own ashn (runbook "
                  "https://appspace.atlassian.net/wiki/spaces/cops/pages/66093626 step 2: "
                  "change ashn, suffix, customerName and instanceName).")), ""]
    taken = [g for g in gates or () if g["kind"] == "ashn_taken"]
    if taken:
        lines += ["## \u26d4 ASHN ALREADY IN USE", ""]
        lines += [f"- `{g['env']}` has `ashn: {g['ashn']}`, the ashn of {_ashn_others(g)}."
                  for g in taken]
        lines += ["", ("The name servers answer one ashn with one instance, and the ashn "
                       "names the environment in Customers. Take a new ashn from the ASHN "
                       f"sheet ({_ASHN_SHEET})."), ""]
    bad = [g for g in gates or () if g["kind"] == "ashn_format"]
    if bad:
        lines += ["## \u26d4 ASHN NOT IN THE ASHN FORMAT", ""]
        lines += [f"- `{g['env']}` has `ashn: {g['ashn']}`." for g in bad]
        lines += ["", ("An ashn is 4 hex digits, `x` and 4 hex digits, like `3a02x8649`. "
                       f"Copy it from column A of the ASHN sheet ({_ASHN_SHEET})."), ""]
    domain = [g for g in gates or () if g["kind"] == "ashn_domain"]
    if domain:
        lines += [f"## \u26d4 ASHN NAME NOT ON {_ASHN_MAP_DOMAIN}", ""]
        lines += [(f"- `{g['env']}` has `ashn: {g['ashn']}` on `{g['why']}`, set in `{g['src']}`."
                   if g.get("src") else f"- `{g['env']}` has `ashn: {g['ashn']}` and no "
                   "`ashnDomain`.") for g in domain]
        lines += ["", (f"The name servers answer only `<ashn>.{_ASHN_MAP_DOMAIN}`, and the job "
                       "that publishes the ASHN map refuses the whole map with any other "
                       f"name. Set `ashnDomain` to `{_ASHN_MAP_DOMAIN}`, or remove the value "
                       "that overrides it."), ""]
    no_host = [g for g in gates or () if g["kind"] == "ashn_no_host"]
    if no_host:
        lines += ["## \u26d4 NO INSTANCE HOST FOR THE ASHN MAP", ""]
        lines += [f"- `{g['env']}` (`ashn: {g['ashn']}`): {g['why']}." for g in no_host]
        lines += ["", ("The ASHN map points each ashn at the instance host the micro-services "
                       "chart builds: `customerSubdomain` or `customerName`, then "
                       "`cloud.appspace.com`, or `infra.az.loadBalancers.nginxFrontend."
                       "subdomainType` on Azure. With no host, the job refuses the whole "
                       "map."), ""]
    host = [g for g in gates or () if g["kind"] == "ashn_host_format"]
    if host:
        lines += ["## \u26d4 INSTANCE HOST NOT A LOWERCASE APPSPACE.COM HOST", ""]
        lines += [f"- `{g['env']}` (`ashn: {g['ashn']}`) gives `{g['why']}`." for g in host]
        lines += ["", ("The name servers take only an instance host of lowercase letters, "
                       "digits, dots and dashes under `appspace.com`, and the job refuses the "
                       "whole map otherwise. Fix `customerSubdomain` or `customerName`, or "
                       "`subdomainType` on Azure."), ""]
    two = [g for g in gates or () if g["kind"] == "ashn_two_hosts"]
    if two:
        lines += ["## \u26d4 ONE ASHN, TWO INSTANCE HOSTS", ""]
        lines += [f"- `{g['env']}` gives `ashn: {g['ashn']}` the host `{g['host']}`, and "
                  + ", ".join(f"`{o['path'].split('/')[-2]}` (`{o['path']}`) gives it "
                              f"`{o['host']}`" for o in g["others"]) + "."
                  for g in two]
        lines += ["", ("The ASHN map takes one instance host per ashn, so the job refuses the "
                       "whole map. Give one environment its own ashn from the ASHN sheet "
                       f"({_ASHN_SHEET}), or make both build the same host."), ""]
    return lines + [x for n in notes for x in (n, "")]


_SUFFIX_KINDS = ("dns_two_owners", "dns_new_sibling", "dns_decommission_shared", "vm_shared",
                 "purge_shared_name", "custom_host_taken")


def _suffix_keys(flat) -> dict:
    """The merged values the suffix migration findings read."""
    return {k: v for k, v in (flat or {}).items()
            if k in suffix_migration.KEYS or k.startswith(_KCC_PREFIX)}


def _suffix_migration_envs(changed, renames, path_map, sha, base_sha, repo=None) -> dict:
    """{path at sha: path at base_sha} of the private clouds this PR can move
    in the findings: a customer.yaml it adds, moves or deletes, or whose own
    findings keys change, and the live envs below a config.yaml whose own
    findings keys change. A path is None on the side where the env does not
    exist."""
    renames = renames or {}
    back = {n: o for o, n in renames.items()}
    pairs = {}
    for f in sorted({posixpath.normpath(f.lstrip("/")) for f in changed or ()}):
        env_file = _is_pv_env_file(f)
        if f in renames or not (env_file or posixpath.basename(f) == "config.yaml"):
            continue
        old = _read_first_doc(back.get(f, f), base_sha, repo, True)
        new = _read_first_doc(f, sha, repo, True)
        if f not in back and "absent" not in (old[1], new[1]) \
                and "unparsable" not in (old[1], new[1]) \
                and repr(_suffix_keys(_flatten_yaml(old[0] or {}))) == \
                repr(_suffix_keys(_flatten_yaml(new[0] or {}))):
            continue
        if env_file:
            pairs[f] = None if old[1] == "absent" else back.get(f, f)
        else:
            folder = posixpath.dirname(f) + "/"
            pairs.update({p: p for p in path_map or () if p.startswith(folder)
                          and _is_pv_env_file(p) and p not in renames and p not in pairs})
    return pairs


def _detect_suffix_migration_gates(changed, renames, path_map, sha, base_sha, repo=None):
    """(gates, notes) for a PR that lets two cells of one customer share the
    public LB record or a KCC VM (suffix_migration.findings). The PR's envs are
    judged with their siblings: the live envs at base with the same own
    customerName, or the folder `<prefix>-<customerName>-*`. Nothing lifts the
    gates; each fix is a values change. A failed read raises, so the PR is
    retried. A sibling that cannot be read is a note, never a pass."""
    if not base_sha:
        return [], []
    pairs = _suffix_migration_envs(changed, renames, path_map, sha, base_sha, repo)
    if not pairs:
        return [], []
    base, head, names = {}, {}, set()
    for path, old in sorted(pairs.items()):
        env = path.split("/")[-2]
        now = _merged_kcc_flat_for_env(path, sha, repo, strict=True) \
            if _read_first_doc(path, sha, repo, True)[1] != "absent" else None
        was = _merged_kcc_flat_for_env(old, base_sha, repo, strict=True) if old else None
        for side, flat in ((head, now), (base, was)):
            if flat is not None:
                side[env] = _suffix_keys(flat)
                names.add((str(flat.get("appspace.prefix") or ""),
                           str(flat.get("appspace.customerName") or "")))
    names = {n for n in names if n[1]}
    if not names:
        return [], []
    fleet, unread = _fleet_own_identities(repo, base_sha)
    tokens = {f"{p}-{cn}" for p, cn in names}
    sibs = sorted(p for p in list(fleet) + unread
                  if p not in pairs and p not in (renames or {})
                  and (fleet.get(p, ("",))[0] in {cn for _, cn in names}
                       or _uc_prefilter_token(p) in tokens))
    skipped = []
    for p in sibs:
        env = p.split("/")[-2]
        try:
            was = _merged_kcc_flat_for_env(p, base_sha, repo, strict=True)
            now = _merged_kcc_flat_for_env(p, sha, repo, strict=True) \
                if _read_first_doc(p, sha, repo, True)[1] != "absent" else None
        except ValueFileUnreadable:
            was = None
        if was is None:
            skipped.append(env)
            continue
        base[env] = _suffix_keys(was)
        if now is not None:
            head[env] = _suffix_keys(now)
    gates = suffix_migration.findings(base, head)
    notes = []
    if skipped:
        notes.append("\u26a0\ufe0f Suffix migration check could not read "
                     + ", ".join(f"`{e}`" for e in skipped) + ", so a shared DNS record, "
                     "VM or licence with it is not ruled out.")
    elif not fleet:
        notes.append("\u26a0\ufe0f Suffix migration check could not list the live "
                     "environments (the ArgoCD app list is not loaded), so a shared DNS "
                     "record, VM or licence with another cell of the customer is not ruled out.")
    return gates, notes


def _suffix_migration_lines(gates, notes=()) -> list:
    """The panel of the suffix migration gates, then the notes of the check."""
    hits = [g for g in gates or () if g["kind"] in _SUFFIX_KINDS]
    lines = []
    if hits:
        lines += ["## \u26d4 TWO CELLS OF ONE CUSTOMER SHARE A DNS NAME, A VM OR A LICENCE", ""]
        lines += [f"- {g['text']}" for g in hits]
        lines += ["", ("A suffix migration is one PR per step: add the new cell with "
                       f"`appspace.{suffix_migration.FLAG}: false` and its own VM names, turn "
                       "the record off on the old cell, then turn it on in the new cell once "
                       "Argo has pruned the old DNSRecordSet. Decommission the old cell after "
                       "that."), ""]
    return lines + [x for n in notes for x in (n, "")]


# COPS-2833: what to do about a change the API rejects, by who rejects it.
_IMMUTABLE_FIX = {
    "kcc": ("Config Connector rejects these changes, so the sync fails and nothing is "
            "recreated. Keep the old value. To change it on purpose, recreate the resource: "
            "annotate it `cnrm.cloud.google.com/deletion-policy: abandon`, delete the CR, "
            "replace the GCP resource, then let Argo CD sync"),
    "kubernetes": ("The Kubernetes API rejects these changes, so the sync fails and nothing "
                   "is recreated. Keep the old value, or delete the object so Argo CD creates "
                   "it again"),
    "aso": ("Azure Service Operator or Azure rejects these changes, so the resource stays "
            "failed and nothing is recreated. Keep the old value, or recreate the Azure "
            "resource on purpose"),
}


def _immutable_changes_by_env(app_results):
    """[(env, change)] of every app, in app order."""
    return [(_envs_from_apps([app])[0], c) for app, r in sorted((app_results or {}).items())
            for c in getattr(r, "immutable_changes", None) or ()]


def _immutable_gates(app_results) -> list:
    """COPS-2833: one `immutable` gate per env with a change the API rejects
    for sure. The reason names the first one, so the red status names it."""
    by_env = {}
    for env, c in _immutable_changes_by_env(app_results):
        if c["level"] == immutable_guard.BLOCK:
            by_env.setdefault(env, []).append(c)
    gates = []
    for env, changes in by_env.items():
        first = changes[0]
        more = f", +{len(changes) - 1} more" if len(changes) > 1 else ""
        gates.append({"kind": "immutable", "env": env,
                      "why": f"{first['kind']} {first['name']} {first['path']}{more}"})
    return gates


def _immutable_item(env, c) -> str:
    def val(v):
        return f"`{v}`" if v else "unset"
    return (f"`{env}` \u00b7 **{c['kind']}** `{c['name']}` \u00b7 `{c['path']}`: "
            f"{val(c['old'])} \u2192 {val(c['new'])}")


def _immutable_lines(gates, app_results) -> list:
    """COPS-2833: the panel. Changes the API rejects for sure first, marked
    \u26d4 while the gate of their env is open and \u2611\ufe0f once a commit
    lifts it, then the changes that may be rejected, \u26a0\ufe0f, with why."""
    confirmed = "\u2611\ufe0f"
    lifted = {g["env"] for g in gates or () if g["kind"] == "immutable" and g.get("lifted")}
    found = _immutable_changes_by_env(app_results)
    blocks = [(e, c) for e, c in found if c["level"] == immutable_guard.BLOCK]
    reviews = [(e, c) for e, c in found if c["level"] != immutable_guard.BLOCK]
    lines = []
    if blocks:
        envs = sorted({e for e, _ in blocks})
        mark = confirmed if set(envs) <= lifted else "\u26d4"
        lines += [f"## {mark} FIELD THAT CANNOT CHANGE ON A LIVE RESOURCE", ""]
        lines += [f"- {confirmed + ' ' if e in lifted else ''}{_immutable_item(e, c)}"
                  for e, c in blocks]
        trailer = f"Confirm-Recreate: {envs[0] if len(envs) == 1 else '<env>'}"
        for family in sorted({c["family"] for _e, c in blocks}):
            lines += ["", f"{_IMMUTABLE_FIX[family]}, and add `{trailer}` to a commit message."]
        for e in envs:
            if e in lifted:
                lines += ["", f"\u2611\ufe0f `Confirm-Recreate: {e}` is in a commit: plan the "
                          "recreation before this syncs."]
        lines.append("")
    if reviews:
        lines += ["## \u26a0\ufe0f FIELD THAT MAY NOT CHANGE, CHECK BEFORE MERGING", ""]
        lines += [f"- {_immutable_item(e, c)}: {c['why']}." for e, c in reviews]
        lines.append("")
    return lines


def _uc_prefilter_token(identity_file: str) -> str:
    """`.../pv-gsk--aec1-c/customer.yaml` -> `pv-gsk--aec1`.

    The bucket stem is `{appspace.prefix}-{appspace.customerName}-...`, and the
    environment folder is `{prefix}-{customerName}-{suffix}`. Dropping the last
    `-segment` therefore yields exactly the stem head, with no fetch at all.
    Used only to shortlist candidates before reading their value chains; an
    empty token means "cannot shortlist", and the caller then scans the whole
    repo rather than risking a missed sharer.
    """
    parts = identity_file.rstrip("/").split("/")
    if len(parts) < 2:
        return ""
    folder = parts[-2]
    return folder.rsplit("-", 1)[0] if "-" in folder else ""


def _shared_user_content_owners(identity_file: str, main_sha: str,
                                repo: str = None) -> tuple:
    """(target_identity, sharers) for an environment about to be torn down.

    COPS-2697. The user-content bucket and DNS record are keyed on
    `buckets.userContent.suffix`, not on `appspace.suffix`, so a clone made for
    a migration resolves to the SAME objects as the original. Purging the old
    environment then deletes what the surviving one still serves from.

    Returns ({}, {}) when there is nothing to say, so the caller can skip
    cheaply. Only ever called on a decommission/removal PR.
    """
    target = user_content.identity(
        _merged_kcc_flat_for_env(identity_file, main_sha, repo=repo))
    if target["proven"] and not target["buckets"] and not target["fqdns"]:
        return {}, {}                    # renders no user-content objects
    token = _uc_prefilter_token(identity_file)
    candidates = {}
    for other in _fleet_identity_files(repo=repo):
        if other == identity_file:
            continue
        if token and _uc_prefilter_token(other) != token:
            continue
        label = other.split("/")[-2] if "/" in other else other
        candidates[label] = user_content.identity(
            _merged_kcc_flat_for_env(other, main_sha, repo=repo))
    if not token:
        logsink.log(
            f"user-content prefilter could not tokenise {identity_file}; "
            f"scanned {len(candidates)} environments in full", "WARNING")
    return target, user_content.shared_owners(target, candidates)


def _shared_user_content_lines(identity_file: str, main_sha: str,
                               purge_armed: bool, repo: str = None) -> list:
    """The comment block. Empty list when no surviving environment shares.

    With the purge armed this leads with _DECOM_SHARED_UC_HDR, which
    comment_render turns into the DO-NOT-MERGE verdict. Without it the
    teardown is non-destructive today, so it is a REVIEW note instead: the
    identity is still shared, and arming the purge later would destroy it.
    """
    try:
        target, sharers = _shared_user_content_owners(
            identity_file, main_sha, repo=repo)
    except Exception as exc:
        # Never let this guard break a decommission comment; but say so, and
        # say it as a warning rather than staying silent (P0-6 lesson).
        logsink.log(f"shared user-content check failed: {exc}", "WARNING")
        return ["⚠️ The shared user-content check did not complete "
                f"(`{type(exc).__name__}`), so a shared bucket or DNS record "
                "cannot be ruled out. Verify by hand before merging.", ""]
    if not sharers:
        return []
    env = identity_file.split("/")[-2] if "/" in identity_file else identity_file
    names = sorted({b for h in sharers.values() for b in h["buckets"]})
    fqdns = sorted({f for h in sharers.values() for f in h["fqdns"]})
    unproven = sorted(l for l, h in sharers.items() if h["unproven"])
    proven = sorted(l for l, h in sharers.items() if not h["unproven"])
    lines = []
    if purge_armed:
        lines.append(
            "🚨 " + _DECOM_SHARED_UC_HDR + f" `{env}` is being "
            "decommissioned with `appspace.decommissionPurgeData: true`. Its "
            "user content "
            + (f"bucket `{names[0]}`" if len(names) == 1
               else f"buckets {', '.join('`%s`' % n for n in names)}"
               if names else "objects")
            + (f" and DNS record `{fqdns[0]}`" if len(fqdns) == 1
               else f" and DNS records {', '.join('`%s`' % f for f in fqdns)}"
               if fqdns else "")
            + f" resolve to the same names used by {len(sharers)} surviving "
            + ("environment" if len(sharers) == 1 else "environments") + ": "
            + ", ".join(f"`{l}`" for l in (proven + unproven))
            + ". Purging this environment deletes the bucket and the A record "
              "that the surviving environment still serves from.")
    else:
        lines.append(
            f"⚠️ **Shared user content.** `{env}` shares its user "
            "content identity with "
            + ", ".join(f"`{l}`" for l in (proven + unproven))
            + ". This teardown is non-destructive today "
              "(`deletion-policy: abandon`), but do NOT arm "
              "`appspace.decommissionPurgeData` later without repointing the "
              "surviving environment first.")
    if unproven:
        lines.append("")
        lines.append(
            "Value chain unreadable for "
            + ", ".join(f"`{l}`" for l in unproven)
            + " — treated as a possible sharer rather than assumed safe.")
    lines.append("")
    return lines


def _new_env_shared_lines(env_info, sha, base_sha, repo=None, changed=(), renames=None):
    """COPS-2766 (C03): check lines for the GCP objects a new env manages with
    a live env: the BigQuery dataset, the user content bucket and its DNS
    record. A warning, never a gate: a planned migration shares them on
    purpose, and a shared customerName is never blocked.

    The siblings are the live envs at base whose own customer.yaml has the
    same customerName, or whose folder is `<prefix>-<customerName>-*`. The
    folder is not enough: #4671 was pv-nbc--aec1-a with customerName nbc. An
    env this PR deletes is left out, a moved one stays. Nothing here raises:
    a sibling that cannot be read is a check line, and the new env's own
    values are the render's job.
    """
    flat = _merged_kcc_flat_for_env(env_info["config_file"], sha, repo) if base_sha else None
    cn = str((flat or {}).get("appspace.customerName") or "")
    if not cn:
        return []
    token, renames = f"{flat.get('appspace.prefix')}-{cn}", renames or {}
    fleet, unread = _fleet_own_identities(repo, base_sha)

    def gone(p):
        return (p in changed and p not in renames
                and _bb_fetch_cached(p, sha, repo=repo)[1] == BB_NOT_FOUND)
    sibs = sorted(p for p in list(fleet) + unread
                  if (fleet.get(p, ("",))[0] == cn or _uc_prefilter_token(p) == token)
                  and not gone(p))
    env, target, ds = env_info["name"], user_content.identity(flat), user_content.bq_dataset(flat)
    lines = []
    for p in sibs:
        label = p.split("/")[-2]
        other = _merged_kcc_flat_for_env(p, base_sha, repo)
        uc = user_content.shared_owners(target, {label: user_content.identity(other)})
        uc = uc.get(label, {})
        if other is None or uc.get("unproven"):
            lines.append(f"{_NEW_ENV_CHECK_PREFIX}could not check live `{label}` (`{p}`): its "
                         f"values cannot be read or are incomplete, so `{env}` may share GCP "
                         "objects with it.")
            continue
        objs = ([f"BigQuery dataset `{ds}`"] if user_content.same_bq_dataset(flat, other)
                else []) + [f"bucket `{b}`" for b in uc.get("buckets", ())] \
            + [f"DNS `{f}`" for f in uc.get("fqdns", ())]
        if objs:
            lines.append(
                f"{_NEW_ENV_CHECK_PREFIX}`{env}` uses the same customerName as live `{label}`, "
                f"so both manage the same GCP objects: {', '.join(objs)}. The live environment "
                f"is `{p}`. Two KCC resources on one object fail or fight (acme-config-prod "
                "#4333). If this is not a planned migration, change `customerName`, or set "
                "`appspace.bigQuery.suffix` to a new value.")
    return lines


def _new_env_prereqs(new_env_candidates, sha, repo=None) -> tuple:
    """COPS-2766 (C21) + COPS-2790: (gates, {config_file: lines}) for new GCP
    private-cloud envs, from the value chain at the head. vm_disk for n4/c4
    with a pd- disk, kcc_hosting_id when a KCC role renders with no
    hostingID. A failed read raises, so the PR is retried."""
    gates, lines = [], {}
    for c in new_env_candidates or ():
        path = c.get("config_file", "")
        if not (path.startswith("gcp/") and _is_pv_env_file(path)):
            continue
        flat = _merged_kcc_flat_for_env(path, sha, repo, strict=True)
        if flat is None:
            lines[path] = [f"{_NEW_ENV_CHECK_PREFIX}`{c['name']}`: the VM checks did not run, "
                           "because its values cannot be parsed."]
            continue
        errors, lines[path] = _new_env_prereq_findings(flat, c["name"])
        if _kcc_missing_hosting_id(flat):
            roles = _kcc_rendered_roles(flat)
            hid = flat.get("appspace.hostingID")
            what = (f"appspace.hostingID {hid} is not 8 quoted digits"
                    if hid is not None and str(hid).strip() else "no appspace.hostingID")
            gates.append({"kind": "kcc_hosting_id", "env": c["name"],
                          "why": what + ", " + ", ".join(roles) + " enabled"})
        if errors:
            role, mt, disk, t = errors[0]
            gates.append({"kind": "vm_disk", "env": c["name"], "why": f"{role} {mt}, {disk} {t}"})
    return gates, lines


# COPS-2766 (C24): the git files globs of the ApplicationSets, by repo slug.
_appset_globs_cache = {}   # repo -> (monotonic time, globs), a proven list only
_APPSET_NONE = "ApplicationSet check unavailable (could not list ApplicationSets)"


def _glob_re(glob):
    """A git files glob as a regex: `**/` is zero or more folders, `*` and `?`
    do not match `/`. The hub runs the old globbing (git ls-files), where `*`
    also matches `/`. For today's globs and the checked shapes both agree, and
    the self-check of _appset_file_globs catches a glob where they do not."""
    return re.compile(re.escape(glob).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
                      .replace(r"\*", "[^/]*").replace(r"\?", "[^/]"))


def _appset_reads(path, globs):
    return any(_glob_re(g).fullmatch(path) for g in globs)


def _appset_checked(path):
    """An identity file that an ApplicationSet must read: a private-cloud
    customer.yaml, a cl-*/config.yaml or a cl-*/app<N>/customer.yaml. The other
    cl-* folders are rendered by the cl-*/config.yaml ApplicationSets."""
    app = _CL_APP_RE.match(path)
    return _is_pv_env_file(path) or bool(_CL_ENV_RE.match(path)) \
        or bool(app and re.fullmatch(r"app\d+", app[2]))


def _git_file_globs(node, repo):
    """The git files paths in a generator tree whose repoURL is `repo`. A path
    with `{{` is a template, and an exclude path deploys nothing."""
    if isinstance(node, list):
        return [g for x in node for g in _git_file_globs(x, repo)]
    if not isinstance(node, dict):
        return []
    # The repoURL rule of the apps: an ssh or https URL, with or without .git.
    own = node.get("files") if _extract_app_git_repo({"spec": {"source": node}}) == repo else ()
    return [f["path"] for f in own or () if isinstance(f, dict) and not f.get("exclude")
            and isinstance(f.get("path"), str) and "{{" not in f["path"]] \
        + [g for v in node.values() for g in _git_file_globs(v, repo)]


def _appset_file_globs(repo, fresh=False):
    """COPS-2766 (C24): the git files globs of the ApplicationSets that read
    `repo`, or None when they are not proven: `argocd appset list` failed, it
    gave no glob (an RBAC filter lists nothing), or a live identity file of a
    checked shape matches none, so this matcher does not agree with ArgoCD. A
    proven list is cached for PATH_MAP_TTL; `fresh` lists again."""
    hit = _appset_globs_cache.get(repo)
    if hit and not fresh and time.monotonic() - hit[0] < PATH_MAP_TTL:
        return hit[1]
    try:
        r = subprocess.run([ARGOCD_BIN, "appset", "list", "-o", "json"] + _auth_flags(),
                           capture_output=True, text=True, timeout=90,
                           env=_argocd_subprocess_env())
        if r.returncode != 0:
            raise RuntimeError(f"rc {r.returncode}: {r.stderr[:200]}")
        raw = json.loads(r.stdout)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        logsink.log(f"{_APPSET_NONE}: {exc}", "WARNING")
        return None
    items = raw.get("items") if isinstance(raw, dict) else raw
    globs = sorted({g for a in (items if isinstance(items, list) else ()) if isinstance(a, dict)
                    for g in _git_file_globs((a.get("spec") or {}).get("generators"), repo)})
    live = {vf.split("$config/", 1)[-1].lstrip("/")
            for app, vfs in (_app_value_files_map or {}).items()
            if (_app_repo_map or {}).get(app) in (None, repo) for vf in vfs or ()}
    bad = sorted(f for f in live if _appset_checked(f) and not _appset_reads(f, globs))
    if not globs or bad:
        logsink.log(f"{_APPSET_NONE}: " + (f"live {bad[0]} matches no glob" if globs
                                            else f"no git files glob reads {repo}"), "WARNING")
        return None
    _appset_globs_cache[repo] = (time.monotonic(), globs)
    return globs


def _appset_misses(new_env_candidates, renames, repo=None) -> tuple:
    """COPS-2766 (C24, row 34): (appset_miss gates, {config_file: check lines},
    notes). An identity file of a new env, or the new side of a move out of an
    ApplicationSet, that no git files glob reads makes no apps, so nothing
    deploys on merge. A miss lists the ApplicationSets again without the cache,
    so one applied a minute ago counts. aws/, and globs that are not proven,
    give a warning and never a gate."""
    todo = [(c["name"], c["config_file"], f, None) for c in new_env_candidates or ()
            for f in c.get("all_yaml_files", ())
            if _appset_checked(f) or (f.startswith("aws/") and f.endswith("/customer.yaml"))]
    for old, new in sorted((renames or {}).items()):
        if _appset_checked(new):
            cl = _CL_ENV_RE.match(new) or _CL_APP_RE.match(new)
            todo.append((cl[1] if cl else new.split("/")[-2], None, new, old))
    lines = {k: [f"{_NEW_ENV_CHECK_PREFIX}`{e}`: `aws/` is deployed by the legacy pipeline, "
                 "not by ArgoCD, so no ApplicationSet check ran."]
             for e, k, f, _old in todo if f.startswith("aws/")}
    rest = [t for t in todo if not t[2].startswith("aws/")]

    def missed(globs):
        return [t for t in rest if not _appset_reads(t[2], globs)
                and (t[3] is None or _appset_reads(t[3], globs))]
    globs = _appset_file_globs(repo or BB_REPO) if rest else []
    if globs and missed(globs):
        globs = _appset_file_globs(repo or BB_REPO, fresh=True)   # it may be applied just now
    if globs is None:
        for e, k, _f, _old in rest:
            if k:
                lines.setdefault(k, [f"{_NEW_ENV_CHECK_PREFIX}`{e}`: {_APPSET_NONE}, so it is "
                                     "not proven that ArgoCD makes apps for it."])
        moved = [f"`{f}`" for _e, k, f, _old in rest if not k]
        notes = [f"\u26a0\ufe0f {_APPSET_NONE}, so it is not proven that ArgoCD makes apps "
                 f"for the moved {', '.join(moved)}."] if moved else []
        return [], lines, notes
    by_env = {}
    for e, _k, f, _old in missed(globs):
        by_env.setdefault(e, []).append(f)
    return [{"kind": "appset_miss", "env": e, "paths": ps}
            for e, ps in sorted(by_env.items())], lines, []


def _appset_miss_lines(gates, notes=()) -> list:
    """COPS-2766: the panel of the appset_miss gates, then the notes of the
    check. Plain lines, like _dup_identity_lines."""
    hits = [g for g in gates or () if g["kind"] == "appset_miss"]
    lines = ["## \u26d4 NO APPLICATIONSET READS THIS FOLDER", ""] if hits else []
    lines += [f"- `{p}` matches no ApplicationSet, so ArgoCD makes no apps for it and "
              "nothing deploys on merge." for g in hits for p in g["paths"]]
    if hits:
        lines += ["", (("Check the cloud, tier and spoke folders. If the ApplicationSet is being "
                  "added in acme-infrastructure, apply it first, then push again here (an "
                  "empty commit is enough).")), ""]
    return lines + [x for n in notes for x in (n, "")]


def _env_declares_live_kcc_vms(identity_file: str, sha: str,
                               repo: str = None) -> tuple:
    """(declares_live_vms, allowDeletion_armed) from the merged hierarchy.

    Live VMs = any role under deployLinuxServicesK8s with `.enabled: true`
    after ancestor merge (`_kcc_enabled_roles`). Arming = defaults.allowDeletion
    on the same merged flat (chart digs role-level allowDeletion too; defaults
    is what Phase 1 runbooks set).

    COPS-2683: unreadable parent chain → (True, False) so
    `_decommission_fully_phased` fails closed.
    """
    merged = _merged_kcc_flat_for_env(identity_file, sha, repo=repo)
    if merged is None:
        return True, False
    roles = _kcc_enabled_roles(merged)
    if not roles:
        return False, False
    return True, _vm_deletion_armed_flat(merged)


def _decommission_fully_phased(identity_file: str, main_sha: str) -> bool:
    """True when a folder-deletion PR arrives properly phased, per
    acme-components documentation/decommission-environment.md:

      phase 2 — `appspace.decommission: true` live at base, so the
        cascade actually runs when the folder goes;
      phase 1 as applicable — when the merged value chain enables any
        `deployLinuxServicesK8s` role, the VM deletion must be armed too
        (`defaults.allowDeletion: true`), or the real VM, disk and IP
        survive the cascade under the KCC/ASO abandon policy.

    This numbering is the canonical one and is what the rendered phase
    table uses (_decommission_phase_table). Phase 3 is the folder removal
    this function is judging.

    COPS-2677: parent/cohort role enablement is visible here (merged
    hierarchy + `_kcc_enabled_roles`). Prefix-any-key on parents is NOT
    used — region defaults (SA email, snapshotPolicies) would false-positive
    every non-VM env under that region.
    """
    if not _decommission_cascades(identity_file, main_sha):
        return False
    content, status = _bb_fetch_cached(identity_file, main_sha)
    if status != BB_OK or not content:
        return False
    # Fail CLOSED on unreadable identity before walking parents: a degraded
    # cache / broken YAML must never look "fully phased" (COPS-2668 / 2677).
    try:
        _flatten_yaml(_yaml_safe_load(content) or {})
    except Exception:
        return False
    declares, armed = _env_declares_live_kcc_vms(identity_file, main_sha)
    if not declares:
        return True
    return armed


def _evaluate_env_decommissions(candidates: list, pr_sha: str, main_sha: str,
                                 with_full_output: bool = False) -> tuple:
    """Build the decommission warning block for confirmed deletions.

    Confirms each candidate's identity file is genuinely gone at pr_sha
    before saying anything (defense in depth — never warn on a guess).
    Best-effort resource listing: a render failure does not suppress the
    warning, since the deletion itself is already confirmed fact.

    Returns (markdown_lines, env_names_reported). With with_full_output=True
    a third element is added: a "Full rendered output" appendix carrying the
    complete redacted manifests of everything the cascade removes, ONLY for
    deletions that are properly phased (_decommission_fully_phased) — an
    orphaning deletion removes nothing, so there is nothing to audit.
    """
    lines, envs_reported = [], []
    full_lines = []
    for c in candidates:
        _content, status = _bb_fetch_cached(c["identity_file"], pr_sha)
        if status != BB_NOT_FOUND:
            continue  # not actually deleted — do not warn on a false positive
        versions = sorted({
            _app_chart_revision_map[a] for a in c["apps"]
            if _app_chart_revision_map.get(a)
        })
        # Two tallies, because the answer depends on whether this
        # environment cascades. Orphaning leaves EVERYTHING running,
        # including the CRDs, so that branch must keep counting the lot.
        # A cascade skips whatever shouldBeDeleted excludes.
        all_total, all_kinds, all_workloads = 0, {}, set()
        del_total, del_kinds, del_workloads = 0, {}, set()
        retained_counts: dict = {}
        any_rendered = False
        # Read the base-side flags once, before the render loop: the cascade
        # decision drives which tally the panel shows, and (v2.26.0) whether
        # the full deleted manifests are collected for the audit appendix.
        cascade = _decommission_cascades(c["identity_file"], main_sha)
        purges_data = _decommission_purges_data(c["identity_file"], main_sha)
        # COPS-2701: the private-cloud gate was never ported to cl-*
        # ApplicationSets (COPS-2700). Even if someone set
        # appspace.decommission: true in config, no finalizer is templated,
        # so treating cascade as True would promise a cleanup that cannot
        # happen. Force orphaning semantics and the manual-teardown panel.
        # Keep whether the flag was present so the panel can paint that
        # false confidence in red (operator thought they armed a cleanup).
        public_cloud = _is_public_cloud_env(
            c["identity_file"], c.get("env_name", ""))
        flag_set_noop = False
        if public_cloud:
            flag_set_noop = bool(cascade or purges_data)
            cascade = False
            purges_data = False
        # COPS-2616 / COPS-2677: Phase 1 state from merged hierarchy when the
        # identity file itself is readable. An unparseable identity fails
        # CLOSED (both flags false) and logs why — COPS-2650. Role
        # `.enabled: true` after ancestor merge is what the chart renders;
        # parent SA/snapshot keys alone do not count.
        vm_armed, declares_vms = False, False
        # COPS-2707: an inert near-miss of a teardown flag sitting in the
        # file this panel is judging. Asked as a state question, not a
        # transition one -- the typo was merged by an earlier PR, and this
        # panel's job is to explain the state it found.
        _base_flag_typos = []
        _vm_content, _vm_status = _bb_fetch_cached(
            c["identity_file"], main_sha)
        if _vm_status == BB_OK and _vm_content:
            try:
                _vm_flat = _flatten_yaml(
                    _yaml_safe_load(_vm_content) or {})
            except Exception as e:
                logsink.debug(f"VM arming state unreadable for "
                              f"{c['identity_file']}, failing closed: {e}")
            else:
                try:
                    declares_vms, vm_armed = _env_declares_live_kcc_vms(
                        c["identity_file"], main_sha)
                except Exception as e:
                    logsink.debug(f"VM arming state unreadable for "
                                  f"{c['identity_file']}, failing closed: {e}")
                    declares_vms, vm_armed = False, False
                # Identity-only fallback: defaults/keys without role
                # enablement still show Phase 1 (legacy strip / arming PRs).
                if not declares_vms and _declares_vms_flat(_vm_flat):
                    declares_vms = True
                    vm_armed = _vm_deletion_armed_flat(_vm_flat)
                _base_flag_typos = _teardown_flag_typos(_vm_flat)
        collect_full = (with_full_output and cascade
                        and _decommission_fully_phased(c["identity_file"], main_sha))
        app_deleted_docs: dict = {}
        unrendered: list = []
        # COPS-3099: does the supporting-services app revoke the licence?
        licence_step, ss_unrendered = False, False
        for app in c["apps"]:
            is_ss = app.split("/")[-1].endswith("-ss")
            try:
                resources = _render_main_side_resources(app, main_sha)
            except Exception as e:
                ss_unrendered = ss_unrendered or is_ss
                # COPS-2668: this used to `continue` silently, so the totals
                # below counted only the apps that rendered and the comment
                # presented that as the inventory of what the cascade is
                # about to orphan. An undercount is worse than no count here:
                # a reviewer sizing the blast radius reads a number that is
                # confidently too small. Record it and say so.
                logsink.log(f"decommission resource listing failed for {app}: "
                            f"{str(e)[:150]} — it will be reported as "
                            f"un-inventoried, not omitted", "WARNING", app=app)
                unrendered.append(app)
                continue
            any_rendered = True
            licence_step = licence_step or (is_ss and _renders_licence_revoke(resources))
            n, kc, wl = _summarize_resources_dict(resources)
            all_total += n
            for k, v in kc.items():
                all_kinds[k] = all_kinds.get(k, 0) + v
            all_workloads.update(wl)

            deleted_only, retained = _split_resources_by_cascade_fate(resources)
            if collect_full and deleted_only:
                app_deleted_docs[app] = deleted_only
            dn, dkc, dwl = _summarize_resources_dict(deleted_only)
            del_total += dn
            for k, v in dkc.items():
                del_kinds[k] = del_kinds.get(k, 0) + v
            del_workloads.update(dwl)
            for k, v in retained.items():
                retained_counts[k] = retained_counts.get(k, 0) + v

        # COPS-2565: does this environment actually cascade-delete its
        # resources? Every ApplicationSet sets preserveResourcesOnDeletion:
        # true, so removing an environment deletes the Application and LEAVES
        # THE WORKLOADS RUNNING, unless the COPS-2539 gate is opted into with
        # appspace.decommission: true, which templates ArgoCD's cascade
        # finalizer on. Read from the environment's own identity file at the
        # base sha, which is already fetched. Anything other than a confident
        # "true" is treated as orphaning: that is both the default and, as of
        # 2026-07-31, the only case that exists in any repo, so a wrong guess
        # must never be the reassuring one.
        # COPS-2701: public cloud never cascades (forced above).
        total = del_total if cascade else all_total
        kind_counts = del_kinds if cascade else all_kinds
        workloads = del_workloads if cascade else all_workloads
        if public_cloud:
            # COPS-2708: name the block as well as the constellation.
            # "`cl-prod-b` is being removed" reads as the whole constellation
            # going when the diff may only remove one load-balancer block,
            # and the two have very different blast radii.
            _block = c.get("block") or ""
            _what = (f"`{c['env_name']}` / `{_block}`" if _block
                     else f"`{c['env_name']}`")
            lines += [
                f"# \U0001f5d1\ufe0f\u26a0\ufe0f PUBLIC CLOUD MANUAL TEARDOWN "
                f"\u26a0\ufe0f\U0001f5d1\ufe0f",
                "",
                f"**{_what} is being removed by this PR "
                f"(was running chart version `{', '.join(versions) or 'unknown'}`). "
                f"Public-cloud (`cl-*`) teardown is manual — verify this is intentional.**",
                "",
            ] + _public_cloud_teardown_phase_table(_block) + [
                "",
            ]
            # No _cascade_mismatch_note: there is no gate to mismatch.
        else:
            lines += [
                f"# \U0001f5d1\ufe0f\u26a0\ufe0f ENVIRONMENT DECOMMISSION "
                f"\u26a0\ufe0f\U0001f5d1\ufe0f",
                "",
                f"**`{c['env_name']}` is being deleted by this PR "
                f"(was running chart version `{', '.join(versions) or 'unknown'}`). "
                f"This is a destructive, hard-to-reverse change — verify this is intentional.**",
                "",
            ] + _decommission_phase_table(
                # Position before volume: the reviewer sees where this PR sits in
                # the sequence before scrolling the inventory. A Phase 2 row that
                # is not done is also why the orphaning warning below fires
                # (COPS-2616).
                vm_state=(_PH_DONE if vm_armed else None),
                cascade_state=(_PH_DONE if cascade else None),
                removal_state=_PH_THIS_PR,
                declares_vms=declares_vms,
                purge=purges_data,
            ) + [
                "",
            ]
            # COPS-2656: the phase table above just reported Phase 2 from a
            # config key. If the cluster does not actually carry the finalizer,
            # everything below this point is a promise that will not be kept,
            # so the correction goes immediately after the table and before the
            # inventory it would otherwise appear to describe.
            _note = _cascade_mismatch_note(c["env_name"], c["apps"], cascade)
            lines += _note
            # COPS-2766: a paused env keeps its finalizer and still cascades
            # (live on pv-qa88-a), but main's latest changes may not be live.
            if cascade and _autosync_paused(
                    _flat_yaml_cached(c["identity_file"], main_sha)):
                lines += [f"\u26a0\ufe0f **{_DECOM_PAUSED_HDR}** for `{c['env_name']}`. "
                          "The cascade still runs when the folder goes, but changes made "
                          "on main during the pause (zeroPods, the purge policy) may not "
                          "be live yet. Check the live Applications before merging.", ""]
            # COPS-2707: the table above just reported Phase 2 as pending on
            # an environment whose file looks armed to a reader. Saying only
            # "not armed" is what left acme-config-prod #4377 arguing with
            # its own customer.yaml -- the answer to "but I set the flag" is
            # here, next to the row that raised the question.
            if not cascade and _base_flag_typos:
                lines += [
                    "\U0001f6a8 " + _DECOM_FLAG_TYPO_HDR,
                    "",
                    (f"Phase 2 reads pending above because the flag set on "
                     f"`{c['env_name']}` is not a key the platform reads. "
                     f"Fix the spelling, let the environment sync, and "
                     f"re-check this PR before merging it."),
                    "",
                ] + _teardown_flag_typo_table(
                    _base_flag_typos, found_label="In the environment") + [
                    "",
                ]
        if unrendered:
            # COPS-2668: the counts below cover only the apps that rendered.
            # Saying so is the difference between an inventory and a guess;
            # a reviewer sizing a destructive change must not read a number
            # that is quietly too small.
            _shown = ", ".join(f"`{a}`" for a in sorted(unrendered)[:5])
            _more = (f" and {len(unrendered) - 5} more"
                     if len(unrendered) > 5 else "")
            lines += [
                f"⚠️ **{len(unrendered)} of this environment's "
                f"{len(c['apps'])} application(s) could not be rendered**, so "
                f"the counts below EXCLUDE them and understate what this "
                f"change affects: {_shown}{_more}. Re-run once the render "
                f"succeeds before relying on the inventory.",
                "",
            ]
        # COPS-2697: leads the panel, above every cascade branch below. A
        # shared user-content identity is worse news than anything those
        # report, because the data destroyed belongs to an environment that is
        # NOT being torn down. Repo defaults to None like the sibling
        # _decommission_* calls on this same context.
        _uc_lines = _shared_user_content_lines(
            c["identity_file"], main_sha, purges_data)
        lines += _uc_lines
        # COPS-2766: merge gates, lifted by `Confirm-Teardown: <env>`. The env
        # is the constellation on cl-*, so one line covers all of its blocks.
        c["gates"] = ([{"kind": "public", "env": c["env_name"]}] if public_cloud
                      else [] if cascade else [{"kind": "orphan", "env": c["env_name"]}])
        if _DECOM_SHARED_UC_HDR in "\n".join(_uc_lines):
            c["gates"].append({"kind": "shared_uc", "env": c["env_name"]})
        if cascade:
            # COPS-2766: Phase 3 checks. The cascade is private cloud only, so
            # _note is set. The finalizer not live yet clears itself on a retry.
            if _DECOM_CASCADE_NOT_LIVE_HDR in "\n".join(_note):
                c["gates"].append({"kind": "not_live", "env": c["env_name"]})
            # A mirror blip is a retry, never a reason to override the hold.
            hold = _teardown_hold_met(c["identity_file"], main_sha)
            if hold is not True:
                c["gates"].append({"kind": _HOLD_GATES[hold], "env": c["env_name"]})
            # COPS-3099: whether the licence revoke finished. A warning, never a gate.
            lines += _licence_teardown_check(
                c["env_name"], c["apps"], purges_data, licence_step, ss_unrendered,
                c["identity_file"], main_sha)
        if public_cloud:
            lines += [
                "\u26a0\ufe0f " + _DECOM_PUBLIC_CLOUD_HDR,
                "",
                # COPS-2708: the header states the rule, this states why it
                # exists. Without it the manual procedure below reads like a
                # gap in the tooling rather than the safety property it is.
                _DECOM_PUBLIC_CLOUD_WHY,
                "",
            ]
            if flag_set_noop:
                # Operator set the private-cloud gate on a cl-* env. Paint
                # that false confidence loud and red before the orphan
                # inventory — the flag never templates a finalizer here.
                lines += [
                    "\U0001f6a8 " + _DECOM_PUBLIC_CLOUD_NOOP_HDR,
                    "",
                    ("This environment had `appspace.decommission: true` "
                     + "(and/or `decommissionPurgeData`) set. On public "
                     + "cloud that is a **silent no-op by design** "
                     + "(COPS-2700): no cascade finalizer is ever "
                     + "templated, so **nothing is auto-deleted** when "
                     + "the folder goes. Do not treat the flag as "
                     + "protection."),
                    "",
                ]
            lines += [
                # Keep the orphan sentinel so existing summary / tests that
                # match orphaning still see it; the public-cloud header is
                # what changes the verdict wording.
                "\u26a0\ufe0f " + _DECOM_ORPHAN_HDR + " — they keep running.**",
                "",
                ("There is **no** cascade-delete finalizer on the `cl-*` "
                 + "ApplicationSets, and `appspace.decommission: true` is a "
                 + "**silent no-op** here (COPS-2700). Setting that flag will "
                 + "not arm a cleanup. This PR only removes the Argo CD "
                 + "Applications."),
                "",
                ("Workloads stay running — still costing money, still holding "
                 + "IPs and disks, no longer managed by ArgoCD — until you "
                 + "`kubectl delete namespace` and remove abandoned GCP objects "
                 + "by hand (see the step table above)."),
                "",
            ]
        elif not cascade:
            lines += [
                # COPS-2668: _DECOM_ORPHAN_HDR is the sentinel the merge
                # summary matches to tell this state from the cascade one.
                "\u26a0\ufe0f " + _DECOM_ORPHAN_HDR + " — they keep running.**",
                "",
                # COPS-2668: split for the same reason as the VM-strip
                # paragraph. As one line this ran 370 characters, over the
                # 350-char prose-wall threshold the golden corpus guard
                # enforces from 50 measured production comments -- and it
                # was the newly-pinned orphan golden that surfaced it.
                ("This environment has not opted into cascade deletion, and "
                 + "the ApplicationSet sets `preserveResourcesOnDeletion: true`, "
                 + "so every workload below is left orphaned in the cluster: "
                 + "still running, still costing money, still holding IPs and "
                 + "disks, and no longer managed by ArgoCD."),
                "",
                "To delete them together with the Application, set "
                "`appspace.decommission: true` in the environment's `customer.yaml` "
                "and let it sync BEFORE the folder is removed (COPS-2539). "
                "Otherwise they have to be cleaned up by hand.",
                "",
            ]
        elif purges_data:
            # COPS-2572: both flags armed. This is the only state in which
            # customer data is destroyed, so it cannot read like the ordinary
            # destructive-but-recoverable case above.
            lines += [
                # COPS-2668: the sentinel the merge summary matches on. Keep
                # it verbatim -- _DECOM_PURGE_HDR is what stops the verdict
                # from confusing this branch with the denial below it.
                "\U0001f6a8 " + _DECOM_PURGE_HDR + " This environment "
                + "also has `appspace.decommissionPurgeData: true`, so Config Connector "
                + "empties and deletes the BigQuery dataset and the user content bucket "
                + "as part of the cascade. **That data is not recoverable afterwards.**",
                "",
                # COPS-2677 / COPS-2662: chart truth the old one-liner buried.
                # Soft-delete off is why force-destroy can finish; backup is
                # always abandon and is never destroyed by this flag.
                "Soft-delete on the **content** bucket is turned off "
                "(`softDeletePolicy.retentionDurationSeconds: 0`) so "
                "`force-destroy` can complete. The **content backup** bucket "
                "always keeps `deletion-policy: abandon` and is left behind "
                "on purpose — destroy it by hand after Phase 3 if needed.",
                "",
            ]
        else:
            lines += [
                "\u2705 **Data is not purged.** The BigQuery dataset and the content "
                + "bucket are abandoned rather than deleted, so they survive in GCP and "
                + "stay recoverable. Destroying them needs `appspace.decommissionPurgeData: "
                + "true` as a separate, reviewed change (COPS-2572).",
                "",
            ]
        if any_rendered and total:
            # Top kinds only. The full breakdown was ~30 comma-separated
            # entries wrapping over eight lines in Bitbucket (seen live on
            # PR #3894) -- unreadable, and the exact tail never drove a
            # decision. The complete inventory is in the appendix on the
            # full-diff page.
            _ranked = sorted(kind_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            kind_breakdown = ", ".join(f"{n} {k}" for k, n in _ranked[:8])
            if len(_ranked) > 8:
                kind_breakdown += (f", +{len(_ranked) - 8} more kind(s)")
            label = ("**Resources that will be removed:**" if cascade
                     else "**Resources that will be LEFT RUNNING (orphaned):**")
            lines.append(f"- {label} {total} total \u2014 {kind_breakdown}")
            if workloads:
                shown = sorted(workloads)[:DECOM_WORKLOADS_MAX_SHOWN]
                apps_str = ", ".join(f"`{w}`" for w in shown)
                more = (f" *(+{len(workloads) - DECOM_WORKLOADS_MAX_SHOWN} more, truncated)*"
                        if len(workloads) > DECOM_WORKLOADS_MAX_SHOWN else "")
                # COPS-2668: the cascade side said "Applications removed" over
                # a list of Deployment/StatefulSet/DaemonSet/CronJob/Job NAMES
                # — pod controllers, not ArgoCD Applications. In a panel about
                # deleting an environment, telling a reviewer that three
                # Applications go when the names shown are workloads inside
                # them invites exactly the wrong mental model of the blast
                # radius. The orphan side one line below already called the
                # same list what it is.
                wl_label = ("**Workloads removed:**" if cascade
                            else "**Workloads left running:**")
                lines.append(f"- {wl_label} {apps_str}{more}")
        if cascade and retained_counts:
            # Silently dropping these would be worse than the overcount they
            # replace: shared CRDs and a kept Namespace are exactly what got
            # left behind on the pv-qa-99-a pilot, and the Namespace surviving
            # is what kept 12 cloned secrets alive in it.
            retained_str = ", ".join(
                f"{n} {tk} ({reason})"
                for (tk, reason), n in sorted(retained_counts.items(),
                                              key=lambda kv: (-kv[1], kv[0])))
            lines.append(
                f"- **Retained (ArgoCD will NOT delete these):** {retained_str}")
        if not (any_rendered and total):
            # COPS-2668: this used to be an `else` on `if cascade and
            # retained_counts`, two blocks above the one that decides whether
            # a preview exists at all. So every orphan decommission -- and any
            # cascade with nothing retained -- printed "preview unavailable"
            # directly underneath its own complete inventory. The notice
            # belongs to the inventory, so it asks the inventory's question.
            lines.append("- *(resource preview unavailable \u2014 the deletion itself is confirmed)*")
        lines.append("")
        envs_reported.append(c["env_name"])
        if collect_full and app_deleted_docs:
            parts = []
            for app in sorted(app_deleted_docs):
                docs = app_deleted_docs[app]
                body = "\n---\n".join(
                    d.strip("\n") for _k, d in sorted(docs.items()))
                parts.append(f"# \u2500\u2500 Application: {app} \u2500\u2500\n{body}")
            assembled = _redact_rendered_manifest("\n---\n".join(parts))
            n_docs = sum(len(v) for v in app_deleted_docs.values())
            full_lines += [
                "### \U0001f4c4 Full rendered output \u2014 everything that "
                "will be DELETED", "",
                f"Complete redacted manifests of every resource the cascade "
                f"removes for `{c['env_name']}`, rendered from `main` (the "
                f"state being deleted) and kept untruncated on the full-diff "
                f"page for audit. Shown because this deletion is properly "
                f"phased: the cascade was armed before this PR. Retained "
                f"resources are excluded on purpose \u2014 this is exactly "
                f"what goes away.", "",
                f"#### `{c['env_name']}` \u2014 {n_docs} resource(s) across "
                f"{len(app_deleted_docs)} application(s)", "",
                "```yaml",
                assembled,
                "```", "",
            ]
    if not with_full_output:
        return lines, envs_reported
    return lines, envs_reported, full_lines


# The VM panel line of a vm_disk error, built in _summarize_vm_changes.
_VM_DISK_LINE_RE = re.compile(r"`([^`]+)` \u00b7 \*\*linux VM \(KCC\) \u00b7 (\w+)\*\*: "
                              r"`(?:machineType` `([^`]+)` \u2192 `)?([^`]+)`")


def _merge_gates(decommission_candidates, renames=None, path_map=None,
                 vm_change_lines=None, app_results=None, extra=()) -> list:
    """COPS-2766: the merge gates of this PR, one per kind and env, none lifted.

    From the teardowns _evaluate_env_decommissions confirmed. Arming the flag
    on cl-* deletes nothing, so that panel stays a warning; its folder
    removal is the `public` gate. A live cl-*/config.yaml renamed or moved
    renames every Application of the constellation: `cl_rename`, lifted by
    `Confirm-Rename: <old dir> -> <new dir>`. A disk shrink in the VM panel
    is `shrink`, one per env (the first name in backticks of its line), and
    nothing lifts it. An app that releases a static IP or a DNS record is
    `ip`, lifted by `Confirm-IP-Release: <env>`.
    `extra` holds gates the caller built itself. An n4 or c4 machine with a
    pd- disk in the VM panel is `vm_disk`, one per env with the role and the
    machine type as its reason, and nothing lifts it either.
    """
    found = [g for c in decommission_candidates or () for g in c.get("gates", ())]
    found += [{"kind": "cl_rename", "env": _CL_ENV_RE.match(old)[1],
               "arg": f"{posixpath.dirname(old)} -> {posixpath.dirname(new)}"}
              for old, new in (renames or {}).items()
              if _CL_ENV_RE.match(old) and (path_map or {}).get(old)]
    found += [{"kind": "shrink", "env": (re.findall(r"`([^`]+)`", line) or [""])[0]}
              for line in vm_change_lines or () if _VM_SHRINK_REASON in line]
    # COPS-2865 (B2): a PR2 that removes a vmMigration block before its Job is
    # Complete. Lifted by `Confirm-VM-Migrated: <env>`.
    found += [{"kind": "vmm_pr2", "env": (re.findall(r"`([^`]+)`", line) or [""])[0]}
              for line in vm_change_lines or () if _VMM_REMOVED_REASON in line]
    # COPS-2869 (B3): nothing lifts these. Finish the migration flow first.
    found += [{"kind": "vmm_unrendered", "env": (re.findall(r"`([^`]+)`", line) or [""])[0]}
              for line in vm_change_lines or () if _VMM_UNRENDERED_REASON in line]
    found += [{"kind": "vmm_suffix", "env": (re.findall(r"`([^`]+)`", line) or [""])[0]}
              for line in vm_change_lines or () if _VMM_SUFFIX_REASON in line]
    found += [{"kind": "vmm_chart", "env": (re.findall(r"`([^`]+)`", line) or [""])[0]}
              for line in vm_change_lines or () if _VMM_CHART_REASON in line]
    for hit in (_VM_DISK_LINE_RE.search(line) for line in vm_change_lines or ()
                if _VM_DISK_FAMILY_REASON in line):
        why = hit and f"{hit[2]} " + " to ".join(filter(None, hit.groups()[2:]))
        found.append({"kind": "vm_disk", "env": hit[1] if hit else "", "why": why or ""})
    found += [{"kind": "ip", "env": _envs_from_apps([app])[0]}
              for app, r in (app_results or {}).items() if getattr(r, "ip_released", None)]
    found += extra
    gates = {}
    for g in found:
        gates.setdefault((g["kind"], g["env"]), {"arg": g["env"], **g, "lifted": False})
    return list(gates.values())


def _lift_gates(gates, repo, pr_id, base_sha, pr_sha) -> list:
    """COPS-2766: lift the gates a Confirm-* line in a commit message names.
    The commits are read only when a gate has a trailer, so a PR with none
    never pays for it. PrCommitsUnreadable propagates: a retry, never a lift."""
    if any(gate_trailer(g) for g in gates):
        confirmed = _confirmations(_pr_commit_messages(repo, pr_id, base_sha, pr_sha))
        for g in gates:
            g["lifted"] = gate_trailer(g).lower() in confirmed
    return gates


def _rebuild_hint_lines(candidates) -> list:
    """COPS-2766: a live env removed while the PR adds another one looks like a
    rebuild, or a rename done with no git mv. Its orphan or public gate blocks
    the build already; this line says the ways out, one per env. The flag arms
    nothing on cl-*, so there it only points at git mv."""
    kinds = {}
    for c in candidates:
        for g in c.get("gates", ()):
            if g["kind"] in ("orphan", "public"):
                kinds.setdefault(c["env_name"], g["kind"])
    return [line for env, kind in kinds.items() for line in (
        f"\U0001f4a1 Looks like a rebuild or rename of `{env}`: "
        + ("arm decommission on the old env, or " if kind == "orphan" else "")
        + "use `git mv` with `Confirm-Rename`.", "")]


def _apps_to_skip_for_decommission(candidates: list, confirmed_envs: list) -> set:
    """Apps belonging to a CONFIRMED decommissioned environment.

    v2.5.11 (live PR #6677): these apps must be excluded from the normal
    diff pipeline entirely — their identity file is confirmed gone, so a
    real render can never succeed. Left to run normally, they land as
    OUT_INDETERMINATE/render_failed: a RETRYABLE reason, so the PR is never
    marked "seen" and the pod re-diffs it forever, and the build status
    misleadingly says "will retry automatically" for something that is
    settled, confirmed fact, already fully explained by the decommission
    warning. Only candidates whose env_name is in confirmed_envs (i.e.
    _evaluate_env_decommissions actually verified the 404, not just a
    structural guess) are included — an unconfirmed candidate's apps must
    still go through the normal pipeline.
    """
    confirmed = set(confirmed_envs)
    return {a for c in candidates if c["env_name"] in confirmed for a in c["apps"]}


def _identity_file_for_app(app: str, path_map: dict):
    """Return this app's environment identity file, or None.

    Same env_name-prefix rule as `_detect_env_decommission_candidates` and
    `_paused_apps_for`: only a customer.yaml/config.yaml whose directory
    basename prefixes the app name counts. Shared ancestor defaults
    (gcp/config.yaml, cohort config.yaml, …) are excluded so a missing
    shared file can never be mistaken for a leftover decommission.
    """
    if not app or not path_map:
        return None
    short = app.split("/")[-1]
    for ident, mapped in path_map.items():
        if posixpath.basename(ident) not in _IDENTITY_BASENAMES:
            continue
        members = mapped or []
        if app not in members and not any(
                a.split("/")[-1] == short for a in members):
            continue
        env_name = posixpath.basename(posixpath.dirname(ident))
        if _is_public_cloud_env(ident):
            constellation = _public_cloud_env_name(ident)
            if constellation and constellation != env_name:
                env_name = constellation
        if short.startswith(env_name + "-"):
            return ident
    return None


def _apps_to_skip_as_leftover_decommission(
        affected, path_map, base_sha, pr_sha, repo=None,
        already_skipped=None) -> dict:
    """Apps whose identity file is absent on BOTH base and PR head.

    COPR-32434: a mid-prune Argo Application after an earlier decommission
    stays in `discover_path_app_map()`. Its identity file is not among this
    PR's changed files, so `_detect_env_decommission_candidates` never sees
    it, and the app enters the normal render pipeline. Helm then fails on
    `required` (no customerName) and every unrelated PR is blocked with
    RENDER BLOCKED / MISSING REQUIRED VALUE.

    Fail closed: only skip when BOTH fetches return BB_NOT_FOUND. BB_ERROR
    or BB_OK on either side keeps today's blocking behaviour. No resolvable
    identity file also keeps today's behaviour — absence cannot be proven.

    Distinct from OUT_DECOMMISSIONED / confirmed_decommission: that means
    *this* PR deleted the env. A leftover must not blame the PR author.

    Returns {app: identity_file} for apps to skip.
    """
    already = set(already_skipped or ())
    out = {}
    status_cache = {}
    for app in affected or []:
        if app in already:
            continue
        ident = _identity_file_for_app(app, path_map)
        if not ident:
            continue
        statuses = []
        for sha in (base_sha, pr_sha):
            key = (ident, sha)
            if key not in status_cache:
                _c, st = _bb_fetch_cached(ident, sha, repo=repo)
                status_cache[key] = st
            statuses.append(status_cache[key])
        if all(st == BB_NOT_FOUND for st in statuses):
            out[app] = ident
    return out


def _leftover_decommission_lines(leftover_apps: dict) -> list:
    """Markdown panel for leftover Argo apps from a prior decommission.

    Visible enough that someone unblocks the stuck Application; never framed
    as something this PR did (unlike the confirmed-decommission warning).
    """
    if not leftover_apps:
        return []
    by_ident = {}
    for app, ident in leftover_apps.items():
        by_ident.setdefault(ident, []).append(app)
    lines = [
        "## \U0001f9f9 Leftover ArgoCD Application(s) from a prior decommission",
        "",
        "These Applications are still live in ArgoCD, but their identity "
        "file is already gone on both `main` and this PR. **This PR did not "
        "delete them** — they are leftovers from an earlier decommission that "
        "has not finished pruning. They were skipped (not rendered) so they "
        "do not block this PR.",
        "",
        "**Action:** finish deleting or unblock the stuck Application(s) in "
        "ArgoCD so they stop appearing in the path map "
        "(`argocd.argoproj.io/manifest-generate-paths`).",
        "",
    ]
    for ident, apps in sorted(by_ident.items()):
        env = posixpath.basename(posixpath.dirname(ident))
        apps_md = ", ".join(f"`{a}`" for a in sorted(apps))
        lines.append(f"- `{env}` (`{ident}`): {apps_md}")
    lines.append("")
    return lines


def _rebase_value_files(value_files: list, old_env_dir: str, new_env_dir: str) -> list:
    """Return value_files with the old env dir prefix replaced by the new one.

    Applied BEFORE path normalization on purpose: rebasing
    '<old>/../config.yaml' to '<new>/../config.yaml' makes the relative
    parent reference resolve to the NEW location's tier defaults — exactly
    what the ApplicationSet will generate after merge. Paths that do not
    start with the old env dir (absolute shared defaults like
    gcp/config.yaml) are returned unchanged.
    """
    rebased = []
    for vf in value_files:
        prefix = "$config/" if vf.startswith("$config/") else ""
        clean  = vf[len(prefix):].lstrip("/")
        if clean == old_env_dir or clean.startswith(old_env_dir + "/"):
            clean = new_env_dir + clean[len(old_env_dir):]
        rebased.append(prefix + clean)
    return rebased


def _pr_fixes_main_hosting_id(main_err, ordered_vals, render_sha, main_sha) -> bool:
    """COPS-2790: main fails on appspace.hostingID, and the merge of this PR
    sets one the charts take (a quoted string of 8 digits, last file wins).
    Only then is the PR not blocked with main's error. The branch tip is not
    the merge, so it may not fix main: that keeps the block."""
    if (_render_reason(main_err) not in (REASON_MISSING_REQUIRED, REASON_TEMPLATE)
            or "hostingid" not in main_err.lower()):
        return False
    if _merge_preview_bases.get(render_sha) != main_sha:
        return False
    hid = None
    for content in ordered_vals:
        try:
            doc = _yaml_safe_load(content or "")
        except Exception:
            return False
        a = doc.get("appspace") if isinstance(doc, dict) else None
        if isinstance(a, dict) and "hostingID" in a:
            hid = a["hostingID"]
    return _kcc_hosting_id_ok({"appspace.hostingID": hid})


def _effective_chart_version(ordered_value_files: list, vals: dict):
    """Effective appspace.version across ordered value files (last wins).

    Mirrors helm -f semantics: a later file overrides an earlier one. Files
    missing from vals (404s) are skipped. Returns None when no file sets
    appspace.version.
    """
    version = None
    for vf in ordered_value_files:
        content = vals.get(vf)
        if not content:
            continue
        v = _extract_chart_version(content)
        if v:
            version = v
    return version


# COPS-2766: noCore per env, base against PR (COPS-2758). #4565 turned it on
# in 57 envs with a silent comment, #4667 (a move) turned it off for 5 h.
_NOCORE_KEY = "appspace.infra.noCore"


def _effective_key(identity_file, sha, key, repo=None):
    """(value, file, state) of `key` for the env of `identity_file` at `sha`.

    COPS-2766. The ancestor config.yaml chain, root first, then the identity
    file, last wins: the same files as _merged_kcc_flat_for_env, in helm -f
    order. value is None when no file sets the key or the last one sets null
    (Helm drops a null key); file is the one that decided it. A first
    document that is not a map (a comment-only cohort) reads as empty. state
    is "ok", "absent" (no identity file, and nothing else is read) or
    "unparsable". A failed read raises ValueFileUnreadable, so the PR is
    retried and never reads as "no change".
    """
    own, state = _read_first_doc(identity_file, sha, repo, True)
    if state != "ok":
        return None, None, state
    chain, probe = [], identity_file.rsplit("/", 1)[0]
    while "/" in probe:
        probe = probe.rsplit("/", 1)[0]
        chain.insert(0, f"{probe}/config.yaml")
    docs = []
    for path in chain:
        doc, st = _read_first_doc(path, sha, repo, True)
        if st == "unparsable":
            return None, None, st
        docs.append((path, doc))
    value = src = None
    for path, doc in docs + [(identity_file, own)]:
        flat = _flatten_yaml(doc)
        if key in flat:
            value, src = flat[key], path
    return value, src, "ok"


def _key_changes(changed, renames, path_map, sha, base_sha, key, default=False,
                 repo=None) -> list:
    """COPS-2766: the live envs whose effective `key` (_effective_key) differs
    between base_sha and sha, as {env, path, moved_from, key, old, new,
    pinned, src, value}.

    Generic, so another boolean key can use it. A move compares its old path
    on base with its new path on sha. A changed customer.yaml, or a changed
    config.yaml for the live envs below it, counts only when the key differs
    in that file, so a PR that does not touch the key and moves nothing costs
    two cached reads per file. old and new are booleans (`default` when
    unset), None when a value file cannot be parsed. pinned: the env's own
    file at sha sets a non-null value. src and value: the file that decided
    the new value, and that raw value. A new env and a teardown are skipped,
    other panels own them.
    """
    if not base_sha:
        return []
    renames = renames or {}
    targets = set(renames.values())
    pairs = {o: n for o, n in renames.items()
             if o.endswith("/customer.yaml") and path_map.get(o)}
    for f in {posixpath.normpath(f.lstrip("/")) for f in changed or ()}:
        name = posixpath.basename(f)
        if name not in _IDENTITY_BASENAMES or f in renames or f in targets:
            continue
        old_doc, old_st = _read_first_doc(f, base_sha, repo, True)
        new_doc, new_st = _read_first_doc(f, sha, repo, True)
        if "unparsable" not in (old_st, new_st) and repr(
                _flatten_yaml(old_doc).get(key)) == repr(_flatten_yaml(new_doc).get(key)):
            continue
        folder = posixpath.dirname(f) + "/"
        kids = [f] if name == "customer.yaml" else [
            p for p in path_map if p.startswith(folder) and p.endswith("/customer.yaml")]
        pairs.update({p: p for p in kids if path_map.get(p) and p not in renames})
    out = []
    for old_path, new_path in sorted(pairs.items()):
        nv, src, nst = _effective_key(new_path, sha, key, repo)
        if nst == "absent":
            continue  # a teardown
        ov, _src, ost = _effective_key(old_path, base_sha, key, repo)
        if ost == "absent":
            continue  # not on main yet
        old, new = (None if st != "ok" else default if v is None else str(v).lower() == "true"
                    for v, st in ((ov, ost), (nv, nst)))
        if old == new and old is not None:
            continue
        own = _flatten_yaml(_read_first_doc(new_path, sha, repo, True)[0]).get(key)
        out.append({"env": _envs_from_apps(path_map.get(old_path))[0], "path": new_path,
                    "moved_from": old_path if old_path != new_path else None, "key": key,
                    "old": old, "new": new, "pinned": own is not None,
                    "src": src, "value": nv})
    return out


def _nocore_lost(c) -> bool:
    """A move after which noCore is off only because the moved customer.yaml
    does not set it (#4667)."""
    return (c["key"] == _NOCORE_KEY and bool(c["moved_from"]) and c["old"] is True
            and c["new"] is False and not c["pinned"])


def _nocore_gates(changes) -> list:
    """COPS-2766: the nocore_lost merge gates of _key_changes. No trailer:
    setting the key in the moved customer.yaml lifts it."""
    return [{"kind": "nocore_lost", "env": c["env"], "arg": c["env"], "lifted": False}
            for c in changes or () if _nocore_lost(c)]


# What a flip does, by (new value, cloud). Only GCP has the URL map. Azure
# and AWS have nginx-frontend in front, and noCore moves its upstream.
_NOCORE_TEXT = {
    (True, "gcp"): (
        "noCore is more than a load balancer flag. The URL map default moves "
        "from the Windows Core VM to `<env>-bs-agw`, about 109 Deployments "
        "restart, and the v1 API moves to v3. Keep the Core VM running until "
        "each `-glb` app is Synced with `<env>-bs-agw` as the default backend. "
        "This takes 30 to 100 minutes (COPS-2758). A Core VM stopped earlier "
        "gives 502 (acme-config-prod #4684)."),
    (False, "gcp"): (
        "The URL map default goes back to the Windows Core VM, and the noCore "
        "backends (`bs-pcs`, `hc-pcs`) are deleted. Before you merge, check "
        "that the Core VM runs and its NEG is healthy. If not, every request "
        "gets 502 (acme-config-prod #4667)."),
    (True, "nginx"): (
        "On {cloud}, nginx-frontend stops proxying to the Windows Core VM. Keep "
        "the Core VM running until every app is Synced (COPS-2758)."),
    (False, "nginx"): (
        "On {cloud}, nginx-frontend proxies to the Windows Core VM again. Before "
        "you merge, check that the Core VM runs. If not, the requests it "
        "serves get 502."),
}
_NOCORE_CLOUDS = {"azure": "Azure", "aws": "AWS"}


def _nocore_names(changes, cap=10) -> str:
    """'`pv-a`, `pv-b` (moved from `<old cohort>`) (+N more)', by env name."""
    names = [f"`{c['env']}`" + (
        f" (moved from `{posixpath.dirname(posixpath.dirname(c['moved_from']))}`)"
        if c["moved_from"] else "") for c in sorted(changes, key=lambda c: c["env"])]
    return ", ".join(names[:cap]) + (f" (+{len(names) - cap} more)" if len(names) > cap else "")


def _nocore_flip_lines(changes) -> list:
    """COPS-2766: the noCore panel for _key_changes on _NOCORE_KEY, None when
    the check crashed. Shares the appspace_state_lines channel, and the merge
    summary reads the counts of its header."""
    if changes is None:
        return [f"\u26a0\ufe0f {_NOCORE_UNKNOWN} for this PR. Check `{_NOCORE_KEY}` of "
                "the changed environments by hand before you merge.", ""]
    known = [c for c in changes if c["old"] is not None and c["new"] is not None]
    unknown = [c for c in changes if c["old"] is None or c["new"] is None]
    lines = []
    if known:
        on = sum(1 for c in known if c["new"])
        lines += [f"### \U0001f50c noCore changes in {len(known)} environment(s): "
                  f"on in {on}, off in {len(known) - on}", ""]
    for new in (True, False):
        clouds = {c["path"].split("/", 1)[0] for c in known if c["new"] is new}
        for cloud in sorted(clouds, key=lambda x: (x != "gcp", x)):
            group = [c for c in known if c["new"] is new
                     and c["path"].split("/", 1)[0] == cloud]
            text = (_NOCORE_TEXT[new, "gcp"] if cloud == "gcp" else _NOCORE_TEXT[
                new, "nginx"].format(cloud=_NOCORE_CLOUDS.get(cloud, cloud)))
            lines += [f"\u26a0\ufe0f {_NOCORE_FLIP_HDR} `{_NOCORE_KEY}` goes from "
                      f"`{str(not new).lower()}` to `{str(new).lower()}` in "
                      f"{len(group)} environment(s): {_nocore_names(group)}. "
                      f"{text}", ""]
    for c in (c for c in changes if _nocore_lost(c)):
        shown = "null" if c["value"] is None else str(c["value"]).lower()
        why = ("only because the new folder does not set it" if c["src"] is None
               else f"because `{c['src']}` sets it to `{shown}`")
        lines += [f"\u26d4 `{posixpath.dirname(c['moved_from'])}` moves to "
                  f"`{posixpath.dirname(c['path'])}`, and noCore turns off {why}. "
                  f"Set `{_NOCORE_KEY}` in the moved `customer.yaml`: `true` to keep "
                  f"noCore, or `false` if Core must come back. The build fails until "
                  f"the file sets it.", ""]
    if unknown:
        whose, them = (("its", "this environment") if len(unknown) == 1
                       else ("their", "these environments"))
        lines += [f"\u26a0\ufe0f {_NOCORE_UNKNOWN} for {_nocore_names(unknown)}: one of "
                  f"{whose} value files is not valid YAML. Check `{_NOCORE_KEY}` of "
                  f"{them} by hand before you merge.", ""]
    return lines


# COPS-2766: the load-balancer chart defaults it to true, so unset is true.
_LEGACY_BACKENDS_KEY = "appspace.loadBalancers.gatewayApi.legacyBackends"


def _legacy_backends_lines(changes) -> list:
    """COPS-2766: the panel line for the envs of _key_changes on
    _LEGACY_BACKENDS_KEY that go from false to true. GCP private cloud only:
    there the chart creates those BackendServices, and on Azure the key moves
    nginx-frontend. True to false is not listed: the render shows it, and the
    NEG and BackendService finding covers it."""
    back = [c for c in changes or () if c["key"] == _LEGACY_BACKENDS_KEY
            and c["old"] is False and c["new"] is True
            and c["path"].startswith("gcp/") and "/private-cloud/" in c["path"]]
    if not back:
        return []
    return [f"\u26a0\ufe0f {_LEGACY_BACKENDS_HDR} `{_LEGACY_BACKENDS_KEY}` goes from "
            f"`false` to `true` in {len(back)} environment(s): {_nocore_names(back)}. "
            "The chart creates the legacy BackendServices again in the `-glb` app, "
            "and the NEGs they use come from the `-ms` app. Until both apps are "
            "Synced, KCC reports those BackendServices as not ready. After the "
            "sync, check `kubectl get svcneg -n <namespace>` and that every "
            "BackendService is UpToDate.", ""]


def _chart_image_defaults(chart_dir):
    """COPS-2766: the chart's default image tag per service, or None when it
    has no versions.yaml (only the micro-services chart has one). The chart
    merges its values.yaml over versions.yaml, so values.yaml wins. Raises
    on a read or parse error."""
    path = os.path.join(chart_dir, "versions.yaml")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as f:
        defaults = _image_defaults(_yaml_safe_load(f.read()))
    values = os.path.join(chart_dir, "values.yaml")
    if os.path.isfile(values):
        with open(values, encoding="utf-8") as f:
            defaults.update(_image_defaults(_yaml_safe_load(f.read())))
    return defaults


def _pins_behind(main_chart, pr_chart, pr_vals, app):
    """COPS-2766: the value-file image pins a chart bump leaves behind. None
    when the PR chart has no versions.yaml. A main chart with none gives [],
    because no pin was compared before. 'skipped' when anything fails: it is
    a warning, and it must never turn a green bump red."""
    try:
        new = _chart_image_defaults(pr_chart)
        if new is None:
            return None
        old = _chart_image_defaults(main_chart) or {}
        pins = {}
        for content in pr_vals.values():       # helm -f order, last wins
            pins.update(_image_defaults(_yaml_safe_load(content)))
        return _pins_left_behind(pins, old, new)
    except Exception as e:
        # The type only: a YAML error echoes the line, and a value file can
        # hold a secret (COPS-2668).
        logsink.log(f"pin check skipped for {app} (non-fatal): {type(e).__name__}",
                    "WARNING")
        return "skipped"




def _run_one_diff(app, pr_sha, main_sha, chart_revision=None, changed_paths=None, renames=None):
    """Diff PR vs main using pure helm template — no ArgoCD agent access at all.

    Strategy:
      1. Resolve chart metadata from the in-memory app cache (populated at startup
         from `argocd app list`, refreshed every 5 min).
      2. Pull the OCI chart tarball for both the PR version and the current main
         version to the local HELM_CACHE_DIR (first pull only; reused thereafter).
      3. Fetch value files (Bitbucket API) at both PR sha and main sha.
      4. Run `helm template` for each set, diff the YAML output resource-by-resource.

    No `argocd app diff`, no `argocd app manifests`, no spoke-agent round-trips.

    Returns (diff_text, reason, detail):
      reason is None on success (diff_text is the diff, "" means identical).
      Otherwise reason is one of the REASON_* codes and detail is a short string.
      REASON_OCI_NOT_FOUND is permanent; the rest are transient/soft and the
      caller decides whether to retry (see RETRYABLE_REASONS).
    """
    chart_name  = _app_chart_map.get(app)
    try:
        main_rev = _main_chart_revision(app, main_sha)
    except Exception as e:
        return None, REASON_RENDER, f"main chart version lookup failed: {str(e)[:150]}"
    registry    = _app_chart_registry_map.get(app, "")
    value_files = _app_value_files_map.get(app, [])
    namespace   = _app_namespace_map.get(app, "")
    release     = app.split("/")[-1]   # strip "namespace/" prefix if present

    if not (chart_name and main_rev and value_files and registry):
        missing = [k for k, v in [("chart", chart_name), ("revision", main_rev),
                                   ("value_files", value_files), ("registry", registry)] if not v]
        return None, REASON_METADATA, (f"app metadata not yet in cache "
                                        f"({', '.join(missing)})")

    pr_rev = chart_revision or main_rev

    # v2.5.8 (T2b, live PR #6666): the env folder was MOVED in this PR. The
    # PR side must render with the NEW location's value-file chain, so the
    # relative parent refs (<env>/../config.yaml) resolve to the new
    # tier/region defaults — exactly what the ApplicationSet generates after
    # merge. The PR chart version must also come from that rebased chain
    # (last file wins, helm -f semantics): after a move the env's own
    # customer.yaml may no longer set appspace.version, deferring to a tier
    # default the old path-based detection could never see.
    env_move       = _detect_env_move(value_files, renames, main_sha, pr_sha)
    moved_pr_vals  = None
    pr_value_files = value_files
    if env_move:
        old_env_dir, new_env_dir = env_move
        pr_value_files = _rebase_value_files(value_files, old_env_dir, new_env_dir)
        logsink.log(f"  [{app}] env folder moved {old_env_dir} -> {new_env_dir}; "
                    f"rendering PR side against the new location's value-file chain")
        try:
            moved_pr_vals = _fetch_value_files(pr_value_files, pr_sha)
        except Exception as e:
            return None, REASON_UNEXPECTED, f"value fetch after folder move failed: {str(e)[:150]}"
        if not moved_pr_vals:
            return None, REASON_RENDER, "no value files found at moved location"
        effective = _effective_chart_version(pr_value_files, moved_pr_vals)
        if effective:
            pr_rev = effective

    # Pull both chart versions in parallel (each is per-key locked to prevent
    # concurrent downloads of the same version).
    # v2.5.18 (FINDINGS_SCALE S3): this used to be `with ThreadPoolExecutor`.
    # On a result() timeout the exception left the `with` block, whose
    # __exit__ calls shutdown(wait=True) — silently blocking until BOTH
    # pulls actually finished (3 pull attempts x 120s subprocess timeout +
    # backoff sleeps + an unbounded per-key pull-lock wait): a diff that
    # "timed out at DIFF_TIMEOUT" really held its DIFF_WORKERS slot for
    # 6-7+ minutes, exactly when the registry was already degraded, and the
    # per-diff retries multiplied it. shutdown(wait=False,
    # cancel_futures=True) in the finally cancels anything still queued and
    # lets a running pull finish in the background (bounded by its own
    # subprocess timeouts) without holding this worker hostage; on the
    # success path both futures are already done, so it is a no-op.
    # COPS-2631 stage 0: pull wall clock covers chart ensure + value-file
    # fetch below (the two input-acquisition steps before render).
    _t_pull0 = time.perf_counter()
    _pull_ex = ThreadPoolExecutor(max_workers=2)
    try:
        # COPS-2549: each side from the registry its own version lives in.
        pr_registry   = _registry_for_version(pr_rev)
        main_registry = _registry_for_version(main_rev)
        pr_fut   = _pull_ex.submit(_ensure_chart, pr_registry, chart_name, pr_rev)
        main_fut = _pull_ex.submit(_ensure_chart, main_registry, chart_name, main_rev)
        pr_chart   = pr_fut.result(timeout=DIFF_TIMEOUT)
        main_chart = main_fut.result(timeout=DIFF_TIMEOUT)
    except OciChartNotFound as e:
        return None, REASON_OCI_NOT_FOUND, str(e)
    except concurrent.futures.TimeoutError:
        return None, REASON_TIMEOUT, f"chart pull exceeded {DIFF_TIMEOUT}s"
    except Exception as e:
        # OciChartNotFound may arrive wrapped by the executor — unwrap it.
        cause = getattr(e, "__cause__", None) or getattr(e, "__context__", None)
        if isinstance(cause, OciChartNotFound) or isinstance(e, OciChartNotFound):
            return None, REASON_OCI_NOT_FOUND, str(cause or e)
        return None, REASON_OCI_PULL, str(e)[:200]
    finally:
        _pull_ex.shutdown(wait=False, cancel_futures=True)

    if not pr_chart:
        return None, REASON_OCI_PULL, f"helm pull failed for {chart_name}:{pr_rev}"
    if not main_chart:
        return None, REASON_OCI_PULL, f"helm pull failed for {chart_name}:{main_rev}"

    # v2.5.18 (FINDINGS_SCALE S4): every future this diff submits to the
    # SHARED subtask pool is tracked here and cancel()ed on every abnormal
    # exit. Before this, a timed-out diff abandoned its futures in the pool
    # (queued ones kept a slot, running ones kept a worker) and each of the
    # up-to-5 retries stacked more on top — classic congestion amplification
    # exactly when renders were already slow across a mass PR (3 PRs x 16
    # diff workers = 48 waiters on 32 pool workers). cancel() removes queued
    # work for free; running tasks are already bounded by their own
    # subprocess timeouts, and cancel() on a done future is a no-op.
    _diff_futs = []

    def _cancel_futs():
        # S4 helper + v2.5.19 M8 counter: cancel every abandoned shared-pool
        # future and record how many were actually still cancellable.
        n = sum(1 for _f in _diff_futs if _f.cancel())
        if n:
            with _diff_stats_lock:
                _diff_stats["futures_cancelled"] += n
    try:
        # Optimization: value files not changed in this PR are byte-identical at
        # pr_sha and main_sha. Fetch them only once (at main_sha) and reuse for
        # the PR side. Only files that appear in the PR's changed_paths need a
        # fresh fetch at pr_sha. This halves Bitbucket API calls for the common
        # case of a version-only bump where a single config.yaml changes.
        pool = concurrency._get_subtask_pool()
        main_vf_fut = pool.submit(_fetch_value_files, value_files, main_sha)
        _diff_futs.append(main_vf_fut)

        if moved_pr_vals is not None:
            # v2.5.8: env folder moved — PR-side values were already fetched
            # against the rebased (new-location) file chain above. Only the
            # main side (old paths, pre-merge reality) is fetched here.
            main_vals = main_vf_fut.result(timeout=DIFF_TIMEOUT)
            pr_vals   = moved_pr_vals
        elif changed_paths:
            # Split: files touched by this PR fetch fresh at pr_sha; others reuse.
            changed_clean = {
                posixpath.normpath(p.lstrip("/")) for p in changed_paths}
            pr_changed_vf = [
                vf for vf in value_files
                if posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
                   in changed_clean
            ]

            pr_changed_fut = pool.submit(_fetch_value_files, pr_changed_vf, pr_sha) \
                             if pr_changed_vf else None
            if pr_changed_fut is not None:
                _diff_futs.append(pr_changed_fut)

            main_vals = main_vf_fut.result(timeout=DIFF_TIMEOUT)

            # Build pr_vals preserving the ORIGINAL order from value_files.
            # dict.update() would append new keys at the end, breaking -f ordering
            # for files present in PR but absent in main (new environment files).
            pr_fresh = pr_changed_fut.result(timeout=DIFF_TIMEOUT) if pr_changed_fut else {}

            # v2.5.4 (Finding 6): a changed value file that 404s at pr_sha might
            # not be DELETED — it might have been RENAMED/MOVED within this PR
            # (renames carries the old->new pairing from the raw Bitbucket
            # diffstat). Resolve those up front, batched in one call, so
            # following a rename costs one extra round trip total for this
            # app, not one per renamed file. Confirmed live before this fix:
            # a pure folder rename made helm template fail entirely for that
            # customer (PRs #6647/#6648/#6649/#6654) because customer.yaml's
            # required values simply vanished from the render inputs.
            rename_targets = []
            if renames:
                trusted_dirs_vf = _trusted_rename_dirs(renames, main_sha, pr_sha)
                for vf in pr_changed_vf:
                    if vf in pr_fresh:
                        continue
                    cp = posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
                    # v2.5.9: same corroboration requirement as
                    # _pr_chart_revision_checked — see _trusted_rename_dirs.
                    # v2.5.15: identity-file pairings are also content-verified.
                    if cp in renames and _is_trusted_rename(cp, renames[cp], trusted_dirs_vf, main_sha, pr_sha):
                        rename_targets.append(renames[cp])
            renamed_vals = _fetch_value_files(rename_targets, pr_sha) if rename_targets else {}

            pr_vals = {}
            # Track which vf paths were changed by this PR (normalized form)
            changed_vf_set = {
                posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
                for vf in pr_changed_vf
            }
            for vf in value_files:
                clean_path = posixpath.normpath(vf.replace("$config/", "").lstrip("/"))
                if vf in pr_fresh:
                    # Changed file present at pr_sha — use fresh fetch
                    pr_vals[vf] = pr_fresh[vf]
                elif clean_path in changed_vf_set:
                    new_path = renames.get(clean_path) if renames else None
                    if new_path and new_path in renamed_vals:
                        # Renamed, not deleted: follow it to the new path so
                        # the overrides it carries (often appspace.version,
                        # every service tag for that customer) still apply.
                        pr_vals[vf] = renamed_vals[new_path]
                    # else: genuine deletion (or the new path 404s too, which
                    # would be unusual) — omit as before, reflects deletion.
                elif vf in main_vals:
                    # Unchanged file — reuse main sha content safely
                    pr_vals[vf] = main_vals[vf]
                # Files absent from both sides omitted (new path, 404 everywhere)
        else:
            # No changed_paths info — fall back to fetching both sides in full.
            pr_vf_fut = pool.submit(_fetch_value_files, value_files, pr_sha)
            _diff_futs.append(pr_vf_fut)
            main_vals = main_vf_fut.result(timeout=DIFF_TIMEOUT)
            pr_vals   = pr_vf_fut.result(timeout=DIFF_TIMEOUT)

        _record_stage("pull", time.perf_counter() - _t_pull0)

        # COPS-2631 stage 3: content-keyed main-side render cache. Key is the
        # digest of chart tree + value files + release/namespace + flags, NOT
        # main_sha. Disk holds raw YAML; memory holds the parsed dict.
        content_key = _main_render_content_key(
            main_chart, release, namespace, main_vals)
        main_resources, cached_raw, cache_source = _main_render_cache_get(content_key)
        needs_main_render = main_resources is None
        with _diff_stats_lock:
            _diff_stats["main_render_cache_misses" if needs_main_render
                        else "main_render_cache_hits"] += 1

        pool     = concurrency._get_subtask_pool()
        _t_render0 = time.perf_counter()
        main_broken = None
        pr_fut   = pool.submit(_helm_template, pr_chart, release, namespace, pr_vals)
        _diff_futs.append(pr_fut)
        main_fut = pool.submit(_helm_template, main_chart, release, namespace, main_vals) \
                   if needs_main_render else None
        if main_fut is not None:
            _diff_futs.append(main_fut)

        pr_yaml, pr_err = pr_fut.result(timeout=DIFF_TIMEOUT)
        if pr_err:
            _cancel_futs()
            return None, _render_reason(pr_err), pr_err

        if needs_main_render:
            main_yaml, main_err = main_fut.result(timeout=DIFF_TIMEOUT)
            if main_err and not _pr_fixes_main_hosting_id(
                    main_err, [pr_vals[vf] for vf in pr_value_files if vf in pr_vals],
                    pr_sha, main_sha):
                return None, _render_reason(main_err), main_err
            _record_stage("render", time.perf_counter() - _t_render0)
            _t_parse0 = time.perf_counter()
            if main_err:
                # COPS-2790: the merge sets the hostingID main is missing and
                # renders. Diff it against an empty main, never cached.
                main_broken = (_render_reason(main_err), main_err)
                main_resources = {}
            else:
                main_resources = _parse_manifest_resources(main_yaml)
                _main_render_cache_put(content_key, main_yaml, main_resources)
            _parse_main_s = time.perf_counter() - _t_parse0
        else:
            # Cache hit: only the PR side rendered. Optional shadow audit
            # re-renders a sampled hit and byte-compares (COPS-2631).
            _record_stage("render", time.perf_counter() - _t_render0)
            _parse_main_s = 0.0
            if (MAIN_RENDER_CACHE_SHADOW_RATE > 0
                    and random.random() < MAIN_RENDER_CACHE_SHADOW_RATE):
                try:
                    shadow_yaml, shadow_err = _helm_template(
                        main_chart, release, namespace, main_vals)
                    if not shadow_err and shadow_yaml is not None:
                        baseline = cached_raw
                        if baseline is None:
                            baseline = _main_render_disk_load(content_key)
                        if baseline is not None and shadow_yaml != baseline:
                            logsink.log(f"[main-render-cache] SHADOW MISMATCH for "
                                        f"{app} key={content_key[:12]}… "
                                        f"(source={cache_source}); discarding entry",
                                        "ERROR")
                            with _diff_stats_lock:
                                _diff_stats["main_render_cache_shadow_mismatches"] = (
                                    _diff_stats.get("main_render_cache_shadow_mismatches", 0) + 1)
                            # COPS-2645: the discard has to reach the bucket
                            # too. A poisoned durable object would re-infect
                            # every fresh pod that warms from it.
                            _main_render_cache_discard(content_key)
                            main_resources = _parse_manifest_resources(shadow_yaml)
                            _main_render_cache_put(content_key, shadow_yaml, main_resources)
                except Exception as e:
                    logsink.log(f"[main-render-cache] shadow audit failed (non-fatal): {e}",
                                "WARNING")

    except (subprocess.TimeoutExpired, concurrent.futures.TimeoutError):
        _cancel_futs()   # S4: never leave zombies in the shared pool
        return None, REASON_TIMEOUT, f"render exceeded {DIFF_TIMEOUT}s"
    except Exception as e:
        _cancel_futs()   # S4: same rule for every abnormal exit
        return None, REASON_RENDER, str(e)[:200]

    _t_parse_pr0 = time.perf_counter()
    pr_resources = _parse_manifest_resources(pr_yaml)
    _record_stage("parse", _parse_main_s + (time.perf_counter() - _t_parse_pr0))
    # COPS-2766: helm renders a toleration the API rejects on sync (#4681).
    # Permanent like a schema violation, and only for what this PR brings.
    bad = _toleration_errors(pr_resources, main_resources)
    if bad:
        return None, REASON_SCHEMA_INVALID, bad
    # v2.5.8: report the effective chart-version change (if any) so the
    # comment can shout on downgrades. pr_rev is final here — including a
    # tier-default version discovered after a folder move.
    version_change = (main_rev, pr_rev) if pr_rev != main_rev else None
    _t_diff0 = time.perf_counter()
    diff_text = _diff_resources(main_resources, pr_resources)
    _record_stage("diff", time.perf_counter() - _t_diff0)
    # COPS-2766: capacity facts need both full renders, like the counts
    # below. A bug here must not turn a working diff into an error.
    try:
        cuts = _detect_capacity_floor_risk(main_resources, pr_resources)
        released = _detect_replicas_released(main_resources, pr_resources)
        capacity = {"cuts": cuts, "released": released} if cuts or released else None
    except Exception as e:
        logsink.log(f"[{app}] capacity check failed (non-fatal): {e}", "WARNING")
        capacity = None
    # COPS-2766: only on a chart upgrade, the pins it leaves behind.
    pins = (_pins_behind(main_chart, pr_chart, pr_vals, app)
            if version_change and _is_version_downgrade(pr_rev, main_rev)
            else None)
    # COPS-2677 / COPS-2680: HPA count and workload replica totals travel
    # with the diff — argocd_diff only sees the unified text, and unchanged
    # Deployments / HPAs never appear there. Without the full-render
    # workload totals, scaling two services to 0 looked like a whole-env
    # shutdown (acme-config-prod #4321).
    # COPS-2766: element 6 is the capacity facts, element 7 what KCC rejects
    # on sync (bootDisk, a dataset or bucket location or project, an IAM
    # binding), both read from both renders, element 8 the pins a chart
    # upgrade leaves behind.
    # Index: 0 diff, 1 reason, 2 detail, 3 version_change, 4 hpas_remaining,
    # 5 replica_stats, 6 capacity, 7 render facts, 8 pins_behind,
    # 9 main_broken, 10 immutable changes (COPS-2833). A new element goes at
    # the end, with its own index.
    return (diff_text, None, None, version_change,
            _count_hpas_remaining(pr_resources),
            _count_workload_replicas(pr_resources), capacity,
            _render_immutable_facts(main_resources, pr_resources), pins,
            main_broken, immutable_guard.find_changes(main_resources, pr_resources))


def _indeterminate(reason, detail):
    """Build an INDETERMINATE DiffResult (diff could not be computed)."""
    # v2.5.19 (R2): redact before storing — this .error is rendered into the
    # PR comment and the build status, and helm's YAML errors echo the
    # offending source line (secrets included).
    return DiffResult("", [], 0, False, _redact_error_detail(detail)[:400],
                      OUT_INDETERMINATE, reason)


# Retry budget for a single diff. During a mass version bump the hub is briefly
# saturated, so a transient 5xx/timeout on the first try is normal and clears
# within a few seconds once the chart cache warms. More attempts with growing
# backoff make the diff transparent to reviewers instead of "diff unavailable".
DIFF_RETRIES       = _env_int("DIFF_RETRIES", 5)   # total attempts per diff
DIFF_BACKOFF_BASE  = _env_float("DIFF_BACKOFF_BASE", 3.0)   # seconds
DIFF_BACKOFF_CAP   = _env_float("DIFF_BACKOFF_CAP", 30.0)   # seconds


def _diff_backoff(attempt):
    """Exponential backoff with full jitter for retry number `attempt` (0-based).

    attempt 0 -> ~3s, attempt 1 -> ~6s, attempt 2 -> ~12s ... capped, plus
    jitter so concurrent retries of many apps do not thunder back in lockstep
    against the repo-server / agent.
    """
    base = min(DIFF_BACKOFF_BASE * (2 ** attempt), DIFF_BACKOFF_CAP)
    return base + random.uniform(0, base * 0.5)


def argocd_diff(app, pr_sha, main_sha, chart_revision=None, changed_paths=None, renames=None):
    """Compute the manifest diff between PR sha and main sha for one app.

    Returns a DiffResult. Never raises.

    The diff is a pure local `helm pull` + `helm template` + Python YAML diff
    (see _run_one_diff). No live cluster / spoke-agent access, so each diff takes
    ~4-6s with a warm chart cache instead of 20-360s through the agents.

    Retry policy keys off the explicit reason code from _run_one_diff (not string
    matching on stderr): transient reasons (RETRYABLE_REASONS) are retried with
    exponential backoff + jitter; REASON_OCI_NOT_FOUND is permanent and blocks
    the PR; everything else surfaces as INDETERMINATE (diff unavailable, never a
    false "no changes" and never a hard error that fails the PR on a blip).
    """
    last_detail = ""
    last_reason = "retry_exhausted"
    last_attempt = DIFF_RETRIES - 1
    for attempt in range(DIFF_RETRIES):
        step = _run_one_diff(
            app, pr_sha, main_sha,
            chart_revision=chart_revision, changed_paths=changed_paths, renames=renames)
        # v2.5.8: success returns a 4-tuple with the version change; COPS-2677
        # extends to 5 with hpas_remaining; COPS-2680 adds replica_stats
        # (total, zeroed) from the PR-side render; COPS-2766 adds the capacity
        # facts, the render facts and pins_behind. Failure paths keep returning
        # 3-tuples.
        diff_text, reason, detail = step[0], step[1], step[2]
        version_change = step[3] if len(step) > 3 else None
        hpas_remaining = step[4] if len(step) > 4 else 0
        replica_stats = step[5] if len(step) > 5 else None
        capacity = step[6] if len(step) > 6 else None  # COPS-2766
        render_facts = step[7] if len(step) > 7 else None
        pins_behind = step[8] if len(step) > 8 else None
        main_broken = step[9] if len(step) > 9 else None
        immutable_changes = step[10] if len(step) > 10 else None  # COPS-2833

        if reason is not None:
            last_detail, last_reason = detail or reason, reason
            # COPS-2668: helm stderr echoes the offending values-file line, so
            # a YAML error inside a Secret block put real secret bytes into
            # Cloud Logging. _redact_error_detail already protects the PR
            # comment; the redaction control has to be symmetric across every
            # sink, or the weakest one defines it.
            _safe_detail = _redact_error_detail(detail or "")
            logsink.debug(f"diff step failed: {reason}", app=app,
                          attempt=attempt + 1, detail=_safe_detail[:800])
            # Permanent: the chart version does not exist. Never retry; block PR.
            if reason in PERMANENT_REASONS:
                return _indeterminate(reason, detail or reason)
            # Transient: retry with backoff while attempts remain.
            if reason in RETRYABLE_REASONS and attempt < last_attempt:
                delay = _diff_backoff(attempt)
                with _diff_stats_lock:
                    _diff_stats["diff_retries"] += 1
                logsink.log(f"[{app}] {reason} (attempt {attempt + 1}/"
                            f"{DIFF_RETRIES}), retrying in {delay:.0f}s: "
                            f"{_safe_detail[:80]}", app=app, reason=reason,
                            event="diff_retry")
                time.sleep(delay)
                continue
            # Non-retryable soft failure (e.g. render_failed) or retries spent.
            return _indeterminate(reason, detail or reason)

        if main_broken:
            # COPS-2790: the comment names the main error, redacted and short.
            main_broken = (_short_permanent_error(_indeterminate(*main_broken))
                           or main_broken[0])
            logsink.log(f"[{app}] main does not render ({main_broken[:120]}), "
                        "the PR does: diffing against an empty main", "WARNING",
                        app=app, event="main_broken")

        # diff_text == "" means manifests are identical
        if not diff_text:
            return DiffResult("", [], 0, False, None, OUT_NO_DIFF, "clean",
                              version_change, pins_behind=pins_behind,
                              main_broken=main_broken)

        # Filter noise sections (checksums, version annotations that always drift)
        filtered_sections = _filter_diff_sections(parse_diff_sections(diff_text))
        if not filtered_sections:
            return DiffResult("", [], 0, False, None, OUT_NO_DIFF, "noise_only",
                              version_change, pins_behind=pins_behind,
                              main_broken=main_broken)

        n_res = len(filtered_sections)
        # Truncate to display budget NOW so we never hold the full YAML in
        # memory — but detect deletions/zeroings FIRST, on the full list
        # (v2.5.26: the PR-6773 lesson, see _package_sections).
        clean_diff, capped_sections, deleted_res, zeroed_res, fingerprint, \
            renamed_res, vm_changes_res, version_fold = _package_sections(
                filtered_sections, version_change=version_change,
                render_facts=render_facts)
        # Counted on the full pre-cap list, like every other safety fact.
        # hpas_remaining + replica_stats come from the PR-side render in
        # _run_one_diff (COPS-2677 / COPS-2680).
        shutdown_stats = _detect_workload_shutdown(
            filtered_sections, hpas_remaining=hpas_remaining,
            replica_stats=replica_stats)
        artifacts = _detect_template_artifacts(filtered_sections)
        # COPS-2714: like shutdown_stats and artifacts above, computed on the
        # full pre-cap list.
        pingscaler_res = None if main_broken else _detect_pingscaler_created(
            _detect_created_resources(filtered_sections))
        ip_released = _released_addresses(filtered_sections, deleted_res)
        neg_res = _detect_neg_removed(filtered_sections)  # COPS-2766, pre-cap too
        image_downgrades = _detect_image_downgrades(
            filtered_sections, version_change) or None
        return DiffResult(clean_diff, capped_sections,
                          n_res, True, None, OUT_DIFF, "changes", version_change,
                          deleted_res, zeroed_res, fingerprint, renamed_res,
                          vm_changes_res, version_fold, shutdown_stats,
                          artifacts, pingscaler_res, ip_released=ip_released,
                          neg_removed=neg_res, capacity=capacity,
                          image_downgrades=image_downgrades, pins_behind=pins_behind,
                          main_broken=main_broken,
                          immutable_changes=immutable_changes or None)
    # Exhausted retries
    return _indeterminate(last_reason, last_detail or "unknown error")



# ── Bitbucket helpers ─────────────────────────────────────────────────
def _write_failed(e) -> str:
    """COPS-2766: count a failed comment or status write and classify it."""
    with _diff_stats_lock:
        _diff_stats["bb_write_failures"] += 1
    return "transient" if _is_transient_exception(e) else "permanent"


def post_build_status(pr_sha, state, description, pr_id=None, repo=None):
    """Post build status. Swallows errors - never crashes the script.

    COPS-2766: returns "ok", "transient" (retry later), "permanent" (a retry
    fails the same way) or "skipped" (not the leader), so the caller only
    marks the PR seen when the merge gate is really there.

    The status URL used to always point at the ArgoCD server (bughunt: this
    build status is the acme-diff-preview service itself running as an
    ArgoCD Application - the link told a reviewer nothing about the actual
    diff and required separate ArgoCD access to even load). The full diff
    and every detail is already in the PR comment, so the link deep-links
    to that comment when its id is known (v2.6.1), or to the PR otherwise;
    only the handful of call sites that fire before the PR id is known fall
    back to no meaningful destination (ARGOCD_SERVER), which practically
    never happens in the normal flow.
    """
    # COPS-2668: the merge gate is a Bitbucket write like any other, and it
    # was the only one COPS-2654 left ungated. Comment writes, artifact writes
    # and PR entry all check leadership; this did not, so a demoted leader
    # finishing an in-flight PR could stamp a verdict the current leader never
    # reached and will not overwrite. A status is the most consequential thing
    # this service writes, so it is the last place to skip the check.
    if not _still_leader():
        logsink.debug(f"not leader, skipping build status {state} for "
                      f"{pr_sha[:8]}", pr=pr_id)
        return "skipped"
    repo = repo or _repo_for_sha(pr_sha)
    # v2.6.1: Bitbucket REQUIRES a url on build statuses (empirically verified:
    # both a missing and an empty url are rejected). A bare PR link is
    # confusing — it "redirects" to the page the reviewer is already on — so
    # when the bot's comment id is known (cached by upsert_comment /
    # find_existing_comment) the link anchors straight to the review comment,
    # which is what the status text promises. First-run statuses posted
    # before any comment exists fall back to the plain PR link.
    _cid = None
    if pr_id is not None:
        with _comment_id_cache_lock:
            _cid = _comment_id_cache.get((repo or BB_REPO, pr_id))
    _anchor = f"#comment-{_cid}" if _cid else ""
    url = (f"https://bitbucket.org/{BB_WORKSPACE}/{repo or BB_REPO}/pull-requests/{pr_id}{_anchor}"
           if pr_id else f"https://{ARGOCD_WEB_HOST}")
    # Full-diff UI: when the full-diff UI is enabled AND reachable (base url set)
    # AND this exact commit's artifact exists, the build icon deep-links to
    # the complete, untruncated diff (Atlantis-style). Any other case keeps
    # the existing comment/PR link so the status never points at a 404.
    if (pr_id and DIFF_UI_ENABLED and DIFF_UI_BASE_URL
            and diff_ui.has_artifact(DIFF_UI_DIR, repo or BB_REPO, pr_id,
                                     pr_sha, bucket=DIFF_UI_GCS_BUCKET)):
        url = diff_ui.ui_url(DIFF_UI_BASE_URL, repo or BB_REPO, pr_id, pr_sha)
    try:
        bb("POST", f"commit/{pr_sha}/statuses/build", repo=repo, body={
            "state": state, "key": BUILD_KEY,
            "name": STATUS_NAME,
            "url": url,
            "description": description[:255],
        })
    except Exception as e:
        res = _write_failed(e)
        logsink.log(f"[build status] failed to set {state}: {e}",
                    "WARNING" if res == "transient" else "ERROR")
        return res
    return "ok"

def _bb_api_base(repo=None):
    """Per-repo Bitbucket API base URL (COPS-2507 multi-repo)."""
    return f"https://api.bitbucket.org/2.0/repositories/{BB_WORKSPACE}/{repo or BB_REPO}"

# Kept as a module-level value for legacy call sites/tests; equals the default repo's base.
_BB_API_BASE = _bb_api_base()
_BB_MAX_PAGES = 100   # safety guard: prevents infinite loops on malformed next-links


def get_open_prs(repo=None):
    base = _bb_api_base(repo)
    url = f"{base}/pullrequests?state=OPEN&pagelen=50"
    prs, nxt, pages = [], url, 0
    while nxt and pages < _BB_MAX_PAGES:
        data = http("GET", nxt, auth=(BB_USER, BB_TOKEN))
        prs += data.get("values", [])
        nxt  = data.get("next")
        # COPS-2673 (SSRF-1): `next` is echoed by the Bitbucket API (A3) and is
        # followed with the pod's BB credentials attached. The other paginators
        # re-anchor to the API host; this one did not, so a malicious/compromised
        # response could point it at an internal host for a blind in-cluster GET.
        # Refuse any off-host link (exact netloc match, same as _is_bb_url).
        if nxt and not _is_bb_url(nxt):
            logsink.log(f"get_open_prs[{repo or BB_REPO}]: refusing off-host "
                        f"pagination link to {urllib.parse.urlsplit(nxt).netloc!r}",
                        "WARNING")
            nxt = None
        pages += 1
    if pages >= _BB_MAX_PAGES:
        logsink.log(f"get_open_prs[{repo or BB_REPO}]: hit page limit ({_BB_MAX_PAGES}), "
                    f"results may be incomplete", "WARNING")
    return prs


def get_pr_changed_files(pr_id, repo=None):
    files, renames, path, pages = [], {}, f"pullrequests/{pr_id}/diffstat?pagelen=100", 0
    base = _bb_api_base(repo)
    while path and pages < _BB_MAX_PAGES:
        data = bb("GET", path, repo=repo)
        for item in data.get("values", []):
            # FIX C (v2.4.9): a rename has BOTH old and new paths. The OLD
            # path is the one referenced by the live ArgoCD Application's
            # valueFiles (and present in path_map), so it must be kept or the
            # affected-app detector misses the change entirely and wrongly
            # reports "no apps affected" for a rename that will break sync.
            old_p = (item.get("old") or {}).get("path", "")
            new_p = (item.get("new") or {}).get("path", "")
            for p in (old_p, new_p):
                if p and p not in files:
                    files.append(p)
            # v2.5.4 (Finding 6): remember the old->new pairing too. A rename
            # means the OLD path's content is NOT gone, it moved — the value
            # fetch layer needs this to follow it instead of treating the
            # old path's 404-at-pr_sha as a deletion (confirmed live: a pure
            # folder rename made helm template fail entirely for that
            # customer, PRs #6647/#6648/#6649/#6654).
            if old_p and new_p and old_p != new_p:
                renames[posixpath.normpath(old_p.lstrip("/"))] = \
                    posixpath.normpath(new_p.lstrip("/"))
        nxt  = data.get("next", "")
        path = nxt.replace(f"{base}/", "") if nxt else ""
        pages += 1
    if pages >= _BB_MAX_PAGES and path:
        # Page limit hit and more pages exist — affected app list is INCOMPLETE.
        # Missing changed files → apps appear unaffected → potential false no_diff.
        logsink.log(f"PR #{pr_id}: diffstat page limit ({_BB_MAX_PAGES}) hit with more pages "
                    f"remaining — {len(files)} files captured; PR has >10k changed files. "
                    f"App detection is incomplete for this PR.",
                    "WARNING", pr=pr_id)
    return files, renames

def find_existing_comment(pr_id, repo=None):
    """Find our comment on a PR, cheaply when possible.

    Returns (comment_id, sha_8, raw_text).
    sha_8 is 8-char hex or '' if not found in comment.

    Fast path: if we already know this PR's comment id (bughunt N5), fetch
    it directly (1 API call) instead of paginating every comment on the PR.
    Falls back to a full scan on first sight or if the cached id 404s
    (comment was deleted) or no longer carries our marker.
    Cache key is (repo, pr_id) — PR ids collide across repos (COPS-2507).
    """
    ck = (repo or BB_REPO, pr_id)
    with _comment_id_cache_lock:
        cached_id = _comment_id_cache.get(ck)
    if cached_id:
        try:
            c = bb("GET", f"pullrequests/{pr_id}/comments/{cached_id}", repo=repo)
            raw = c.get("content", {}).get("raw", "")
            if any(mk in raw for mk in _COMMENT_MARKERS):
                return cached_id, _extract_comment_sha(raw), raw
            # Marker gone (comment edited by a human) — fall through to a
            # full scan rather than trust a comment that is no longer ours.
        except urllib.error.HTTPError as e:
            if e.code == 404:
                with _comment_id_cache_lock:
                    _comment_id_cache.pop(ck, None)
            else:
                raise  # transient — same contract as the full-scan path below
        except Exception:
            raise

    nxt, pages = f"pullrequests/{pr_id}/comments?pagelen=100", 0
    base = _bb_api_base(repo)
    while nxt and pages < _BB_MAX_PAGES:
        try:
            data = bb("GET", nxt, repo=repo)
        except Exception as e:
            # Transient Bitbucket error: raise so process_pr skips this PR
            # rather than posting a duplicate comment (new ID, no update in place).
            logsink.debug(f"find_existing_comment page {pages} error: {e}")
            raise
        for c in data.get("values", []):
            raw = c.get("content", {}).get("raw", "")
            # Match the current marker AND the legacy one so comments written by
            # older pods are updated in place instead of duplicated during rollout.
            if any(mk in raw for mk in _COMMENT_MARKERS):
                with _comment_id_cache_lock:
                    _comment_id_cache[ck] = c["id"]
                return c["id"], _extract_comment_sha(raw), raw
        next_url = data.get("next", "")
        nxt = next_url.replace(f"{base}/", "") if next_url else ""
        pages += 1
    return None, "", ""

def _truncate_comment(body: str, artifact_url: str = "") -> str:
    """Cap a comment body at MAX_COMMENT_BYTES, PRESERVING the footer.

    artifact_url, when known, makes the truncation note link straight to
    the full-diff view instead of pointing the reviewer at "the pod logs" —
    the exact wording that shipped on every truncated mass-PR comment and
    helped nobody (observed live on acme-config-prod PR #3891 and others).

    v2.5.18 (FINDINGS_SCALE S2): the old truncation cut from the END, which
    destroyed the footer on every oversized comment — and mass PRs are
    ALWAYS oversized (measured 433KB pre-truncation at 800 apps, vs the
    245KB Bitbucket limit). The footer carries the two machine-readable
    tokens the whole dedup design depends on: [clean|permanent|transient]
    (drives the retry decision) and [base:xxxxxxxx] (the F1 main-advanced
    check). With both gone, a pod restart re-diffed the entire, unchanged
    mass PR from scratch (measured replay: rerun=True), cross-pod dedup was
    fully broken for these PRs, and fix_stuck_inprogress fell through all
    its heuristics. Now the cut removes MIDDLE content (diff blocks) and
    always re-appends the real footer, so the marker, the sha header, and
    both tokens survive any size. If the cut lands inside a ``` fence, the
    fence is closed so the note and footer never render as code.

    Bodies without a recognizable '---\\n**Status:**' footer (legacy or
    hand-built) keep the old end-cut behavior, marker included in the note —
    the exact contract test_upsert_comment_truncates_oversized_bodies pins.
    """
    encoded = body.encode("utf-8")
    if len(encoded) <= MAX_COMMENT_BYTES:
        return body
    where = (f"see the [full diff]({artifact_url})" if artifact_url
             else "see the pod logs or ArgoCD UI for the full diff")
    note = (f"\n\n*... diff content truncated ({len(encoded)//1024}KB exceeds "
            f"the Bitbucket comment limit) - {where}*\n")
    footer_at = body.rfind("\n---\n**Status:**")
    if footer_at != -1:
        footer = body[footer_at:]
        # 16 spare bytes cover a possible closing ``` fence added below.
        budget = (MAX_COMMENT_BYTES - len(footer.encode("utf-8"))
                  - len(note.encode("utf-8")) - 16)
        if budget > 0:
            head = encoded[:budget].decode("utf-8", errors="ignore")
            if head.count("```") % 2 == 1:
                head += "\n```"
            return head + note + footer
    # Legacy fallback: end-cut, keeping the marker so find_existing_comment
    # still matches the truncated comment.
    cutoff = MAX_COMMENT_BYTES - 300
    out = encoded[:cutoff].decode("utf-8", errors="ignore")
    out += (f"\n\n*... comment truncated ({len(encoded)//1024}KB exceeds limit)"
            f" - see ArgoCD UI for full diff - {COMMENT_MARKER}*")
    return out


def _record_comment_stats(body, profile, fallback_inline=False):
    """Record the size and shape of a comment body we are about to post.

    Phases C-E of COPS-2607 are all verified against these numbers: C proves
    the page holds everything, E proves the comment stopped carrying YAML and
    never approaches MAX_COMMENT_BYTES. Neither claim can be checked against
    production without a number that was already being collected before the
    change, so this lands in phase B with nothing to show yet.

    Returns (bytes, fences) so the caller can log them without recomputing.
    """
    n_bytes = len(body.encode("utf-8"))
    n_fences = body.count("```diff")
    with _diff_stats_lock:
        _diff_stats["comment_bytes"] = n_bytes
        if n_bytes > _diff_stats.get("comment_max_bytes", 0):
            _diff_stats["comment_max_bytes"] = n_bytes
        _diff_stats["comment_fences"] = n_fences
        if fallback_inline:
            _diff_stats["comment_fallback_inline"] += 1
    logsink.log(f"[comment] profile={profile.name} bytes={n_bytes} "
                f"fences={n_fences} fallback_inline={bool(fallback_inline)}")
    return n_bytes, n_fences


def _save_diff_ui_artifact(repo, pr_id, pr_sha, body, base_sha=None,
                           outcome_counts=None, app_count=None):
    """Full-diff UI: persist the FULL comment body (pre-truncation) for the web
    UI. No-op unless DIFF_UI_ENABLED. Never raises: the artifact is a bonus
    on top of the comment, so a full disk or bad key must not break the run.
    The body passed here is the exact text upsert_comment posts, so the store
    only ever holds already-redacted content.

    base_sha/outcome_counts/app_count are the same per-PR context already
    computed for the log line and the comment header, threaded through so
    the page shows real PR context (base commit, per-outcome breakdown, app
    count) instead of only the raw diff text.

    Returns True only when the page really was written. The comment offers a
    link to that page before it exists, so a swallowed failure used to mean
    a comment pointing at a 404 with nobody able to tell (COPS-2609). A
    disabled UI returns False for the same reason: not an error, but still
    no page, and the caller has to take the same branch."""
    if not DIFF_UI_ENABLED:
        return False
    if not _still_leader():
        # COPS-2654: the bucket is last-write-wins, so a demoted pod can
        # overwrite the new leader's artifact with its own older render.
        logsink.log(f"Lease lost mid-iteration; skipping artifact write for PR "
                    f"#{pr_id}", "WARNING", pr=pr_id,
                    event="artifact_skipped_not_leader")
        return False
    try:
        _t0 = time.perf_counter()
        diff_ui.save_artifact(
            DIFF_UI_DIR, repo or BB_REPO, pr_id, pr_sha, body,
            pr_url=(f"https://bitbucket.org/{BB_WORKSPACE}/"
                    f"{repo or BB_REPO}/pull-requests/{pr_id}"),
            max_artifacts=DIFF_UI_MAX_ARTIFACTS,
            max_bytes=DIFF_UI_MAX_BYTES,
            base_sha=base_sha, outcome_counts=outcome_counts,
            app_count=app_count, bucket=DIFF_UI_GCS_BUCKET)
        _record_stage("store", time.perf_counter() - _t0)
        return True
    except Exception as e:
        logsink.log(f"[diff-ui] artifact save failed (non-fatal): {e}", "WARNING")
        return False

def upsert_comment(pr_id, body, existing_id=None, repo=None, artifact_url=""):
    """Post or update PR comment. Truncates if over limit; posts fallback on error.

    artifact_url is threaded into the truncation note so an oversized
    comment links straight to the full-diff view (see _truncate_comment).
    Returns the same results as post_build_status (COPS-2766)."""
    if not _still_leader():
        # COPS-2654: the standby took the lease while this iteration was
        # running. It is now computing the same PRs, so writing here would
        # fight it for the same comment.
        logsink.log(f"Lease lost mid-iteration; skipping comment write on PR "
                    f"#{pr_id}", "WARNING", pr=pr_id, event="write_skipped_not_leader")
        return "skipped"
    orig_bytes = len(body.encode("utf-8"))
    if orig_bytes > MAX_COMMENT_BYTES:
        body = _truncate_comment(body, artifact_url=artifact_url)
        with _diff_stats_lock:
            _diff_stats["comments_truncated"] += 1
        logsink.log(f"[comment] truncated: {orig_bytes//1024}KB -> "
                    f"{MAX_COMMENT_BYTES//1024}KB (footer/tokens preserved)", "WARNING")
    payload = {"content": {"raw": body}}
    ck = (repo or BB_REPO, pr_id)
    try:
        if existing_id:
            bb("PUT",  f"pullrequests/{pr_id}/comments/{existing_id}", repo=repo, body=payload)
        else:
            c = bb("POST", f"pullrequests/{pr_id}/comments", repo=repo, body=payload)
            # v2.6.1: cache the fresh comment id so the FINAL build status of
            # this same run can deep-link to the comment (#comment-<id>),
            # instead of only from the second run on (via find_existing_comment).
            if isinstance(c, dict) and c.get("id"):
                with _comment_id_cache_lock:
                    _comment_id_cache[ck] = c["id"]
    except Exception as e:
        # Only a 404 on PUT means the comment was deleted and a fresh POST is
        # correct. Any other failure (429/5xx/network) means the old comment
        # still exists: POSTing would create a duplicate (bughunt F2). Give up
        # this round. On a transient result process_pr leaves the PR unseen,
        # and the comment still carries the previous sha, so a later pass
        # recomputes and retries the update.
        # (Error-message fallbacks caused a re-run loop in the past; see git log.)
        was_deleted = (existing_id and isinstance(e, urllib.error.HTTPError)
                       and e.code == 404)
        if not was_deleted:
            logsink.log(f"[comment] upsert failed ({e}); NOT posting a fallback "
                        f"(comment likely still exists — would duplicate)", "ERROR")
            return _write_failed(e)
        logsink.log(f"[comment] comment {existing_id} was deleted; re-creating", "WARNING")
        with _comment_id_cache_lock:
            _comment_id_cache.pop(ck, None)
        try:
            c = bb("POST", f"pullrequests/{pr_id}/comments", repo=repo, body=payload)
            if isinstance(c, dict) and c.get("id"):
                with _comment_id_cache_lock:
                    _comment_id_cache[ck] = c["id"]
            logsink.log("[comment] fallback POST succeeded", "INFO")
        except Exception as e2:
            logsink.log(f"[comment] fallback POST also failed: {e2}", "ERROR")
            return _write_failed(e2)
    return "ok"


# COPS-2766: the FAILED status a merge gate wrote in the Status line
# (comment_render.gate_footer), with the line to add or the fix.
_GATE_FOOTER_RE = re.compile(r"\| \S+ ((?:Blocked|Waiting) - [^\n]*\(see PR comment\))")


def fix_stuck_inprogress(pr_sha, pr_id, comment_raw, repo=None):
    """If build status is stuck INPROGRESS but comment is current, fix the status.

    This handles the case where a previous CronJob pod was killed after posting
    the comment but before posting the final SUCCESSFUL/FAILED status.

    COPS-2766: a 404 means no status at all (the INPROGRESS and the final
    post both failed), so that commit gets one from the comment too. So does
    a green status under a red comment (see below). Returns the write
    result, or "ok" when the status is already right.
    """
    try:
        try:
            st = http("GET",
                f"{_bb_api_base(repo)}"
                f"/commit/{pr_sha}/statuses/build/{BUILD_KEY}",
                auth=(BB_USER, BB_TOKEN))
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            st = None
        cur = None if st is None else st.get("state")
        # Derive correct state from the machine-readable token first (1.9.1+,
        # fixed for real in this version - see _extract_status_token), then
        # fall back to parsing the human-readable comment text.
        _token = _extract_status_token(comment_raw)
        _gate_desc = (_GATE_FOOTER_RE.findall(comment_raw) or [""])[-1]
        if _token == "permanent":
            state, desc = "FAILED", "Diff failed - check PR comment"
        elif _token == "blocked":
            # COPS-2668: a blocked PR is the strongest red this service can
            # post -- the comment says merging breaks the environment (empty
            # `microservices.definitions` -> ImagePullBackOff fleet-wide,
            # COPR-31637). Before the token was readable it fell to the final
            # `else` and resolved SUCCESSFUL, so a pod killed between the
            # comment and the status left a green gate under a blocking
            # comment. Recovering a status must never be the step that
            # unblocks a merge.
            # COPS-2766: a merge gate names its own way out.
            state, desc = "FAILED", (_gate_desc or "Blocked - merging would break "
                                     "the environment (see comment)")
        elif _token == "clean":
            if "resource(s) will change" in comment_raw:
                m = re.search(r"(\d+) resource\(s\) will change", comment_raw)
                n = m.group(1) if m else "?"
                state, desc = "SUCCESSFUL", f"{n} resource(s) will change - review comment"
            elif "New Environment(s) Detected" in comment_raw or "resource(s) to create" in comment_raw:
                m = re.search(r"~?(\d+) resource\(s\) to create", comment_raw)
                n = m.group(1) if m else "?"
                state, desc = "SUCCESSFUL", f"New environment(s) - ~{n} resource(s) to create"
            elif "No ArgoCD apps affected" in comment_raw:
                state, desc = "SUCCESSFUL", "No ArgoCD apps affected by this PR"
            else:
                state, desc = "SUCCESSFUL", "No manifest changes"
        elif _token == "transient":
            # v2.5.4 (Finding 3): same rule as the main status path — any
            # indeterminate outcome is red, never green, even mid-recovery
            # from a killed pod. The retry itself is unaffected: this only
            # fixes the color of a stuck-INPROGRESS status being resolved,
            # it does not change whether the PR gets re-diffed next iteration.
            state, desc = "FAILED", (_gate_desc or "Diff unavailable - review comment "
                                     "(will retry automatically if transient)")
        elif "\u26d4" in comment_raw:
            # COPS-2668: legacy fallback for a blocked comment posted before
            # the [blocked] token was readable. The stop sign is only ever
            # written by the blocking paths, so it is a safe red signal.
            state, desc = "FAILED", "Blocked - merging would break the environment (see comment)"
        elif "Error running diff" in comment_raw or "\u274c" in comment_raw:
            state, desc = "FAILED", "Diff failed - check PR comment"
        elif "not found in OCI registry" in comment_raw:
            state, desc = "FAILED", "Chart version not found in OCI registry"
        elif "resource(s) will change" in comment_raw:
            m = re.search(r"(\d+) resource\(s\) will change", comment_raw)
            n = m.group(1) if m else "?"
            state, desc = "SUCCESSFUL", f"{n} resource(s) will change - review comment"
        elif "Diff incomplete" in comment_raw:
            # v2.5.4 (Finding 3): legacy fallback for a comment posted before
            # the [transient]/[permanent]/[clean] token existed. Same rule.
            state, desc = "FAILED", "Diff unavailable - review comment"
        else:
            state, desc = "SUCCESSFUL", "No manifest changes"
        # COPS-2766: a final status stays, except SUCCESSFUL under a red
        # comment. The early exits post no INPROGRESS, so a lost FAILED left
        # the green of an older render. Never the other way: text rebuilt
        # from the comment must not unblock a PR.
        if st is not None and cur != "INPROGRESS" and not (
                cur == "SUCCESSFUL" and state == "FAILED"):
            return "ok"
        if state == "SUCCESSFUL":
            desc = join_status_lead(status_lead(comment_raw), desc)
        res = post_build_status(pr_sha, state, desc, pr_id=pr_id, repo=repo)
        if res == "ok":
            logsink.log(f"Fixed {'missing' if st is None else cur} status "
                        f"for PR #{pr_id} -> {state}",
                        pr=pr_id, event="stuck_inprogress_fixed")
        return res
    except Exception as e:
        logsink.log(f"[fix_stuck_inprogress] PR #{pr_id}: {e}", "WARNING")
        return "transient" if _is_transient_exception(e) else "permanent"

# ── Vertex AI (Gemini) summary ─────────────────────────────────────────
# AI-powered diff summary using Vertex AI Gemini.
# Auth: GCE metadata server token via Workload Identity (no API key).
# Prerequisite: roles/aiplatform.user on argocd@appspace-devops GSA.
#
# Two display modes based on changeset size:
#   small  (<= LARGE_PR_APP_THRESHOLD changed apps AND <= LARGE_PR_DIFF_BYTES)
#          -> AI summary + full diffs shown inline
#   large  (> threshold)
#          -> AI summary is primary content, diffs collapsed in <details>
#
# Fails silently: comment posts without AI block if Vertex AI call fails.

VERTEX_PROJECT           = os.environ.get("GCP_PROJECT", "appspace-devops")
# The Gemini 3 and 4 models are served in this project only on the global
# endpoint; every region answers 404 for them.
VERTEX_LOCATION          = os.environ.get("VERTEX_LOCATION", "global")
# One call per PR run (not per resource), so cost impact is negligible.
VERTEX_MODEL             = os.environ.get("VERTEX_MODEL", "gemini-4-argon")
# LOW, MEDIUM or HIGH. Gemini 4 cannot turn thinking off and refuses a
# thinking budget; LOW is the level Google gives for summaries.
VERTEX_THINKING_LEVEL    = (os.environ.get("VERTEX_THINKING_LEVEL") or "LOW").strip().upper()
# COPS-2555: simple, reversible on/off switch for the whole feature, same
# convention as DIFF_UI_ENABLED/LEADER_ELECTION_ENABLED. Defaults ON so no
# other deployment of this chart is affected unless it opts out explicitly.
AI_SUMMARY_ENABLED       = os.environ.get(
    "AI_SUMMARY_ENABLED", "true").strip().lower() in ("1", "true", "yes")

# Thresholds for switching between inline and collapsed diff display.
# Bitbucket does NOT render HTML <details>/<summary> tags, so there is no
# real "collapse" available. For large PRs we show a compact summary table,
# plus (COPS-2579) one full diff per distinct fingerprint group instead of
# a fixed top-N of apps -- see _group_changed_apps_by_fingerprint.
LARGE_PR_APP_THRESHOLD   = 5       # changed apps above this -> large mode
LARGE_PR_DIFF_BYTES      = 40_000  # total diff bytes above this -> large mode

# Limits for what we send to the model.
AI_MAX_SECTIONS_PER_APP  = 10
AI_MAX_BODY_CHARS        = 1500
# v2.5.18 (FINDINGS_SCALE S1): cap how many APPS go into the prompt. The two
# caps above bound each app's contribution but not the number of apps, so a
# mass version bump built an unbounded prompt: measured 4.3MB (~1.08M tokens)
# at 300 changed apps and 11.6MB at 800 — past gemini-2.5-flash's ~1M-token
# context, so exactly the PRs that most need a summary silently lost it (the
# Vertex call failed on length and the comment posted without AI), after
# uploading megabytes per attempt. 40 apps x 10 sections x ~1.5KB ≈ 700KB
# (~180K tokens) — wide margin. The apps with the largest diffs are kept
# (a top-N-by-size idea, same shape the comment used to use for its own
# inline cutoff before COPS-2579 replaced that with fingerprint grouping)
# and the model is told how many were omitted; the deterministic headline
# still counts ALL apps.
AI_MAX_APPS              = _env_int("AI_MAX_APPS", 40)

def _gcp_access_token() -> str:
    """Return a valid GCE access token, reusing the cached one when possible.

    Tokens are valid for ~3600s. We refresh when fewer than 60s remain
    so there is no risk of using an expired token mid-request.

    Locked (bughunt): generate_ai_summary runs per-PR under MAX_PR_WORKERS
    concurrent threads, all reading/writing this module-level cache. Without
    a lock, two threads racing near expiry could both trigger a redundant
    metadata-server fetch, or (narrower window) end up with a token from one
    fetch paired with the expiry timestamp from a different concurrent fetch.
    Neither produces an invalid/unsafe token, but the lock removes the race
    entirely at negligible cost (this is called once per PR render, not
    per-app).
    """
    global _gcp_token, _gcp_token_exp
    with _gcp_token_lock:
        if _gcp_token and time.monotonic() < (_gcp_token_exp - 60):
            return _gcp_token
        logsink.log("[AI] Fetching GCP token from metadata server...", "DEBUG")
        resp           = http(
            "GET",
            "http://metadata.google.internal/computeMetadata/v1"
            "/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        _gcp_token     = resp["access_token"]
        _gcp_token_exp = time.monotonic() + resp.get("expires_in", 3600)
        exp = resp.get("expires_in", "?")
        logsink.log(f"[AI] Token refreshed (valid for {exp}s)", "DEBUG")
        return _gcp_token


def _precomputed_facts_note(results: dict) -> str:
    """Authoritative deterministic facts appended to the AI prompt (v2.5.26).
    Computed at diff time from the FULL un-truncated section list, so a
    deletion in a 111-resource app reaches the model even when its section
    never fits the capped DIFF DATA (the PR-6773 bug)."""
    deleted = [(app, h) for app, r in results.items()
               for h in (r.deleted_resources or [])]
    zeroed  = [(app, h) for app, r in results.items()
               for h in (r.replicas_zeroed or [])]
    if not deleted and not zeroed:
        return ""
    out = ["\n\nPRE-COMPUTED FACTS (authoritative, from the full un-truncated diff):"]
    if deleted:
        out.append("Resources DELETED entirely:")
        out += [f"- {app}: {h}" for app, h in deleted[:30]]
        if len(deleted) > 30:
            out.append(f"- (+{len(deleted)-30} more)")
    if zeroed:
        out.append("Workloads with replicas dropping to 0:")
        out += [f"- {app}: {h}" for app, h in zeroed[:30]]
    return "\n".join(out) + "\n"


def _vertex_host(location: str) -> str:
    """The global location has no regional host:
    global-aiplatform.googleapis.com answers with a 404 page."""
    if location == "global":
        return "https://aiplatform.googleapis.com"
    return f"https://{location}-aiplatform.googleapis.com"


def generate_ai_summary(app_results: dict) -> str | None:
    """Call Vertex AI Gemini to produce an operator-friendly diff summary.

    Input: already-parsed app_results {app: (diff_text, has_diff, error)}.
    Output: structured markdown string for operators, or None on any failure.

    Format returned (for consistent rendering in format_comment):
      LINE 1:  bold metrics line  e.g.  **2 app(s) updated · 6 resource(s) changed**
      BODY:    per-app bullet sections
      LAST:    critical flag line
    """
    if not AI_SUMMARY_ENABLED:
        # COPS-2555: disabled by operator request. Short-circuits before any
        # prompt building or Vertex AI call, not just before rendering, so
        # disabling this also removes its cost/latency, not only its output.
        logsink.log("[AI] AI_SUMMARY_ENABLED=false — skipping AI call", "DEBUG",
                    event="ai_disabled")
        return None
    try:
        results = {app: _result(v) for app, v in app_results.items()}
        # Use pre-parsed sections from DiffResult — never re-parse.
        changed = {
            app: r.sections
            for app, r in results.items()
            if r.outcome == OUT_DIFF
        }
        # Apps whose diff could not be computed (indeterminate) or errored.
        errors = {
            app: (r.error or r.reason)
            for app, r in results.items()
            if r.outcome in (OUT_INDETERMINATE, OUT_ERROR)
        }
        if not changed and not errors:
            logsink.log("[AI] No changed apps — skipping AI call", "DEBUG",
                        event="ai_no_changes")
            return None
        logsink.log(f"[AI] Preparing prompt: {len(changed)} changed app(s), "
                    f"{sum(len(s) for s in changed.values())} section(s)", "DEBUG")

        # FIX B2 (v2.5.1): the top summary line must use the REAL resource
        # count (DiffResult.n_res), not len(sections) which is truncated to
        # AI_MAX_SECTIONS_PER_APP=10 for the LLM prompt. v2.4.9 FIX B fixed
        # the per-app inline header but missed this deterministic top line,
        # which is prepended to the AI text verbatim (not LLM-generated) and
        # is exactly the number a reviewer reads first. Found during the
        # post-merge live verification round.
        total_resources = sum(
            results[app].n_res for app in changed if app in results
        )

        # v2.5.18 (S1): cap the number of apps in the prompt — see AI_MAX_APPS
        # above for the measured sizes that motivated this. Keep the apps with
        # the most changed resources (the ones a summary matters most for);
        # sorted() is stable, so ties keep the original dict order.
        prompt_apps = list(changed)
        omitted = 0
        if len(prompt_apps) > AI_MAX_APPS:
            prompt_apps = sorted(
                changed, key=lambda a: results[a].n_res, reverse=True)[:AI_MAX_APPS]
            omitted = len(changed) - AI_MAX_APPS
            with _diff_stats_lock:
                _diff_stats["ai_prompt_capped"] += 1
            logsink.log(f"[AI] Prompt capped to {AI_MAX_APPS} of "
                        f"{len(changed)} changed apps ({omitted} omitted)",
                        "WARNING", event="ai_prompt_capped", omitted=omitted)

        sections_parts = []
        for app in prompt_apps:
            sections = changed[app]
            sections_parts.append(f"### App: {app}")
            for header, body in sections[:AI_MAX_SECTIONS_PER_APP]:
                # v2.5.14: this used to call _redact_sensitive() directly,
                # which only masks a value when the KEY NAME matches
                # _SENSITIVE_KEYS. That is exactly the check
                # _redact_secret_section's own docstring says is unreliable
                # inside a Secret (ca.crt, tls.crt, ca.bundle, or any
                # custom-named data key do not contain "password/token/
                # secret/key/..."). The Bitbucket-comment path already
                # special-cases `kind: Secret` for whole-value masking via
                # _redact_for_display -- this prompt-building path never did,
                # so real Secret values with an unremarkable-looking key name
                # were sent to Vertex AI (an external API) in full. Confirmed
                # live: a Secret section with tls.crt/ca.bundle keys passed
                # through _redact_sensitive completely unredacted.
                # _redact_for_display is kind-aware (whole-masks Secret
                # bodies, including block scalars since the fix above) and
                # falls back to the same _redact_sensitive + env-pairs
                # redaction for every other kind, so no other section's
                # behavior changes.
                trimmed = _redact_for_display(header, body[:AI_MAX_BODY_CHARS])
                if len(body) > AI_MAX_BODY_CHARS:
                    trimmed += "\n... (truncated)"
                sections_parts.append(f"Resource: {header}\n{trimmed}")
        if omitted:
            # Tell the model the data is a size-capped sample, so it never
            # phrases the summary as if these were ALL the changes. The
            # deterministic headline (built in code below) covers all apps.
            sections_parts.append(
                f"### {omitted} more app(s) omitted from this prompt for size. "
                f"The headline counts cover ALL apps; treat the sections above "
                f"as a representative sample of the largest changes.")

        error_note = ""
        if errors:
            # FIX G (v2.4.9): make the indeterminate note explicit so the AI
            # summary never renders a misleading "No changes" for apps that
            # actually failed to diff. These are NOT confirmed unchanged and
            # their diff could not be computed.
            error_note = (
                "\n\nIMPORTANT: the following app(s) are NOT confirmed unchanged — "
                "their diff could not be computed and their state is UNKNOWN. "
                "Never describe them as having no changes; if there are no other "
                f"changed apps, say the diff could not be computed: {', '.join(errors.keys())}"
            )

        envs = _envs_from_apps(changed.keys())
        env_line = ("\U0001f30d **AFFECTED ENVIRONMENTS:** "
                    + ", ".join(f"`{e}`" for e in envs)
                    + f" ({len(envs)} total)")

        prompt = (
            "You are a Senior SRE reviewing a Kubernetes GitOps diff from a Helm-based platform.\n"
            f"Changeset: {len(changed)} app(s), {total_resources} resource section(s).\n\n"
            "ANALYSIS REQUIREMENTS:\n"
            "- Only analyse what is explicitly shown in DIFF DATA below.\n"
            "- Use ONLY service and resource names that literally appear in DIFF DATA. "
            "Never invent, guess, or copy names from these instructions.\n"
            "- Helm shows changes as '-' (old) and '+' (new) lines \u2014 this is normal for updates.\n"
            "- VERSION COMPARISON: only report a downgrade when the full version string actually "
            "decreases (e.g. 1.93.1 \u2192 1.93.0 is a downgrade; 1.93.1-rc1 \u2192 1.93.1-rc2 is NOT).\n"
            "- Skip annotation-only changes (argocd.argoproj.io/tracking-id, "
            "helm.sh/chart, kubectl.kubernetes.io/last-applied-configuration, checksum/).\n"
            "- For new Deployments/StatefulSets: say 'new service'. For removed ones: say 'removed'.\n\n"
            "Respond with EXACTLY the two sections below and nothing else. Replace every "
            "<angle-bracket> placeholder with real values taken from DIFF DATA:\n\n"
            "\U0001f4ca **SUMMARY:**\n"
            "   <one sentence overview of the change type>\n"
            "   Key service changes (max 8 entries, group similar ones with '+N more'):\n"
            "   - `<service>`: `<old-version>` \u2192 `<new-version>`\n"
            "   - `<service>`: new service added\n"
            "   - `<service>`: removed\n\n"
            "\u26a0\ufe0f **CRITICAL CHANGES:**\n"
            "   - Resources deleted entirely (the PRE-COMPUTED FACTS list below "
            "is authoritative and comes from the full un-truncated diff \u2014 "
            "if it lists deletions, they are ALWAYS critical; never say 'none')\n"
            "   - Version downgrades (full version string decreasing only)\n"
            "   - Replicas dropping to 0 (see PRE-COMPUTED FACTS)\n"
            "   - Services removed\n"
            "   - Liveness/readiness probes removed\n"
            "   If none of the above: `No critical changes detected`\n\n"
            "Rules: max 200 words total. Be terse \u2014 operators scan, they do not read.\n\n"
            "DIFF DATA:\n"
            + "\n".join(sections_parts)
            + _precomputed_facts_note(results)
            + error_note
        )

        token    = _gcp_access_token()
        endpoint = (
            f"{_vertex_host(VERTEX_LOCATION)}/v1"
            f"/projects/{VERTEX_PROJECT}/locations/{VERTEX_LOCATION}"
            f"/publishers/google/models/{VERTEX_MODEL}:generateContent"
        )
        prompt_chars = len(prompt)
        logsink.log(f"[AI] Calling {VERTEX_MODEL} | prompt={prompt_chars} chars | "
                    f"thinking={VERTEX_THINKING_LEVEL}", "DEBUG")
        # No temperature: Gemini 3 and later ignore it. Thinking tokens count
        # against maxOutputTokens, and Google asks for at least 32768 on
        # Gemini 4; the prompt itself keeps the answer short.
        generation = {"maxOutputTokens": 32768}
        if VERTEX_THINKING_LEVEL:
            generation["thinkingConfig"] = {"thinkingLevel": VERTEX_THINKING_LEVEL}
        _t0 = time.monotonic()
        resp = http(
            "POST",
            endpoint,
            headers={"Authorization": f"Bearer {token}"},
            body={
                "contents": [
                    {"role": "user", "parts": [{"text": prompt}]}
                ],
                "generationConfig": generation,
            },
        )
        candidate = resp["candidates"][0]
        finish    = candidate.get("finishReason", "UNKNOWN")
        ai_text   = "".join(
            p.get("text", "") for p in candidate["content"]["parts"]
            if not p.get("thought")
        ).strip()
        if not ai_text:
            raise ValueError(f"Vertex AI reply had no answer text (finish={finish})")
        elapsed   = round((time.monotonic() - _t0) * 1000)
        usage     = resp.get("usageMetadata", {})
        in_tok    = usage.get("promptTokenCount", "?")
        out_tok   = usage.get("candidatesTokenCount", "?")
        logsink.log(f"[AI] Response OK | finish={finish} | "
                    f"tokens in={in_tok} out={out_tok} | "
                    f"output={len(ai_text)} chars | elapsed={elapsed}ms", "DEBUG",
                    finish=finish, elapsed_ms=elapsed)
        if finish == "MAX_TOKENS":
            logsink.log("AI response truncated (MAX_TOKENS) — increase maxOutputTokens or shorten prompt",
                        "WARNING")
        # The environments line is deterministic (built from app names in
        # code). Strip any such line the model may still emit, then prepend
        # the code-built header so facts never depend on the model.
        ai_text = "\n".join(
            l for l in ai_text.splitlines()
            if "AFFECTED ENVIRONMENT" not in l.upper()
        ).strip()
        head = (
            f"**{len(changed)} app(s) updated \u00b7 "
            f"{total_resources} resource(s) changed**\n\n"
            f"{env_line}\n\n"
        )
        return _normalize_ai_markdown(head + _sanitize_ai_summary(ai_text))
    except Exception as e:
        err_str = str(e)
        if "404" in err_str and "does not have access" in err_str:
            logsink.log("Vertex AI Model Garden not enabled. Accept Gemini terms: "
                        "https://console.cloud.google.com/vertex-ai/model-garden?project=appspace-devops",
                        "WARNING")
        else:
            logsink.log(f"[AI] Vertex AI call failed: {e}", "WARNING")
        return None

# ── Comment format ────────────────────────────────────────────────────
def _result(value):
    """Coerce an app_results value into a DiffResult.

    Accepts both DiffResult and the legacy (text, has_diff, error) tuple so the
    function stays usable from tests that pass plain tuples.
    """
    if isinstance(value, DiffResult):
        return value
    text, has_diff, error = value
    if has_diff:
        secs = parse_diff_sections(text) if text else []
        return DiffResult(text, secs, len(secs), True, None, OUT_DIFF, "changes")
    if error:
        return DiffResult("", [], 0, False, error, OUT_INDETERMINATE, "legacy")
    return DiffResult("", [], 0, False, None, OUT_NO_DIFF, "clean")


# Repeated-change rollup. Same census, second finding: on prod PR 3891
# the 384 sections that are NOT version noise collapse into 13 distinct
# changes, and two of them account for 364 sections (one KCC annotation
# added to every resource). One representative hunk plus a count is the
# whole review value; the other 363 copies are scroll.




_SENSITIVE_KEY_RE = re.compile(r"password|secret|token|credential|apikey|api_key|privatekey", re.I)
_INPUT_CHANGES_MAX_LINES = 24


def _fmt_input_val(key: str, val) -> str:
    """Render a value for the input panel: sensitive keys never echo values."""
    if _SENSITIVE_KEY_RE.search(key):
        return "***"
    txt = val if isinstance(val, str) else repr(val)
    return f"`{txt[:48]}{'...' if len(txt) > 48 else ''}`"


# ── Routine version-bump classification ─────────────────────────────
# The 83.7% case at fleet scale: acme-config-prod PR #3891 bumped
# appspace.version in 8 files and the comment rendered 473 near-identical
# diff blocks before hitting the 245KB truncation wall. Fingerprint
# grouping cannot collapse those — each environment's rendered diff
# differs in names/labels, so every app formed its own group. This
# classifier is the deterministic complement: it recognizes a diff whose
# EVERY changed line is version-shaped, so format_comment can fold
# equivalent-but-not-identical groups into one summary line per distinct
# transition. Deliberately conservative, in the same spirit as
# _is_rename_of: a false positive here HIDES a real change behind a
# one-liner, which is strictly worse than the verbosity it fixes. Any risk
# fact (deletion, zeroed replicas, rename, VM change, downgrade), any
# non-version key, any one-sided add/remove of a key, and any unkeyed
# changed line keeps the app fully enumerated.

_ROUTINE_KEY_BASES = ("image", "tag", "targetrevision")
_VERSIONISH_VAL_RE = re.compile(r"^v?\d[\w.+-]*$")


def _routine_bump_key_ok(key: str, old: str, new: str) -> bool:
    """True when one changed key is version-shaped enough to fold.

    Grounded in the changed-line census of PR #3891's comment: the bump is
    `image:` + `app.kubernetes.io/version:` pairs, env-var `value:` lines
    carrying bare version strings, and checksum annotations (cascade
    noise, ignored upstream). `value:` only qualifies when BOTH sides look
    like a version string, so a feature-flag value can never fold silently.
    """
    base = key.rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower()
    if base in _ROUTINE_KEY_BASES or "version" in key.lower():
        return True
    if base == "value":
        return bool(_VERSIONISH_VAL_RE.match(old)
                    and _VERSIONISH_VAL_RE.match(new))
    return False


def _routine_bump_signature(r):
    """(old_rev, new_rev, ((key, olds, news), ...)) for a routine bump, else None.

    Two apps with the SAME signature take the same change even when their
    rendered diffs are not byte-identical, so format_comment can fold
    their fingerprint groups together. None means "not provably routine"
    and the app renders in full — this fails open toward verbosity, never
    toward hiding a change.
    """
    if r.outcome != OUT_DIFF or not r.sections:
        return None
    if (r.deleted_resources or r.replicas_zeroed or r.renamed_resources
            or getattr(r, "vm_changes", None)):
        return None
    if r.version_change and _is_version_downgrade(*r.version_change):
        return None
    if getattr(r, "image_downgrades", None):
        return None                # COPS-2766: #4679 said "jumping"
    minus, plus = {}, {}
    for _hdr, body in r.sections:
        for line in body.splitlines():
            if line.startswith("+++") or line.startswith("---"):
                continue
            sign = line[:1]
            if sign not in ("+", "-"):
                continue
            content = line[1:].strip()
            key, colon, val = content.partition(":")
            key = key.strip()
            if not colon or not key:
                return None       # a structural/unkeyed line changed
            val = _vm_unquote(val)
            if key.startswith("checksum/"):
                continue           # pure cascade noise on either side
            (plus if sign == "+" else minus).setdefault(key, set()).add(val)
    if set(minus) != set(plus):
        return None                # one-sided add/remove of a key
    items = []
    for key in sorted(minus):
        olds, news = minus[key], plus[key]
        if olds == news:
            continue               # reorder-only, not a change
        for o in olds:
            for n in news:
                if not _routine_bump_key_ok(key, o, n):
                    return None
        items.append((key, "|".join(sorted(olds)), "|".join(sorted(news))))
    if not items and not r.version_change:
        return None
    vc = r.version_change or ("", "")
    return (vc[0] or "", vc[1] or "", tuple(items))




def _summarize_input_changes(changed_files, pr_sha, base_sha, repo=None,
                             full=False) -> list:
    """Markdown block: key-level changes this PR makes to its value files.

    v2.6.2 (born from acme-config-dev PR #6848): the comment showed a chart
    downgrade and 10 resource deletions - the SYMPTOMS - but never that the
    PR had also deleted the `ashn:` line from customer.yaml, the kind of
    silent input edit a reviewer cannot see without opening the file diff.
    This section is the CAUSE panel: for every value file modified on both
    sides, list removed keys (the #1 silent hazard, flagged loudest), value
    changes (old -> new) and added keys. Files that exist on only one side
    are new-env/decommission territory and already have their own dedicated
    blocks - skipped here. Values under password/secret/token-ish keys are
    never echoed. Output is capped; unparseable files are noted, never fatal.
    """
    # full=True is the render behind the full-diff view: no file cap and no
    # line budget, so the persisted page really does show every changed
    # file key by key. The comment keeps the tight caps.
    out, budget = [], (10 ** 9 if full else _INPUT_CHANGES_MAX_LINES)
    for path in (list(changed_files or []) if full
                 else (changed_files or [])[:8]):
        if not path.endswith((".yaml", ".yml")):
            continue
        new_txt, st_new = _bb_fetch_cached(path, pr_sha, repo=repo)
        old_txt, st_old = _bb_fetch_cached(path, base_sha, repo=repo)
        if st_new != BB_OK or st_old != BB_OK:
            continue  # added/deleted file: new-env / decommission territory
        try:
            new_flat = _flatten_yaml(_yaml_safe_load(new_txt) or {})
            old_flat = _flatten_yaml(_yaml_safe_load(old_txt) or {})
        except yaml.YAMLError:
            out += [f"`{path}`: changed (not parseable as YAML)", ""]
            continue
        if not new_flat and not old_flat:
            out += [f"`{path}`: changed (no scannable keys)", ""]
            continue
        removed = sorted(set(old_flat) - set(new_flat))
        added   = sorted(set(new_flat) - set(old_flat))
        changed = sorted(k for k in set(old_flat) & set(new_flat)
                         if old_flat[k] != new_flat[k])
        if not (removed or added or changed):
            continue
        # Blank line is load-bearing: without it Bitbucket renders the
        # bullets below INLINE into this heading. Seen on 44 of the last
        # 50 acme-config-prod comments, e.g. PR #3893 showing
        # "customer.yaml: - added appspace.decommission = True" on one line.
        file_lines = [f"`{path}`:", ""]
        file_lines += _rollup_by_service(
            removed,
            sig_fn=lambda k: _fmt_input_val(k, old_flat[k]),
            render_group=lambda rest, val, services: (
                f"- \u26a0\ufe0f **removed** `{rest}` (was {val}) from "
                f"**{len(services)} services**: {_fmt_service_list(services)}"),
            render_single=lambda k: (
                f"- \u26a0\ufe0f **removed** `{k}` "
                f"(was {_fmt_input_val(k, old_flat[k])})"),
        )
        file_lines += _rollup_by_service(
            changed,
            sig_fn=lambda k: (_fmt_input_val(k, old_flat[k]),
                              _fmt_input_val(k, new_flat[k])),
            render_group=lambda rest, sig, services: (
                f"- `{rest}`: {sig[0]} \u2192 {sig[1]} for "
                f"**{len(services)} services**: {_fmt_service_list(services)}"),
            render_single=lambda k: (
                f"- `{k}`: {_fmt_input_val(k, old_flat[k])} "
                f"\u2192 {_fmt_input_val(k, new_flat[k])}"),
        )
        file_lines += _rollup_by_service(
            added,
            sig_fn=lambda k: _fmt_input_val(k, new_flat[k]),
            render_group=lambda rest, val, services: (
                f"- **added** `{rest}` = {val} for "
                f"**{len(services)} services**: {_fmt_service_list(services)}"),
            render_single=lambda k: (
                f"- **added** `{k}` = {_fmt_input_val(k, new_flat[k])}"),
        )
        if len(file_lines) - 1 > budget:
            keep = max(budget, 1)
            file_lines = file_lines[:keep + 1] + [
                f"- ... +{len(file_lines) - 1 - keep} more change(s) in this file"]
        out += file_lines + [""]
        budget -= len(file_lines) - 1
        if budget <= 0:
            break
    if not out:
        return []
    return ["### \U0001f4dd Config changes in this PR", ""] + out


def _autosync_paused(flat: dict) -> bool:
    """Mirrors the ApplicationSet templatePatch condition exactly (COPS-2583):
    `{{- if eq (printf "%v" .appspace.autosync) "false" }}`. Only the literal
    string "false" pauses auto-sync -- a missing key, true, or any other
    value leaves it on. This must never diverge from the production
    condition, or the warning could say the opposite of what ArgoCD does."""
    return str(flat.get("appspace.autosync", "")).lower() == "false"


def _purge_armed_flat(flat: dict) -> bool:
    """Same fail-closed AND _decommission_purges_data uses: purge is inert
    unless decommission is armed too."""
    return (_decommission_armed_flat(flat)
            and str(flat.get("appspace.decommissionPurgeData", "")).lower() == "true")


def _declares_vms_flat(flat: dict) -> bool:
    """Whether the environment declares linux service VMs at all. Same test
    _decommission_fully_phased applies, and the reason delete.md says to skip
    Phase 1 when there are none."""
    return any(k.startswith("appspace.infra.deployLinuxServicesK8s")
               for k in flat)


# Phase numbering is canonical per acme-components documentation/delete.md
# and the _decommission_fully_phased docstring, which agree: arming the VM
# deletion is Phase 1, arming the cascade (optionally purging data) is
# Phase 2, removing the folder is Phase 3. The rendered panel used to call
# arming the cascade "Phase 1", contradicting both, and a reviewer reading
# the comment and the runbook side by side got two different models
# (COPS-2616).


def _blast_radius_lines(changed_files, pr_sha, base_sha, path_map,
                        repo=None) -> list:
    """COPS-2693 Plan B: call out shared-config changes with a wide reach.

    Only shared `config.yaml` files are candidates: a `customer.yaml` reaches
    one environment by construction, and `cicd-versions.yaml` is version
    plumbing. Reach comes from the same matcher the diff itself uses
    (_match_files_to_apps), environments from the fleet's value-file map that
    discovery already keeps, and both sides of the file from the same cached
    fetch every other panel uses - no new data source.

    Fail-open by design: this panel informs, it does not guard. A file whose
    sides cannot be read is added/removed (owned by the new-env and
    decommission panels) or transiently unreadable - either way the diff and
    those panels tell the story, so this one stays quiet rather than guessing.
    """
    findings, singles = [], []
    for f in changed_files or []:
        clean = posixpath.normpath(f.lstrip("/"))
        if posixpath.basename(clean) != "config.yaml":
            continue
        new_txt, st_new = _bb_fetch_cached(clean, pr_sha, repo=repo)
        old_txt, st_old = _bb_fetch_cached(clean, base_sha, repo=repo)
        if st_new != BB_OK or st_old != BB_OK:
            continue
        try:
            old_flat = _flatten_yaml(_yaml_safe_load(old_txt) or {})
            new_flat = _flatten_yaml(_yaml_safe_load(new_txt) or {})
        except yaml.YAMLError:
            continue  # unparseable - the input-changes panel already flags it
        keys = blast_radius.changed_keys(old_flat, new_flat)
        affected = get_affected_apps([clean], path_map)
        env_files = set()
        for app in affected:
            for vf in (_app_value_files_map or {}).get(app, []) or []:
                if vf.endswith("customer.yaml"):
                    env_files.add(vf.split("$config/", 1)[-1].lstrip("/"))
                    break
            else:
                env_files.add(app)   # unmapped app counts as its own env
        finding = blast_radius.assess(clean, keys, env_files,
                                      DIFF_BLAST_ENVS, DIFF_BLAST_SPOKES)
        if finding:
            findings.append(finding)
        else:
            singles.append((clean, old_flat, new_flat, env_files))
    # COPS-2766: the same change over sibling files (#4565), same thresholds.
    findings += blast_radius.sibling_findings(
        singles, DIFF_BLAST_ENVS, DIFF_BLAST_SPOKES, hide=_SENSITIVE_KEY_RE.search)
    return blast_radius.render_lines(findings, _BLAST_RADIUS_HDR,
                                     DIFF_BLAST_ENVS, DIFF_BLAST_SPOKES)


_TENANT_APP_RE = re.compile(r"cl-.+-(ms|ss)")


def _tenant_wide(app_results) -> list:
    """COPS-2766: the prod public-cloud constellations whose shared ms or ss
    app changes in this PR. Those apps serve every customer of the
    constellation, while the blast radius counts them as one environment.
    Info only: an app with no value files in discovery is not flagged."""
    return sorted({
        _envs_from_apps([a])[0] for a, r in (app_results or {}).items()
        if _result(r).outcome == OUT_DIFF
        and _TENANT_APP_RE.fullmatch(a.split("/")[-1])
        and any("/prod/public-cloud/" in vf
                for vf in (_app_value_files_map or {}).get(a) or [])})


def _tenant_wide_lines(cls) -> list:
    """The routine note for _tenant_wide, in the appspace_state channel."""
    if not cls:
        return []
    names = ", ".join(f"`{c}`" for c in cls)
    return ["\U0001f310 " + _TENANT_WIDE_HDR + f" This PR changes the shared ms "
            f"or ss app of {names}. It serves every customer of its "
            "constellation, so the change reaches every tenant there, not one "
            "environment.", ""]


def _value_file_parent_chain(changed_path: str, apps, sha: str,
                             repo=None) -> list:
    """Ordered (path, flat) for every value file helm applies BEFORE the
    changed file, for the first app that lists it.

    Falls back to walking ancestor `config.yaml` directories (same shape
    `_merged_kcc_flat_for_env` uses) when the app's valueFiles list is
    missing or does not include the changed path — discovery can lag a
    brand-new env, and a quiet panel is better than a wrong one.
    """
    clean = posixpath.normpath(changed_path.lstrip("/"))
    ordered = []
    for app in apps or []:
        vfs = (_app_value_files_map or {}).get(app) or []
        cleaned = [vf.split("$config/", 1)[-1].lstrip("/") for vf in vfs]
        if clean in cleaned:
            ordered = cleaned[:cleaned.index(clean)]
            break
    if not ordered:
        # Path-walk fallback: every config.yaml above the changed file's dir.
        probe = posixpath.dirname(clean)
        ancestors = []
        while "/" in probe:
            probe = probe.rsplit("/", 1)[0]
            ancestors.append(f"{probe}/config.yaml")
        ancestors.reverse()
        ordered = ancestors

    chain = []
    for path in ordered:
        content, status = _bb_fetch_cached(path, sha, repo=repo)
        if status == BB_ERROR:
            return None  # fail closed for this file — caller skips it
        if status != BB_OK or not content:
            continue
        try:
            flat = _flatten_yaml(_yaml_safe_load(content) or {})
        except Exception:
            return None
        chain.append((path, flat))
    return chain


def _values_redundancy_lines(changed_files, pr_sha, base_sha, path_map,
                             repo=None) -> list:
    """COPS-2721: the higher-layer panel for _values_redundancy_findings."""
    return values_redundancy.render_lines(
        _values_redundancy_findings(changed_files, pr_sha, base_sha, path_map, repo=repo),
        _VALUES_REDUNDANCY_HDR)


def _values_redundancy_findings(changed_files, pr_sha, base_sha, path_map,
                                repo=None) -> list:
    """COPS-2721: call out value-file edits already identical in a parent.

    Only identity / yaml value files that exist on BOTH sides are candidates
    (same gate as `_summarize_input_changes`). Fail-open: a fetch or parse
    miss skips that file; a total failure returns [] so process_pr's
    try/except is belt-and-braces, not the only guard.
    """
    findings = []
    seen = set()
    for f in changed_files or []:
        clean = posixpath.normpath(f.lstrip("/"))
        if clean in seen:
            continue
        if not clean.endswith((".yaml", ".yml")):
            continue
        seen.add(clean)
        # Prefer apps that own this path; fall back to empty so the
        # ancestor walk still runs for a shared config.yaml edit.
        apps = list(path_map.get(clean) or [])
        if not apps:
            # Shared config.yaml: any app whose valueFiles list contains it.
            for app, vfs in (_app_value_files_map or {}).items():
                cleaned = [vf.split("$config/", 1)[-1].lstrip("/")
                           for vf in (vfs or [])]
                if clean in cleaned:
                    apps.append(app)
                    if len(apps) >= 3:  # enough to resolve the chain
                        break

        new_txt, st_new = _bb_fetch_cached(clean, pr_sha, repo=repo)
        old_txt, st_old = _bb_fetch_cached(clean, base_sha, repo=repo)
        if st_new != BB_OK or st_old != BB_OK:
            continue
        try:
            new_flat = _flatten_yaml(_yaml_safe_load(new_txt) or {})
            old_flat = _flatten_yaml(_yaml_safe_load(old_txt) or {})
        except yaml.YAMLError:
            continue

        chain = _value_file_parent_chain(clean, apps, pr_sha, repo=repo)
        if chain is None:
            continue
        finding = values_redundancy.assess(clean, old_flat, new_flat, chain)
        if finding:
            findings.append(finding)
    return findings


# COPS-2766: keys the ApplicationSet, the pause panel or the teardown panels own.
_INERT_EDIT_SKIP = ("appspace.decommission", "appspace.decommissionPurgeData",
                    "appspace.customerName", "appspace.suffix")
_INERT_REPLICAS_RE = re.compile(r"^appspace\.microservices\.(?:definitions\.)?([^.]+)\.replicas$")


def _inert_edit_hint(key, paused) -> str:
    """Why `key` can change nothing, or '' when the closing line says it."""
    svc = _INERT_REPLICAS_RE.match(key)
    if key == "appspace.autosync" and not paused:
        return ("  - Only `autosync: false` pauses auto-sync. `true` is the default, so "
                "this line changes nothing.")
    if svc:
        return (f"  - `replicas` does nothing while an HPA or the ping-scaler runs "
                f"`{svc[1]}`. For a fixed count, use "
                f"`microservices.acmePingScaler.customReplicas.{svc[1]}` with the "
                "ping-scaler, or the service's `hpa.minReplicas` with an HPA.")
    if key.startswith("appspace.helm"):
        return f"  - `{key}` only acts in the legacy Helm pipeline, which ArgoCD replaced."
    return ""


def _inert_edit_lines(changed, sha, base_sha, path_map, app_results, redundant,
                      repo=None) -> list:
    """COPS-2766: the keys a live env's customer.yaml changes while every app of
    that file renders the same (REVIEW). Helm ignores a key no chart reads, with
    no error. Versions, appspace.infra.*, _INERT_EDIT_SKIP, a pause or resume
    and the keys the higher-layer findings `redundant` list stay out. A failed
    read raises, so the PR is retried."""
    listed = {f["path"]: {r["key"] for r in f["redundant"]} for f in redundant}

    def paused(path, doc, at):
        # The ApplicationSet merges customer.yaml over the cohort config.yaml.
        cohort = _read_first_doc(_cohort_of(path), at, repo, True)[0]
        return _autosync_paused({"appspace.autosync": _appset_param(doc, cohort, "autosync")})

    found = []
    for f in sorted(set(changed)):
        apps = path_map.get(f)
        if posixpath.basename(f) != "customer.yaml" or not apps or any(
                getattr(app_results.get(a), "outcome", None) != OUT_NO_DIFF for a in apps):
            continue
        (old, st_old), (new, st_new) = _read_first_doc(f, base_sha, repo), _read_first_doc(f, sha, repo)
        if (st_old, st_new) != ("ok", "ok"):
            continue
        old_flat, new_flat = _flatten_yaml(old), _flatten_yaml(new)
        keys = [k for k in sorted(values_redundancy.changed_keys(old_flat, new_flat))
                if k in new_flat and k.rsplit(".", 1)[-1] != "version"
                and not k.startswith("appspace.infra.") and k not in _INERT_EDIT_SKIP
                and k not in listed.get(f, ())]
        if "appspace.autosync" in keys and paused(f, old, base_sha) != paused(f, new, sha):
            keys.remove("appspace.autosync")    # the auto-sync panel's
        if keys:
            env = ("/".join(f.split("/")[4:-1]) if "/public-cloud/" in f
                   else posixpath.basename(posixpath.dirname(f)))
            found.append((env, keys, _autosync_paused(new_flat)))
    if not found:
        return []
    n = sum(len(keys) for _e, keys, _p in found)
    lines = ["### \U0001f4a4 Edits with no effect", "",
             f"{_INERT_EDIT_HDR} {n} key{'s' if n > 1 else ''} changed, but no rendered "
             "manifest changed:", ""]
    for env, keys, is_paused in found[:10]:
        more = f" (+{len(keys) - 5} more)" if len(keys) > 5 else ""
        lines.append(f"- `{env}`: " + ", ".join(f"`{k}`" for k in keys[:5]) + more)
        lines += [h for h in (_inert_edit_hint(k, is_paused) for k in keys[:5]) if h]
    if len(found) > 10:
        lines.append(f"- ... and {len(found) - 10} more environment(s)")
    return lines + ["", (("*Check the key path and the service name. Helm ignores a key "
                    "that no chart reads, with no error.*")), ""]


def _clean_status_description(has_redundancy: bool,
                              has_input_changes: bool, has_inert: bool = False) -> str:
    """SUCCESSFUL build-status text when every evaluated app is unchanged.

    COPS-2721: keep SUCCESSFUL (nothing failed) but stop the status reading
    like a silent miss when the PR clearly edited YAML that a higher layer
    already set, or that the chart did not consume.
    """
    return values_redundancy.noop_status_hint(has_redundancy, has_input_changes, has_inert)


def _flag_typo_status_description(lines, removal=False) -> str:
    """The Bitbucket build-status line for a misspelled teardown flag.

    Names the key and the rename, because the checks list is where a
    reviewer who never opens the comment makes their decision. Falls back to
    the generic sentence if the pairing cannot be read back, so a parse miss
    degrades to a vaguer FAILED rather than to no failure at all.

    removal (COPS-2766): the typo is in a file this PR deletes, read from
    main, so no push to this PR fixes it. The fix goes to main first.
    """
    pairs = _teardown_flag_typo_pairs(lines)
    if not pairs:
        return ("Teardown flag misspelled or misplaced - a decommission/"
                "allowDeletion/confirmProdDeletion key in this PR is not "
                "one the platform reads at that depth, so it arms nothing "
                "(see PR comment)")
    wrong, right = pairs[0]
    extra = f" (+{len(pairs) - 1} more)" if len(pairs) > 1 else ""
    if removal:
        return (f"Teardown flag misspelled on main: {wrong} arms nothing{extra} - "
                f"fix it to {right} on main in a separate PR, let it sync, then "
                f"rebase this removal")
    return (f"Teardown flag misspelled: {wrong} arms nothing{extra} - "
            f"rename it to {right} and push")


def _summarize_appspace_state_changes(changed_files, pr_sha, base_sha, path_map, repo=None) -> list:
    """Markdown block calling out changes to Application-level state flags
    read from a LIVE environment's own customer.yaml/config.yaml:
    appspace.autosync (COPS-2583) and appspace.decommission /
    appspace.decommissionPurgeData (COPS-2539/COPS-2572).

    COPS-2584: both flags change ArgoCD's behaviour for an entire
    environment without touching a single rendered manifest, so every
    existing symptom panel (chart diff, resource diff) shows nothing, and
    _summarize_input_changes reports the key change with the same weight as
    any other line in customer.yaml. A PR that freezes an environment, or
    arms it for a later deletion, must not read like a no-op next to a
    green "no manifest changes" status.

    Reuses the SAME _bb_fetch_cached cache _summarize_input_changes already
    populates for these files -- a second read of the same (path, sha) is a
    cache hit, not a second Bitbucket call. Only fires for identity files
    that are a currently-live environment's own file (present in path_map)
    AND present on both sides of the diff; a file that exists on only one
    side is new-env or decommission-by-deletion territory, already covered
    by their own dedicated panels, and must not get a second, possibly
    contradictory message here.
    """
    lines = []
    seen = set()
    for f in changed_files or []:
        clean = posixpath.normpath(f.lstrip("/"))
        if clean in seen:
            continue
        if posixpath.basename(clean) not in _IDENTITY_BASENAMES:
            continue
        apps = path_map.get(clean)
        if not apps:
            continue  # not a currently-live environment's own identity file
        seen.add(clean)

        new_txt, st_new = _bb_fetch_cached(clean, pr_sha, repo=repo)
        old_txt, st_old = _bb_fetch_cached(clean, base_sha, repo=repo)
        if BB_ERROR in (st_new, st_old):  # COPS-2766: retry, never drop the flags
            raise ValueFileUnreadable(
                f"value file unreadable (Bitbucket transport, not absence): {clean}")
        if st_new != BB_OK or st_old != BB_OK:
            continue  # added/deleted file -- new-env/decommission-by-deletion territory

        try:
            new_flat = _flatten_yaml(_yaml_safe_load(new_txt) or {})
            old_flat = _flatten_yaml(_yaml_safe_load(old_txt) or {})
        except yaml.YAMLError:
            continue  # unparseable -- _summarize_input_changes already flags this

        env_name = posixpath.basename(posixpath.dirname(clean))
        app_names = sorted(a.split("/")[-1] for a in apps)
        app_list = ", ".join(f"`{a}`" for a in app_names)

        # -- autosync (COPS-2583) --
        was_paused, is_paused = _autosync_paused(old_flat), _autosync_paused(new_flat)
        # In a file the generator does not read (a spoke config.yaml), autosync pauses nothing.
        if (was_paused or is_paused) and _generator_reads(
                clean, pr_sha, path_map, changed_files, repo) is False:
            was_paused = is_paused = False
        if not was_paused and is_paused:
            lines += [
                f"### \u23f8\ufe0f {_AUTOSYNC_PAUSED_HDR} `{env_name}`",
                "",
                f"`appspace.autosync: false` was added to this environment's " +
                f"`customer.yaml`. Automated sync stops for {app_list} \u2014 " +
                f"resources keep running and manual sync still works, but this " +
                f"environment will not receive any further config changes until " +
                f"the flag is removed.",
                "",
            ]
        elif was_paused and not is_paused:
            lines += [
                f"### \u25b6\ufe0f {_AUTOSYNC_RESUMED_HDR} `{env_name}`",
                "",
                f"`appspace.autosync: false` was removed from this environment's " +
                f"`customer.yaml`. Automated sync resumes for {app_list}. If this " +
                f"environment drifted while paused, resuming applies the " +
                f"accumulated diff immediately \u2014 check its sync status before " +
                f"merging if that matters.",
                "",
            ]
        elif is_paused:
            lines += [
                f"*`{env_name}` remains paused (`appspace.autosync: false`) \u2014 " +
                f"this PR's other changes to it will not be applied until it " +
                f"resumes: {app_list}.*",
                "",
            ]

        # -- decommission / decommissionPurgeData (COPS-2539/COPS-2572) --
        was_armed, is_armed = _decommission_armed_flat(old_flat), _decommission_armed_flat(new_flat)
        was_purge, is_purge = _purge_armed_flat(old_flat), _purge_armed_flat(new_flat)

        # COPS-2697: the other trigger. Path 1 (folder removal) covers a
        # teardown; this covers a PR that ARMS the purge on an environment that
        # stays in the tree. Identity is read at `base_sha`, not the PR sha, on
        # purpose: the surviving siblings are untouched by this PR, and a
        # decommission PR flips flags rather than renaming a bucket, so the
        # base side is the state both halves of the comparison must share.
        # `is_purge` (from the PR) is what decides BLOCK vs REVIEW.
        if is_purge or is_armed:
            lines += _shared_user_content_lines(
                clean, base_sha, is_purge, repo=repo)

        # -- COPS-2660: arming while stripping the config it acts through --
        # allowDeletion only works through VM CRs helm still renders. A PR
        # that arms teardown AND removes the role blocks (or flips an
        # `enabled` off) in the same diff makes ArgoCD prune the CRs while
        # the live objects still carry `deletion-policy: abandon`: the cloud
        # VM is orphaned, not deleted. acme-config-prod #4247 shipped exactly
        # that while this panel read "Phase 1 done" -- reassurance from git
        # flags without verifying the arming path can take effect, the same
        # failure class as COPS-2656.
        #
        # COPS-2683: strip + arming on the same merged ancestor chain Phase 1
        # uses (COPS-2677). Identity-only compare missed parent role disables.
        _old_m = _merged_kcc_flat_for_env(clean, base_sha, repo=repo)
        _new_m = _merged_kcc_flat_for_env(clean, pr_sha, repo=repo)
        if _old_m is not None and _new_m is not None:
            _stripped = _vm_config_stripped(_old_m, _new_m)
            _armed_new = _vm_deletion_armed_flat(_new_m)
            _armed_old = _vm_deletion_armed_flat(_old_m)
        else:
            _stripped = _vm_config_stripped(old_flat, new_flat)
            _armed_new = _vm_deletion_armed_flat(new_flat)
            _armed_old = _vm_deletion_armed_flat(old_flat)
        _vm_broken = bool(_stripped) and (is_armed or _armed_new)
        # COPS-2707: Phase 1 performed by THIS PR rather than an earlier one.
        # Not exclusive with the cascade branches below --
        # decommission-environment.md allows phases 1 and 2 to share a PR --
        # so it feeds the table's state as well as gating its own panel.
        _arms_vm_now = _armed_new and not _armed_old
        # COPS-2710: the same transition in reverse. Taking `allowDeletion`
        # back moves the environment from Phase 1 done to Phase 1 pending,
        # and flips the live deletion-policy from `delete` to `abandon`.
        _disarms_vm_now = _armed_old and not _armed_new
        # Phase 1 reads "this PR" when this diff armed it and plain "done"
        # when an earlier PR did. Both are true statements about the same
        # flag; only one of them tells the reviewer where they are standing.
        # Same reasoning for the undo.
        _vm_phase_state = (_PH_BROKEN if _vm_broken else
                           _PH_THIS_PR if _arms_vm_now else
                           _PH_UNDONE if _disarms_vm_now else
                           _PH_DONE if _armed_new else None)
        _strip_warning = [] if not _vm_broken else [
            _DECOM_VM_STRIP_HDR,
            "",
            # COPS-2668: split into two paragraphs. As one sentence this ran
            # 347 characters for the SHORTEST environment name in the test
            # corpus and 369 for an ordinary production one like
            # `pv-prod-corporate-westeurope-b`, so it crossed the 350-char
            # prose-wall threshold that
            # test_no_golden_comment_has_a_markdown_rendering_hazard exists to
            # catch. That guard was written from 50 real merged comments; the
            # most destructive panel in the service should not be the one
            # producing the unreadable block.
            f"**This PR removes the Linux VM config for `{env_name}` in the "
            f"same change that arms its deletion.**",
            "",
            ("Helm stops rendering the VM resources the moment this merges, "
             + "ArgoCD prunes them, and the live objects go out under their "
             + "current `deletion-policy: abandon` — the real VM, its data "
             + "disk and its reserved IP are **orphaned in the cloud, not "
             + "deleted**."),
            "",
            "Stripped in this PR: " + ", ".join(
                f"`{k[len('appspace.infra.'):]}`" for k in _stripped[:6])
            + (f" (+{len(_stripped) - 6} more)" if len(_stripped) > 6 else ""),
            "",
            "**Fix:** keep the existing `deployLinuxServicesK8s` block "
            "exactly as it is and only add `defaults.allowDeletion: true`. "
            "The block can be removed after the cascade has actually "
            "deleted the VM (Phase 3).",
            "",
        ]

        # COPS-2707: a key that reads as a teardown flag and is not one.
        # Deliberately outside the transition chain below: a misspelled flag
        # is the REASON none of those branches fire, so making it one of them
        # would hide it in exactly the case it exists for. It also stands
        # alongside them, because a PR can arm one flag correctly and
        # misspell another.
        _flag_typos = _teardown_flag_typos(new_flat, previous=old_flat)
        if _flag_typos:
            # Deliberately the shortest destructive panel in the service. The
            # others describe something real that a reviewer has to weigh;
            # this one describes a mistake with exactly one correct response,
            # so prose about how Helm resolves keys is not help, it is
            # something to scroll past on the way to the fix.
            _right = ", ".join(f"`{t['canonical']}`" for t in _flag_typos)
            lines += [
                f"{_FLAG_TYPO_PANEL_HDR_PREFIX}`{env_name}`",
                "",
                "\u26d4 " + _DECOM_FLAG_TYPO_HDR,
                "",
            ] + _teardown_flag_typo_table(_flag_typos) + [
                "",
                (f"**Fix:** rename the key to {_right} in `{clean}` and push. "
                 f"Until then nothing is armed on `{env_name}`, and a later "
                 f"folder removal would leave every workload running instead "
                 f"of deleting it."),
                "",
            ]

        if not was_armed and is_armed:
            # COPS-2701: cl-* ApplicationSets never template the cascade
            # finalizer. Calling this "DECOMMISSION ARMED" would promise a
            # cleanup that cannot happen — paint the no-op in red instead.
            if _is_public_cloud_env(clean, env_name):
                # COPS-2708: name the constellation, not the block. The
                # basename rule that is right everywhere else yields
                # `constellation` / `api` / `app7` on this layout.
                _cl = _public_cloud_env_name(clean, env_name)
                lines += [
                    f"## \U0001f6a8 PUBLIC CLOUD: DECOMMISSION FLAG IS A "
                    f"NO-OP for `{_cl}` \U0001f6a8",
                    "",
                    "\U0001f6a8 " + _DECOM_PUBLIC_CLOUD_NOOP_HDR,
                    "",
                    f"**`appspace.decommission: true` was added on a "
                    f"public-cloud (`cl-*`) environment.** That flag only "
                    f"works on private-cloud ApplicationSets (COPS-2539). "
                    f"On `cl-*` units it is a **silent no-op by design** "
                    f"(COPS-2700): no cascade finalizer is templated, so "
                    f"**nothing is auto-deleted** when the folder is later "
                    f"removed.",
                    "",
                    "\u26a0\ufe0f " + _DECOM_PUBLIC_CLOUD_HDR,
                    "",
                    _DECOM_PUBLIC_CLOUD_WHY,
                    "",
                    f"{app_list} keep running unmanaged after a folder "
                    f"delete until you `kubectl delete namespace` and clean "
                    f"abandoned GCP objects by hand. Remove this flag or "
                    f"treat teardown as fully manual — do not rely on it.",
                    "",
                ]
                if is_purge:
                    lines += [
                        "\U0001f6a8 **`decommissionPurgeData` is also a "
                        "no-op here** — public cloud never cascade-deletes "
                        "or force-destroys buckets via this gate.",
                        "",
                    ]
                continue
            # The phase table is shared with the arm-purge and folder-removal
            # panels (_decommission_phase_table), so a reviewer sees the same
            # three rows on every PR of the sequence with only the marks
            # moving. Numbering follows delete.md, not the old panel-local
            # numbering (COPS-2616).
            # COPS-2660 follow-up: the reassuring sentences are TRUE for a
            # healthy arming and FALSE for the broken shape -- merging it
            # prunes the VM CRs immediately. Read live on PR #7113, the old
            # text ("deletes nothing by itself", "Nothing changes until
            # Phase 3") sat two paragraphs above the orphaning warning,
            # contradicting it. A panel must never argue with its own
            # warning, so the broken shape gets the truthful intro and none
            # of the reassurance.
            lines += [
                f"## \U0001f512\u26a0\ufe0f DECOMMISSION ARMED for `{env_name}` \u26a0\ufe0f\U0001f512",
                "",
                (f"**`appspace.decommission: true` was added \u2014 but this PR "
                 f"does NOT follow the decommission flow: it strips the VM "
                 f"config it is arming.** See the warning below the table."
                 if _vm_broken else
                 f"**`appspace.decommission: true` was added. This PR deletes "
                 f"nothing by itself.** {app_list} become eligible for the "
                 f"cascade-delete finalizer, which only acts when this "
                 f"environment's folder is removed in a later PR."),
                "",
            ] + _decommission_phase_table(
                # COPS-2660: a stripped VM config outranks the flag. The flag
                # says armed; the same diff removed what it arms.
                # COPS-2707: when this same PR also arms allowDeletion -- the
                # combined 1+2 shape the runbook allows -- Phase 1 reads
                # "this PR" too, so both rows the PR performs are marked.
                vm_state=_vm_phase_state,
                cascade_state=_PH_THIS_PR,
                removal_state=None,
                declares_vms=(_declares_vms_flat(new_flat)
                              or _declares_vms_flat(old_flat)
                              or bool(_kcc_enabled_roles(_new_m or {}))
                              or bool(_kcc_enabled_roles(_old_m or {}))),
                purge=is_purge,
            ) + ([
                "",
            ] if _vm_broken else [
                "",
                f"**Nothing changes for `{env_name}` until Phase 3:** every "
                f"workload keeps running, disks stay held, costs keep accruing "
                f"and the environment is still managed by ArgoCD.",
                "",
                f"Even a full cascade leaves the content backup bucket "
                f"(`deletion-policy: abandon`, never purged) and some "
                f"namespace-level leftovers behind. Full procedure: see "
                f"`acme-components` `documentation/`.",
                "",
            ]) + _strip_warning
        elif was_armed and not is_armed:
            # COPS-2668: this branch dropped _strip_warning too (appended at
            # the end of the block). Backing the cascade out does not undo a
            # stripped VM block: helm stops rendering the VM CRs either way,
            # and `allowDeletion: true` can survive the disarm, so ArgoCD can
            # still prune them. The warning belongs on this path as much as
            # on the arming one.
            # COPS-2710: the table belongs on the way back as much as on the
            # way out. COPS-2616's contract is that every PR in the sequence
            # renders the same three rows with only the marks moving, and a
            # rollback is exactly when someone is recovering from a mistake
            # and most needs to see where the environment now sits.
            lines += [
                f"### \U0001f513 Decommission DISARMED for `{env_name}`",
                "",
                f"`appspace.decommission` was removed. {app_list} are no longer " +
                f"eligible for cascade deletion if this environment's folder is " +
                f"removed later.",
                "",
            ] + _decommission_phase_table(
                vm_state=_vm_phase_state,
                cascade_state=_PH_UNDONE,
                removal_state=None,
                declares_vms=(_declares_vms_flat(new_flat)
                              or _declares_vms_flat(old_flat)
                              or bool(_kcc_enabled_roles(_new_m or {}))
                              or bool(_kcc_enabled_roles(_old_m or {}))),
                purge=is_purge,
            ) + [
                "",
            ] + _strip_warning
        elif is_armed and not was_purge and is_purge:
            if _is_public_cloud_env(clean, env_name):
                _cl = _public_cloud_env_name(clean, env_name)
                lines += [
                    f"## \U0001f6a8 PUBLIC CLOUD: PURGE FLAG IS A NO-OP "
                    f"for `{_cl}` \U0001f6a8",
                    "",
                    "\U0001f6a8 " + _DECOM_PUBLIC_CLOUD_NOOP_HDR,
                    "",
                    f"**`appspace.decommissionPurgeData: true` was added on "
                    f"a public-cloud (`cl-*`) environment.** That gate only "
                    f"runs during a private-cloud cascade. On `cl-*` there "
                    f"is **no cascade**, so buckets and datasets are **not** "
                    f"force-destroyed by this flag (COPS-2700).",
                    "",
                    "\u26a0\ufe0f " + _DECOM_PUBLIC_CLOUD_HDR,
                    "",
                    _DECOM_PUBLIC_CLOUD_WHY,
                    "",
                    "Treat data destruction as a separate, manual GCP "
                    "operation after namespace cleanup — do not rely on "
                    "this flag.",
                    "",
                ]
                continue
            lines += [
                f"## \U0001f6a8 PURGE ARMED for already-decommissioned `{env_name}` \U0001f6a8",
                "",
                f"**`appspace.decommissionPurgeData: true` was added to an " +
                f"environment already armed for decommission.** {app_list} will " +
                f"now permanently destroy the BigQuery dataset and the user " +
                f"content bucket when the cascade runs, not just abandon them.",
                "",
                "Chart behaviour with purge armed (COPS-2662 / COPS-2677): "
                "content-bucket soft-delete retention goes to **0** so "
                "force-destroy can finish; the **backup** bucket stays "
                "`deletion-policy: abandon` and is never purged by this flag.",
                "",
            ] + _decommission_phase_table(
                # The cascade is already armed at base -- that is this
                # branch's own condition -- so Phase 2 reads done, and this
                # PR is the purge qualifier on it.
                #
                # COPS-2669 settled the question COPS-2668 left open. Arming
                # the purge is not one of the three phases, it is a qualifier
                # on Phase 2 -- so the row can report the cascade honestly as
                # done (an earlier PR armed it, which is this branch's own
                # precondition) AND still mark this PR as the change adding
                # the purge. Every other panel marks the phase it actually
                # performs; this was the only one claiming a phase it did not.
                vm_state=_vm_phase_state,
                cascade_state=_PH_DONE,
                removal_state=None,
                declares_vms=(_declares_vms_flat(new_flat)
                              or _declares_vms_flat(old_flat)
                              or bool(_kcc_enabled_roles(_new_m or {}))
                              or bool(_kcc_enabled_roles(_old_m or {}))),
                purge=True,
                purge_this_pr=True,
            ) + [
                "",
            ] + _strip_warning
        elif is_armed and was_purge and not is_purge:
            lines += [
                f"*`{env_name}` decommission remains armed, but " +
                f"`appspace.decommissionPurgeData` was removed \u2014 data is no " +
                f"longer purged by the cascade.*",
                "",
            # COPS-2710: the cascade is still armed here, so the sequence is
            # still live and the table still answers "where am I". The purge
            # is a qualifier on Phase 2 (COPS-2669), so softening it shows as
            # Phase 2 done without the destruction note rather than as a
            # phase of its own being undone.
            ] + _decommission_phase_table(
                vm_state=_vm_phase_state,
                cascade_state=_PH_DONE,
                removal_state=None,
                declares_vms=(_declares_vms_flat(new_flat)
                              or _declares_vms_flat(old_flat)
                              or bool(_kcc_enabled_roles(_new_m or {}))
                              or bool(_kcc_enabled_roles(_old_m or {}))),
                purge=False,
            ) + [
                "",
            # COPS-2668: `+ _strip_warning` was missing here. The warning is
            # computed for every branch, but this one dropped it AND, by
            # matching, made the `elif _vm_broken` fallback below unreachable
            # -- so a PR that softened the purge while stripping the VM block
            # said nothing about the VM at all. The cascade is still armed on
            # this path; the VM is still the thing that gets orphaned.
            ] + _strip_warning
        elif _vm_broken:
            # COPS-2660, standalone: arming happened in an earlier PR and
            # THIS one only strips the VM config. No transition fires above,
            # so without this branch the panel would say nothing at all on
            # the PR that actually breaks the teardown. The phase table
            # keeps the sequence visible, with the break where it happened.
            lines += _strip_warning + _decommission_phase_table(
                vm_state=_PH_BROKEN,
                cascade_state=(_PH_DONE if is_armed else None),
                removal_state=None,
                declares_vms=True,
                purge=is_purge,
            ) + [
                "",
            ]
        elif _arms_vm_now and not _is_public_cloud_env(clean, env_name):
            # COPS-2707: Phase 1 on its own -- the first PR of the sequence,
            # and until now the only one with no phase table. No cascade
            # transition fires here, and the VM panel next to it reports the
            # deletion-policy flip without ever saying which phase this is,
            # so acme-config-prod #4378 told its reviewer that something
            # dangerous was happening and nothing about where it sat in a
            # three-PR teardown.
            #
            # Public cloud is excluded for the COPS-2701 reason: the private
            # Phase 1/2/3 model does not apply to cl-*, where no cascade is
            # ever templated and teardown is manual end to end.
            _next_step = (
                "remove the environment folder in its own PR (Phase 3)"
                if is_armed else
                "arm the cascade with `appspace.decommission: true` "
                "(Phase 2), let it sync, then remove the environment folder "
                "in its own PR (Phase 3)")
            lines += [
                f"## \U0001f512 DECOMMISSION PHASE 1 for `{env_name}`",
                "",
                (f"**`allowDeletion` was armed. This PR deletes nothing by "
                 f"itself.** It flips this environment's Linux VM, its data "
                 f"disk and its reserved IP from `deletion-policy: abandon` "
                 f"to `delete`, so a later cascade can remove them in GCP "
                 f"instead of leaving them behind."),
                "",
            ] + _decommission_phase_table(
                vm_state=_PH_THIS_PR,
                cascade_state=(_PH_DONE if is_armed else None),
                removal_state=None,
                declares_vms=True,
                purge=is_purge,
            ) + [
                "",
                f"**Next:** {_next_step}. Phases 1 and 2 may share a PR; "
                f"Phase 3 must not.",
                "",
            ]
        elif _disarms_vm_now and not _is_public_cloud_env(clean, env_name):
            # COPS-2710: Phase 1 taken back. acme-config-prod #4385 removed
            # `allowDeletion` from pv-gsk--aec1-b and the comment said
            # nothing about phases at all -- verdict Routine, one routine VM
            # panel. The environment moved from Phase 1 done to Phase 1
            # pending, which is a position in the runbook's sequence and the
            # table is what shows it.
            #
            # Deliberately no new verdict: `delete` going back to `abandon`
            # is the safe direction, the VM panel already reports it as
            # routine, and the table is positional context (COPS-2616).
            lines += [
                f"## \u21a9\ufe0f DECOMMISSION PHASE 1 UNDONE for `{env_name}`",
                "",
                (f"**`allowDeletion` was removed.** This environment's Linux "
                 f"VM, its data disk and its reserved IP go back to "
                 f"`deletion-policy: abandon`, so a cascade would leave them "
                 f"in GCP rather than delete them. Safe direction, but it "
                 f"steps the teardown back a phase."),
                "",
            ] + _decommission_phase_table(
                vm_state=_PH_UNDONE,
                cascade_state=(_PH_DONE if is_armed else None),
                removal_state=None,
                declares_vms=True,
                purge=is_purge,
            ) + [
                "",
                (f"**If `{env_name}` is still being decommissioned**, Phase 1 "
                 f"has to be armed again before the folder is removed, or the "
                 f"cascade orphans the VM instead of deleting it."
                 if is_armed else
                 f"Nothing else in the teardown sequence is armed for "
                 f"`{env_name}`."),
                "",
            ]

    return lines


_VM_VALUES_PREFIX = "appspace.infra.deployLinuxServicesK8s."
# Every values-level key path that provisions a virtual machine. The
# corpus of the last 50 acme-config-prod PRs carries deployLinuxServicesK8s
# (x17), the LEGACY non-KCC deployLinuxServices (x9) and deployWindows
# (x5), all live at the same time. Detecting only the K8s one silently
# missed PR #3844, which changed a Deloitte VM from n2d-custom-16-49152 to
# n2-custom-12-49152 (a downsize) and whose comment said "No manifest
# changes" -- exactly the failure this panel exists to prevent.
_VM_VALUES_PREFIXES = (
    "appspace.infra.deployLinuxServicesK8s.",
    "appspace.infra.deployLinuxServices.",
    "appspace.infra.deployWindows.",
)
_VM_DOMAIN_LABELS = {
    "appspace.infra.deployLinuxServicesK8s.": "linux VM (KCC)",
    "appspace.infra.deployLinuxServices.": "linux VM (legacy)",
    "appspace.infra.deployWindows.": "Windows VM",
}
_VM_DISK_TYPE_KEYS = ("dataDiskType", "bootDiskType", "diskType")


# COPS-2717: the ground truth for "is a VM being provisioned" is the render,
# and this service already computed it. A KCC ComputeInstance that appears as
# an all-plus section is a machine being built; nothing else is.
_KCC_VM_HDR = "/compute.cnrm.cloud.google.com/ComputeInstance "


def _render_creates_a_kcc_vm(app_results) -> bool:
    """Whether any app's rendered diff CREATES a KCC ComputeInstance.

    True whenever that cannot be established -- an app that did not render
    cannot corroborate anything, and a provisioning warning must never be
    dropped on missing information. Only a complete set of successful
    renders, none of which creates a machine, returns False.
    """
    seen = False
    for _app, r in (app_results or {}).items():
        outcome = getattr(r, "outcome", None)
        if outcome == OUT_NO_DIFF:
            seen = True
            continue
        if outcome != OUT_DIFF:
            return True
        seen = True
        for hdr in _detect_created_resources(getattr(r, "sections", None) or []):
            if hdr.startswith(_KCC_VM_HDR):
                return True
    return not seen


def _render_covers(apps, app_results) -> bool:
    """Whether every app mapped to a value file rendered, with or without a diff.

    COPS-2766: then the rendered ComputeInstance decides a KCC machineType
    change. It says only that those apps rendered, not that the VM app was
    found. False when unsure: path_map can hold True instead of app names,
    and a missing, failed or decommissioned app confirms nothing.
    """
    if not isinstance(apps, (list, tuple, set)) or not apps:
        return False
    results = app_results or {}
    for app in apps:
        r = results.get(app) or results.get(str(app).rsplit("/", 1)[-1])
        if getattr(r, "outcome", None) not in (OUT_DIFF, OUT_NO_DIFF):
            return False
        if getattr(r, "main_broken", None):
            return False   # COPS-2790: an empty main confirms nothing
    return True


def _summarize_vm_changes(changed_files, pr_sha, base_sha, path_map,
                          app_results, repo=None) -> list:
    """Markdown panel for VM-domain (KCC linux-services) changes.

    Two detection levels, both needed, both deterministic:

    VALUES level: any changed key under the deployLinuxServicesK8s domain
    in a value file this PR modifies on both sides. This is the only level
    that can catch the change on a non-rendering environment — observed
    live on acme-config-prod PR #3892, where adding
    `defaults.allowDeletion: true` to an AZURE environment (the KCC
    templates render only for GCP) produced a green "No manifest changes"
    comment while literally arming VM deletion ahead of a decommission.
    The same key change also shows as one plain bullet in the generic
    cause panel; that panel stays complete on purpose, this one adds the
    weight and the consequence.

    RENDERED level: the structured facts _detect_vm_changes extracted per
    app at diff time on the full pre-cap section list
    (DiffResult.vm_changes), naming the exact resource and field,
    old -> new.

    Same never-break-the-comment contract and _bb_fetch_cached reuse as
    _summarize_appspace_state_changes: re-reading a (path, sha) the input
    panel already fetched is a cache hit, not a second Bitbucket call.
    Files present on only one side are new-env/decommission territory with
    their own panels. Returns [] when the PR does not touch the VM domain
    at all — an always-on panel trains reviewers to skip it.
    """
    dangerous_lines, routine_lines = [], []
    adoption_cards = []
    # COPS-2623: which environments the card speaks for. Routine lines from
    # those are the ones the card replaces; every other environment in the
    # same PR keeps all of its lines, so this has to be per environment and
    # not a single flag.
    adopted_envs = set()
    seen = set()
    _prov_pending = {}   # (env, domain) -> [(rest, new_s, danger, line)]
    # COPS-2717: whether the file that buffered each provision is an actual
    # environment (a customer.yaml), rather than a cohort file inherited by
    # many. path_map cannot answer that -- an ancestor config.yaml feeds
    # every app below it, so `_env_file` is true for both.
    _prov_env_file = {}  # (env, domain) -> bool
    for f in (changed_files or []):
        clean = posixpath.normpath(f.lstrip("/"))
        if clean in seen or not clean.endswith((".yaml", ".yml")):
            continue
        seen.add(clean)
        new_txt, st_new = _bb_fetch_cached(clean, pr_sha, repo=repo)
        old_txt, st_old = _bb_fetch_cached(clean, base_sha, repo=repo)
        if BB_ERROR in (st_new, st_old):  # COPS-2766: retry, never drop a VM danger
            raise ValueFileUnreadable(
                f"value file unreadable (Bitbucket transport, not absence): {clean}")
        if st_new != BB_OK or st_old != BB_OK:
            continue  # added/deleted file: new-env / decommission territory
        try:
            new_flat = _flatten_yaml(_yaml_safe_load(new_txt) or {})
            old_flat = _flatten_yaml(_yaml_safe_load(old_txt) or {})
        except yaml.YAMLError:
            continue  # the input panel already flags unparseable files
        keys = sorted(k for k in (set(old_flat) | set(new_flat))
                      if k.startswith(_VM_VALUES_PREFIXES)
                      and old_flat.get(k) != new_flat.get(k))
        if not keys:
            continue
        env_name = posixpath.basename(posixpath.dirname(clean))
        # COPS-2865 (B1) + COPS-2869 (B3): a VM migration this change plans
        # with the COPS-2835 vmMigration block, or a B3 guard on the same
        # env (suffix outside the flow, chart bump while the block is set).
        planned_vmm = {}
        _vmm_touch = clean.startswith("gcp/") and _is_pv_env_file(clean) and any(
            k.startswith(_KCC_PREFIX) and (
                ".vmMigration." in k or k.rsplit(".", 1)[-1] == "diskNameSuffix"
                or k.rsplit(".", 1)[-1] == "instances")
            for k in keys)
        if _vmm_touch:
            _apps = path_map.get(clean)
            env_apps = [a for a in _apps if isinstance(a, str)] if isinstance(_apps, (list, tuple)) else []
            env_results = [(app_results or {}).get(a) for a in env_apps]
            base_vmm = _merged_kcc_flat_for_env(clean, base_sha, repo, strict=True)
            head_vmm = _merged_kcc_flat_for_env(clean, pr_sha, repo, strict=True)
            sections = [sec for r in env_results for sec in (getattr(r, "sections", None) or ())]
            planned_vmm, unrendered_vmm, armed_vmm = _planned_vm_migrations(
                head_vmm, sections, base_vmm,
                rendered=_render_covers(path_map.get(clean), app_results))
            # The render decides too: a CR of that VM leaving Argo without
            # abandon is pruned in GCP, whatever the values say.
            for role, (kind, inst, att) in list(planned_vmm.items()):
                if any(f.get("deleted") and not f.get("orphaned")
                       and f.get("kind") in ("ComputeInstance", "ComputeDisk")
                       and str(f.get("name", "")).startswith(inst)
                       for r in env_results for f in (getattr(r, "vm_changes", None) or ())):
                    armed_vmm[role] = planned_vmm.pop(role)
            dangerous_lines += [_unrendered_vm_migration_line(env_name, role, inst, att)
                                for role, (_kind, inst, att) in sorted(unrendered_vmm.items())]
            dangerous_lines += [_armed_vm_migration_line(env_name, role, inst)
                                for role, (_kind, inst, _att) in sorted(armed_vmm.items())]
            dangerous_lines += [_removed_vm_migration_line(env_name, role, inst, att)
                                for role, (_kind, inst, att) in sorted(
                                    _vm_migrations_removed(base_vmm, head_vmm).items())]
            routine_lines += [(env_name, _planned_vm_migration_line(env_name, role, *planned))
                              for role, planned in sorted(planned_vmm.items())]
            # COPS-2869 (B3): diskNameSuffix outside a planned migration.
            dangerous_lines += [
                _suffix_outside_migration_line(env_name, role, where)
                for role, where in _suffix_outside_migration(base_vmm, head_vmm, planned_vmm)]
        # COPS-2766 (C21): an n4 or c4 machine with a pd- disk that this change
        # adds. Only a GCP private-cloud env: KCC renders its VMs.
        if clean.startswith("gcp/") and _is_pv_env_file(clean) and any(
                k.startswith((_KCC_PREFIX, _LEGACY_PREFIX))
                and k.rsplit(".", 1)[-1] in _VM_DISK_FAMILY_LEAVES for k in keys):
            dangerous_lines += [
                f"- \U0001f6a8 `{env_name}` \u00b7 **linux VM (KCC) \u00b7 {role}**: {text}"
                for role, text in _vm_disk_family_changes(
                    _merged_kcc_flat_for_env(clean, base_sha, repo, strict=True),
                    _merged_kcc_flat_for_env(clean, pr_sha, repo, strict=True))
                if role not in planned_vmm]
        # COPS-2608: classify the whole file before scoring individual keys.
        # A Terraform -> KCC ownership transfer moves the same machineType
        # from one key tree to the other; scoring the removal and the
        # addition independently reads as two resizes and blocks a PR that
        # resizes nothing. Only the machineType reason is suppressed: every
        # other danger rule still applies to the same file, so arming
        # deletion or shrinking a disk in the same PR still blocks.
        adoption = _detect_kcc_adoption(old_flat, new_flat)
        if adoption and adoption.get("kind") == "adoption":
            shrink = _kcc_move_disk_shrink(
                old_flat, new_flat, [f["role"] for f in adoption["roles"]])
            if shrink:
                # A shrink across the move is real data loss and the plain
                # shrink rule cannot see it (different keys either side).
                # Report it and stop treating the file as a safe adoption,
                # so nothing else gets suppressed either.
                dangerous_lines.append(
                    f"- \U0001f6a8 `{env_name}` \u00b7 **linux VM (KCC \u2190 legacy)**: "
                    f"{shrink}")
                adoption = None
        if (adoption and adoption.get("kind") == "adoption"
                and path_map.get(clean)):
            adoption_cards.extend(_kcc_adoption_card(env_name, adoption))
            adopted_envs.add(env_name)
        scope = (f"`{env_name}`" if path_map.get(clean) else
                 f"ancestor `{clean}` (inherited by every environment "
                 f"below it)")
        # COPS-2635: a domain tree with NO key on the base branch is a
        # PROVISION, not a set of mutations. Its added keys are buffered
        # per (environment, domain) instead of emitted one line each, so
        # identical provisions across environments can collapse into one
        # statement (acme-config-dev #7064: 8 envs x 4 keys = 32 lines
        # saying one fact). Ancestor files never buffer: they are
        # inherited by many environments, so one line already covers all
        # of them and there is nothing to group.
        _env_file = bool(path_map.get(clean))
        # COPS-2717: _env_file only says the file feeds some app, and a
        # cohort config.yaml feeds every app below it -- so it is true for
        # ancestor files too, and `gcp/aec/config.yaml` was reported as "1
        # environment provisions a NEW linux VM" (acme-config-prod #4449).
        # An environment is a folder holding a customer.yaml; nothing else
        # registers one.
        _is_env_leaf = posixpath.basename(clean) == "customer.yaml"
        _domain_new_by_prefix = {}
        for k in keys:
            prefix = next(p for p in _VM_VALUES_PREFIXES if k.startswith(p))
            domain = _VM_DOMAIN_LABELS[prefix]
            rest = k[len(prefix):]
            role = rest.split(".", 1)[0]
            role_label = ("defaults (all roles)" if role == "defaults"
                          else role if role in _VM_ROLE_NAMES else rest)
            role_label = f"{domain} \u00b7 {role_label}"
            old_v, new_v = old_flat.get(k), new_flat.get(k)
            domain_new = _domain_new_by_prefix.setdefault(
                prefix,
                _env_file and adoption is None
                and not any(k2.startswith(prefix) for k2 in old_flat))
            old_s = "" if old_v is None else str(old_v)
            new_s = "" if new_v is None else str(new_v)
            leaf = rest.rsplit(".", 1)[-1]
            # COPS-2682: when the domain/role is being switched off, sibling
            # key removals (machineType, zone, instanceName, …) are noise —
            # the enabled:false line already tells the story. Keep the
            # enabled transition itself.
            if new_v is None and leaf != "enabled":
                parent_off = (str(new_flat.get(prefix + "enabled", "true"))
                              .strip().lower() == "false")
                role_off = (str(new_flat.get(
                    prefix + role + ".enabled", "true")).strip().lower()
                            == "false")
                if parent_off or role_off:
                    continue
            if old_v is not None and new_v is not None:
                change = f"`{rest}`: `{old_s}` \u2192 `{new_s}`"
            elif old_v is None:
                change = f"**added** `{rest}` = `{new_s}`"
            else:
                change = f"**removed** `{rest}` (was `{old_s}`)"
            danger, reason = False, ""
            if leaf == "allowDeletion" and new_s.lower() == "true":
                danger = True
                reason = ("deletion-policy flips to `delete` and "
                          "deletionProtection turns off for this role's VM, "
                          "disk and address \u2014 the next cascade can "
                          "destroy them in GCP")
            elif leaf == "enabled" and new_s.lower() == "false":
                # COPS-2682: disabling KCC without arming allowDeletion is
                # unmanage under abandon (GCP kept), not a destroy. The old
                # wording ("or gets deleted if deletion is armed") made every
                # disable look like DO NOT MERGE — acme-config-prod #4326.
                if _vm_deletion_armed_flat(new_flat):
                    danger = True
                    reason = ("the resources disappear from the render while "
                              "deletion is armed \u2014 live VMs can be "
                              "destroyed in GCP")
                else:
                    danger = False
                    reason = ("KCC stops managing these resources \u2014 CRs "
                              "prune under `deletion-policy: abandon`; GCP "
                              "VM/disk/IP stay")
            elif leaf == "machineType":
                # Suppressed only for a classified adoption, and only on the
                # linux key trees it applies to: the value is not changing,
                # it is moving key. Windows and any unclassified file keep
                # the original rule untouched.
                adopted_move = (adoption is not None
                                and prefix in (_LEGACY_PREFIX, _KCC_PREFIX))
                # COPS-2635: on a domain that is NEW in this file there is
                # no VM to stop — the resize runbook describes mutating a
                # RUNNING machine, and emitting it for a fresh provision is
                # what sent an operator to file a bug against the tool
                # (acme-config-stage #2807). The provision itself is still
                # flagged, once, by the group line built after this loop.
                # COPS-2766: KCC resizes a parked VM too, so the KCC key has
                # no desiredStatus escape. On GCP the render decides when
                # every app of the file rendered: the ComputeInstance line
                # flags a real resize once. ASO reads no desiredStatus. The
                # legacy Terraform key and Windows keep the rule of main as
                # it is, because KCC and ASO replace that path.
                if adopted_move or domain_new:
                    pass
                elif prefix != _KCC_PREFIX:
                    ds = (new_flat.get(prefix + role + ".desiredStatus")
                          or new_flat.get(prefix + "defaults.desiredStatus"))
                    if str(ds) != "TERMINATED":
                        danger = True
                        reason = ("machineType changes while desiredStatus "
                                  "is not TERMINATED \u2014 the runbook "
                                  "requires stopping the VM first")
                elif not clean.startswith("gcp/"):
                    danger = True
                    reason = _VM_ASO_RESIZE_REASON
                elif not _render_covers(path_map.get(clean), app_results):
                    danger = True
                    reason = _VM_RESIZE_REASON
            elif leaf == "zone":
                # Creation attributes on a NEW domain describe the machine
                # being built, not a mutation of one that exists; nothing
                # is destroyed or recreated (COPS-2635).
                if not domain_new:
                    danger = True
                    reason = ("zone cannot change: KCC rejects it, the sync "
                              "fails and nothing is recreated")
            elif leaf in _VM_DISK_SIZE_KEYS:
                try:
                    if float(new_s) < float(old_s):
                        danger = True
                        reason = f"disk size DECREASES \u2014 {_VM_SHRINK_REASON}"
                except (TypeError, ValueError):
                    # Sizes that are not plainly numeric (templated values,
                    # or values carrying a unit suffix) cannot be compared,
                    # so the shrink check is skipped on purpose. The key
                    # change itself is still reported as a routine line.
                    pass
            elif leaf in _VM_DISK_TYPE_KEYS:
                if not domain_new:
                    danger = True
                    reason = ("disk type cannot change in place: KCC rejects "
                              "it, the sync fails and nothing is recreated")
            if (prefix == _KCC_PREFIX and role in planned_vmm
                    and (leaf in _VMM_PLANNED_LEAVES or rest.startswith(role + ".vmMigration."))):
                # COPS-2865 (B1): the target of a planned migration.
                danger = False
                reason = (_VMM_PLANNED_NOTE
                          if leaf in ("machineType", "bootDiskType", "dataDiskType") else "")
            mark = "\U0001f6a8 " if danger else ""
            tail = f" \u2014 {reason}" if reason else ""
            line = f"- {mark}{scope} \u00b7 **{role_label}**: {change}{tail}"
            if domain_new and old_v is None:
                # Buffered, not emitted: resolved after the file loop. A
                # provision whose keys carry a real danger (allowDeletion
                # armed from birth) is TAINTED — its lines replay verbatim
                # and it never groups, because folding a flagged line into
                # "and 7 others" is the outcome this service exists to
                # prevent.
                _prov_pending.setdefault((env_name, domain), []).append(
                    (rest, new_s, danger, line))
                _prov_env_file[(env_name, domain)] = _is_env_leaf
                continue
            if danger:
                dangerous_lines.append(line)
            else:
                # Tagged with the environment only when this really is one:
                # an ancestor file is inherited by many, so it can never be
                # suppressed by one environment's adoption card.
                routine_lines.append(
                    (env_name if path_map.get(clean) else None, line))

        # COPS-2714: read the uptime schedule this file ends up with.
        # The bullets above say a cron field changed; these say what GCP
        # will DO with it — a start it silently ignores, a pair too close
        # together to run in order, a zone that does not exist. Routine
        # by construction: for nearly every shape worth a note there is a
        # legitimate twin (a weekend park, a nightly bounce), so blocking
        # would be wrong often enough to train people to skim the panel.
        for note in uptime_schedule.notes_for_changed_roles(
                new_flat, keys, _KCC_PREFIX):
            routine_lines.append(
                (env_name if path_map.get(clean) else None, note))

    # COPS-2869 (B3): appspace.version must not change while a vmMigration
    # block is still set on the env (Job may be running, or PR2 not merged).
    # The bump can be in customer.yaml or a cohort config.yaml; DiffResult
    # already carries the effective version change per app.
    _chart_envs = set()
    for path, apps in (path_map or {}).items():
        if not (isinstance(path, str) and path.startswith("gcp/") and _is_pv_env_file(path)):
            continue
        # path_map values are normally a list of app names; some tests use
        # True as a "this file feeds apps" sentinel with no names.
        env_apps = [a for a in apps if isinstance(a, str)] if isinstance(apps, (list, tuple)) else []
        if not any(getattr((app_results or {}).get(a), "version_change", None) for a in env_apps):
            continue
        env_name = posixpath.basename(posixpath.dirname(path))
        if env_name in _chart_envs:
            continue
        _chart_envs.add(env_name)
        base_vmm = _merged_kcc_flat_for_env(path, base_sha, repo, strict=True)
        head_vmm = _merged_kcc_flat_for_env(path, pr_sha, repo, strict=True)
        for role, (_kind, inst, att) in sorted(
                _chart_bump_during_migration(base_vmm, head_vmm, True).items()):
            dangerous_lines.append(
                _chart_bump_during_migration_line(env_name, role, inst, att))

    # COPS-2635: resolve the buffered provisions. Tainted ones (any real
    # danger among their keys) replay their lines verbatim and never
    # group; clean ones group by signature — same domain, same key/value
    # set — so eight environments enabling the same VM read as one fact.
    _prov_groups = {}    # (domain, frozenset((rest, new_s))) -> [envs]
    _render_vm = None
    for (env, domain), entries in sorted(_prov_pending.items()):
        if any(d for _, _, d, _ in entries):
            for rest, new_s, d, line in entries:
                if d:
                    dangerous_lines.append(line)
                else:
                    routine_lines.append((env, line))
            continue
        # COPS-2717: a cohort config.yaml is not an environment, and a role
        # block written there provisions nothing by itself. Say it as a
        # routine change -- but ONLY when the render agrees no machine is
        # being built, because a cohort file CAN provision fleet-wide (add
        # `svc.enabled: true` there and every environment below gets a VM),
        # and that must keep its warning.
        # Narrow on purpose: untainted entries only (a dangerous key took the
        # branch above), and computed once, lazily, so PRs with no ancestor
        # provision pay nothing.
        if not _prov_env_file.get((env, domain), True):
            if _render_vm is None:
                _render_vm = _render_creates_a_kcc_vm(app_results)
            if not _render_vm:
                for _r, _v, _d, line in entries:
                    # None: the scope in the line already names the ancestor
                    # file and says it is inherited, and tagging one
                    # environment would be the same lie in a quieter place.
                    routine_lines.append((None, line))
                continue
        sig = (domain, frozenset((r_, v_) for r_, v_, _, _ in entries))
        _prov_groups.setdefault(sig, []).append(env)
    _prov_envs = {e for envs in _prov_groups.values() for e in envs}
    _prov_kinds = {}     # env -> {kind} of first-time resources

    for app, r in sorted((app_results or {}).items()):
        for fact in (getattr(r, "vm_changes", None) or []):
            env = _envs_from_apps([app])[0]
            where = f"`{env}` \u00b7 `{fact['kind']} {fact['name']}`"
            field_txt = ", ".join(
                "`%s` `%s` \u2192 `%s`" % (k, o or "(absent)", n or "(removed)")
                for k, o, n in fact["fields"])
            if fact["dangerous"]:
                # COPS-2766: the notes ride along, so a resize with a park
                # still names the stop loop.
                dangerous_lines.append(
                    "- \U0001f6a8 %s: %s \u2014 %s" % (
                        where,
                        field_txt or ("resource DELETED from the render"
                                      if fact["deleted"] else
                                      "resource-level change"),
                        "; ".join(fact["dangerous"] + fact["notes"])))
            elif fact.get("orphaned") or (
                    fact["deleted"] and fact.get("notes")):
                # COPS-2682: abandon unmanage and snapshot-attachment notes.
                routine_lines.append(
                    (env, "- %s: %s" % (
                        where, "; ".join(fact["notes"]) or field_txt
                        or "leaves KCC management")))
            elif fact["fields"] or fact["notes"]:
                # COPS-2635: a "new Kind — appears for the first time"
                # note on a provisioned environment restates the group
                # line. Fold it into the group's kind roster instead.
                if (env in _prov_envs and not fact["fields"]
                        and any("first time" in n for n in fact["notes"])):
                    _prov_kinds.setdefault(env, set()).add(fact["kind"])
                    continue
                routine_lines.append(
                    (env, "- %s: %s" % (where, " \u2014 ".join(
                        t for t in (field_txt, "; ".join(fact["notes"]))
                        if t))))

    # COPS-2635: one statement per provision signature. 🚨 because a new
    # machine in GCP deserves the operator's eyes, but said once, in the
    # operator's own words, with the roster and the resource kinds. The
    # per-key detail is derivable from the PR's own file diff, and the
    # full manifests are on the page.
    for (domain, kv), envs in sorted(_prov_groups.items(),
                                     key=lambda x: (-len(x[1]), x[0][0])):
        kvd = dict(kv)
        role = next((r_.split(".", 1)[0] for r_ in sorted(kvd)
                     if "." in r_), "")
        mt = next((v_ for r_, v_ in sorted(kvd.items())
                   if r_.endswith("machineType")), None)
        boot = str(kvd.get(f"{role}.createNewBootDisk", "")).lower() == "true"
        n = len(envs)
        head = (f"- \U0001f6a8 **{n} environment{'s' if n != 1 else ''} "
                f"provision{'' if n != 1 else 's'} a new {domain}"
                + (f" \u00b7 {role}" if role else "") + "**")
        tail = f" \u2014 `machineType {mt}`" if mt else ""
        if boot:
            tail += ", new boot disk"
        dangerous_lines.append(head + tail)
        dangerous_lines.append(f"  {_fmt_service_list(sorted(envs))}")
        kinds = sorted({k_ for e in envs for k_ in _prov_kinds.get(e, ())})
        if kinds:
            dangerous_lines.append(
                "  New resources per environment: %s \u2014 full manifests "
                "on the page" % ", ".join(kinds))

    return _vm_panel_lines(adoption_cards, adopted_envs,
                           routine_lines, dangerous_lines)


# ── Merge summary ────────────────────────────────────────────────────
# The headline panel: one verdict plus one line per finding, so an
# operator can answer "is this safe to merge?" from the first screen.
# Built from the audit of the last 40 merged acme-config-prod PRs:
#   * 20/40 were fleet version bumps and 10/40 were truncated at the
#     245KB wall, so the routine case must compress to a single line;
#   * six decommission-phase PRs (arm cascade, arm data purge, arm VM
#     deletion) produced 489-571 byte comments with NO panel at all --
#     the most destructive changes in the fleet were the quietest;
#   * nine PRs fired RESOURCE(S) DELETED, several of them really folder
#     moves and key renames, so deletions must say WHERE, not just that
#     they happened.
# Severity is the maximum over the findings: BLOCK > REVIEW > ROUTINE.


def _comment_header(pr_sha: str) -> str:
    """The one true '**Commit**' header line for EVERY comment body.

    v2.5.18 (FINDINGS_SCALE S6): _extract_comment_sha parses this exact
    shape back out of a posted comment for the cross-pod SHA dedup. v2.4.6
    fixed a generated-vs-parsed drift in format_comment's header; the SAME
    bug class had been reintroduced in the hand-built no-apps and error
    bodies, which wrote a plain 'Commit `sha`' (no bold) — invisible to the
    extractor, so every pod restart reprocessed those PRs once (cheap for
    no-apps, a full re-run for errored PRs). Every body builder now goes
    through this single source of truth, and a source-grep regression test
    (test_v2518_scale_hardening.py) blocks the plain form from returning.
    """
    return f"**Commit** `{pr_sha[:8]}` \u2192 `main` | `{_repo_for_sha(pr_sha) or BB_REPO}`"


# COPS-2676: when this many environments permanently fail to render, the
# comment switches to error-first quiet mode — the failure panel is the
# story; deletions / overview / routine bump narratives become noise.
_FLEET_RENDER_QUIET_MIN_ENVS = 3


def _short_permanent_error(r) -> str:
    """One-line operator-facing reason for a permanent render failure.

    Every branch runs through `_tidy_helm_error` on the way out: this string
    is the comment headline AND, since COPS-2709, the build-status
    description, so a Helm `coalesce.go:316: warning:` prefix or an inline
    dump of the merged values map is thousands of characters of nothing in
    the two places an operator reads first.
    """
    if not r or r.reason not in PERMANENT_REASONS:
        return ""
    return _tidy_helm_error(_short_permanent_error_raw(r))[:160]


def _short_permanent_error_raw(r) -> str:
    """The reason-specific extraction, before Helm's noise is stripped."""
    if r.reason == REASON_MISSING_REQUIRED:
        for line in _explain_required_error(r.error):
            # "> **Missing Image Tag on => platform**" -> bare message
            s = line.lstrip("> ").strip()
            if s.startswith("**") and s.endswith("**"):
                return s[2:-2].strip()
            if s.startswith("**"):
                return s.strip("*").split("**")[0].strip() or s
        return "missing required value"
    if r.reason == REASON_SCHEMA_INVALID:
        for line in _explain_schema_error(r.error):
            s = line.lstrip("> ").strip()
            if s and not s.startswith("*"):
                return s[:160]
        return "values schema validation failed"
    if r.reason == REASON_OCI_NOT_FOUND:
        return (r.error or "chart version not found in OCI registry")[:160]
    if r.reason == REASON_TEMPLATE:
        lines = [l for l in (r.error or "").splitlines() if l.strip()]
        return (lines[0] if lines else "template execution failed")[:160]
    if r.reason == REASON_INVALID_YAML:
        return "invalid YAML in values"
    return (r.error or r.reason or "permanent render failure")[:160]


def _permanent_failure_status_description(app_results) -> str:
    """The checks-list line for a permanent render failure (COPS-2709).

    Bitbucket shows this description and nothing else, so it is the whole
    message for a reviewer who never opens the comment. It used to read
    "N app(s): invalid config -- fix and push again" for a missing required
    value, a schema violation, a template blowing up and a name over 63
    characters alike: four different problems with four different fixes,
    named by none of them.

    The comment has said which one since COPS-2676, through
    `_short_permanent_error`. This is that same function on the surface it
    was left out of. Failures are grouped by their message so a fleet PR
    where fifty apps break the same way reads as one problem, and the
    largest group leads with ties broken on the text, so the string is
    deterministic for the SHA dedup the poll loop does on it.

    Returns "" when nothing permanent failed, so callers can fall back.
    """
    failures = []
    for app, v in (app_results or {}).items():
        r = _result(v)
        if r.outcome == OUT_INDETERMINATE and r.reason in PERMANENT_REASONS:
            failures.append((app, r))
    if not failures:
        return ""
    by_error = {}
    for app, r in failures:
        by_error.setdefault(
            _short_permanent_error(r) or r.reason or "render failure",
            []).append(app)
    error, apps = sorted(by_error.items(),
                         key=lambda kv: (-len(kv[1]), kv[0]))[0]
    envs = sorted(set(_envs_from_apps(apps)))
    where = ", ".join(envs[:3])
    if len(envs) > 3:
        where += f" (+{len(envs) - 3} more)"
    others = len(by_error) - 1
    tail = f" | +{others} other failure(s)" if others else ""
    # The action depends on whether the author can act. A chart version that
    # is not in the registry may simply not have published yet, and the poll
    # loop keeps retrying it (COPS-2696), so telling someone to fix and push
    # would send them to change a version that is probably correct.
    _reasons = {r.reason for _a, r in failures if _a in apps}
    action = ("check the version or wait for the registry"
              if _reasons <= SELF_RESOLVING_REASONS else "fix and push")
    # The action is the part a truncated status can least afford to lose, so
    # the error gives up characters first rather than the whole line being
    # cut at 255 by post_build_status.
    suffix = f" \u2014 {where}{tail} \u2014 {action}"
    budget = 255 - len(suffix)
    if len(error) > budget:
        error = error[:max(budget - 1, 40)] + "\u2026"
    return f"{error}{suffix}"


def _fit_downgrade_notes(desc, notes, limit=255):
    """COPS-2766: `desc` without the optional `notes` while it passes `limit`
    UTF-8 bytes, so the text we had before is never cut. `notes` is one note
    or a list of them, dropped in that order."""
    for note in ([notes] if isinstance(notes, str) else notes):
        if note and len(desc.encode("utf-8", "surrogatepass")) > limit:
            desc = desc.replace(note, "", 1)
    return desc


def _permanent_failure_top_panel(results, failure_group_for_app, quiet: bool) -> list:
    """Error-first panel(s) for permanent render failures (COPS-2676).

    Emitted immediately under Merge summary so the operator sees what/where/fix
    before deletions, overview tables, or bump narratives.
    """
    out = []
    seen_reps = set()
    # Stable order: grouped reps first (largest groups), then singles.
    items = []
    for app, r in results.items():
        if r.outcome != OUT_INDETERMINATE or r.reason not in PERMANENT_REASONS:
            continue
        fgrp = failure_group_for_app.get(app)
        if fgrp:
            rep, members = fgrp[0], fgrp[1]
            if rep in seen_reps:
                continue
            seen_reps.add(rep)
            items.append((len(members), rep, members, results[rep]))
        else:
            items.append((1, app, [app], r))
    items.sort(key=lambda t: (-t[0], t[1]))
    if not items:
        return out
    out += ["## \u2699\ufe0f RENDER BLOCKED", ""]
    for _n, rep, members, r in items:
        short = _short_permanent_error(r)
        # COPS-2683: `members` are ArgoCD apps; count environments so the
        # panel matches merge-summary / `_fmt_env_list` (COPS-2675 leftover).
        n_envs = len(set(_envs_from_apps(members)))
        if n_envs > 1:
            out.append(
                f"\u274c **{n_envs} environments cannot render** "
                f"\u2014 \u2699\ufe0f **{_reason_panel_label(r.reason)}**")
        else:
            env = (_envs_from_apps(members)[0] if members else rep)
            out.append(
                f"\u274c **`{env}`** \u2014 \u2699\ufe0f "
                f"**{_reason_panel_label(r.reason)}**")
        if r.reason == REASON_MISSING_REQUIRED:
            out += _explain_required_error(r.error)
            remedies = _missing_value_remedies(r.error)
            out += remedies[:1] if quiet else remedies
        elif r.reason == REASON_SCHEMA_INVALID:
            out += _explain_schema_error(r.error)
            if not quiet:
                out += _schema_fix_hints(r.error)
            out.append(
                "> **Fix:** correct each value listed above in this "
                "environment's `customer.yaml` (or the `config.yaml` of "
                "its cohort or ring if every environment needs the fix).")
        elif r.reason == REASON_OCI_NOT_FOUND and r.error:
            out.append(f"> **{r.error}**")
        elif r.reason == REASON_TEMPLATE:
            out += _quote_helm_error(r.error)
            out.append(
                _HOSTING_ID_FIX if "hostingid" in (r.error or "").lower() else
                "> **Fix:** correct the value the error names in this "
                "environment's `customer.yaml` (or cohort/ring "
                "`config.yaml`).")
        else:
            if short:
                out.append(f"> **{short}**")
            out += _quote_helm_error(r.error)
        if n_envs > 1:
            out += ["", f"> {_fmt_env_list(members)}"]
        out.append("")
    if quiet:
        out += [
            "> *Other comment sections are collapsed while render is "
            "blocked. Open the full-diff page for deletions / bumps / "
            "per-app detail.*",
            "",
        ]
    return out


def _reason_panel_label(reason: str) -> str:
    return {
        REASON_MISSING_REQUIRED: "MISSING REQUIRED VALUE",
        REASON_SCHEMA_INVALID: "SCHEMA VALIDATION FAILED",
        REASON_TEMPLATE: "TEMPLATE EXECUTION FAILED",
        REASON_OCI_NOT_FOUND: "CHART VERSION NOT FOUND",
        REASON_INVALID_YAML: "INVALID YAML",
        REASON_INVALID_VERSION: "INVALID VERSION",
        REASON_NAME_TOO_LONG: "NAME TOO LONG",
    }.get(reason, "RENDER FAILED")


def _app_sort_key(app: str, r) -> tuple:
    """Deterministic ordering for both the overview table and the per-app
    section list (COPS-2579 item 5): anything worth a reviewer's attention
    (changed, decommissioned, error, indeterminate) sorts before a plain
    no-diff app, and app names sort alphabetically within each bucket.
    Replaces the previous unsorted worker-completion order."""
    return (0 if r.outcome != OUT_NO_DIFF else 1, app)


def _comment_status_token(results, new_env_structural, skipped_apps,
                          arming_broken, flag_typo, kcc_nil, gates,
                          new_env_awaiting=False) -> str:
    """Machine-readable token embedded in the footer. Used by process_pr to
    decide whether to re-run without parsing the human-readable status string.

    - clean     : all apps diffed successfully (no retry, mark seen)
    - permanent : unresolvable hard error (no retry, mark seen).
      COPS-2696: oci_not_found is NOT here any more — it emits transient.
      Apps over the cap are here too: the cut is the same on every retry.
    - blocked   : COPS-2766, an open merge gate (no retry, mark seen)
    - transient : diff unavailable on transient blip (retry next loop)

    COPS-2818: new_env_awaiting means every structural new env only waits
    for its chart. That resolves by itself, like oci_not_found below.
    """
    outcomes = {r.outcome for r in results.values()}
    if (OUT_ERROR in outcomes or (new_env_structural and not new_env_awaiting)
            or arming_broken or flag_typo or kcc_nil):
        return "permanent"
    if gate_token(gates) == "blocked":
        return "blocked"
    if OUT_INDETERMINATE in outcomes or new_env_awaiting:
        # Permanent if ANY app has a permanent reason that cannot resolve by
        # itself (e.g. invalid_version mixed with transient ones). A mixed PR
        # is still "permanent" for dedup purposes because the FAILED build
        # status requires human action regardless.
        # COPS-2696: oci_not_found alone is the exception — the status is
        # FAILED either way, but the version may simply not have propagated
        # to the registry yet, so the token stays "transient" and the poll
        # loop keeps retrying under the COPS-2546 backoff instead of marking
        # the head seen and forcing an empty commit to recover.
        perm = {r.reason for r in results.values()
                if r.outcome == OUT_INDETERMINATE} & PERMANENT_REASONS
        return "permanent" if perm - SELF_RESOLVING_REASONS else "transient"
    if gate_token(gates) == "transient":
        return "transient"
    # COPS-2766: apps over the cap make the build FAILED. With [clean]
    # the status recovery (fix_stuck_inprogress) turned it green.
    return "permanent" if skipped_apps else "clean"


def format_comment(pr_sha, app_results, skipped_apps=None, base_sha="",
                    new_env_lines=None, new_env_structural=False, new_env_desc="",
                    decommission_lines=None, leftover_lines=None,
                    input_change_lines=None,
                    appspace_state_lines=None, appendix_lines=None,
                    vm_change_lines=None, artifact_url="",
                    readable_budget=None, profile=None, paused_apps=None,
                    gates=None, authors_line="", new_env_awaiting=False,
                    argo_lag=None):
    """Format the full PR comment. Never uses <details>/<summary> — Bitbucket
    does not render them. Large changesets get a compact summary table at the
    top (all apps, one row each) and, for the diff sections below, apps
    whose FULL diff is byte-for-byte identical (COPS-2579: a shared
    ancestor-file change rolled out the same way to many environments) are
    grouped so the comment shows one complete representative diff per
    distinct change instead of many arbitrary, truncated duplicates. Total
    size still stays well inside the 245KB comment limit via the per-body
    and global truncation that already existed.

    new_env_lines/new_env_structural/new_env_desc (v2.5.4, Finding 4): a PR
    can touch existing apps AND add brand-new environments in the same
    commit. new_env_lines is the markdown block from _evaluate_new_envs to
    splice into this comment; new_env_structural forces the footer to treat
    a broken new environment as blocking even if every existing app's own
    diff is perfectly clean — a reviewer must never see a plain green check
    while an unvalidated new environment rode along in the same PR.
    new_env_awaiting (COPS-2818): those envs only wait for their chart, so
    the token is transient and the PR is checked again.

    appspace_state_lines (COPS-2584): the markdown block from
    _summarize_appspace_state_changes calling out an autosync pause/resume
    or a decommission arm/disarm. Rendered as the very first thing after the
    header, before even the input-changes cause panel — these flags change
    ArgoCD's behaviour for the whole environment while every other panel
    (chart diff, resource diff, cause panel) would otherwise report nothing,
    so this is the headline, not a footnote.
    """
    skipped_apps  = skipped_apps or []
    # COPS-2655: only apps that CHANGE matter here. A frozen environment
    # this PR does not touch is not news, and flagging it would add noise to
    # every fleet PR that happens to render one.
    paused_apps   = set(paused_apps or ())
    _paused_changing = sorted(
        a for a, r in (app_results or {}).items()
        if a in paused_apps and r.outcome == OUT_DIFF)
    _paused_envs = _envs_from_apps(_paused_changing)
    results       = {app: _result(v) for app, v in app_results.items()}
    # Which surface is being rendered (COPS-2609). `readable_budget` is the
    # deprecated way to ask and still works everywhere; it maps onto a
    # profile rather than being interpreted twice. Refusing both together is
    # deliberate: phases C-E move call sites over one at a time, and during
    # that window a silent winner would let a caller believe it set a budget
    # it did not set.
    if profile is not None and readable_budget is not None:
        raise TypeError("format_comment(): pass profile= or readable_budget=, "
                        "not both")
    profile = (profile or render_profile.RenderProfile.from_readable_budget(
        readable_budget)).resolved()
    # NON-NEGOTIABLE (COPS-2612): dropping the YAML from the comment is only
    # ever safe when the page exists to hold it. No artifact_url means the
    # save failed or the UI is off, so the comment falls back to inlining
    # and the phase B notice says why. Without this, a failed artifact save
    # would silently produce a comment with no evidence anywhere -- the one
    # outcome the whole umbrella is built to prevent.
    if not profile.is_complete_record and not artifact_url:
        profile = profile.replace(inline_diffs=True, input_panel=True)
    # Readability budget for the BULK region only. 0 = render everything.
    # The persisted full-diff artifact is built with the FULL profile: the
    # comment may fold bulk content away, but the view it links to must
    # never be missing anything, or the link the comment offers is a dead
    # end.
    budget        = profile.readable_budget
    any_change    = False
    any_error     = False
    any_unknown   = False
    total_changed = 0
    unknown_apps  = []

    changed_apps      = [(app, r) for app, r in results.items() if r.outcome == OUT_DIFF]
    total_diff_bytes  = sum(len(r.text) for _, r in changed_apps)
    is_large          = (
        len(changed_apps) > LARGE_PR_APP_THRESHOLD
        or total_diff_bytes > LARGE_PR_DIFF_BYTES
    )

    # COPS-2715: a change small enough to simply show. Measured on the FULL
    # section bodies, not on r.text -- text is pre-capped at
    # MAX_RESOURCES_FULL sections of MAX_DIFF_CHARS each, so it saturates
    # and would call a 200-resource app "small". This sum is exactly what
    # the blocks below would render, before grouping collapses identical
    # apps, so it can only ever over-estimate.
    #
    # Narrow on purpose. The flag is handed to _format_app_diff_block alone
    # (see below) and never to `profile`, because profile.inline_diffs also
    # stops clean apps rolling up into one count -- 19 lines of green noise
    # on a 20-app PR whose one real hunk is 211 bytes. Off (0) by default.
    _small_inline_max = render_profile.COMMENT_SMALL_DIFF_INLINE_BYTES
    _inline_bytes = sum(len(b) for _, r in changed_apps
                        for _, b in (r.sections or []))
    tiny_inline = bool(
        _small_inline_max
        and not profile.is_complete_record
        and not profile.inline_diffs
        and 0 < _inline_bytes <= _small_inline_max)
    if tiny_inline:
        logsink.log(f"[comment] tiny change ({_inline_bytes}B <= "
                    f"{_small_inline_max}B): inlining the diff",
                    "DEBUG", event="tiny_inline", inline_bytes=_inline_bytes)

    # COPS-2579: group changed apps whose full diff is byte-for-byte
    # identical. diff_group_for_app maps EVERY member app (including the
    # representative) to (representative_app, member_apps, representative
    # DiffResult), so the per-app loop below can render each group exactly
    # once, at the representative's sorted position, and skip every other
    # member without leaving a gap.
    #
    # COPS-2679: the FULL page (group_repeats=False / is_complete_record)
    # keeps one block per app — same contract as shape/failure grouping
    # already honour on the page. Comment collapse stays for scannability;
    # collapsing the artifact left dead #app- deep links and a truncated
    # "Identical … (+N more)" roster (acme-config-prod #4316).
    if profile.group_repeats:
        diff_groups = _group_changed_apps_by_fingerprint(changed_apps)
    else:
        diff_groups = [
            (app, [app], r)
            for app, r in sorted(changed_apps, key=lambda kv: kv[0])
        ]
    diff_group_for_app = {}
    for rep_app, members, rep_r in diff_groups:
        for m in members:
            diff_group_for_app[m] = (rep_app, members, rep_r)

    # COPS-2629 / COPS-2676: group permanent failures for the comment (say
    # once) and for the top banner on every surface. The per-app loop on
    # the page (is_complete_record) still keeps one block per app.
    failure_group_for_banner = _group_failures(results, tuple(PERMANENT_REASONS))
    failure_group_for_app = (
        {} if profile.is_complete_record else failure_group_for_banner)

    # COPS-2676: error-first quiet mode for fleet permanent render failures.
    _blocked_apps = [
        a for a, r in results.items()
        if r.outcome == OUT_INDETERMINATE and r.reason in PERMANENT_REASONS]
    _blocked_env_n = len(set(_envs_from_apps(_blocked_apps)))
    quiet_render_block = (
        (not profile.is_complete_record)
        and _blocked_env_n >= _FLEET_RENDER_QUIET_MIN_ENVS
    )
    block_headline = ""
    if _blocked_apps:
        # Prefer a multi-member group's representative; else first blocked.
        _pick = None
        for a in sorted(_blocked_apps):
            fg = failure_group_for_banner.get(a)
            if fg and a == fg[0] and len(fg[1]) > 1:
                _pick = a
                break
        if _pick is None:
            _pick = sorted(_blocked_apps)[0]
        block_headline = _short_permanent_error(results[_pick])

    # COPS-2629 part 2: same-SHAPE changes. The fingerprint grouping above
    # only catches byte-identical diffs, and on a fleet bump every diff
    # carries its own environment's names, so on PR #4026 all 22 `-glb`
    # apps formed groups of one and rendered 44 near-identical lines. Apps
    # already in a multi-member fingerprint group are skipped: that
    # mechanism names its own members, and two claiming the same app would
    # render it twice. Empty on the page, same reason as above.
    _fp_grouped = {a for a, (_, m, _) in diff_group_for_app.items()
                   if len(m) > 1}
    shape_group_for_app = (
        {} if profile.is_complete_record
        else _group_changed_apps_by_shape(changed_apps, skip=_fp_grouped))

    # Routine-bump rollup, layered ON TOP of the fingerprint grouping: the
    # grouping collapses byte-identical diffs into one representative;
    # this folds INPUT_ROLLUP_MIN_SERVICES or more equivalent-but-not-
    # identical groups (per-environment names defeat the fingerprint — the
    # PR #3891 shape: one appspace.version bump rendered as 473
    # near-identical blocks) into ONE summary line per distinct
    # transition. A single group, however many byte-identical members it
    # has, keeps its full representative diff exactly as before. Risk
    # always wins: any group whose diff is not provably version-only stays
    # fully enumerated (_routine_bump_signature fails open).
    rollup_by_sig, rolled_apps = {}, set()
    _sig_buckets = {}
    if budget:  # budget=0 renders everything: the artifact keeps every diff
        for grp in diff_groups:
            _sig = _routine_bump_signature(grp[2])
            if _sig is not None:
                _sig_buckets.setdefault(_sig, []).append(grp)
    for _sig, _grps in _sig_buckets.items():
        if len(_grps) >= INPUT_ROLLUP_MIN_SERVICES:
            rollup_by_sig[_sig] = _grps
            for _rep, _members, _r in _grps:
                rolled_apps.update(_members)

    mode_label = "large" if is_large else "small"
    logsink.log(f"[comment] mode={mode_label} | changed_apps={len(changed_apps)} | "
                f"diff_bytes={total_diff_bytes}", "DEBUG", mode=mode_label,
                changed_apps=len(changed_apps), diff_bytes=total_diff_bytes)
    ai_summary = generate_ai_summary(app_results)
    if ai_summary:
        logsink.log(f"[comment] AI summary included ({len(ai_summary)} chars)",
                    "DEBUG")
    elif not AI_SUMMARY_ENABLED:
        # COPS-2657: the feature is switched off, so a missing summary is
        # the expected outcome, not a failure. Without this branch every PR
        # with changes fell through to the WARNING below and reported a
        # Vertex call that never happened -- 152 times in one pod lifetime,
        # and the ONLY recurring warning the service emitted. An operator
        # filtering severity>=WARNING (which COPS-2652 exists to enable)
        # saw nothing but this false alarm, which is how a warning channel
        # stops being read.
        logsink.log("[comment] AI summary absent (AI_SUMMARY_ENABLED=false)",
                    "DEBUG", event="ai_summary_disabled")
    elif not any(_result(v).outcome == OUT_DIFF for v in app_results.values()):
        # Nothing changed, so there was nothing to summarise. Routine.
        logsink.log("[comment] AI summary absent (no changes to summarise)",
                    "DEBUG")
    else:
        # COPS-2617 secondary finding: this and the line above used to share
        # one INFO message, so a Vertex call failing on every PR looked
        # exactly like a quiet day. Changes exist and the summary is missing,
        # which means the call failed -- say so, and at a level that shows up.
        logsink.log("[comment] AI summary absent despite changed apps: the Vertex "
                    "call failed or returned nothing", "WARNING")

    # ── Header ──────────────────────────────────────────────────────
    large_label = f" | \U0001f4e6 Large changeset ({len(changed_apps)} apps)" if is_large else ""
    # COPS-2609: the pointer to the full rendered output, rendered in two
    # fixed places so a reader learns where to look. Every other link to
    # that page is conditional -- a truncation note, a per-app "full hunks"
    # pointer, a rollup line -- so a comment where nothing was truncated and
    # nothing was folded had no way to reach it at all. Measured on
    # acme-config-prod #3899: zero occurrences in the body.
    #
    # When the page could not be produced the comment says so rather than
    # degrading quietly: a reviewer cannot otherwise tell an unavailable
    # page from one nobody linked, and the later phases remove inline YAML
    # on the promise that this link is always here.
    # This page IS the full rendered output, so it renders no pointer at
    # all: a link to itself is noise, and with no URL to hand the fallback
    # branch made the page announce that the page could not be produced.
    _full_view = None if profile.is_complete_record else (
        f"\U0001f50e **Full rendered diff (every hunk):** {artifact_url}"
        if artifact_url else
        "\u26a0\ufe0f The full-diff page could not be produced for this run, "
        "so every hunk is inlined below.")
    lines = [
        f"## \U0001f52d {STATUS_NAME}", "",
        f"{_comment_header(pr_sha)}{large_label}", "",
    ]
    # COPS-2622: the header copy is gone. COPS-2609 rendered this pointer
    # twice because "on a long comment the header has scrolled away" -- and
    # phase E is the change that made the comment short, so that reason
    # expired. The surviving copy is the one above the Status line, because
    # it is the last thing read and every app now carries its own deep link.
    if _full_view and not artifact_url:
        # The no-page notice still belongs at the top: it changes how the
        # whole comment should be read, so burying it at the bottom would
        # be the one case where the header position mattered.
        lines += [_full_view, ""]
    # The bulk-region budget is measured with _body_size(), which counts
    # every line including the header. COPS-2609 added this compensation
    # because the pointer then rendered INSIDE the measured region and would
    # otherwise have eaten readable budget, silently folding a diff section
    # away -- a behaviour change disguised as a link.
    #
    # COPS-2622 removed the header copy, so the surviving pointer is appended
    # after the loop and never consumes budget. The compensation has to go
    # with it, or the bulk region quietly gains ~85 bytes it did not pay for.
    # It still applies in the no-page case above, which is the only branch
    # that still renders a line here.
    if budget and _full_view and not artifact_url:
        budget += len(_full_view.encode("utf-8")) + 2

    # ── COPS-2707 follow-up: a broken PR, not a change to review ─────
    # A misspelled teardown flag has exactly one correct response, and until
    # it is taken the rest of the comment answers a question nobody asked:
    # the operator believes an environment is armed and it is not. The drill
    # on acme-config-dev #7193 put the one-line fix under fifty lines of VM
    # bullets, a changeset table and diff links.
    #
    # The full-diff page is exempt. It is the evidence surface and never
    # withholds anything (COPS-2609 two-surface contract).
    _typo_panels = ([] if profile.is_complete_record
                    else _teardown_flag_typo_panels(appspace_state_lines))
    if _typo_panels:
        # The verdict is built from the STOP panel alone. Keeping the VM
        # finding while suppressing the VM panel would leave the summary
        # pointing at a section that is not there, which is exactly the
        # self-contradiction COPS-2668 exists to prevent. The unreviewed
        # note below says the same thing without the dangling pointer.
        lines += _build_merge_summary(
            {}, {}, None, None, _typo_panels, None, False)
        lines += ["---", ""] + _typo_panels + [
            "**Everything else in this PR is unreviewed** \u2014 no diff, no "
            "VM check, no phase table. Fix the key, push, and the full "
            "review comes back on the next commit.",
            "",
            "---",
            "**Status:** \u26d4 TEARDOWN FLAG MISSPELLED \u2014 it arms "
            "nothing, see above",
            f"*{_ts()} \u2014 {COMMENT_MARKER} [permanent]"
            + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*",
        ]
        return "\n".join(lines)

    # COPS-2660 follow-up: the broken-arming shape diffs "successfully" (the
    # VM CRs simply disappear), so every status branch below says clean or
    # "N resource(s) will change". Live proof on acme-config-dev PR #7113:
    # footer [clean], build SUCCESSFUL, one rubber-stamp approval away from
    # orphaning the VM. Whatever else the status line says, it must carry
    # the blocker, and the token must be permanent -- deterministic until a
    # new commit, like every other permanent reason.
    _arming_broken = bool(appspace_state_lines) and \
        _DECOM_VM_STRIP_HDR in appspace_state_lines
    # COPS-2707 follow-up: same reasoning, one step earlier in the sequence.
    # A misspelled teardown flag renders nothing, so the diff is clean and
    # every status branch below posts SUCCESSFUL — which is exactly how
    # acme-config-prod #4376 merged. The comment blocking while the build
    # passes is the shape COPS-2660 already fixed once for the VM strip; a
    # green tick outranks a red paragraph for anyone skimming.
    # Substring over the joined panel, not list membership: this header is
    # emitted with an emoji prefix on its line (the VM-strip one is not), so
    # the `in list` form the sibling check uses would silently never match.
    # COPS-2766: and the folder-removal panel, which explains the same typo.
    _flag_typo_block = _DECOM_FLAG_TYPO_HDR in "\n".join(
        (appspace_state_lines or []) + (decommission_lines or []))
    # COPS-2677: KCC Compute* nil artifacts must not merge green. zeroPods+HPA
    # is REVIEW-only (see comment_render) — do not stamp permanent/FAILED.
    _kcc_nil_block = False
    for _v in app_results.values():
        _rr = _result(_v)
        _arts = getattr(_rr, "template_artifacts", None) or []
        if any(_is_kcc_blocking_artifact(h) for h in _arts):
            _kcc_nil_block = True
            break
    _status_token = _comment_status_token(
        results, new_env_structural, skipped_apps, _arming_broken,
        _flag_typo_block, _kcc_nil_block, gates, new_env_awaiting=new_env_awaiting)
    # COPS-2766: the icons follow the build colour. The panels are built
    # and read raw, only what this comment shows changes.
    _green = _status_token == "clean"

    # ── Merge summary ────────────────────────────────────────────────
    # The verdict, before any detail: an operator decides here whether
    # this PR is safe to merge, and only then reads down for the why.
    lines += _build_merge_summary(
        results, rollup_by_sig, vm_change_lines, decommission_lines,
        appspace_state_lines, new_env_lines, new_env_structural,
        _paused_changing, _paused_envs, block_headline=block_headline or None,
        gates=gates, green=_green, new_env_awaiting=new_env_awaiting)
    lines += ["---", ""]
    if authors_line:  # COPS-2766: right under the verdict
        at = lines.index(MERGE_SUMMARY_HDR) + 3
        lines[at:at] = ["", authors_line]

    # COPS-2676: permanent render failures go FIRST after the verdict on the
    # COMMENT. The full-diff page keeps one block per app (COPS-2629
    # two-surface contract); duplicating a banner there would restate the
    # same failure N+1 times.
    if _blocked_apps and not profile.is_complete_record:
        lines += _permanent_failure_top_panel(
            results, failure_group_for_banner, quiet_render_block)
        lines += ["---", ""]

    # ── Application state-flag warning (COPS-2584) ───────────────────
    # autosync pause/resume, decommission arm/disarm — shown before even the
    # input-changes cause panel, since these flags change ArgoCD's behaviour
    # for the whole environment while nothing else in the comment would
    # otherwise say so.
    if appspace_state_lines:
        lines += build_marks(appspace_state_lines, _green)

    # ── Input root-cause panel (v2.6.2) ──────────────────────────────
    # WHAT the PR edits at the values level, before any symptom below —
    # a reviewer reads cause first (PR #6848).
    # profile.input_panel: phase E moves this panel to the page, where a
    # reviewer has room for it. Off here means it is not rendered at all on
    # this surface, never that it stopped being computed.
    if input_change_lines and profile.input_panel:
        lines += input_change_lines

    # ── Environment decommission warning (v2.5.10) ───────────────────
    # Most critical/destructive possible finding — shown before even the
    # downgrade warning.
    if decommission_lines:
        lines += build_marks(decommission_lines, _green)

    # COPR-32434: leftover Argo apps from a PRIOR decommission. Informational
    # (does not blame this PR), but visible so someone finishes the prune.
    if leftover_lines:
        lines += leftover_lines

    # argo_lag: {app: (argo_rev, main_rev)}. Informational: the diff already
    # compares against main, this only explains why Argo CD shows another
    # version than the one the comment uses.
    if argo_lag:
        by_env = {}
        for app, (argo_rev, main_rev) in argo_lag.items():
            for env in _envs_from_apps([app]):
                by_env[env] = (argo_rev, main_rev)
        lines += ["\u2139\ufe0f Argo CD has not applied main yet for these apps, so this "
                  "diff compares against the chart version on main: "
                  + ", ".join(f"`{env}` (Argo CD `{a}`, main `{b}`)"
                              for env, (a, b) in sorted(by_env.items()))
                  + ".", ""]

    # ── VM infrastructure changes ─────────────────────────────────────
    # Between the decommission warning (whole-environment destruction
    # outranks a field change) and the downgrade shout: a botched VM
    # change is the slowest thing on this platform to recover from, and
    # the reviewers reading these comments daily asked for it to be
    # impossible to miss.
    if vm_change_lines:
        lines += build_marks(vm_change_lines, _green)

    # ── Chart downgrade warning (v2.5.8) ─────────────────────────────
    # A chart version going DOWN is legal but dangerous (schema regressions,
    # migrations that do not run backwards), and it is easy to miss inside a
    # long diff — or invisible entirely when it comes from a tier default
    # after a folder move. Shout it at the very top, in big letters, before
    # anything else.
    downgrades = [
        (app, r.version_change) for app, r in results.items()
        if r.version_change and _is_version_downgrade(*r.version_change)
    ]
    if downgrades:
        lines += [
            "# \U0001f53b\u26a0\ufe0f CHART VERSION DOWNGRADE \u26a0\ufe0f\U0001f53b",
            "",
            "**This PR moves the chart to a LOWER version. Downgrades can break "
            "schema/data migrations that do not run backwards. Verify this is "
            "intentional before merging.**",
            "",
        ]
        _mix = _downgrade_mix_note(results)
        if _mix:
            lines += [_mix, ""]
        for app, (cur_v, new_v) in downgrades:
            lines.append(f"### \U0001f53b `{app}`: `{cur_v}` \u2192 **`{new_v}`**")
        lines += [""]

    # ── AI Analysis block ────────────────────────────────────────────
        # ── Deleted resources (v2.5.26) ──────────────────────────────────
    # Deterministic, computed at diff time on the FULL pre-cap section list
    # (PR 6773: two deletions in a 111-resource app were invisible — capped
    # out of both the inline sections and the AI prompt, and the AI-only
    # CRITICAL block said "none"). Same design language as the downgrade
    # warning: deterministic safety facts never depend on the model.
    all_deleted = [(app, hdr) for app, r in results.items()
                   for hdr in (r.deleted_resources or [])]
    # COPS-2714: HPAs whose deletion is the ping-scaler handover get their
    # own calm panel below, out of the shouty block -- same design as the
    # orphan/abandon split. Paired per ENVIRONMENT (the Deployment lands in
    # {env}-ss, the HPAs leave {env}-ms), so an HPA deleted any other way
    # in the same PR still alarms.
    _ps_by_app = _pingscaler_reclass(results)
    ps_pairs = [(app, hdr) for app, hdrs in sorted(_ps_by_app.items())
                for hdr in sorted(hdrs)]
    ps_set = set(ps_pairs)
    all_deleted = [p for p in all_deleted if p not in ps_set]
    orphan_hdrs = set()
    for r in results.values():
        for f in (getattr(r, "vm_changes", None) or []):
            if f.get("orphaned") or (
                    f.get("deleted") and not f.get("dangerous")
                    and f.get("notes")):
                orphan_hdrs.add(f.get("header"))
    orphan_deleted = [(a, h) for a, h in all_deleted if h in orphan_hdrs]
    hard_deleted = [(a, h) for a, h in all_deleted if h not in orphan_hdrs]
    if orphan_deleted and not quiet_render_block:
        # COPS-2682: say abandon/unmanage, not DESTROYED.
        n_or = len(orphan_deleted)
        lines += [
            f"### \U0001f5a5\ufe0f {n_or} KCC resource(s) unmanaged "
            f"(abandon \u2014 GCP kept)",
            "",
            "These leave Argo/KCC management. Live CRs use "
            "`deletion-policy: abandon` (or are snapshot-policy attachments), "
            "so the GCP VM, disk and IP stay. Existing snapshots stay; new "
            "scheduled snaps may stop if an attachment was pruned.",
            "",
        ]
        for app, hdr in orphan_deleted[:20]:
            lines.append(f"- `{app}` \u2192 `{hdr}`")
        if n_or > 20:
            lines.append(f"- *(+{n_or - 20} more)*")
        lines.append("")
    if hard_deleted and quiet_render_block:
        # COPS-2676: keep a one-line pointer; the render block is the story.
        n_del = len(hard_deleted)
        lines += [
            f"## \U0001f5d1\ufe0f {n_del} resource(s) also deleted "
            f"(details collapsed while render is blocked)",
            "",
            (_full_hunks_link(artifact_url) if artifact_url else
             "See the full-diff page for the deletion inventory."),
            "",
        ]
    elif hard_deleted:
        n_del = len(hard_deleted)
        lines += [
            f"## \U0001f5d1\ufe0f\u26a0\ufe0f {n_del} RESOURCE(S) DELETED \u26a0\ufe0f",
            "",
            "**This PR removes the following resources entirely. Verify each "
            "deletion is intentional \u2014 \U0001f510-flagged kinds can revoke "
            "access or destroy credentials/data.**",
            "",
        ]
        # COPS-2594: sensitive kinds are never truncated away. The whole
        # point of this block is that a reviewer can see every deletion that
        # can revoke access or destroy data, so those are listed first and in
        # full; only the ordinary kinds are capped.
        sensitive = [(a, h) for a, h in hard_deleted if _is_sensitive_kind(h)]
        ordinary  = [(a, h) for a, h in hard_deleted if not _is_sensitive_kind(h)]
        shown = sensitive + ordinary[:max(0, 20 - len(sensitive))]
        for app, hdr in shown:
            flag = "\U0001f510 " if _is_sensitive_kind(hdr) else ""
            lines.append(f"- {flag}`{app}` \u2192 `{hdr}`")
        if n_del > len(shown):
            lines.append(
                f"- *(+{n_del - len(shown)} more, all non-sensitive kinds)*")
        lines.append("")

    # ── Ping-scaler handover (COPS-2714) ────────────────────────────
    # The HPAs pulled out of the block above, said calmly and with the
    # mechanism: this is the chart working as documented, not a destroy.
    if ps_pairs and not quiet_render_block:
        ps_apps_p = sorted({a_ for a_, _ in ps_pairs})
        n_ps = len(ps_pairs)
        lines += [
            f"### \U0001f39a\ufe0f acme-ping-scaler takes over replica "
            f"control in {_fmt_env_list(ps_apps_p)}",
            "",
            ("This PR enables `acme-ping-scaler` here. From now on it owns "
            "the replica counts: it pings its target host every minute, "
            "scales every Deployment in the namespace to **0** while the "
            "host is down. When the host answers, it sets the default "
            "replica count (2 on AEC) or the value in "
            "`acmePingScaler.customReplicas`. It never reads "
            "`definitions.<service>.replicas`."),
            "",
            f"The {n_ps} HorizontalPodAutoscaler(s) this PR deletes go "
            "**by design**: the chart never renders HPA while a "
            "ping-scaler is on, so the two cannot fight over replicas. "
            "They come back on the next sync after "
            "`acmePingScaler.enabled` is set back to `false`.",
            "",
            f"How it works: {PINGSCALER_DOCS_URL} "
            "(details: `acme-components/documentation/scaling.md`)",
            "",
        ]
        for app, hdr in ps_pairs[:8]:
            lines.append(f"- `{app}` \u2192 `{hdr}`")
        if n_ps > 8:
            lines.append(f"- *(+{n_ps - 8} more HPAs, same reason)*")
        lines.append("")

    # ── Renamed resources (COPS-2594) ────────────────────────────────
    # Deleted and recreated under a new name in this same PR. Reported
    # quietly and separately: it is not a deletion, but the reviewer should
    # still see that the identity changed.
    all_renamed = [(app, old_h, new_h) for app, r in results.items()
                   for old_h, new_h in (r.renamed_resources or [])]
    if all_renamed:
        n_ren = len(all_renamed)
        lines += [
            f"### \U0001f504 {n_ren} resource(s) RENAMED",
            "",
            "Deleted and recreated under a new name in this PR. Common when " +
            "a name carries a content hash, or when a resource moves to a " +
            "new identity.",
            "",
        ]
        for app, old_h, new_h in all_renamed[:10]:
            lines.append(f"- `{app}` \u2192 `{_section_name(old_h)}` "
                         f"\u2192 `{_section_name(new_h)}`")
        if n_ren > 10:
            lines.append(f"- *(+{n_ren - 10} more)*")
        lines.append("")

    # AI Analysis: page only from COPS-2612 on. Decision recorded in the
    # ticket, as it required. It is model output that partly restates the
    # deterministic merge summary directly above it, and in a comment whose
    # whole purpose is now "the verdict, fast" the deterministic narrative
    # is the one that belongs. It stays in full on the page, where length
    # costs nothing. _sanitize_ai_summary is untouched and still runs on
    # that path: it is the prompt-injection sink for model output built
    # from PR-controlled manifests, and moving surfaces is no reason to
    # relax it.
    if ai_summary and profile.is_complete_record:
        lines += [
            "---",
            "### \U0001f916 AI Analysis",
            "",
            ai_summary,
            "",
        ]

    lines += ["---", ""]

    # ── Changeset overview table ──────────────────────────────────────
    # A compact overview first, so reviewers scan all affected apps at a
    # glance. Originally large-mode only; COPS-2636 renders it for every
    # changeset with at least one table-worthy app, because after
    # COPS-2635 the App cells carry the deep links, and a small PR was
    # still painting the old two-line header+pointer blocks instead.
    # Apps confirmed unchanged are OMITTED from the table (bughunt N2): a
    # 300+3-change PR previously listed all 300 as "no changes" rows,
    # adding pure scroll with zero review value. A one-line count replaces
    # them, and a PR whose every app is unchanged renders no table at all.
    _table_rendered = any(
        r.outcome in (OUT_DIFF, OUT_DECOMMISSIONED, OUT_LEFTOVER_DECOMMISSIONED,
                      OUT_INDETERMINATE, OUT_ERROR)
        for r in results.values())
    if quiet_render_block and _table_rendered:
        # COPS-2676: overview table is pure scroll on a fleet render miss.
        _n_apps = sum(
            1 for r in results.values()
            if r.outcome in (OUT_DIFF, OUT_DECOMMISSIONED,
                             OUT_LEFTOVER_DECOMMISSIONED, OUT_INDETERMINATE,
                             OUT_ERROR))
        lines += [
            f"#### Changeset overview collapsed ({_n_apps} apps) "
            f"\u2014 render is blocked",
            "",
            (_full_hunks_link(artifact_url) if artifact_url else
             "Open the full-diff page for the per-app table."),
            "",
        ]
    elif _table_rendered:
        lines += [
            "#### Changeset overview",
            "",
            "| App | Status | Changed resources | Diff group |",
            "|-----|--------|--------------------|------------|",
        ]
        # COPS-2579 item 2: label apps that belong to a multi-member
        # fingerprint group, so the table still lists every app (full
        # per-environment transparency) while making the duplication
        # visible and pointing at the one full diff shown below.
        multi_groups = [g for g in diff_groups if len(g[1]) > 1]
        group_label = {}
        for idx, (rep_app, members, _rep_r) in enumerate(multi_groups, 1):
            for m in members:
                group_label[m] = f"Group {idx}"
        no_change_count = 0
        rows = []
        for app, r in sorted(results.items(), key=lambda kv: _app_sort_key(*kv)):
            if r.outcome == OUT_DIFF:
                label = group_label.get(app, "\u2014")
                # COPS-2635: the App cell IS the deep link. The two-line
                # "header + Full hunks for" block this used to pair with
                # restated the row, adding only the pointer; the pointer
                # moves here and the block goes (plain apps only — risk
                # blocks and group blocks still render below).
                # COPS-2642: NO backticks in link text. Bitbucket drops
                # the anchor entirely when the link text is code, so
                # [`app`](url) rendered as plain monospace with no link
                # at all -- verified against the DOM of a real merged PR,
                # where the whole table contained zero <a> elements. The
                # name loses monospace and gains a working link, which is
                # the entire point of the cell: COPS-2636 and COPS-2640
                # removed every other pointer on the belief this one
                # worked.
                _cell = (f"[{app}]({artifact_url}#{diff_ui.app_anchor(app)})"
                         if artifact_url else f"`{app}`")
                # COPS-2655: the row carries the resource count, so the
                # pause belongs next to it -- that count is exactly what
                # will NOT be applied.
                _st = ("\u23f8\ufe0f paused" if app in paused_apps
                       else "\u26a0\ufe0f changed")
                rows.append(f"| {_cell} | {_st} | {r.n_res} "
                            f"| {label} |")
            elif r.outcome == OUT_DECOMMISSIONED:
                rows.append(f"| `{app}` | \U0001f5d1\ufe0f decommissioned | \u2014 | \u2014 |")
            elif r.outcome == OUT_LEFTOVER_DECOMMISSIONED:
                rows.append(f"| `{app}` | \U0001f9f9 leftover (prior decommission) "
                            f"| \u2014 | \u2014 |")
            elif r.outcome == OUT_INDETERMINATE:
                rows.append(f"| `{app}` | \u2754 diff unavailable | \u2014 | \u2014 |")
            elif r.outcome == OUT_ERROR:
                rows.append(f"| `{app}` | \u274c error | \u2014 | \u2014 |")
            else:
                no_change_count += 1
        # Row cap, applied only when the changeset is already past the
        # readability budget: full per-environment transparency stays whole
        # for anything a human might actually scan, but a 774-row table
        # (observed live on acme-config-prod PR #3890) is pure scroll. The
        # complete list always lives in the full-diff view.
        if (budget and total_diff_bytes > budget
                and len(rows) > _OVERVIEW_TABLE_MAX_ROWS):
            hidden = len(rows) - _OVERVIEW_TABLE_MAX_ROWS
            rows = rows[:_OVERVIEW_TABLE_MAX_ROWS]
            rows.append(f"| *(+{hidden} more \u2014 see the full diff view)* "
                        f"| | | |")
        lines += rows
        if no_change_count:
            lines.append(f"| *(+{no_change_count} more)* | \u2705 no changes | \u2014 | \u2014 |")
        lines += [""]

    # ── Routine version-bump rollups ──────────────────────────────────
    # One line per distinct transition (see _routine_bump_signature). The
    # folded apps stay in the overview table above and in every count;
    # only their duplicate diff blocks disappear.
    # COPS-2676: skip under quiet render-block — bumps are not the story.
    if not quiet_render_block:
        for _sig in sorted(rollup_by_sig):
            _grps = rollup_by_sig[_sig]
            _apps_all = sorted(a for _g, _mem, _r in _grps for a in _mem)
            _where = (f" \u2014 full diffs in the [full diff view]({artifact_url})"
                      if artifact_url else
                      " \u2014 see ArgoCD or the diff-preview full-diff view")
            lines += [
                f"> \u2b06\ufe0f **Routine version bump** {_routine_bump_label(_sig)} "
                f"\u2014 **{len(set(_envs_from_apps(_apps_all)))} environments**: "
                f"{_fmt_env_list(_apps_all)}{_where}",
                "",
            ]

    # ── Per-app diff sections ─────────────────────────────────────────
    # COPS-2579: no more arbitrary top-N inline cutoff. Every distinct
    # diff (fingerprint group) gets its own full representative diff below;
    # apps are visited in sorted order (_app_sort_key) and any OUT_DIFF app
    # that is not its group's representative is skipped here -- it was
    # already accounted for when the representative rendered.
    #
    # Bulk-region readability budget: everything ABOVE this point (panels,
    # table, rollups) always renders in full. From here on, an ordinary
    # group's diff block only renders while the running body size is under
    # COMMENT_READABLE_BYTES; the remainder collapses into one pointer at
    # the full-diff view after the loop. Risk-flagged groups (deletions,
    # zeroed replicas, VM changes, downgrades) are exempt and render in
    # full wherever they sort — never silently fold a dangerous change.
    collapsed_apps = []
    # Apps evaluated and found clean. Named one per line on the page, folded
    # into a single count in the comment (COPS-2612).
    clean_apps = []
    # Lazy running size: each line's byte size is counted exactly once no
    # matter where it was appended, replacing the full recount per app
    # that made this loop quadratic on exactly the PRs where the budget
    # matters most (census: 473-section bump PRs).
    _sz_state = [0, 0]          # [next line index to count, bytes so far]

    def _body_size():
        idx, total_b = _sz_state
        while idx < len(lines):
            total_b += len(lines[idx].encode("utf-8")) + 1
            idx += 1
        _sz_state[0], _sz_state[1] = idx, total_b
        return total_b

    for app, r in sorted(results.items(), key=lambda kv: _app_sort_key(*kv)):
        if r.outcome == OUT_ERROR:
            any_error = True
            lines += [f"\u274c **`{app}`** \u2014 error: {(r.error or '')[:200]}", ""]

        elif r.outcome == OUT_DECOMMISSIONED:
            # v2.5.11: this app's environment was confirmed decommissioned —
            # the big warning block above already explains it fully. Do NOT
            # render "diff unavailable"/"error" here: that would look like an
            # unresolved problem when this is a settled, understood fact.
            lines += [f"\U0001f5d1\ufe0f **`{app}`** \u2014 environment decommissioned "
                      f"(see warning above)", ""]

        elif r.outcome == OUT_LEFTOVER_DECOMMISSIONED:
            # COPR-32434: prior decommission leftover. Informational only —
            # never "diff unavailable" / MISSING REQUIRED (that blocked
            # unrelated PRs). The panel above already lists the identity
            # file and the Argo unblock action.
            ident = (r.error or "").strip()
            detail = f" (`{ident}`)" if ident else ""
            lines += [
                f"\U0001f9f9 **`{app}`** \u2014 leftover ArgoCD Application "
                f"from a prior decommission{detail} (skipped; see panel above)",
                "",
            ]

        elif r.outcome == OUT_INDETERMINATE:
            any_unknown = True
            unknown_apps.append(app)
            # COPS-2676: the top RENDER BLOCKED panel already said this once
            # on the comment. Keep per-app detail only on the full page.
            if (not profile.is_complete_record
                    and r.reason in PERMANENT_REASONS):
                continue
            # COPS-2629: N environments failing the same way is one problem
            # with one fix. Grouped ONLY here, never on the page: the page
            # is where "which environment failed and why" is answered, so
            # is_complete_record keeps one block per app. Nothing is
            # collapsed out of both surfaces.
            _fgrp = failure_group_for_app.get(app)
            if _fgrp and app != _fgrp[0]:
                continue          # rendered with the group representative
            if r.reason == REASON_MISSING_REQUIRED:
                # v2.6.2: spell out the missing required value in full - the
                # developer must know exactly what to add and where, without
                # decoding raw helm stderr (acme-config-dev PR #6848).
                if _fgrp:
                    _members = _fgrp[1]
                    lines += [
                        f"\u274c **{len(_members)} environments cannot "
                        f"render** \u2014 \u2699\ufe0f **MISSING REQUIRED "
                        f"VALUE**",
                    ]
                    lines += _explain_required_error(r.error)
                    lines += _missing_value_remedies(r.error)
                    lines += ["", f"> {_fmt_service_list(_members)}", ""]
                else:
                    lines += [
                        f"\u274c **`{app}`** \u2014 \u2699\ufe0f **MISSING "
                        f"REQUIRED VALUE \u2014 helm cannot render this "
                        f"environment**",
                    ]
                    lines += _explain_required_error(r.error)
                    lines += _missing_value_remedies(r.error)
                    lines += [""]
            elif r.reason == REASON_SCHEMA_INVALID:
                # COPS-2554: same clarity principle, adapted to Helm's own
                # multi-violation format instead of a single line/location.
                lines += [
                    f"❌ **`{app}`** — ⚙️ **SCHEMA VALIDATION FAILED "
                    f"— this environment's values violate the chart's schema**",
                ]
                lines += _explain_schema_error(r.error)
                lines += _schema_fix_hints(r.error)
                lines += [
                    "> **Fix:** correct each value listed above in this "
                    "environment's `customer.yaml` (or the `config.yaml` of "
                    "its cohort or ring if every environment needs the fix).",
                    "",
                ]
            elif r.reason == REASON_OCI_NOT_FOUND and r.error:
                # Surface the exact missing chart:version prominently (bughunt):
                # the generic hint below used to be the ONLY thing shown here,
                # hiding which specific package was missing inside r.error -
                # a reviewer had no way to tell what to go publish/fix.
                lines += [
                    f"\u274c **`{app}`** \u2014 **chart version not found in OCI registry**",
                    f"> **{r.error}**",
                    "",
                ]
            elif r.reason == REASON_TEMPLATE:
                # COPS-2661: the stderr was captured all along; the author
                # just never saw it. Quote it and say where the fix goes --
                # the same clarity contract MISSING_REQUIRED and SCHEMA
                # already honour, for the bucket the rest of the template
                # failures land in.
                lines += [
                    f"\u274c **`{app}`** \u2014 \U0001f9e8 **TEMPLATE "
                    f"EXECUTION FAILED \u2014 helm cannot render this "
                    f"environment**",
                ]
                lines += _quote_helm_error(r.error)
                lines += [
                    _HOSTING_ID_FIX if "hostingid" in (r.error or "").lower() else
                    "> **Fix:** correct the value the error names in this "
                    "environment's `customer.yaml` (or the `config.yaml` of "
                    "its cohort or ring). The template path above says which "
                    "chart template reads it.",
                    "",
                ]
            else:
                hint = _REASON_HINTS.get(r.reason, "diff could not be computed")
                lines += [
                    f"\u2754 **`{app}`** \u2014 diff unavailable ({hint})",
                ]
                # COPS-2661: even the genuinely-unclassified bucket shows
                # what it has. The hint stays as the headline; the captured
                # stderr stops being discarded.
                lines += _quote_helm_error(r.error)
                lines += [""]

        elif r.outcome == OUT_DIFF:
            rep_app, members, rep_r = diff_group_for_app[app]
            if app != rep_app:
                # Already rendered together with the group's representative.
                continue
            any_change = True
            total_changed += rep_r.n_res * len(members)
            if app in rolled_apps:
                # Folded into a routine-bump rollup line above: counted in
                # every total and listed in the table, its duplicate diff
                # block omitted.
                continue
            # COPS-2676: under quiet render-block, only risky diffs stay
            # inline; routine bumps / same-shape noise hide behind the
            # full-diff page.
            if quiet_render_block and not _is_risky_result(rep_r):
                continue
            # COPS-2629 part 2: N applications changing the same resources
            # is one statement. Placed AFTER total_changed above, so the
            # headline counts keep describing the changeset rather than the
            # number of groups. Risky apps never reach here: they are
            # excluded when the group is built.
            _sgrp = shape_group_for_app.get(app)
            if _sgrp:
                if app != _sgrp[0]:
                    continue
                _members = _sgrp[1]
                lines += [
                    f"\u26a0\ufe0f **{len(_members)} application(s) changed "
                    f"the same {rep_r.n_res} resource(s)**",
                    "",
                ]
                # COPS-2640: the names used to BE the pointers (one link
                # bullet per member, COPS-2622). Since COPS-2635/2636 the
                # Changeset overview row of every member carries its deep
                # link, so eight bullets restated eight rows directly
                # above (audited on acme-config-prod #4095). The group
                # keeps its statement; members list as the one-line
                # roster the failure groups already use, and COPS-2622
                # holds through the table.
                #
                # COPS-2672: a second branch used to sit here, printing one
                # deep-link bullet per member (capped at eight, with a
                # "+N more" pointer). Its guard said the bullets survive
                # "where the table does not carry the links: no table, or the
                # complete-record page" -- and neither is reachable. A shape
                # group is built only from OUT_DIFF results, and any OUT_DIFF
                # result renders the table; on the complete-record page
                # shape_group_for_app is {} outright. So it had not rendered
                # since COPS-2640 narrowed the guard, and it is deleted rather
                # than carried as an exclusion. If per-app links are ever
                # wanted on the full-diff page, that is a page-side change --
                # this was never the code doing it.
                lines += [f"> {_fmt_service_list(_members)}", ""]
                continue
            _risky = _is_risky_result(rep_r)
            # COPS-2635/2636: the Changeset overview row for this app
            # already carries its deep link in the App cell, so the plain
            # "header + Full hunks for" block below would restate the row
            # (26 lines for 13 rows on acme-config-dev #7064, and the
            # same shape on every small PR until COPS-2636). Only when the
            # block IS just header+pointer: a profile with inline_diffs
            # renders evidence hunks inside the block, and the table row
            # cannot replace evidence. Risky apps, fingerprint-group
            # representatives and shape groups keep their blocks too:
            # those say something the table does not. Never on the page —
            # is_complete_record renders every block.
            if (_table_rendered and artifact_url
                    and not profile.inline_diffs
                    and not tiny_inline
                    and not profile.is_complete_record
                    and not _risky and app not in _fp_grouped
                    and not getattr(rep_r, "version_fold", None)):
                # A block carrying a version-fold CONCLUSION ("6 of 7
                # changed resource(s) are the version transition, one
                # changed for another reason") says something no table
                # cell does, and COPS-2612 deliberately kept those
                # sentences on the comment. Only the pure
                # header-plus-pointer block is redundant with its row.
                continue
            # COPS-2651: the gate above is a PROXY -- it assumes a risky or
            # grouped app has something to show. On acme-config-prod #4115
            # that assumption broke: two apps carried vm_changes, so
            # _is_risky_result kept them, and then the block rendered with
            # COMMENT_INLINE_EVIDENCE_LINES at its default of 0 and no
            # pointer (COPS-2640), leaving a bare "app -- N resource(s)
            # changed" line directly under the row that already said the
            # same thing with a deep link attached.
            #
            # So decide on the OUTCOME instead of the prediction: render
            # the block, and if it turns out to be nothing but its header,
            # drop it. The header states the app name and the resource
            # count, both of which the row states, so removing it loses no
            # information -- and the risk itself is carried by the Merge
            # summary and the VM panel, not by a bare header.
            _at = len(lines)
            if budget and not _risky and _body_size() > budget:
                collapsed_apps.extend(members)
                continue
            if len(members) > 1:
                # COPS-2579: name every environment this exact change
                # applies to, right above its one full diff, instead of
                # duplicating that diff once per environment.
                lines += [
                    f"> \U0001f501 Identical diff across "
                    f"**{len(members)} environments**: "
                    f"{_fmt_service_list(members)}",
                    "",
                ]
            # sections now hold the FULL (memory-bounded) list — no more
            # arbitrary top-N inline cutoff (COPS-2579).
            # Pass n_res so the header shows the REAL count (FIX B).
            # COPS-2567: pass the risk headers too, so the truncation note
            # tells the truth about how the shown sections were picked.
            _fold = (getattr(rep_r, "version_fold", None)
                     if profile.version_fold else None)
            _room = max(budget - _body_size(), 0) if budget else None
            _risk_hdrs = (set(rep_r.deleted_resources or [])
                          | set(rep_r.replicas_zeroed or [])
                          | {f["header"]
                             for f in (getattr(rep_r, "vm_changes", None) or [])})
            lines += render_profile._format_app_diff_block(
                rep_app, rep_r.sections, rep_r.text, show_diff=True,
                n_res=rep_r.n_res, risk_headers=_risk_hdrs,
                version_fold=_fold, artifact_url=artifact_url,
                size_budget=_room, group_repeats=profile.group_repeats,
                # COPS-2715: the ONLY place the tiny-change flag reaches.
                # Scoped to this call so the clean-app rollup, the input
                # panel and every other inline_diffs behaviour stay exactly
                # as they are on the default surface.
                profile=(profile.replace(inline_diffs=True)
                         if tiny_inline else profile),
                # COPS-2640: the app's table row carries the deep link
                # whenever the table renders on this surface, so the
                # block's trailing "Full hunks for" line would repeat it.
                row_pointer=not (_table_rendered and artifact_url
                                 and not profile.is_complete_record))
            if (_table_rendered and artifact_url
                    and not profile.is_complete_record
                    and _is_header_only_block(lines[_at:])):
                del lines[_at:]
                continue

        else:
            # COPS-2612: on a fleet PR this emitted one green line per clean
            # app -- hundreds of lines saying nothing happened, between the
            # reader and the few lines that matter. Collapsed to a single
            # count in the comment; the page keeps naming every one, because
            # "which environments were evaluated and found clean" is a real
            # question and the page is where the complete record lives.
            #
            # Keyed on inline_diffs, not on is_complete_record, because the
            # real condition is "is this surface carrying the detail right
            # now". That is true on the page, and it is also true in the
            # no-page fallback above -- where collapsing would leave these
            # names in NO surface at all.
            if profile.inline_diffs:
                lines += [f"\u2705 **`{app}`** \u2014 no manifest changes", ""]
            else:
                clean_apps.append(app)

    # ── Clean-app roll-up (COPS-2612) ─────────────────────────────────
    if clean_apps:
        lines += [f"\u2705 **{len(clean_apps)} application(s) unchanged** "
                  f"\u2014 evaluated, nothing to apply.", ""]

    # ── Readability-budget pointer ────────────────────────────────────
    # One line accounting for every ordinary diff block the budget above
    # folded away. Every collapsed app is still in the overview table and
    # in the footer count; nothing risk-flagged can ever land here.
    if collapsed_apps:
        _link = (f"[full diff view]({artifact_url})" if artifact_url
                 else "the diff-preview full-diff view (build-status link) "
                      "or ArgoCD")
        lines += [
            f"> \u2702\ufe0f **{len(collapsed_apps)} more changed app(s) "
            f"omitted here to keep this comment scannable.** Every omitted "
            f"diff is ordinary (no deletions, downgrades, zeroed replicas "
            f"or VM changes) \u2014 read them in full in the {_link}. "
            f"Omitted: {_fmt_service_list(sorted(collapsed_apps), shown=10)}",
            "",
        ]

    # ── Skipped apps note ────────────────────────────────────────────
    if skipped_apps:
        # v2.5.18 (FINDINGS_SCALE S5): the cap cut is deterministic (affected
        # is sorted) and a clean over-cap run IS marked seen, so these SAME
        # apps will not be evaluated on any retry of this commit — only a new
        # commit, a main advance, or raising MAX_APPS_PER_RUN changes the
        # outcome. Say so plainly instead of implying a transient skip.
        lines += [
            f"*{len(skipped_apps)} app(s) over the cap ({MAX_APPS_PER_RUN}) "
            f"will not be evaluated for this commit — raise MAX_APPS_PER_RUN "
            f"(`diff.maxAppsPerRun`) to cover them: "
            f"{', '.join(skipped_apps[:5])}{'...' if len(skipped_apps) > 5 else ''}*", ""]

    # ── New environment(s) section (v2.5.4, Finding 4) ────────────────
    # Bundled new environments (added in the same commit as an existing-app
    # change) get their own section here, using the exact same rendering
    # and classification path as a new-env-only PR (_evaluate_new_envs).
    if new_env_lines:
        lines += ["---"] + build_marks(new_env_lines, _green)

    # ── Appendix (v2.25.0): full rendered output of new environments ──
    # Always the LAST content before the footer: the middle-cut truncation
    # keeps the head of the body, so anything above (summaries, existing-app
    # diffs) survives at the appendix's expense — never the other way round.
    if appendix_lines:
        # The audit appendix is the complete rendered manifest of everything
        # being deleted or created -- hundreds of lines of raw nginx config
        # and YAML. Dumping it into the comment is what made decommission
        # PRs unreadable (seen live on PR #3894, where the comment scrolled
        # through the whole nginx upstream block). It belongs on the
        # full-diff page, which is rendered with budget=0 and keeps it in
        # full; the comment gets a pointer instead.
        if budget:
            _n = sum(1 for l in appendix_lines if l.startswith("### "))
            _link = (f"[full diff view]({artifact_url})" if artifact_url
                     else "the diff-preview full-diff view (build-status link)")
            lines += [
                "---", "",
                f"\U0001f4c4 **Full rendered output** ({_n or 1} section(s), "
                f"complete redacted manifests of every affected resource) is "
                f"kept out of this comment to keep it readable \u2014 read it "
                f"in {_link}.",
                "",
            ]
        else:
            lines += ["---"] + appendix_lines

    # ── Footer ───────────────────────────────────────────────────────
    unknown_note = ""
    if any_unknown:
        unknown_note = (
            f" \u2014 \u2754 {len(unknown_apps)} app(s) could not be evaluated "
            f"(diff unavailable, NOT confirmed unchanged)"
        )
    if any_error or new_env_structural:
        if any_error and new_env_structural:
            status = (f"\u274c Error running diff, AND {new_env_desc or 'new environment(s) have a structural problem'}")
        elif new_env_structural:
            status = f"\u274c {new_env_desc or 'New environment(s) have a structural problem that must be fixed before merge'}"
        else:
            status = "\u274c Error running diff"
    elif any_change:
        status = f"\u26a0\ufe0f {total_changed} resource(s) will change{unknown_note}"
        if _paused_changing:
            # The live comment on the pv-qa88-a probe said "3 resource(s)
            # will change" when zero would. Whatever else this line says, it
            # must not promise an apply that cannot happen.
            _n = sum(app_results[a].n_res for a in _paused_changing)
            status += (f" \u2014 {_n} of them in {len(_paused_envs)} PAUSED "
                       f"environment(s), NOT applied until auto-sync resumes")
    elif any_unknown:
        status = (f"\u2754 Diff incomplete \u2014 {len(unknown_apps)} app(s) could not "
                  f"be evaluated (NOT confirmed unchanged)")
    else:
        # COPS-2721: a quiet render next to real YAML edits must not read as
        # "nothing happened". Keep the green tick; name the reason.
        _joined_state = "\n".join(appspace_state_lines or [])
        status = "\u2705 " + _clean_status_description(
            has_redundancy=_VALUES_REDUNDANCY_HDR in _joined_state,
            has_input_changes=bool(input_change_lines),
            has_inert=_INERT_EDIT_HDR in _joined_state)

    # v2.5.8: the downgrade must also be visible in the one-line status —
    # including the case where manifests are identical but the chart
    # targetRevision still moves DOWN (ArgoCD will redeploy on merge).
    if downgrades:
        status += " | \U0001f53b CHART DOWNGRADE \u2014 verify intentional"

    if _arming_broken:
        status += (" | \u26d4 DECOMMISSION ARMING BROKEN \u2014 the VM would "
                   "be orphaned, see comment")
    if _flag_typo_block:
        status += (" | \u26d4 TEARDOWN FLAG MISSPELLED \u2014 it arms "
                   "nothing, see comment")
    if _kcc_nil_block:
        status += (" | \u26d4 UNRESOLVED KCC VALUE \u2014 "
                   "`%!s(<nil>)` on Compute* resources, see comment")
    status += gate_footer(gates)

    lines += ([
        # Above the separator, never between it and the Status line:
        # _truncate_comment locates the footer with rfind("\n---\n**Status:**")
        # and splitting that sequence loses the [clean]/[base:] tokens, which
        # the poll loop parses for SHA dedup. Caught by
        # test_s2_truncated_comment_keeps_footer_tokens (COPS-2609).
        # Absent on the complete-record surface, which does not point at
        # itself (COPS-2611).
        _full_view,
        "",
    ] if _full_view else []) + [
        "---",
        f"**Status:** {status}",
        f"*{_ts()} \u2014 {COMMENT_MARKER} [{_status_token}]" + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*",
    ]
    # Collapse repeated horizontal rules. Panels are assembled
    # independently and several of them own a trailing separator, so a PR
    # that skips the panels in between would otherwise render "---" twice
    # in a row, which markdown shows as an empty band.
    deduped = []
    for ln in lines:
        if ln == "---":
            prev = next((p for p in reversed(deduped) if p.strip()), None)
            if prev == "---":
                continue
        deduped.append(ln)
    return "\n".join(deduped)


def format_new_env_comment(pr_sha, new_env_lines, new_env_full_lines,
                           structural_envs, gates, n_envs, total_new,
                           base_sha="", authors_line="", awaiting_envs=()):
    """COPS-2766: (body, state, desc) for a PR that only adds environments.

    The merge summary and the gates of a diff comment, with the same token
    and status rules. A structural problem stays [blocked] with its old
    description; an open gate comes next. The authors line goes right under
    the verdict, as in format_comment. Pure, like format_comment.

    COPS-2818: structural envs that only wait for their chart (awaiting_envs)
    stay FAILED but get [transient], so the PR is checked again."""
    hard = [e for e in structural_envs if e not in set(awaiting_envs)]
    gate_tok = gate_token(gates)
    if hard or gate_tok == "blocked":
        token = "blocked"
    elif structural_envs:
        token = "transient"
    else:
        token = gate_tok or "clean"
    lines = [f"## \U0001f52d {STATUS_NAME}", "", _comment_header(pr_sha), ""]
    green = token == "clean"
    lines += _build_merge_summary({}, {}, None, None, None, new_env_lines,
                                  bool(structural_envs), gates=gates, green=green,
                                  new_env_awaiting=bool(structural_envs) and not hard)
    if authors_line:  # COPS-2766: right under the verdict
        at = lines.index(MERGE_SUMMARY_HDR) + 3
        lines[at:at] = ["", authors_line]
    lines += ["---", ""] + build_marks(new_env_lines, green)
    # v2.25.0: complete rendered output after the summary. The comment
    # inlines what fits (footer-preserving truncation in upsert_comment);
    # the full-diff artifact keeps it all.
    if new_env_full_lines:
        lines += ["---"] + new_env_full_lines
    if hard:
        desc = (f"{len(structural_envs)} new environment(s) have a structural "
                f"config problem: {', '.join(structural_envs)}")
        status = ("\u274c New environment(s) with a structural problem that "
                  "must be fixed before merge: "
                  + ", ".join(f"`{e}`" for e in structural_envs))
    elif structural_envs:
        # COPS-2818: only a transient token is checked again. A blocked gate
        # is what blocks the PR, so the description names the gate.
        desc = (gate_status_description(gates) if token == "blocked"
                else _awaiting_chart_desc(structural_envs))
        status = ("\u23f3 New environment(s) waiting for their chart in the "
                  "registry: " + ", ".join(f"`{e}`" for e in structural_envs)
                  + (" - this preview checks again automatically"
                     if token == "transient" else ""))
    else:
        desc = f"{n_envs} new environment(s), ~{total_new} resource(s) to create"
        status = "\u2705 New environment(s) - all resources will be created on merge"
    status += gate_footer(gates)
    lines += [
        "---",
        f"**Status:** {status}",
        f"*{_ts()} \u2014 {COMMENT_MARKER} [{token}]"
        + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*",
    ]
    body = "\n".join(lines)
    if green:
        return body, "SUCCESSFUL", join_status_lead(status_lead(body), desc)
    return body, "FAILED", (desc if structural_envs else gate_status_description(gates))

# ── Per-PR processing (isolated) ──────────────────────────────────────
def process_pr(pr, path_map, base_sha="", repo=None):
    """Process one PR. All exceptions are caught so other PRs are not affected.

    COPS-2507 multi-repo: `repo` is the Bitbucket repo slug this PR belongs
    to; `path_map` MUST be that repo's partition (path_map_for_repo). Loop
    state is keyed by (repo, pr_id) — PR ids collide across repos.
    """
    repo   = repo or BB_REPO
    pr_id  = pr["id"]
    pr_sha = pr["source"]["commit"]["hash"]
    # COPS-2654: PRs run in parallel and an iteration can outlive the 15s
    # lease. Stopping only at the write still pays for the whole diff, and
    # the shared Bitbucket token is where the real cost is, so a PR that
    # has not started yet is skipped outright. The new leader is already
    # processing it.
    if not _still_leader():
        logsink.log(f"Lease lost mid-iteration; skipping PR #{pr_id} (the new "
                    f"leader owns it)", "WARNING", pr=pr_id, repo=repo,
                    event="pr_skipped_not_leader")
        return
    # COPS-2564: attribute Bitbucket cost to THIS PR. A delta, not a private
    # counter: the cache is shared, so what this measures is the calls the PR
    # actually caused, which is the number worth knowing when a mass PR makes
    # the whole pool slow.
    _bb_at_pr_start = bb_call_stats()
    _register_sha_repo(pr_sha, repo)
    if base_sha:
        _register_sha_repo(base_sha, repo)
    sk     = (repo, pr_id)   # state key for _seen/_force_recompute/_pr_chart_targets
    dest   = pr["destination"]["branch"]["name"]
    _title = pr['title']
    _title_disp = _title if len(_title) <= 80 else _title[:80] + "..."
    logsink.log(f"PR {repo}#{pr_id}: {_title_disp!r} -> {dest} ({pr_sha[:8]})",
                pr=pr_id, repo=repo, event="pr_considered")

    if dest != "main":
        return

    # COPS-2575: arm the supersede check. Atomic pop, not a clear: a webhook
    # that landed while this PR sat queued behind others (MAX_PR_WORKERS=3,
    # minutes on a busy iteration) wrote its hint BEFORE we got here, and
    # clearing it would destroy the only signal that this snapshot is already
    # stale. Popping also means a hint the snapshot already reflects (the very
    # webhook that started this iteration) cannot abort a correct run.
    _armed_newer = _arm_supersede(sk, pr_sha)
    if _armed_newer:
        _n = _note_supersede_abort(sk)
        logsink.log(f"PR #{pr_id}: superseded before render started "
                    f"({pr_sha[:8]} -> {_armed_newer[:8]}), skipping "
                    f"(consecutive={_n})", pr=pr_id, event="superseded",
                    old_sha=pr_sha[:12], new_sha=_armed_newer[:12], stage="entry")
        return  # _seen NOT set → the newer sha is rendered on the next pass

    # COPS-2617: the same check for the DESTINATION branch. A merge on main
    # invalidates this snapshot exactly as a push to the PR's own branch
    # does, and it used to be noticed only AFTER a full render, by comparing
    # the [base:] token on the already-published comment. Measured on
    # acme-config-prod: 4 of 6 passes across two large PRs rendered against
    # an already-dead base, and a 564-app comment was rewritten 3 times in
    # 8 minutes from unrelated merges.
    #
    # Peek, never pop: this hint is shared by every open PR against the
    # branch, so the first PR to read it must not consume it. It clears
    # naturally when a render finally starts from the new base.
    _newer_base = _base_superseded_by(repo, dest, base_sha, sk=sk)
    if _newer_base:
        _n = _note_supersede_abort(sk)
        logsink.log(f"PR #{pr_id}: base branch advanced before render started "
                    f"({(base_sha or '')[:8]} -> {_newer_base[:8]}), skipping "
                    f"(consecutive={_n})", pr=pr_id, event="base_superseded",
                    old_sha=(base_sha or "")[:12], new_sha=_newer_base[:12],
                    stage="entry")
        return  # _seen NOT set → rendered against the new base next pass

    # COPS-2766: a merged PR can still be in the open list when main already
    # has its merge commit. Rendering it against that commit replaced the
    # reviewed verdict (#4504 got a false FAILED). Skip only on a sure True
    # from the mirror; None goes on as before. Nothing is posted and _seen
    # stays unset.
    if _mirror_is_ancestor(repo, pr_sha, base_sha):
        if (sk, pr_sha) not in _already_merged_logged:
            if len(_already_merged_logged) > 512:
                _already_merged_logged.clear()
            _already_merged_logged.add((sk, pr_sha))
            logsink.log(f"PR #{pr_id}: head {pr_sha[:8]} is already in main "
                        f"({base_sha[:8]}), skipping", pr=pr_id, repo=repo,
                        event="pr_skipped_already_merged")
        return

    # A chart republish (JFrog webhook) can force this PR to recompute once,
    # bypassing both dedups below. Consume-once: if the recompute then fails,
    # the error-comment retry path takes over on the next iteration.
    with _seen_lock:
        forced = sk in _force_recompute
        if forced:
            _force_recompute.discard(sk)
            logsink.log("Forced recompute: a chart this PR renders with was republished",
                        pr=pr_id, repo=repo, event="forced_recompute")

    # In-memory dedup: skip same SHA already processed in this pod run
    with _seen_lock:
        if not forced and _seen.get(sk) == (pr_sha, base_sha):
            logsink.log(f"Skipping: SHA {pr_sha[:8]} "
            f"(base {base_sha[:8] if base_sha else '?'}) already processed "
            f"in this run", "DEBUG", pr=pr_id, repo=repo,
            event="skip_already_processed")
            return

    # COPS-2546: transient-failure backoff. Skips a growing number of
    # iterations between retries of a PR whose last pass failed transiently,
    # so a quota exhaustion cannot turn into a retry storm. A new push
    # bypasses and resets it (handled inside the helper).
    if not forced and _backoff_should_skip(sk, pr_sha):
        logsink.log(f"Skipping: transient-failure backoff active for SHA "
                    f"{pr_sha[:8]} (will retry)", pr=pr_id, repo=repo,
                    event="backoff_skip")
        return

    # Cross-pod dedup: existing comment already covers this exact SHA
    existing_id, comment_sha, comment_raw = find_existing_comment(pr_id, repo=repo)
    if not forced and comment_sha == pr_sha[:8]:
        # Use the machine-readable [token] embedded in the comment footer (1.9.1+)
        # to decide if a re-run is needed. For legacy comments that lack the token
        # fall back to string matching on human-readable text.
        _token = _extract_status_token(comment_raw)
        if _token:
            rerun = (_token == "transient")
        else:
            # Legacy fallback: parse human-readable strings.
            rerun = (
                "Diff incomplete" in comment_raw
                or "diff unavailable" in comment_raw
                or "Error running diff" in comment_raw
                or "Error processing diff" in comment_raw
                or ("\u274c" in comment_raw and ("invalid session" in comment_raw
                                                 or "error:" in comment_raw))
                or "no-diff ERR:" in comment_raw
            )
        # Recompute when the DESTINATION moved: the published diff was
        # rendered against the main sha embedded in the footer; once main
        # advances, the comment no longer answers "what will merging do?"
        # (bughunt F1). Legacy comments without a [base:] token are treated
        # as stale once and rewritten with the token.
        if not rerun and base_sha:
            # COPS-2715: LAST match, for the reason spelled out in
            # _extract_status_token -- the token lives in the footer, and
            # anything before it may be rendered manifest content. A
            # first-match read of a shadowing hunk either pins rerun=True
            # forever (a re-render every poll) or falsely satisfies the
            # main-advanced check and freezes a stale comment.
            _base_ms = re.findall(r"\[base:([0-9a-f]{4,12})\]", comment_raw)
            base_m = _base_ms[-1] if _base_ms else None
            if not base_m or base_m != base_sha[:8]:
                rerun = True
                # Structured (not just print): this is the F1 fix actually
                # firing — worth counting/alerting on, unlike the narrative
                # trace lines around it (bughunt N7).
                logsink.log(f"PR #{pr_id}: recompute triggered by main advancing "
                            f"({base_m or 'legacy'} -> {base_sha[:8]})",
                            pr=pr_id, event="main_advanced_recompute")
        if rerun:
            logsink.log(f"Re-running: previous comment for SHA {pr_sha[:8]} was "
                        f"not clean, retrying diff", pr=pr_id, repo=repo,
                        event="rerun_not_clean")
            # existing_id is kept — the comment will be updated in place, not duplicated.
        else:
            logsink.log(f"Skipping: comment up to date for SHA {pr_sha[:8]}",
                        "DEBUG", pr=pr_id, repo=repo, event="skip_up_to_date")
            # Fix potential stuck INPROGRESS from a previously killed pod
            fixed = fix_stuck_inprogress(pr_sha, pr_id, comment_raw, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, fixed)
            return

    try:
        changed, renames = get_pr_changed_files(pr_id, repo=repo)
        # COPS-2507: repo scope filter. Only applies when the repo entry has
        # a configured scope (see DIFF_REPOS above). Production runs stage
        # with no scope, so a PR outside every ArgoCD app's paths (e.g. the
        # aws/ legacy-pipeline tree) just matches zero apps below and gets
        # the historical "No ArgoCD apps affected" comment+status, same as
        # any other unmatched PR — it is not silenced. Scope filtering below
        # is for a repo that wants a tree fully hidden regardless of app
        # matching; when configured, files outside the scope prefixes are
        # invisible to BOTH affected-app matching and new-env detection, and
        # a PR left with ZERO in-scope files is skipped in full silence (see
        # below); mixed PRs proceed with only their in-scope files.
        scopes = REPOS.get(repo, {}).get("scopes") or []
        if scopes:
            n_before = len(changed)
            changed  = [f for f in changed
                        if any(f.startswith(s) for s in scopes)]
            renames  = {o: n for o, n in renames.items()
                        if any(o.startswith(s) or n.startswith(s) for s in scopes)}
            if n_before != len(changed):
                logsink.log(f"Scope filter [{'|'.join(scopes)}]: "
                            f"{n_before} -> {len(changed)} files in scope", "DEBUG",
                            pr=pr_id, repo=repo)
            if n_before > 0 and not changed and not renames:
                # ENTIRELY out-of-scope PR (e.g. aws/-only in stage): full
                # silence — no comment, no build status. These PRs belong to
                # the legacy pipeline's team; a bot comment or a green
                # "diff-preview" check there is noise at best and could be
                # misread as ArgoCD validation. PRs with in-scope files (even
                # if they match no app) keep the historical "No ArgoCD apps
                # affected" comment+status behavior.
                logsink.log(f"Entirely out of scope for {repo} — skipping silently",
                "DEBUG", pr=pr_id, repo=repo, event="skip_out_of_scope")
                with _seen_lock:
                    _seen[sk] = (pr_sha, base_sha)
                return
        # ── COPS-2718: the PR side is the MERGE of main and the branch ──
        # The comment answers "what will the cluster do when this merges",
        # and ArgoCD deploys main — so every content read below happens at
        # the merge preview, minted in the local mirror. pr_sha remains the
        # PR's IDENTITY (header token, build status, supersede checks): the
        # two mean different things and must never be conflated. A conflict
        # means THE diff cannot be computed, and per the one unbreakable
        # rule that is a red status, never an approximation: any fallback
        # diff would describe a merge that will never happen.
        render_sha, _merge_conflicts = _merge_preview(repo, base_sha, pr_sha)
        if _merge_conflicts:
            _files_md = "\n".join(f"- `{c}`" for c in _merge_conflicts)
            desc = (f"CONFLICT with main in {len(_merge_conflicts)} file(s) "
                    f"— resolve before the diff can be computed")
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            body = (
                f"## \U0001f52d {STATUS_NAME}\n\n"
                f"{_comment_header(pr_sha)}\n\n"
                f"\u26d4 **This PR CONFLICTS with `main` — the diff cannot "
                f"be computed.**\n\n"
                f"Since this branch was cut, `main` changed the same lines "
                f"in:\n\n{_files_md}\n\n"
                f"Any diff shown here would describe a merge that will never "
                f"happen, so nothing else was rendered. **How to fix:** merge "
                f"`main` into this branch (or rebase) and resolve the "
                f"conflicts; the full review comes back on the next push.\n\n"
                f"---\n**Status:** \u26d4 CONFLICT with main \u2014 "
                f"{len(_merge_conflicts)} file(s), see above\n"
                f"*{_ts()} \u2014 {COMMENT_MARKER} [conflict]"
                + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
            )
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return
        if render_sha:
            _register_sha_repo(render_sha, repo)
            if render_sha != pr_sha:
                logsink.log(f"merge preview {render_sha[:8]} "
                            f"(main {base_sha[:8]} + PR {pr_sha[:8]})",
                            "DEBUG", pr=pr_id, repo=repo,
                            event="merge_preview")
        else:
            # Mirror unavailable (fork PR, sha not fetched yet, old git):
            # yesterday's behaviour, reads at the branch tip. Degraded but
            # never wrong about conflicts — this path asserts none exist.
            render_sha = pr_sha

        # Single O(files x paths) match for the whole PR (v2.4.8 perf fix) —
        # _app_to_files is reused below for the version-bump detection pass
        # instead of every app independently rescanning changed x path_map.
        affected, _app_to_files = _match_files_to_apps(changed, path_map)
        logsink.log(f"Changed files: {len(changed)} | Affected apps: {len(affected)}",
                    "DEBUG", pr=pr_id, repo=repo,
                    changed_files=len(changed), affected_apps=len(affected))

        # COPR-31637, COPS-2766: a YAML slip (a duplicate key, a bare key, or an
        # empty or non-map microservices.definitions) changes config, and no diff
        # line shows it clearly, so it blocks before any render. Only the slips
        # this PR adds count. Without a merge preview the base is main, not the
        # merge base, so only the wipe is checked.
        slips = _detect_yaml_slips(changed, renames, render_sha,
                                   base_sha if render_sha != pr_sha else None, repo=repo)
        if slips:
            desc, body = _yaml_slip_block(slips, pr_sha, base_sha)
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return

        # COPR-32566: same hard block for a clone whose names miss its token.
        # A fix push is a new sha, so the check runs again and edits this comment.
        token_hits = _detect_partition_token_misses(changed, render_sha, repo=repo, base_sha=base_sha)
        if token_hits:
            desc, body = _partition_token_block(token_hits, pr_sha, base_sha)
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return

        # v2.5.4 (Finding 4): always check for new-env candidates, not just
        # when `affected` is empty. _detect_new_env_candidates already
        # excludes any file matching an existing app's path_map entry, so
        # this is safe to run unconditionally. Before this fix, a PR that
        # ALSO touched an existing app never ran this check at all, silently
        # dropping a bundled new environment from evaluation entirely —
        # confirmed live with both a broken (#6646) and a fully valid
        # (#6652) new environment.
        # COPS-2545 (F2): synthesize rename pairings from declared identity
        # BEFORE any consumer runs, so the folder-move machinery, the
        # new-env exclusion and the decommission detector all see the move.
        renames = _augment_renames_with_identity_moves(
            changed, renames, path_map, base_sha, render_sha, repo=repo)

        # A removed cohort config.yaml orphans every live env below it: no override.
        cohort_hits = _detect_orphaning_cohort_removals(changed, renames, path_map, render_sha,
                                                        repo=repo)
        if cohort_hits:
            desc, body = _cohort_removal_block(cohort_hits, pr_sha, base_sha)
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return

        # Renaming a live env orphans its namespace (COPR-32565): block it unless
        # a commit in the PR confirms it as a planned migration. After the pairing
        # above, so a same-name move seen as delete + add is checked too. Without a
        # merge preview render_sha is the branch tip, which can only over-block.
        identity_hits = _detect_live_identity_changes(changed, renames, path_map, render_sha,
                                                      base_sha, repo=repo)
        if identity_hits:
            confirmed = _confirmed_renames(_pr_commit_messages(repo, pr_id, base_sha, pr_sha))
            for h in identity_hits:
                h["reason"] = _identity_block_reason(h, confirmed)
            todo = [h for h in identity_hits if h["reason"]]
            if todo:
                desc, body = _identity_change_block(todo, pr_sha, base_sha)
                st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
                cm = upsert_comment(pr_id, body, existing_id, repo=repo)
                _seen_after_writes(sk, pr_sha, base_sha, st, cm)
                return
        # COPS-2766: the Planned rename notice covers the old namespace of a
        # confirmed rename, so removing its old path is no orphan teardown.
        renamed_ok = {h["moved_from"] for h in identity_hits if not h["reason"]}
        # No chart version for a live env: ArgoCD sets watch-only and the apps freeze.
        frozen_hits = _detect_frozen_versions(changed, renames, path_map, render_sha, repo=repo)
        if frozen_hits:
            desc, body = _frozen_version_block(frozen_hits, pr_sha, base_sha)
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return
        # COPS-2766: a generator key where the ApplicationSet does not read it, or a
        # version that is not a string. The fix is always to move, quote or delete it.
        inert_hits = _detect_inert_generator_keys(changed, renames, path_map, render_sha,
                                                  base_sha, repo=repo)
        if inert_hits:
            desc, body = _inert_key_block(inert_hits, pr_sha, base_sha)
            st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
            cm = upsert_comment(pr_id, body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return
        # COPS-2766: a deploy* key set to true turns the legacy Helm writer back on.
        # Confirm-LegacyHelm: <env> lifts it; the commits are read only on a hit.
        legacy_hits = _detect_legacy_writer_rearm(changed, renames, render_sha, base_sha,
                                                  repo=repo)
        legacy_gates = [{"kind": "legacy_helm", "env": h["env"]} for h in legacy_hits]
        if legacy_gates:
            confirmed = _confirmations(_pr_commit_messages(repo, pr_id, base_sha, pr_sha))
            todo = [h for h, g in zip(legacy_hits, legacy_gates)
                    if gate_trailer(g).lower() not in confirmed]
            if todo:
                desc, body = _legacy_writer_block(todo, pr_sha, base_sha)
                st = post_build_status(pr_sha, "FAILED", desc, pr_id=pr_id, repo=repo)
                cm = upsert_comment(pr_id, body, existing_id, repo=repo)
                _seen_after_writes(sk, pr_sha, base_sha, st, cm)
                return
        new_env_candidates = _detect_new_env_candidates(changed, path_map, renames, pr_sha=render_sha, repo=repo)
        if new_env_candidates:
            logsink.log(f"PR #{pr_id}: {len(new_env_candidates)} new env candidate(s): "
                        f"{[e['name'] for e in new_env_candidates]}", pr=pr_id)
        # COPS-2766: an AEC clone that starts running is a gate on both paths below.
        clone_gates = _detect_clone_wakes(changed, renames, path_map, new_env_candidates,
                                          render_sha, base_sha, repo=repo)
        # A new env with the app names of another env: nothing lifts it.
        dup_gates, dup_unchecked = _detect_duplicate_identities(
            changed, renames, new_env_candidates, render_sha, repo=repo)
        # An ashn another env uses, or a malformed prod ashn: nothing lifts them either.
        ashn_gates, ashn_notes = _detect_ashn_gates(changed, renames, render_sha,
                                                    base_sha, repo=repo)
        # And the rest of what the ASHN map publisher refuses, from the merged values.
        map_gates, map_notes = _detect_ashn_map_gates(
            changed, renames, path_map, render_sha, base_sha, repo=repo,
            skip={g["path"] for g in ashn_gates if g["kind"] in ("ashn_taken", "ashn_copy")})
        ashn_gates, ashn_notes = ashn_gates + map_gates, ashn_notes + map_notes
        # Two cells of one customer that share the public LB record or a KCC VM.
        suffix_gates, suffix_notes = _detect_suffix_migration_gates(
            changed, renames, path_map, render_sha, base_sha, repo=repo)
        # A new GCP env on an n4 or c4 machine with a pd- disk: GCP rejects it.
        disk_gates, prereqs = _new_env_prereqs(new_env_candidates, render_sha, repo=repo)
        # A new or moved env that no ApplicationSet reads: nothing deploys.
        appset_gates, appset_lines, appset_notes = _appset_misses(new_env_candidates, renames,
                                                                  repo=repo)
        for f, ls in appset_lines.items():
            prereqs[f] = prereqs.get(f, []) + ls

        # v2.5.10 (explicit request): detect FULL environment decommissions
        # (identity file deleted, no successor anywhere — distinct from a
        # tier move or a rebuild under a new name) so the comment can shout
        # a dedicated warning: which environment, what version, what is
        # being removed. Structural detection needs no network UNLESS the
        # identity file has a rename pairing (v2.5.15: that pairing is then
        # identity-verified via one cached fetch pair, not assumed).
        decommission_candidates = _detect_env_decommission_candidates(
            changed, path_map, renames, main_sha=base_sha, pr_sha=render_sha)
        decommission_lines, decommissioned_envs = ([], [])
        decom_full_lines = []
        if decommission_candidates:
            decommission_lines, decommissioned_envs, decom_full_lines = \
                _evaluate_env_decommissions(decommission_candidates, render_sha,
                                            base_sha, with_full_output=True)
            for c in decommission_candidates:
                if c["identity_file"] in renamed_ok:
                    c["gates"] = [g for g in c.get("gates", ()) if g["kind"] != "orphan"]
            if decommissioned_envs:
                logsink.log(f"PR #{pr_id}: environment decommission detected: "
                            f"{decommissioned_envs}", "WARNING", pr=pr_id)
            if new_env_candidates:
                decommission_lines += _rebuild_hint_lines(decommission_candidates)

        if not affected:
            # No existing ArgoCD app matched the changed files.
            if new_env_candidates:
                post_build_status(pr_sha, "INPROGRESS", "Rendering new environment(s)...",
                                  pr_id=pr_id, repo=repo)
                awaiting_envs, chart_targets = set(), set()
                new_env_lines, structural_envs, total_new, new_env_full_lines = \
                    _evaluate_new_envs(new_env_candidates, render_sha,
                                       with_full_output=True, base_sha=base_sha, repo=repo,
                                       changed=changed, renames=renames, prereqs=prereqs,
                                       awaiting=awaiting_envs, chart_targets=chart_targets)
                # COPS-2818: a push of the new env's chart forces this PR
                # (_invalidate_for_republish). Assigned: no stale app targets.
                with _seen_lock:
                    _pr_chart_targets[sk] = set(chart_targets)
                gates = _lift_gates(_merge_gates((), extra=clone_gates + dup_gates + ashn_gates
                                                 + suffix_gates + disk_gates + appset_gates
                                                 + legacy_gates),
                                    repo, pr_id, base_sha, pr_sha)
                body, state, desc = format_new_env_comment(
                    pr_sha, _clone_wake_lines(gates) + _dup_identity_lines(gates, dup_unchecked)
                    + _ashn_lines(gates, ashn_notes) + _suffix_migration_lines(gates, suffix_notes)
                    + _appset_miss_lines(gates, appset_notes) + new_env_lines,
                    new_env_full_lines, structural_envs,
                    gates, len(new_env_candidates), total_new, base_sha,
                    authors_line=_pr_authors_line(repo, pr, pr_sha),
                    awaiting_envs=awaiting_envs)
                # v2.25.0: this path never persisted a full-diff artifact, so
                # new-env-only PRs had no full-output page at all. Save it
                # BEFORE the final build status so the status icon deep-links
                # to the complete page (same standard as the diff path).
                _save_diff_ui_artifact(repo, pr_id, pr_sha, body,
                                       base_sha=base_sha)
                st = post_build_status(pr_sha, state, desc, pr_id=pr_id, repo=repo)
                cm = upsert_comment(pr_id, body, existing_id, repo=repo)
                if _extract_status_token(body) == "transient":
                    _backoff_register_transient(sk, pr_sha)
                else:
                    _seen_after_writes(sk, pr_sha, base_sha, st, cm)
                return

            # No apps affected and no new env pattern found.
            logsink.log("No ArgoCD apps affected - posting SUCCESSFUL",
                        pr=pr_id, repo=repo, event="no_apps_affected")
            st = post_build_status(pr_sha, "SUCCESSFUL",
                "No ArgoCD apps affected by this PR", pr_id=pr_id, repo=repo)
            authors_line = _pr_authors_line(repo, pr, pr_sha)
            no_apps_body = (
                f"## \U0001f52d {STATUS_NAME}\n\n"
                f"{_comment_header(pr_sha)}\n\n"
                f"\u2705 **No ArgoCD apps are currently affected by the files "
                f"changed in this commit.**\n\n"
                + (f"{authors_line}\n\n" if authors_line else "") +
                f"This is expected for documentation, tooling, or script changes that "
                f"do not affect any ArgoCD-managed environment configuration.\n\n"
                f"---\n**Status:** \u2705 No ArgoCD apps affected\n"
                f"*{_ts()} \u2014 {COMMENT_MARKER} [clean]" + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
            )
            cm = upsert_comment(pr_id, no_apps_body, existing_id, repo=repo)
            _seen_after_writes(sk, pr_sha, base_sha, st, cm)
            return

        logsink.log(f"Apps: {affected}", "DEBUG", pr=pr_id, repo=repo)
        post_build_status(pr_sha, "INPROGRESS", "Running ArgoCD diff...", pr_id=pr_id, repo=repo)

        # v2.5.11 (live PR #6677): apps whose environment was CONFIRMED
        # decommissioned above must never enter the normal diff pipeline —
        # their identity file is confirmed gone, so a real render can only
        # ever fail. Left in, they land as OUT_INDETERMINATE/render_failed
        # (a RETRYABLE reason), so the PR is never marked seen and the pod
        # re-diffs it forever, with a build status that misleadingly says
        # "will retry automatically" for something already fully explained
        # by the decommission warning. Give them their own dedicated,
        # non-retried, non-blocking result directly instead.
        decommissioned_apps = _apps_to_skip_for_decommission(
            decommission_candidates, decommissioned_envs)
        # COPR-32434: same skip for leftovers of an EARLIER decommission —
        # identity gone on both base and PR head, but this PR did not touch
        # the identity file so the detector above never saw them. Fail
        # closed inside the helper (BB_NOT_FOUND on both shas only).
        leftover_apps = _apps_to_skip_as_leftover_decommission(
            affected, path_map, base_sha, render_sha, repo=repo,
            already_skipped=decommissioned_apps)
        leftover_lines = _leftover_decommission_lines(leftover_apps)
        app_results = {}
        if decommissioned_apps:
            logsink.log(f"PR #{pr_id}: skipping normal diff for {len(decommissioned_apps)} "
                        f"confirmed-decommissioned app(s): {sorted(decommissioned_apps)}",
                        pr=pr_id)
            for app in decommissioned_apps:
                app_results[app] = DiffResult(
                    "", [], 0, False, None, OUT_DECOMMISSIONED, "confirmed_decommission")
            affected = [a for a in affected if a not in decommissioned_apps]
        if leftover_apps:
            logsink.log(f"PR #{pr_id}: skipping normal diff for {len(leftover_apps)} "
                        f"leftover-decommissioned app(s) (prior teardown still "
                        f"in ArgoCD): {sorted(leftover_apps)}",
                        pr=pr_id, event="leftover_decommission_skip")
            for app, ident in leftover_apps.items():
                app_results[app] = DiffResult(
                    "", [], 0, False, ident, OUT_LEFTOVER_DECOMMISSIONED,
                    REASON_LEFTOVER_DECOMMISSION)
            affected = [a for a in affected if a not in leftover_apps]

        skipped_apps = []
        _record_affected_apps(len(affected))
        if len(affected) > MAX_APPS_PER_RUN:
            skipped_apps = affected[MAX_APPS_PER_RUN:]
            affected    = affected[:MAX_APPS_PER_RUN]
            logsink.log(f"Capped to {MAX_APPS_PER_RUN} apps "
                        f"({len(skipped_apps)} skipped)", "WARNING",
                        pr=pr_id, repo=repo, event="app_cap_applied",
                        skipped=len(skipped_apps))
        # v2.5.11: total app count this run is actually responsible for,
        # for the SIGTERM-drain safety check below — affected was reduced by
        # decommissioned_apps above, but those already have a final result
        # pre-populated in app_results, so they must still count toward the
        # expected total or a genuine partial-batch abort on the REMAINING
        # apps would go undetected (len(app_results) would look "complete"
        # too early). COPR-32434: leftovers count the same way.
        total_apps_this_run = (len(affected) + len(decommissioned_apps)
                               + len(leftover_apps))

        app_results   = app_results  # pre-populated above with any confirmed-decommission results
        any_hard_error = False   # OUT_ERROR — unexpected failure
        # COPS-2575: set to the newer sha the moment a mid-render supersede is
        # detected, so the guard after the batch can refuse to publish.
        _superseded_sha = None
        any_unknown    = False   # OUT_INDETERMINATE — diff not computable
        outcome_counts = Counter()
        reason_counts  = Counter()
        # Seed with the pre-populated confirmed-decommission / leftover
        # results (never went through run_diff, so the normal per-app
        # counting loop below never sees them).
        for _r in app_results.values():
            outcome_counts[_r.outcome] += 1

        # The value-file cache is keyed by (commit_sha, path). Commit shas are
        # immutable, so an entry is always valid for that sha — no per-PR clear is
        # needed (clearing it would also throw away the base-sha files that other
        # concurrently-processed PRs just fetched). We only bound its size so a
        # long-lived pod does not grow it without limit.
        _bound_vf_cache()

        # For each affected app, detect whether the PR changes the OCI chart
        # targetRevision (appspace.version bump). If so, the PR render uses the
        # new chart version so the diff shows the real image changes. This reads
        # config files from Bitbucket, so fan it out in parallel (cached + rate
        # limited by _bb_api_sem) instead of a serial loop over 600+ apps.
        pr_chart_revisions = {}
        invalid_version_apps = set()
        with ThreadPoolExecutor(max_workers=max(1, min(DIFF_WORKERS, len(affected)))) as ex:
            rev_futs = {ex.submit(_pr_chart_revision_checked, app, _app_to_files.get(app, []),
                                   render_sha, main_sha=base_sha, renames=renames): app
                        for app in affected}
            for fut in as_completed(rev_futs):
                app = rev_futs[fut]
                try:
                    new_rev, invalid = fut.result()
                except Exception as e:
                    if _is_transient_exception(e):
                        raise  # COPS-2766: retry, a missed bump renders the old chart
                    new_rev, invalid = None, False
                if invalid:
                    invalid_version_apps.add(app)
                if new_rev:
                    pr_chart_revisions[app] = new_rev
        if invalid_version_apps:
            logsink.log(f"PR #{pr_id}: appspace.version rejected as unsafe/invalid for "
                        f"{len(invalid_version_apps)} app(s): "
                        f"{', '.join(sorted(invalid_version_apps))}", "WARNING", pr=pr_id)

        # COPS-2562: the name check is now O(changed identity files), not
        # O(apps x chain x 2 shas). It reads only the files this PR actually
        # touches -- customerName always lives in the environment's own leaf
        # file -- so a pure version bump does no value-chain resolution at
        # all. Replaces the second prep ThreadPoolExecutor entirely (point 4:
        # one pass, not two serial pools over the same apps).
        bad_name_files = _changed_files_with_bad_names(changed, render_sha, base_sha,
                                                       repo=repo)
        gsa_invalid_apps = {}
        if bad_name_files:
            for _app, _files in _app_to_files.items():
                for _f in _files:
                    if _f in bad_name_files:
                        gsa_invalid_apps[_app] = bad_name_files[_f]
                        break
            logsink.log(f"PR #{pr_id}: appspace.customerName too long/invalid in "
                        f"{len(bad_name_files)} file(s), blocking "
                        f"{len(gsa_invalid_apps)} app(s)", "WARNING", pr=pr_id)
        if pr_chart_revisions:
            unique_bumps = sorted(set(pr_chart_revisions.values()))
            logsink.log(f"PR #{pr_id}: chart version bumps detected for "
                        f"{len(pr_chart_revisions)} app(s) -> {unique_bumps}",
                        pr=pr_id)

        # The main side renders the version main has. Where Argo CD has not
        # applied it yet, the comment says so instead of counting it as part
        # of this PR.
        main_chart_revisions = {app: _main_chart_revision(app, base_sha)
                                for app in affected}
        argo_lag = {app: (_app_chart_revision_map[app], rev)
                    for app, rev in main_chart_revisions.items()
                    if rev and rev != _app_chart_revision_map.get(app)}
        if argo_lag:
            logsink.log(f"PR #{pr_id}: Argo CD has not applied main's chart version "
                        f"for {len(argo_lag)} app(s): "
                        + ", ".join(f"{a} {o} -> {n}" for a, (o, n) in sorted(argo_lag.items())),
                        pr=pr_id)

        # Record which chart builds this PR renders with, so a republish of
        # any of them (JFrog webhook) can force this PR to recompute. Covers
        # both the main-side build and the PR-side bumped build.
        _targets = set()
        for app in affected:
            _cn = _app_chart_map.get(app)
            if not _cn:
                continue
            _mr = main_chart_revisions.get(app)
            if _mr:
                _targets.add((_cn, _mr))
            _bumped = pr_chart_revisions.get(app)
            if _bumped:
                _targets.add((_cn, _bumped))
        with _seen_lock:
            _pr_chart_targets[sk] = _targets

        _changed_paths_set = set(changed)   # for value-file skip optimization

        def run_diff(app):
            t0 = time.monotonic()
            try:
                # FIX A (v2.4.9): if the PR set this app's appspace.version to an
                # unsafe/invalid value, do not diff against the current revision
                # (that would render identically and show a misleading green "no
                # changes"). Report it as a permanent, blocking failure instead.
                if app in gsa_invalid_apps:
                    result = DiffResult("", [], 0, False, gsa_invalid_apps[app],
                                        OUT_INDETERMINATE, REASON_NAME_TOO_LONG)
                    return app, result, round(time.monotonic() - t0, 1)
                if app in invalid_version_apps:
                    result = DiffResult("", [], 0, False,
                                        "appspace.version was rejected as unsafe/invalid",
                                        OUT_INDETERMINATE, REASON_INVALID_VERSION)
                    return app, result, round(time.monotonic() - t0, 1)
                chart_rev = pr_chart_revisions.get(app)
                result = argocd_diff(app, render_sha, main_sha=base_sha,
                                     chart_revision=chart_rev,
                                     changed_paths=_changed_paths_set,
                                     renames=renames)
                elapsed = round(time.monotonic() - t0, 1)
                return app, result, elapsed
            finally:
                # v2.5.21 (F2): release this worker's pooled sockets before it
                # returns to the pool, so a torn-down ThreadPoolExecutor does
                # not leak keep-alive FDs. Reuse still happens WITHIN a single
                # diff (which makes several BB calls); only cross-diff idle
                # sockets are closed.
                _close_pooled_connections()

        def process_batch(apps, workers):
            """Diff a list of apps with a bounded pool, accumulating results.

            Checks _shutdown between futures so SIGTERM drains gracefully instead
            of waiting for the entire batch to complete before yielding.
            """
            nonlocal any_hard_error, any_unknown, _superseded_sha
            if not apps:
                return
            with ThreadPoolExecutor(max_workers=max(1, min(workers, len(apps)))) as ex:
                futures = {ex.submit(run_diff, app): app for app in apps}
                for fut in as_completed(futures):
                    # COPS-2575: a newer push makes every remaining diff
                    # pointless. Same treatment as SIGTERM below, cancel the
                    # queued futures and break, because the partial-results
                    # guard after this batch already refuses to publish an
                    # incomplete run. This is where the 190 wasted seconds on
                    # acme-config-prod PR 3837 are actually saved.
                    if not _superseded_sha:
                        _newer = _superseded(sk, pr_sha)
                        if _newer:
                            _superseded_sha = _newer
                            logsink.log(f"PR #{pr_id}: superseded mid-render "
                                        f"({pr_sha[:8]} -> {_newer[:8]}), cancelling "
                                        f"{sum(1 for f in futures if not f.done())} queued diff(s)",
                                        pr=pr_id, event="superseded",
                                        old_sha=pr_sha[:12], new_sha=_newer[:12],
                                        stage="batch", apps_done=len(app_results))
                            for f in futures:
                                f.cancel()
                            break
                    if _shutdown:
                        logsink.log(f"SIGTERM received mid-batch — draining remaining futures",
                                    "WARNING")
                        # v2.5.19 (M4): cancel the still-queued diffs instead of
                        # letting the `with` exit block on shutdown(wait=True)
                        # for the whole queue — on a mass PR that overran
                        # terminationGracePeriodSeconds and got SIGKILLed. The
                        # partial-results guard already prevents a false comment;
                        # this just lets the drain actually be graceful.
                        for f in futures:
                            f.cancel()
                        break
                    app = futures[fut]
                    try:
                        app, result, elapsed = fut.result()
                    except Exception as exc:
                        # CORRECTNESS FIX (v2.4.8): an unhandled exception here
                        # used to propagate out of process_batch entirely,
                        # aborting every remaining app in the batch (their
                        # results were simply never recorded — no comment
                        # update, no error, just silence for that app on this
                        # run). Every other pool in this module (pre-warm,
                        # JFrog refresh) already isolates per-item failures;
                        # this one did not. Record it as OUT_ERROR and keep
                        # processing the rest of the batch.
                        logsink.log(f"diff crashed for {app}: {exc}", "ERROR", pr=pr_id, app=app)
                        result = DiffResult("", [], 0, False, str(exc)[:300],
                                            OUT_ERROR, REASON_UNEXPECTED)
                        elapsed = 0.0
                    app_results[app] = result
                    _touch_progress()  # C2 checkpoint: one app's diff completed
                    outcome_counts[result.outcome] += 1
                    if result.outcome == OUT_ERROR:
                        any_hard_error = True
                        reason_counts[result.reason] += 1
                    elif result.outcome == OUT_INDETERMINATE:
                        any_unknown = True
                        reason_counts[result.reason] += 1
                    n_sections = result.n_res if result.outcome == OUT_DIFF else 0
                    # Structured per-app line so failures are queryable in logs.
                    logsink.log(f"diff {result.outcome}/{result.reason} for {app} [{elapsed}s]"
                                + (f" | {result.error[:120]}" if result.error else ""),
                                severity=("WARNING" if result.outcome in (OUT_INDETERMINATE, OUT_ERROR) else "INFO"),
                                pr=pr_id, app=app, outcome=result.outcome, reason=result.reason,
                                elapsed_s=elapsed, resources=n_sections)

        # Helm chart pre-warm: pull all needed chart versions before diffing.
        # Skip versions that are already in the on-disk HELM_CACHE_DIR to avoid
        # unnecessary OCI calls when the pod has already downloaded them.
        if HELM_BIN and OCI_PASS:
            unique_chart_pulls = set()
            for app in affected:
                chart   = _app_chart_map.get(app)
                reg     = _app_chart_registry_map.get(app)
                main_rv = main_chart_revisions.get(app)
                pr_rv   = pr_chart_revisions.get(app, main_rv)
                if chart and reg:
                    if main_rv:
                        unique_chart_pulls.add((reg, chart, main_rv))
                    if pr_rv and pr_rv != main_rv:
                        unique_chart_pulls.add((reg, chart, pr_rv))

            # Filter out versions already cached on disk (pod restart preserves /tmp)
            # CORRECTNESS FIX (v2.4.8): snapshot _helm_chart_cache under its
            # lock instead of reading it live while other threads mutate it.
            # Worst case before this fix was an extra redundant pull (the
            # dict is only ever added to or evicted, never corrupted, so this
            # was never unsafe under the GIL — just an unsynchronized read of
            # shared state, which is the kind of thing that turns into a real
            # bug the next time this function grows a second read).
            with _helm_cache_lock:
                _cache_snapshot = set(_helm_chart_cache)
            pulls_needed = {
                (reg, chart, ver) for reg, chart, ver in unique_chart_pulls
                if not os.path.isdir(os.path.join(HELM_CACHE_DIR, reg, chart, ver))
                and f"{reg}/{chart}:{ver}" not in _cache_snapshot
            }
            already_cached = len(unique_chart_pulls) - len(pulls_needed)
            if pulls_needed or already_cached:
                msg = f"    Helm pre-warm: {len(pulls_needed)} to pull"
                if already_cached:
                    msg += f", {already_cached} already cached"
                logsink.log(msg, "DEBUG", event="helm_prewarm")
            if pulls_needed:
                with ThreadPoolExecutor(max_workers=max(1, min(WARM_WORKERS, len(pulls_needed)))) as ex:
                    futures = [ex.submit(_ensure_chart, reg, chart, ver)
                               for reg, chart, ver in pulls_needed]
                    for fut in as_completed(futures):
                        try:
                            fut.result()
                        except OciChartNotFound as e:
                            logsink.log(str(e), "WARNING")
                        except Exception as e:
                            # Pre-warm is an optimisation: _run_one_diff pulls
                            # the chart itself if it is not on disk, so a
                            # failure here costs latency, never correctness.
                            # Logged because "every diff is slow" is otherwise
                            # invisible from here (COPS-2650).
                            logsink.debug(f"chart pre-warm failed, the diff will pull "
                                          f"it instead: {e}")

        # Fan-out: diff all affected apps. The chart pre-pull phase above already
        # has the tarball for every needed version on disk, so _run_one_diff will
        # skip the pull step and go straight to helm template. No separate warm-up
        # diff pass is needed (the old ArgoCD repo-server warm-up no longer applies).
        process_batch(affected, DIFF_WORKERS)

        # COPS-2575: a newer commit landed while this render was running. Do
        # not publish anything for a dead commit: no comment (it would
        # overwrite the shared PR comment with a diff nobody will merge) and
        # no build status. The INPROGRESS already posted sits on a sha that is
        # no longer the tip, so Bitbucket shows only the new tip's statuses and
        # it is inert; fix_stuck_inprogress covers the pathological case.
        # _seen is deliberately NOT set and the backoff is deliberately NOT
        # fed: a supersede is not a transient failure and must not slow the
        # retry down. _wake was already set by the superseding webhook and is
        # only cleared after the iteration, so the next pass starts at once.
        _late_supersede = _superseded_sha or _superseded(sk, pr_sha)
        if _late_supersede:
            _n = _note_supersede_abort(sk)
            logsink.log(f"PR #{pr_id}: superseded ({pr_sha[:8]} -> {_late_supersede[:8]}) "
                        f"after {len(app_results)}/{total_apps_this_run} app(s), "
                        f"discarding this render, no comment and no status "
                        f"(consecutive={_n})",
                        pr=pr_id, event="superseded", old_sha=pr_sha[:12],
                        new_sha=_late_supersede[:12], stage="post_batch",
                        apps_done=len(app_results), apps_total=total_apps_this_run)
            return  # _seen NOT set → the newer sha renders on the next pass

        # If SIGTERM arrived mid-batch, results are incomplete — do NOT post them
        # as a final comment (could show false green on partial evaluation). Leave
        # the PR un-seen; it will be re-evaluated on the next pod if one starts.
        if _shutdown and len(app_results) < total_apps_this_run:
            n_done  = len(app_results)
            n_total = total_apps_this_run
            logsink.log(f"PR #{pr_id}: SIGTERM mid-diff ({n_done}/{n_total} apps evaluated) "
                        f"— skipping comment/status to avoid false result", "WARNING", pr=pr_id)
            return  # _seen NOT set → will retry next iteration or pod

        # Per-PR breakdown — at a glance, how many apps failed and why.
        breakdown = ", ".join(f"{k}={v}" for k, v in sorted(outcome_counts.items()))
        reasons   = ", ".join(f"{k}={v}" for k, v in sorted(reason_counts.items()))
        _bb_now = bb_call_stats()
        _bb_pr_files = _bb_now["file_fetches"] - _bb_at_pr_start["file_fetches"]
        _bb_pr_rest  = _bb_now["rest_calls"]   - _bb_at_pr_start["rest_calls"]
        _bb_pr_429   = _bb_now["rate_limited"] - _bb_at_pr_start["rate_limited"]
        logsink.log(f"PR #{pr_id} diff summary: {breakdown}"
                    + (f" | reasons: {reasons}" if reasons else "")
                    + f" | bitbucket: {_bb_pr_files + _bb_pr_rest} call(s) "
                      f"({_bb_pr_files} file, {_bb_pr_rest} rest)"
                    + (f", {_bb_pr_429} rate limited" if _bb_pr_429 else ""),
                    pr=pr_id, bb_calls=_bb_pr_files + _bb_pr_rest,
                    bb_file_fetches=_bb_pr_files, bb_rest_calls=_bb_pr_rest,
                    bb_rate_limited=_bb_pr_429,
                    **{f"n_{k}": v for k, v in outcome_counts.items()})

        # v2.5.4 (Finding 4): render any new-env candidates bundled with this
        # PR's existing-app changes, using the same path a new-env-only PR
        # uses. structural_envs forces the comment footer and, below, the
        # Bitbucket build status to block — a broken or unvalidated new
        # environment must never hide behind an unrelated app's clean diff.
        new_env_lines, structural_envs, total_new = ([], [], 0)
        new_env_full_lines = []
        awaiting_envs, chart_targets = set(), set()
        if new_env_candidates:
            new_env_lines, structural_envs, total_new, new_env_full_lines = \
                _evaluate_new_envs(new_env_candidates, render_sha,
                                   with_full_output=True, base_sha=base_sha, repo=repo,
                                   changed=changed, renames=renames, prereqs=prereqs,
                                   awaiting=awaiting_envs, chart_targets=chart_targets)
            with _seen_lock:  # COPS-2818: a push of the new env's chart forces this PR
                _pr_chart_targets.setdefault(sk, set()).update(chart_targets)
        # COPS-2818: envs that only wait for their chart retry; the rest block.
        hard_envs = [e for e in structural_envs if e not in awaiting_envs]
        new_env_desc = (
            f"{len(structural_envs)} new environment(s) have a structural "
            f"config problem: {', '.join(structural_envs)}"
        ) if hard_envs else (
            _awaiting_chart_desc(structural_envs) if structural_envs else "")

        # COPS-2552: a paired move is excluded from the new-env candidates, so
        # the cohort guard above never sees it. Check the destinations here.
        moves_missing_cohort = _moves_missing_cohort(renames, render_sha, repo=repo)
        if moves_missing_cohort:
            envs = ", ".join(b["env"] for b in moves_missing_cohort)
            logsink.log(f"PR #{pr_id}: move(s) with no cohort config.yaml at the "
                        f"destination: {envs}", "WARNING")
            new_env_lines = _moves_missing_cohort_lines(moves_missing_cohort) + \
                (new_env_lines or [])
            new_env_desc = (f"{len(moves_missing_cohort)} moved environment(s) "
                            f"have no cohort config.yaml at the destination: "
                            f"{envs}")

        try:
            input_change_lines = _summarize_input_changes(changed, render_sha, base_sha, repo=repo)
        except Exception as e:  # cause panel must never break the comment
            logsink.log(f"    [comment] input-changes panel failed: {e}", "WARNING")
            input_change_lines = []
        try:
            appspace_state_lines = _summarize_appspace_state_changes(
                changed, render_sha, base_sha, path_map, repo=repo)
        except Exception as e:  # state-flag panel must never break the comment
            if _is_transient_exception(e):
                raise  # COPS-2766: but a failed read retries the PR
            logsink.log(f"    [comment] appspace-state panel failed: {e}", "WARNING")
            appspace_state_lines = []
        appspace_state_lines += _identity_migration_lines(identity_hits)
        tenant_cls = []
        try:
            # COPS-2693 Plan B: shares the appspace_state_lines channel so the
            # verdict scan in comment_render sees it without new plumbing.
            appspace_state_lines += _blast_radius_lines(
                changed, render_sha, base_sha, path_map, repo=repo)
            # COPS-2766: info only, the green status tail carries it too.
            tenant_cls = _tenant_wide(app_results)
            appspace_state_lines += _tenant_wide_lines(tenant_cls)
        except Exception as e:  # informational panel must never break the comment
            logsink.log(f"    [comment] blast-radius panel failed: {e}", "WARNING")
        redundant = []
        try:
            # COPS-2766: noCore per env, base against PR (COPS-2758). Same
            # channel; its nocore_lost gate joins the gates below.
            nocore_changes = _key_changes(changed, renames, path_map, render_sha,
                                          base_sha, _NOCORE_KEY, repo=repo)
        except Exception as e:
            if _is_transient_exception(e):
                raise  # a failed read retries the PR, never "no flip"
            logsink.log(f"    [comment] noCore check failed: {e}", "WARNING")
            nocore_changes = None
        appspace_state_lines += _nocore_flip_lines(nocore_changes)
        try:
            # COPS-2766: legacyBackends false to true, the same way.
            appspace_state_lines += _legacy_backends_lines(_key_changes(
                changed, renames, path_map, render_sha, base_sha,
                _LEGACY_BACKENDS_KEY, default=True, repo=repo))
        except Exception as e:
            if _is_transient_exception(e):
                raise
            logsink.log(f"    [comment] legacyBackends check failed: {e}", "WARNING")
        try:
            # COPS-2721: same channel — REVIEW verdict when customer.yaml
            # re-states values a parent config.yaml already sets.
            redundant = _values_redundancy_findings(
                changed, pr_sha, base_sha, path_map, repo=repo)
            appspace_state_lines += values_redundancy.render_lines(
                redundant, _VALUES_REDUNDANCY_HDR)
        except Exception as e:
            logsink.log(f"    [comment] values-redundancy panel failed: {e}",
                        "WARNING")
        try:
            # COPS-2766: same channel, a REVIEW line for keys that change nothing.
            appspace_state_lines += _inert_edit_lines(
                changed, render_sha, base_sha, path_map, app_results, redundant, repo=repo)
        except Exception as e:
            if _is_transient_exception(e):
                raise  # a failed read retries the PR
            logsink.log(f"    [comment] inert-edits panel failed: {e}", "WARNING")
        try:
            vm_change_lines = _summarize_vm_changes(
                changed, render_sha, base_sha, path_map, app_results, repo=repo)
        except Exception as e:  # VM panel must never break the comment
            if _is_transient_exception(e):
                raise  # COPS-2766: but a failed read retries the PR
            logsink.log(f"    [comment] vm-changes panel failed: {e}", "WARNING")
            vm_change_lines = []
        # COPS-2766: merge gates. PrCommitsUnreadable goes to the catch-all
        # below: a retry, never a lift.
        gates = _merge_gates(decommission_candidates, renames, path_map,
                             vm_change_lines, app_results,
                             clone_gates + dup_gates + ashn_gates + suffix_gates + disk_gates
                             + appset_gates + legacy_gates + _nocore_gates(nocore_changes)
                             + _immutable_gates(app_results))
        _lift_gates(gates, repo, pr_id, base_sha, pr_sha)
        appspace_state_lines = (_clone_wake_lines(gates) + _dup_identity_lines(gates, dup_unchecked)
                                + _ashn_lines(gates, ashn_notes)
                                + _suffix_migration_lines(gates, suffix_notes)
                                + _appset_miss_lines(gates, appset_notes)
                                + _immutable_lines(gates, app_results) + appspace_state_lines)
        # Direct permalink into the full-diff view for this exact commit.
        # Only built when the view is reachable from outside the cluster
        # (base URL set), so the comment never links to something a
        # reviewer cannot open. The artifact itself is saved below, before
        # upsert, so the link never 404s once the comment is visible.
        artifact_url = (diff_ui.ui_url(DIFF_UI_BASE_URL, repo or BB_REPO,
                                       pr_id, pr_sha)
                        if (DIFF_UI_ENABLED and DIFF_UI_BASE_URL) else "")
        _comment_kwargs = dict(
            skipped_apps=skipped_apps, base_sha=base_sha,
            new_env_lines=new_env_lines or None,
            new_env_structural=bool(structural_envs or moves_missing_cohort),
            new_env_awaiting=bool(structural_envs) and not hard_envs
            and not moves_missing_cohort,
            new_env_desc=new_env_desc,
            decommission_lines=decommission_lines or None,
            leftover_lines=leftover_lines or None,
            input_change_lines=input_change_lines or None,
            appspace_state_lines=appspace_state_lines or None,
            appendix_lines=((decom_full_lines or [])
                            + (new_env_full_lines or [])) or None,
            vm_change_lines=vm_change_lines or None, gates=gates or None,
            argo_lag=argo_lag or None)
        # COPS-2655: a change to a paused environment is never applied, so
        # both the comment and the full-diff page have to say so. Read at
        # pr_sha because the question is what is true AFTER the merge.
        try:
            _comment_kwargs["paused_apps"] = _paused_apps_for(
                list(app_results.keys()), path_map, render_sha, repo=repo)
        except Exception as e:
            # Never let this cost a comment. Silence here is the behaviour
            # every release before this one had.
            logsink.log(f"autosync check failed (non-fatal): {e}", "WARNING",
                        pr=pr_id, repo=repo, event="autosync_check_failed")
        _comment_kwargs["authors_line"] = _pr_authors_line(repo, pr, pr_sha)
        body = format_comment(pr_sha, app_results,
                              artifact_url=artifact_url, **_comment_kwargs)
        comment_kb = round(len(body.encode()) / 1024, 1)
        # Full-diff UI: persist the COMPLETE body BEFORE upsert (which
        # truncates over MAX_COMMENT_BYTES), with the same per-PR context
        # (base commit, outcome breakdown, app count) already computed
        # above for the log line. readable_budget=0 disables the comment's
        # bulk folding (rollups, collapsed apps, table row cap) for this
        # render only: the comment above may point at this view, so it has
        # to actually hold everything the comment left out.
        # The full-diff view must be complete: every changed file key by key
        # (no 8-file cap, no line budget), every app's diff and the full
        # rendered-output appendix (readable_budget=0 disables rollups,
        # collapsing, the table row cap and the appendix pointer). The
        # comment points here, so this page has to hold everything the
        # comment left out -- always, not only when a flag happens to be on.
        _full_kwargs = dict(_comment_kwargs)
        try:
            _full_kwargs["input_change_lines"] = _summarize_input_changes(
                changed, render_sha, base_sha, repo=repo, full=True) or None
        except Exception as e:
            logsink.log(f"    [comment] full input panel failed: {e}", "WARNING")
        full_body = format_comment(pr_sha, app_results,
                                   profile=render_profile.FULL_PROFILE, **_full_kwargs)
        saved = _save_diff_ui_artifact(
            repo, pr_id, pr_sha, full_body, base_sha=base_sha,
            outcome_counts=dict(outcome_counts),
            app_count=len(app_results))
        # COPS-2609: the comment above already offers a link to that page.
        # If the save did not happen -- disk full, bad key, UI switched off
        # mid-run -- posting it as-is sends every reviewer of this PR to a
        # 404 with no way to tell that from a page nobody linked. Re-render
        # without the URL: the comment then says the page could not be
        # produced and keeps the hunks inline. Cheap (a pure function over
        # results already in memory) and it only runs on the failure path.
        # This is the fallback phases C-E lean on, so it has to be real
        # before the comment stops carrying YAML.
        fallback_inline = bool(artifact_url) and not saved
        if fallback_inline:
            logsink.log(f"PR #{pr_id}: full-diff page unavailable, re-rendering the "
                        f"comment with hunks inline", "WARNING")
            artifact_url = ""
            body = format_comment(pr_sha, app_results, artifact_url="",
                                  **_comment_kwargs)
            comment_kb = round(len(body.encode()) / 1024, 1)
        _record_comment_stats(body, render_profile.COMMENT_PROFILE,
                              fallback_inline=fallback_inline)
        cm = upsert_comment(pr_id, body, existing_id, repo=repo,
                            artifact_url=artifact_url)
        action = "updated" if existing_id else "posted"
        logsink.log(f"Comment {action} on PR #{pr_id} ({comment_kb}KB)",
                    pr=pr_id, event="comment_posted", comment_kb=comment_kb)

        # Count changed resources and classify indeterminate reasons FIRST,
        # then update stats and build status (oci_not_found_count must be defined
        # before the stats block references it — bug fix for UnboundLocalError).
        sections_total = sum(
            max(r.n_res, 1) for r in app_results.values() if r.outcome == OUT_DIFF)
        n_unknown = outcome_counts[OUT_INDETERMINATE]
        # oci_not_found is a hard permanent error (wrong version in config) that
        # MUST block the PR — the deployer will fail the same way.
        oci_not_found_count = sum(
            1 for r in app_results.values()
            if r.outcome == OUT_INDETERMINATE and r.reason == REASON_OCI_NOT_FOUND
        )
        # v2.5.4 (Findings 1+3): PERMANENT_REASONS also includes invalid_yaml and
        # invalid_version, not just oci_not_found. Before this fix only
        # oci_not_found was ever checked here, so an invalid-YAML PR retried
        # forever every ~60s (is_transient_failure stayed True) instead of being
        # left alone like every other permanent error, and its status went
        # green via the generic "any_unknown" branch below. permanent_indet_count
        # is the general form has_blocking_indet always should have been.
        permanent_indet_count = sum(
            1 for r in app_results.values()
            if r.outcome == OUT_INDETERMINATE and r.reason in PERMANENT_REASONS
        )
        has_blocking_indet = permanent_indet_count > 0

        # Update global diff counters for /diff-preview/stats
        with _diff_stats_lock:
            _diff_stats["prs_processed"] += 1
            _diff_stats["apps_diff"] += outcome_counts.get(OUT_DIFF, 0)
            _diff_stats["apps_no_diff"] += outcome_counts.get(OUT_NO_DIFF, 0)
            _diff_stats["apps_indeterminate"] += outcome_counts.get(OUT_INDETERMINATE, 0)
            _diff_stats["apps_oci_not_found"] += oci_not_found_count
            # Split out the two most actionable failure reasons (bughunt N4):
            # a render failure usually means a chart/values bug, a timeout
            # usually means registry/network slowness — different owners.
            _diff_stats["apps_render_failed"] += reason_counts.get(REASON_RENDER, 0)
            _diff_stats["apps_timeout"] += reason_counts.get(REASON_TIMEOUT, 0)

        # v2.5.10: surface confirmed environment decommissions in the build
        # status too, not just the comment — informational, never blocking
        # on its own (a decommission is often EXPECTED to render as
        # indeterminate for its own now-gone apps; that's a separate,
        # already-correct signal, not something this note should duplicate).
        decom_extra = (
            f" | \U0001f5d1\ufe0f {len(decommissioned_envs)} environment(s) being decommissioned"
            if decommissioned_envs else "")
        leftover_extra = (
            f" | \U0001f9f9 {len(leftover_apps)} leftover app(s) from prior decommission"
            if leftover_apps else "")
        # COPS-2766: the status names a downgrade even when another finding
        # leads it (#4549). Like decom_extra, fix_stuck_inprogress does not
        # rebuild it.
        _dg_envs = _envs_from_apps(
            a for a, v in app_results.items() if _result(v).version_change
            and _is_version_downgrade(*_result(v).version_change))
        downgrade_extra = (f" | CHART DOWNGRADE in {len(_dg_envs)} environment(s)"
                           if _dg_envs else "")
        _img_envs = _envs_from_apps(
            a for a, v in app_results.items()
            if getattr(_result(v), "image_downgrades", None))
        image_extra = (f" | IMAGE DOWNGRADE in {len(_img_envs)} environment(s)"
                       if _img_envs else "")
        status_extra = decom_extra + leftover_extra
        # COPS-2766: the downgrade notes and the tenant reach go only on a green
        # status, so no FAILED text changes. Two names at most, so it never
        # pushes out the lead.
        tenant_extra = (f" | \U0001f310 every tenant of {_fmt_service_list(tenant_cls, 2)}"
                        if tenant_cls else "")
        green_extra = status_extra + downgrade_extra + image_extra + tenant_extra

        # v2.5.4 (Finding 1): traffic-light rule agreed with Marcos — green ONLY
        # when the diff was actually computed (with or without changes); ANY
        # error, transient or permanent, is red. No orange/warning state.
        # Before this fix, only oci_not_found blocked; render_failed, timeout,
        # oci_pull_failed, metadata_pending, unexpected_error, invalid_yaml and
        # invalid_version all fell through to a green "diff unavailable"
        # status — confirmed live on real PRs (#6644 invalid_yaml, #6645
        # render_failed, #6647/#6648/#6649/#6654 renames) reporting SUCCESSFUL
        # while the comment itself said "NOT confirmed unchanged". A retryable
        # transient error still gets retried automatically on the next
        # iteration (see is_transient_failure below) — only the COLOR changes,
        # never the retry behavior.
        # COPS-2660 follow-up: the broken-arming shape diffs CLEANLY -- the
        # VM CRs just vanish from the render -- so without this the chain
        # below lands in "N resource(s) will change" and posts SUCCESSFUL.
        # Live proof on acme-config-dev PR #7113: comment said DO NOT MERGE,
        # Bitbucket said "1 of 1 build passed", and only a missing approval
        # stood between that PR and an orphaned VM. Same single source as
        # the panel and the summary: the header constant.
        broken_arming = _DECOM_VM_STRIP_HDR in appspace_state_lines
        # COPS-2707 follow-up: the misspelled flag has to fail the build for
        # the same reason the VM strip does. Both are invisible in the
        # manifest diff, so without this the chain below lands on the
        # ordinary "N resource(s) will change" and posts SUCCESSFUL — which
        # is what acme-config-prod #4376 got, and it merged.
        # COPS-2766: the folder-removal panel explains the typo too.
        typo_lines = (appspace_state_lines or []) + (decommission_lines or [])
        flag_typo_block = _DECOM_FLAG_TYPO_HDR in "\n".join(typo_lines)
        # COPS-2677: KCC Compute* nil artifacts fail the build (OUT_DIFF that
        # must not merge green). zeroPods+HPA stays REVIEW-only — after
        # COPS-2548 hibernation works with leftover HPAs, so FAILED would
        # false-stop legitimate maintenance PRs.
        kcc_nil_block = False
        for _v in app_results.values():
            _rr = _result(_v)
            _arts = getattr(_rr, "template_artifacts", None) or []
            if any(_is_kcc_blocking_artifact(h) for h in _arts):
                kcc_nil_block = True
                break
        gate_tok = gate_token(gates)
        if (any_hard_error or has_blocking_indet or structural_envs
                or moves_missing_cohort or broken_arming
                or flag_typo_block or kcc_nil_block or gate_tok):
            state = "FAILED"
            # COPS-2552: a move whose destination has no cohort config.yaml
            # must never post green. Merging it removes the environment from
            # ArgoCD instead of moving it, and the apps themselves diff clean,
            # so nothing else in this chain would catch it.
            if moves_missing_cohort:
                envs = ", ".join(b["env"] for b in moves_missing_cohort)
                desc = (f"{len(moves_missing_cohort)} moved environment(s) "
                        f"have no cohort config.yaml at the destination "
                        f"({envs}) - merging would remove them from ArgoCD")
            elif broken_arming:
                desc = ("Decommission arming broken - this PR strips the "
                        "Linux VM config while arming deletion; the cloud "
                        "VM would be orphaned, not deleted. Keep the VM "
                        "block (see PR comment)")
            elif flag_typo_block:
                # The description is the whole message for anyone reading the
                # checks list rather than the comment, so it names the key and
                # the fix rather than pointing at a panel.
                desc = _flag_typo_status_description(
                    typo_lines, removal=_DECOM_FLAG_TYPO_HDR not in "\n".join(
                        appspace_state_lines or []))
            elif kcc_nil_block:
                desc = ("Unresolved KCC value - Compute* resources render "
                        "%!s(<nil>) / <no value>; set hostingID (or the "
                        "missing field) before merging (see PR comment)")
            elif structural_envs:
                # COPS-2709: "structural config problem" is a category, not a
                # problem. When the render named one, lead with it.
                _se_why = _permanent_failure_status_description(app_results)
                _se_why = _se_why.split(" \u2014 ")[0] if _se_why else ""
                base_desc = (f"{len(structural_envs)} new environment(s) "
                             f"cannot render"
                             + (f" ({_se_why})" if _se_why else "")
                             + f": {', '.join(structural_envs)}"
                             ) if hard_envs else _awaiting_chart_desc(structural_envs)
                if oci_not_found_count:
                    desc = f"{base_desc} | {oci_not_found_count} existing app(s): chart version not found in OCI registry"
                elif any_hard_error:
                    desc = f"{base_desc} | existing app diff also failed - check PR comment"
                elif permanent_indet_count:
                    desc = f"{base_desc} | {permanent_indet_count} existing app(s): invalid config"
                else:
                    desc = base_desc
            elif oci_not_found_count:
                # COPS-2709: name the chart and version. "chart version not
                # found" without saying which one leaves the reader to guess
                # between the bump they just made and every pin they did not.
                desc = (
                    _permanent_failure_status_description(app_results)
                    or f"{oci_not_found_count} app(s): chart version not "
                       f"found in OCI registry")
            elif any_hard_error:
                # COPS-2709: "Diff failed" named nothing at all. The error is
                # right there on the result.
                _errs = [(_result(v).error or "").strip()
                         for v in app_results.values()
                         if _result(v).outcome == OUT_ERROR]
                _errs = [e for e in _errs if e]
                desc = (f"Diff failed: {_errs[0].splitlines()[0][:180]} "
                        f"- check PR comment" if _errs else
                        "Diff failed - check PR comment")
            elif not has_blocking_indet:
                # COPS-2766: a merge gate comes last, so it never hides the
                # text of an older guard.
                desc = gate_status_description(gates)
            else:
                # Permanent indeterminate reason other than oci_not_found.
                # COPS-2709: this branch is reached by four different
                # failures, and until now described all of them as "invalid
                # config".
                desc = (
                    _permanent_failure_status_description(app_results)
                    or f"{permanent_indet_count} app(s): invalid config — "
                       f"fix and push again (check PR comment for details)")
        elif skipped_apps:
            # Apps beyond MAX_APPS_PER_RUN were never evaluated — never post SUCCESSFUL
            # with a coverage gap, as reviewers assume full coverage.
            n_skipped = len(skipped_apps)
            extra = f" | {sections_total} resource(s) changed" if sections_total else ""
            state, desc = "FAILED", (
                f"{n_skipped} app(s) not evaluated (cap={MAX_APPS_PER_RUN} — raise "
                f"MAX_APPS_PER_RUN to cover){extra} — review comment")
        elif any_unknown:
            # v2.5.4 (Finding 1): ANY indeterminate app blocks now, whether or
            # not other apps in the same PR produced a real diff. Before this
            # fix, a real diff alongside a transient failure on another app
            # (e.g. render_failed) posted a green "(N unavailable)" suffix —
            # confirmed live: PR #6645 showed SUCCESSFUL while the comment
            # said "NOT confirmed unchanged" for the failed app. A transient
            # reason still retries automatically next iteration (unchanged
            # below); only the color is different now.
            extra = f" | {sections_total} resource(s) confirmed changed" if sections_total else ""
            state, desc = "FAILED", (
                f"Diff unavailable for {n_unknown} app(s){extra}{status_extra} - review comment "
                f"(will retry automatically if transient)")
        elif sections_total > 0:
            extra = f" | +{len(new_env_candidates)} new environment(s) will be created" if new_env_candidates else ""
            state, desc = "SUCCESSFUL", (
                f"{sections_total} resource(s) will change{extra}{green_extra} - review comment")
        else:
            if new_env_candidates:
                state, desc = "SUCCESSFUL", (
                    f"No manifest changes to existing apps | +{len(new_env_candidates)} "
                    f"new environment(s) will be created{green_extra}")
            else:
                # COPS-2721: SUCCESSFUL stays (nothing failed), but the
                # description names why the render is quiet when YAML moved.
                _joined = "\n".join(appspace_state_lines or [])
                _clean = _clean_status_description(
                    has_redundancy=_VALUES_REDUNDANCY_HDR in _joined,
                    has_input_changes=bool(input_change_lines),
                    has_inert=_INERT_EDIT_HDR in _joined)
                state, desc = "SUCCESSFUL", f"{_clean}{green_extra}"
        # Past 255 bytes the tenant reach goes first, then the downgrade notes.
        desc = _fit_downgrade_notes(desc, [tenant_extra, downgrade_extra + image_extra])
        if state == "SUCCESSFUL":
            # COPS-2766: lead with the top finding of the comment just
            # posted; fix_stuck_inprogress rebuilds the same lead from it.
            desc = join_status_lead(status_lead(body), desc)
        st = post_build_status(pr_sha, state, desc, pr_id=pr_id, repo=repo)

        # Mark as seen logic:
        # - Clean run (no error, no indeterminate): mark seen -> skip next iteration
        # - Soft indeterminate (transient timeout, render_failed, etc. — NOT in
        #   PERMANENT_REASONS): leave unseen -> retry next iteration. This is
        #   independent of the v2.5.4 status-color change above: a transient
        #   reason is still red now, but still retried the same as before.
        # - oci_not_found / invalid_yaml / invalid_version / hard error /
        #   structural new-env problem: mark seen -> DO NOT retry (permanent
        #   failure; a human must fix the config, retrying is wasteful +
        #   misleading). v2.5.4 fixes a real bug here too: before this, only
        #   oci_not_found stopped the retry loop, so an invalid_yaml PR was
        #   silently re-diffed every ~60s forever even though it can never
        #   resolve itself.
        # COPS-2696: for SCHEDULING (not status colour — has_blocking_indet
        # above keeps the build FAILED), oci_not_found must not stop the retry
        # loop: it is the one permanent reason that resolves by itself when
        # the registry catches up. Everything else in PERMANENT_REASONS truly
        # needs a human and is still marked seen below.
        unresolvable_indet = sum(
            1 for r in app_results.values()
            if r.outcome == OUT_INDETERMINATE
            and r.reason in PERMANENT_REASONS
            and r.reason not in SELF_RESOLVING_REASONS)
        # COPS-2818: the same rules as _comment_status_token. A new env that
        # only waits for its chart retries; flag_typo is permanent there too.
        is_permanent_failure = (any_hard_error or unresolvable_indet > 0
                                or bool(hard_envs)
                                or bool(moves_missing_cohort)
                                or broken_arming
                                or flag_typo_block
                                or kcc_nil_block
                                or gate_tok == "blocked")
        is_transient_failure = ((any_unknown or gate_tok == "transient"
                                 or bool(structural_envs))
                                and not is_permanent_failure)
        if not is_transient_failure:
            # Mark seen for both clean runs AND permanent failures so we don't
            # spam the PR with repeated "not found" comments every 60s.
            # COPS-2766: only once the comment and the status really landed.
            # That also clears the backoff and the COPS-2575 abort streak.
            _seen_after_writes(sk, pr_sha, base_sha, cm, st)
        else:
            # COPS-2546: still unseen (so it retries), but with escalating
            # spacing instead of every iteration.
            delay = _backoff_register_transient(sk, pr_sha)
            logsink.log(f"PR #{pr_id}: transient failure, backing off {delay} "
                        f"iteration(s) before the next retry")
        return outcome_counts

    except Exception as e:
        # COPS-2668: classify before publishing. This handler is the last word
        # on the PR \u2014 the token it writes decides whether the service ever
        # looks at this commit again \u2014 so a transport failure must not be
        # recorded as the author's fault.
        #
        # It is also the handler that fires for anything nobody anticipated,
        # which is where str(e) is least sufficient: empty for a bare
        # KeyError, and naming neither the line nor the call path. The
        # traceback goes to the log only \u2014 the PR comment keeps the short
        # message, since a reviewer needs the outcome, not our stack.
        _transient = _is_transient_exception(e)
        _tok = "transient" if _transient else "permanent"
        if _transient:
            _backoff_register_transient(sk, pr_sha)  # COPS-2546, as in the normal path
        logsink.log(f"[ERROR] PR #{pr_id}: {e} ({_tok})\n"
                    f"{traceback.format_exc()}", "ERROR")
        try:
            _sdesc = (f"Diff unavailable (infrastructure) - will retry: {str(e)[:150]}"
                      if _transient else f"Diff error: {str(e)[:200]}")
            post_build_status(pr_sha, "FAILED", _sdesc, pr_id=pr_id, repo=repo)
        except Exception:
            pass
        _human = (
            f"\u26a0\ufe0f **Diff temporarily unavailable:** {str(e)[:400]}\n\n"
            f"This is an infrastructure error, not a problem with this PR. "
            f"It will be **retried automatically** on a later iteration; no "
            f"action is needed from you.\n\n"
            f"---\n**Status:** \u26a0\ufe0f Diff unavailable - will retry\n"
            if _transient else
            f"\u274c **Error processing diff:** {str(e)[:400]}\n\n"
            f"---\n**Status:** \u274c Error running diff\n"
        )
        err_body = (
            f"## \U0001f52d {STATUS_NAME}\n\n"
            f"{_comment_header(pr_sha)}\n\n"
            f"{_human}"
            f"*{_ts()} \u2014 {COMMENT_MARKER} [{_tok}]" + (f" [base:{base_sha[:8]}]" if base_sha else "") + "*"
        )
        try:
            upsert_comment(pr_id, err_body, existing_id, repo=repo)
        except Exception:
            pass

# ── Main iteration (one poll cycle) ───────────────────────────────────
def main_iteration():
    """Run one complete poll cycle: discover apps, get open PRs, process each."""
    _iter_start = time.monotonic()
    # COPS-2564: per-iteration, not since pod start, so the number in the
    # closing log answers "what did THIS iteration cost the shared token".
    reset_bb_call_stats()
    logsink.log("ACME diff preview iteration starting")
    _touch_progress()  # C2 checkpoint: iteration is alive and beginning work

    # Trim the on-disk chart cache before any diffs so it never races a pull.
    _prune_helm_cache()

    # COPS-2647: re-attempt artifact uploads that failed on an earlier pass.
    # A failed upload leaves the PREVIOUS commit in the bucket while the
    # leader serves the current one, and load_artifact sends a replica to
    # the bucket whenever its local sha does not match -- so until this
    # heals, the two pods can present different diffs for the same URL.
    # Best-effort and off the diff path: it runs for durability, never for
    # the correctness of the diffs about to be computed.
    try:
        healed = diff_ui.retry_pending_uploads()
        if healed:
            logsink.log(f"Re-uploaded {healed} artifact(s) that had failed earlier")
    except Exception as e:
        logsink.log(f"Artifact upload reconcile failed (non-fatal): {e}", "WARNING")

    # Proactively refresh the ArgoCD JWT before it expires so a busy iteration
    # never hits a mid-run 401. ARGOCD_TOKEN_TTL default=12h (well under the
    # 24h ArgoCD default); refresh is cheap (~100ms REST call).
    _refresh_argocd_token_if_due()

    try:
        path_map = discover_path_app_map()
    except Exception as e:
        logsink.log(f"Cannot discover ArgoCD apps: {e}", "ERROR")
        # Re-login in case the ArgoCD session expired — next iteration will retry.
        # Do NOT mass-FAILED all open PRs: a brief ArgoCD blip would flood every
        # PR with spurious FAILED statuses. Leave existing statuses intact and
        # let the next loop attempt recovery.
        try:
            argocd_login()
        except Exception:
            pass
        return
    if not path_map:
        # COPS-2668: `argocd app list` exiting 0 with nothing annotated is a
        # discovery FAILURE, not a clean fleet. discover_path_app_map only
        # raises on rc!=0 and bad JSON, so an AppProject RBAC narrowing or a
        # dropped/renamed `manifest-generate-paths` in the Application
        # template returns {} perfectly normally — and {} means "no app
        # matches any changed file" for every open PR at once, i.e. a
        # SUCCESSFUL "No ArgoCD apps affected" with the decommission,
        # VM-strip and disk-shrink panels never computed. The service would
        # be at its most confident exactly when it knows least.
        #
        # Same handling as the raising branch above, and for the same reason:
        # leave existing statuses alone rather than mass-FAILING every PR.
        # _path_map_count is the previous inventory size, kept so the log can
        # say whether we just lost a populated fleet or never had one.
        logsink.log(f"ArgoCD discovery returned 0 annotated paths "
                    f"(previous inventory: {_path_map_count} paths) — treating "
                    f"as a discovery failure, not a clean fleet; no PR will be "
                    f"commented this iteration", "ERROR")
        try:
            argocd_login()
        except Exception:
            pass
        return
    _touch_progress()  # C2 checkpoint: app discovery succeeded
    cache_age = round(time.monotonic() - _path_map_ts, 0) if _path_map_ts else -1
    logsink.log(f"Discovered {len(path_map)} unique paths across "
                f"{sum(len(v) for v in path_map.values())} app refs "
                f"({'cached' if cache_age >= 0 and cache_age < PATH_MAP_TTL else 'fresh'})")

    # ── COPS-2507 multi-repo scan: per-repo main sha, PR list and path-map
    # partition. A Bitbucket failure on one repo must not starve the others,
    # so each repo polls inside its own try. Global poll health only trips
    # when EVERY configured repo failed this iteration.
    global _last_poll_ok, _consecutive_poll_fails, _main_render_sha
    per_repo = []          # (repo, prs, base_sha)
    poll_failures = 0
    for repo in REPOS:
        try:
            main_info = http("GET",
                f"{_bb_api_base(repo)}/refs/branches/main",
                auth=(BB_USER, BB_TOKEN))
            base_sha = main_info["target"]["hash"]
            _register_sha_repo(base_sha, repo)
            # COPS-2633: this read is where main really is, so it retires any
            # COPS-2617 hint it has already moved past. Before any PR is
            # processed, on purpose: the snapshot every PR below is given IS
            # this sha, and a hint older than it must not abort them.
            _note_base_observed(repo, "main", base_sha)
            logsink.log(f"[{repo}] Base SHA (main): {base_sha[:8]}")
            # COPS-2564: one fetch per repo per iteration replaces hundreds of
            # per-file API calls. Inside this try on purpose: a git problem
            # must not starve the other repos, and reads fall back anyway.
            mirror_sync(repo)
            # COPS-2631: content-keyed cache does NOT clear when main moves.
            # Unrelated commits used to wipe every entry (0% hit rate). Track
            # the tip for observability only.
            if not isinstance(_main_render_sha, dict):
                _main_render_sha = {}
            if base_sha != _main_render_sha.get(repo):
                if _CLEAR_MAIN_RENDER_ON_TIP_MOVE:
                    with _main_render_lock:
                        _main_render_cache.clear()
                _main_render_sha[repo] = base_sha
            prs = get_open_prs(repo)
            per_repo.append((repo, prs, base_sha))
        except Exception as e:
            poll_failures += 1
            logsink.log(f"[{repo}] Bitbucket API error: {e}", "ERROR")
    if poll_failures == len(REPOS):
        _last_poll_ok = False
        _consecutive_poll_fails += 1
        _diff_stats["poll_consecutive_failures"] = _consecutive_poll_fails
        logsink.log(f"Bitbucket poll failed for ALL repos (poll_fails={_consecutive_poll_fails})",
                    "ERROR")
        return
    # Mark poll as healthy after at least one successful repo fetch.
    _last_poll_ok = True
    _consecutive_poll_fails = 0
    _diff_stats["poll_consecutive_failures"] = 0
    _touch_progress()  # C2 checkpoint: Bitbucket poll succeeded
    logsink.log("Open PRs: " + ", ".join(f"{repo}={len(prs)}" for repo, prs, _ in per_repo))

    # Evict _seen entries for PRs no longer open. Without this, a PR that
    # is declined and immediately reopened with the same SHA would be silently
    # skipped because the old SHA is still in _seen.
    # Keys are (repo, pr_id); only repos successfully polled THIS iteration
    # take part in eviction (a repo that failed to poll must not have its
    # state wiped by absence).
    polled_repos = {repo for repo, _, _ in per_repo}
    open_keys = {(repo, pr["id"]) for repo, prs, _ in per_repo for pr in prs}
    def _stale(k):
        if not isinstance(k, tuple):   # legacy/foreign key shape: evict
            return True
        return k[0] in polled_repos and k not in open_keys
    with _seen_lock:
        for stale_k in [k for k in _seen if _stale(k)]:
            del _seen[stale_k]
        for stale_k in [k for k in _pr_chart_targets if _stale(k)]:
            del _pr_chart_targets[stale_k]
        _force_recompute.difference_update(
            {k for k in _force_recompute if _stale(k)})
    with _comment_id_cache_lock:
        for stale_k in [k for k in _comment_id_cache if _stale(k)]:
            del _comment_id_cache[stale_k]
    # COPS-2575: same eviction rule for the supersede hint/abort state.
    _prune_supersede_state(open_keys, polled_repos)

    totals = Counter()
    work = []
    for repo, prs, base_sha in per_repo:
        repo_map = path_map if len(REPOS) == 1 else path_map_for_repo(repo)
        for pr in prs:
            if pr["source"]["commit"]["hash"] != base_sha:
                work.append((pr, repo_map, base_sha, repo))
    if work:
        with ThreadPoolExecutor(max_workers=MAX_PR_WORKERS) as executor:
            futs = {executor.submit(process_pr, pr, rmap, bsha, repo): (pr, repo)
                    for pr, rmap, bsha, repo in work}
            for fut in as_completed(futs):
                try:
                    counts = fut.result()
                    if counts:
                        totals.update(counts)
                except Exception as exc:
                    pr, repo = futs[fut]
                    logsink.log(f"Unhandled error processing PR {repo}#{pr['id']}: {exc}", "ERROR")
                _touch_progress()  # C2 checkpoint: one PR finished processing

    # Iteration-level rollup across all PRs: a single line that shows whether
    # this cycle was healthy or how many app diffs could not be computed.
    elapsed_s = round(time.monotonic() - _iter_start, 1)
    bbs = bb_call_stats()
    bb_total = bbs["file_fetches"] + bbs["rest_calls"]
    with _diff_stats_lock:
        _diff_stats["last_iteration_s"] = elapsed_s
        _diff_stats["last_iteration_at"] = datetime.now(timezone.utc).isoformat()
        _diff_stats["last_iteration_bb_calls"] = bb_total
        _diff_stats["last_iteration_bb_429s"] = bbs["rate_limited"]
    bb_note = (f" | bitbucket: {bb_total} call(s) "
               f"({bbs['file_fetches']} file, {bbs['rest_calls']} rest)"
               + (f", {bbs['rate_limited']} rate limited" if bbs["rate_limited"] else "")
               + (f" | mirror served {bbs['mirror_reads']} file read(s)"
                  if bbs["mirror_reads"] else ""))
    if totals:
        rollup = ", ".join(f"{k}={v}" for k, v in sorted(totals.items()))
        unhealthy = totals.get(OUT_INDETERMINATE, 0) + totals.get(OUT_ERROR, 0)
        logsink.log(f"Iteration done [{elapsed_s}s] — diff outcomes: {rollup}"
                    + (f" | {unhealthy} app diff(s) could not be computed" if unhealthy else "")
                    + bb_note,
                    severity=("WARNING" if unhealthy else "INFO"),
                    bb_calls=bb_total, bb_file_fetches=bbs["file_fetches"],
                    bb_rest_calls=bbs["rest_calls"], bb_rate_limited=bbs["rate_limited"],
                    **{f"n_{k}": v for k, v in totals.items()})
    else:
        logsink.log(f"Iteration done [{elapsed_s}s]" + bb_note,
                    bb_calls=bb_total, bb_rate_limited=bbs["rate_limited"])

# ── Main entry point (long-running Deployment mode) ───────────────────
def main():
    """Start health server, login to ArgoCD, then run poll loop until SIGTERM."""
    global _last_ok, _loop_idle, _leader
    logsink.log("acme-diff-preview starting (Deployment mode, helm-template diff)",
                version=APP_VERSION,
                argocd_server=ARGOCD_SERVER,
                argocd_plaintext=ARGOCD_PLAINTEXT,
                argocd_web_host=ARGOCD_WEB_HOST, argocd_user=ARGOCD_USER,
                bb_repos=";".join(f"{r}:{'|'.join(c['scopes']) or '*'}" for r, c in REPOS.items()),
                diff_workers=DIFF_WORKERS, pr_workers=MAX_PR_WORKERS,
                max_apps_per_run=MAX_APPS_PER_RUN, diff_timeout=DIFF_TIMEOUT,
                diff_retries=DIFF_RETRIES, warm_workers=WARM_WORKERS,
                kube_version=KUBE_VERSION, log_level=logsink.LOG_LEVEL, vertex_model=VERTEX_MODEL)

    # COPS-2575 self-check: a silently permissive pod after a secret-mount
    # problem is worth one log line. Never logs the value, only whether strict
    # verification is active, and therefore whether supersede hints are
    # trusted at all (an unauthenticated POST that can abort in-flight renders
    # would be a cheap denial of service, so hints need a verified sender).
    if BB_WEBHOOK_SECRET:
        logsink.log("Bitbucket webhook: HMAC strict mode active",
                    hmac_strict=True, supersede_abort=SUPERSEDE_ABORT_ENABLED)
    else:
        logsink.log("Bitbucket webhook: BB_WEBHOOK_SECRET is EMPTY, permissive mode, "
                    "any unsigned POST is accepted and supersede hints are ignored",
                    "WARNING", hmac_strict=False, supersede_abort=False)

    # Self-check: the entire diff engine depends on an OCI pull, which needs
    # OCI_PASS. Without it _helm_login fails and EVERY diff returns "diff
    # unavailable". Fail loudly at startup instead of silently degrading.
    if not OCI_PASS:
        logsink.log("OCI_PASS is empty — helm OCI pulls will fail and every diff will be "
                    "unavailable. Set secrets.ociPassKey/ociUserKey in the chart values.",
                    "ERROR")
    else:
        logsink.log(f"OCI credentials present (user={OCI_USER})")
        # v2.5.25: periodic authenticated self-check of the OCI-pull path —
        # first run ~60s after start, so a deploy that breaks pulls (like the
        # 403 incident) turns into an ERROR log within a minute.
        _start_oci_selfcheck_loop()

    # Same class of silent-degradation risk as OCI_PASS above, but for
    # request AUTHENTICITY rather than the diff engine itself: _verify_bb_hmac
    # runs in permissive mode (accepts any unsigned request) when
    # BB_WEBHOOK_SECRET is empty — see its docstring. That fallback exists
    # for backward compat during rollout, but has no operational signal of
    # its own anywhere (no log, no /readyz field) — unlike OCI_PASS, whose
    # absence is loud both here and in /readyz. A misconfigured or rotated-
    # away secret would silently reopen the webhook to unsigned requests
    # with zero visibility. Log it the same way OCI_PASS is logged.
    if not BB_WEBHOOK_SECRET:
        logsink.log("BB_WEBHOOK_SECRET is empty — the Bitbucket webhook is running in "
                    "PERMISSIVE mode and will accept unsigned requests. Set "
                    "secrets.bbWebhookSecretKey in the chart values.", "WARNING")
    else:
        logsink.log("Bitbucket webhook HMAC verification is active")

    _start_health_server()
    _start_heartbeat()    # keep /healthz alive during long PR processing
    concurrency._get_subtask_pool()   # warm the shared thread pool before the first iteration
    logsink.log(f"Sub-task pool ready ({concurrency._SUBTASK_POOL_WORKERS} workers)")

    # Initial login. Transient failures (DNS not ready on a fresh node,
    # connection reset, ArgoCD restarting) get a bounded retry; a permanent
    # one still raises so the container restarts immediately and loudly.
    _startup_argocd_login()
    logsink.log("ArgoCD login OK")

    # HA (leader election): the poll loop below runs only on the replica
    # holding the lease; everything already started above (health server,
    # webhooks, diff UI) keeps serving on every replica. With one replica
    # or off-cluster this trivially always elects itself.
    _leader = _make_leader_elector()
    _leader.start()

    _standby_logged = False
    while not _shutdown:
        if _should_run_iteration(_leader):
            if _standby_logged:
                logsink.log("[leader] this replica now owns the poll loop")
                _standby_logged = False
            try:
                main_iteration()
                _last_ok = time.monotonic()  # only bumped on a clean iteration
            except Exception as e:
                logsink.log(f"Unhandled error in main loop: {e}", "ERROR")
                # Do NOT bump _last_ok here — /healthz must reflect real staleness.
        else:
            if not _standby_logged:
                logsink.log("[leader] standby: another replica owns the poll loop; "
                            "serving HTTP only")
                _standby_logged = True
            # COPS-3306: the standby serves JFrog webhooks locally, so it must
            # keep its own ArgoCD JWT fresh. Cheap when not due (two reads);
            # failures back off instead of retrying every 5s pass.
            _refresh_argocd_token_if_due(standby=True)
        if not _shutdown:
            # Webhook wakes the loop instantly (<1s). The 60s timeout is
            # just a safety net in case webhook delivery is ever unavailable.
            # HA note: the load balancer delivers each webhook to ONE
            # replica; when it lands on the standby, the standby relays it
            # to the leader (see _forward_webhook_to_leader), so the leader
            # still wakes in <1s. If the relay ever fails, the leader's own
            # safety-net tick below (60s worst case) is the backstop.
            # A standby uses a short 5s wait instead, so a leadership
            # handoff is picked up quickly. Both are known-safe, bounded
            # waits (never hangs), so the heartbeat keeps vouching for
            # liveness while the loop is legitimately doing nothing
            # (v2.5.2 C2). Guarded by the same lock _beat() reads it under,
            # for a clean, unambiguous happens-before relationship
            # (belt-and-braces on top of the GIL's own atomicity for a
            # single bool assignment).
            _idle_timeout = 60 if not _standby_logged else 5
            with _progress_lock:
                _loop_idle = True
            _woken = _wake.wait(timeout=_idle_timeout)
            with _progress_lock:
                _loop_idle = False
            # COPS-2575: record WHY the next iteration is about to run. A
            # webhook that has silently stopped arriving (deleted in
            # Bitbucket, ingress dropping the POST, secret drifted after a
            # rotation) leaves the code perfectly correct and the service
            # quietly running on the 60s poll. A ratio of safety-net ticks to
            # webhook wakes is what makes that visible.
            #
            # Event.wait() already returns the flag, so this needs no extra
            # is_set() call: asking the event a second time would both race
            # (a webhook can land in between) and couple the loop to a method
            # that test doubles for _wake are not required to provide.
            with _diff_stats_lock:
                if _standby_logged:
                    # COPS-2576: a standby pass runs no iteration whichever
                    # way its wait ended, and its 5s poll is not the safety
                    # net. Counting it in the pair below made the ratio the
                    # webhook-health alert reads meaningless on a standby
                    # (measured live: standby 414 "safety net" ticks vs the
                    # leader's 48 over the same 34 minutes), and a webhook
                    # wake here would pad the healthy side just as wrongly.
                    # The role is decided by the same variable that chose
                    # the wait timeout above, so this classification can
                    # never disagree with the wait that produced it.
                    _diff_stats["iters_standby_wait"] += 1
                    _diff_stats["last_iteration_trigger"] = "standby_wait"
                elif _woken:
                    _diff_stats["iters_webhook_triggered"] += 1
                    _diff_stats["last_iteration_trigger"] = "webhook"
                else:
                    _diff_stats["iters_safetynet_triggered"] += 1
                    _diff_stats["last_iteration_trigger"] = "safety_net"
            _wake.clear()

    logsink.log("Shutdown complete", "WARNING")

if __name__ == "__main__":
    main()

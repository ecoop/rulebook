"""FastAPI surface — a single POST /ask endpoint.

The endpoint returns not just the answer but also the retrieved chunks
that fed the model. That's the whole point of this project as a learning
artifact: the frontend can render the chunks alongside the answer so the
user can see how retrieval quality maps to answer quality. Watching a
wrong answer next to the chunks that produced it is worth more than any
diagram of "what RAG is".

The API is intentionally thin — all the interesting code lives in
src/rulebook. If you want to swap providers, add reranking, or filter
by more metadata, do it there, not here.
"""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import asdict
from datetime import UTC

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from guest_auth import InviteAuthMiddleware, get_current_guest
from llm_cost_governor.counters import (
    _week_of,  # canonical Monday-UTC week key; matches the cost counter's weekly buckets
)
from pydantic import BaseModel, Field, ValidationError

# Wire the guardrails singletons BEFORE anything Depends()-related runs.
# Rulebook has a single-file API so ordering inside this module is
# sufficient — see rulebook/app_state.py for the multi-file case.
from rulebook import app_state  # noqa: E402
from rulebook.allowed_domains import (  # noqa: E402
    ALL_SENTINEL,
    append_allowed_domains_row,
    constrain_domains,
    grants_from_rows,
    read_allowed_domains_rows,
    resolve_allowed_domains,
)
from rulebook.allowed_domains import RESET_SENTINEL as DOMAINS_RESET_SENTINEL  # noqa: E402
from rulebook.build_info import BUILD_INFO
from rulebook.config import settings
from rulebook.gold_domains import gold_target_domains  # noqa: E402
from rulebook.gold_domains import qa_domains as _qa_domains  # noqa: E402
from rulebook.index_sync import sync_index_from_gcs
from rulebook.log_sync import sync_logs_from_gcs
from rulebook.rules_sync import sync_rules_from_gcs

app_state.initialize(settings)

# Hosted (gcs) deploys don't ship the index in the image and can't write
# under repo_root; pull it into the writable INDEX_PATH before any request.
# No-op in local dev (state_backend_kind="local"); best-effort otherwise.
sync_index_from_gcs()

# Same story for the append-only JSONL logs: on gcs the log dir is ephemeral
# /tmp, so pull prior feedback/gold/qa rows in at boot. Each append then
# writes through to GCS (interaction_log._append). No-op in local dev.
sync_logs_from_gcs()

# #170: the source rule PDFs no longer ride in the image — pull them from the
# bucket's rules/ prefix into the writable rules_dir so the source-listing /
# diagnostics views populate. /ask doesn't need them (it reads the index); a
# rebuild re-syncs for freshness. Best-effort; no-op in local dev.
sync_rules_from_gcs()

from jsonl_log import utc_now_iso  # noqa: E402

from rulebook import join_public  # noqa: E402
from rulebook import join_requests as jr  # noqa: E402
from rulebook.interaction_log import (  # noqa: E402
    count_comments_by_author,
    count_golds_by_author,
    count_questions_by_author,
    log_audit,
    log_feedback,
    log_gold,
    log_gold_curation,
    log_qa,
    log_source_curation,
    read_audit,
    read_latest_curation,
    read_latest_feedback,
    read_latest_golds,
    read_latest_source_curation,
    read_qa_entries,
    read_qa_questions,
)
from rulebook.notify import (  # noqa: E402
    email_configured,
    notify_join_request,
    notify_recipient,
    send_email,
)
from rulebook.pipeline import DEFAULT_DOMAINS, ask  # noqa: E402
from rulebook.registry import display_labels, domain_sources, visible_domains  # noqa: E402
from rulebook.roles import (  # noqa: E402
    CAP_ACTIVITY_VIEW,
    CAP_ASK,
    CAP_ATTRIBUTION_VIEW,
    CAP_DOMAINS_UNSCOPED,
    CAP_FEEDBACK_COMMENT,
    CAP_FEEDBACK_TAG,
    CAP_FEEDBACK_VIEW,
    CAP_FEEDBACK_VIEW_ALL,
    CAP_GOLD_AUTHOR,
    CAP_GOLDS_CLONE,
    CAP_GOLDS_CURATE,
    CAP_GOLDS_VIEW,
    CAP_GOLDS_VIEW_ALL,
    CAP_INDEX_REBUILD,
    CAP_QUESTIONS_VIEW_ALL,
    CAP_RATE,
    CAP_REQUESTS_CONFIGURE,
    CAP_REQUESTS_DECIDE,
    CAP_REQUESTS_PURGE,
    CAP_REQUESTS_VIEW,
    CAP_SOURCES_CURATE,
    CAP_SOURCES_VIEW,
    CAP_USERS_ADD,
    CAP_USERS_CHANGE_ROLE,
    CAP_USERS_REMOVE,
    CAP_USERS_RENAME,
    CAP_USERS_VIEW,
    RESET_SENTINEL,
    ROLE_CAPABILITIES,
    append_role_row,
    capabilities_for,
    has_capability,
    is_valid_role,
    ordered_roles,
    overrides_from_rows,
    read_role_rows,
    require_capability,
    resolve_role,
    role_fingerprint,
    role_order,
)
from rulebook.store import list_domains  # noqa: E402
from rulebook.tokens import (  # noqa: E402
    mint_token,
    read_tokens_object,
    write_tokens_object,
)

app = FastAPI(title="rulebook", description="RAG over disc-domain rules.")

log = logging.getLogger(__name__)

# CORS — the Vite dev server runs on 5173 by default. In production you'd
# lock this down; for a local demo `*` is fine.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Invite-token gate. Off by default (RULEBOOK_DEMO_MODE unset/false)
# so local dev and any public deploy keep the current no-auth
# behaviour — the middleware is a complete pass-through in that
# case. When on, the settings object supplies both `demo_mode` and
# `invite_tokens` via the GuestAuthConfig Protocol; attribute access
# happens at request time so runtime mutations (tests, hot reload)
# take effect on the live app.
#
# welcome_html: the invite-only message, plus the join form when requests
# are open. It's rendered once, so its script asks /join/status.
#
# public_paths: the join endpoints (#347), for people with no invite. Keep
# these exact. A "/join/" entry would make every path under it public too.
app.add_middleware(
    InviteAuthMiddleware,
    config=settings,
    welcome_html=join_public.WELCOME_HTML,
    public_paths=["/join", "/join/status"],
)


class AskRequest(BaseModel):
    question: str = Field(..., min_length=1, description="Natural-language question about the rules.")
    domain: str | None = Field(
        default=None,
        description="Single-domain mode (e.g. 'ultimate'). Back-compat alias; "
                    "prefer `domains`. Takes precedence if set.",
    )
    domains: list[str] | None = Field(
        default=None,
        description="Cross-domain mode: retrieve from exactly this subset and let the "
                    "model compare. Empty/null (and no `domain`) = every domain in the index.",
    )
    k: int = Field(default=5, ge=1, le=20, description="Top-k retrieval (per domain in cross-domain mode).")


class RetrievedChunkOut(BaseModel):
    text: str
    source: str
    domain: str
    rule_id: str
    page_start: int
    page_end: int
    # None for a linked definition, which wasn't retrieved by similarity.
    distance: float | None
    # The term a linked definition defines (rulebook.definitions); None otherwise.
    defines: str | None = None


class AskResponse(BaseModel):
    qa_id: str = Field(..., description="Opaque id — pass this to POST /feedback to rate the answer.")
    question: str
    answer: str
    chunks: list[RetrievedChunkOut]
    input_tokens: int
    output_tokens: int
    model: str
    stop_reason: str = Field(..., description='"end_turn" if the model finished, "max_tokens" if truncated, etc.')
    unverified_citations: list[str] = Field(
        default_factory=list,
        description="Inline [domain rule_id] citations in the answer that match no retrieved chunk (#172) — surfaced so a hallucinated citation can't pass as verified.",
    )


class FeedbackRequest(BaseModel):
    qa_id: str = Field(..., description="The qa_id returned from a prior /ask response.")
    rating: int = Field(..., ge=1, le=5, description="1 (very wrong) to 5 (perfect).")
    tags: list[str] = Field(
        default_factory=list,
        description="Issue tags — small taxonomy chosen by the client; stored as-is.",
    )
    comment: str | None = Field(
        default=None,
        max_length=400,
        description="Optional note — what worked, what didn't. Capped short (400) to keep feedback terse; see rbac-capabilities.md.",
    )


class FeedbackResponse(BaseModel):
    ok: bool = True


class GoldRequest(BaseModel):
    qa_id: str = Field(..., description="The qa_id returned from a prior /ask response.")
    question: str = Field(..., min_length=1, description="Original question, duplicated for self-contained gold rows.")
    gold_answer: str = Field(..., min_length=1, max_length=20000, description="User-authored canonical answer, markdown.")


class GoldResponse(BaseModel):
    ok: bool = True


class AdminGoldRow(BaseModel):
    gold_id: str = Field(..., description="Stable id for this gold (legacy golds: == qa_id).")
    qa_id: str
    question: str
    gold_answer: str
    author: str | None = Field(default=None, description="Who authored this gold (recipient label).")
    is_own: bool = Field(..., description="Whether the current caller authored it — drives Edit vs Clone.")
    timestamp: str
    included: bool = Field(..., description="Whether this gold is included in the next index rebuild.")
    domains: list[str] = Field(
        default_factory=list,
        description="Domains this gold indexes into (#135) — persisted if stamped, else resolved live "
                    "(headings ▸ its question's frozen list ▸ legacy).",
    )


class AdminGoldListResponse(BaseModel):
    golds: list[AdminGoldRow]


class GoldCurationRequest(BaseModel):
    gold_id: str
    included: bool


class CloneGoldResponse(BaseModel):
    gold_id: str = Field(..., description="Id of the new gold, now owned by the caller.")
    ok: bool = True


class AuditRow(BaseModel):
    timestamp: str
    actor: str | None = None
    actor_fingerprint: str | None = Field(default=None, description="Actor's capability-set fingerprint at the time.")
    action: str = Field(..., description="The capability the write exercised, e.g. 'golds.curate'.")
    target: str | None = Field(default=None, description="Affected id — gold_id, source path, token…")
    detail: dict = Field(default_factory=dict, description="Before→after specifics.")


class AuditListResponse(BaseModel):
    audit: list[AuditRow]


class GoldCurationResponse(BaseModel):
    ok: bool = True


class AdminFeedbackRow(BaseModel):
    qa_id: str
    timestamp: str
    rating: int
    tags: list[str] = Field(default_factory=list)
    comment: str | None = None
    domains: list[str] = Field(
        default_factory=list,
        description="Domains the rated question ran against (#128), resolved from its qa_log row.",
    )
    question: str = Field(..., description="From qa_log; may be empty for orphan feedback rows.")
    has_gold: bool = Field(..., description="True if the user has authored a gold answer for this qa_id.")
    is_own: bool = Field(..., description="Whether the current caller authored it — gates inline Edit.")
    author: str | None = Field(default=None, description="Who left this feedback; shown to view-all readers (L5+).")


class AdminFeedbackListResponse(BaseModel):
    feedback: list[AdminFeedbackRow]


class AdminQuestionRow(BaseModel):
    qa_id: str
    question: str
    answer: str = Field(..., description="The stored answer, so you can revisit it.")
    domain: str | None = None
    domains: list[str] = Field(
        default_factory=list,
        description="Domains the query ran against (v4+ rows). Empty for older rows; "
                    "fall back to `domain` there.",
    )
    timestamp: str
    rating: int | None = Field(default=None, description="Your rating for this Q&A, if you gave one.")
    has_gold: bool = Field(..., description="True if you've authored a gold for this qa_id.")
    is_own: bool = Field(..., description="Whether the current caller asked it — gates the inline Add-gold action.")
    author: str | None = Field(default=None, description="Who asked; shown to view-all readers (L5+).")


class AdminQuestionListResponse(BaseModel):
    questions: list[AdminQuestionRow]


class AdminSourceRow(BaseModel):
    path: str = Field(..., description="Repo-relative posix path, e.g. 'rules/ultimate/strategy.md'.")
    domain: str
    size_bytes: int
    modified_at: str = Field(..., description="ISO 8601 UTC of the file's last mtime.")
    included: bool = Field(..., description="Whether this file is included in the next index rebuild.")


class AdminSourceListResponse(BaseModel):
    sources: list[AdminSourceRow]


class SourceCurationRequest(BaseModel):
    path: str = Field(..., description="Repo-relative posix path to include/exclude.")
    included: bool


class SourceCurationResponse(BaseModel):
    ok: bool = True


class RebuildIndexResponse(BaseModel):
    ok: bool
    duration_seconds: float
    stdout_tail: str = Field(..., description="Last few lines of build_index.py output — for the UI to show a build summary.")
    stderr_tail: str = Field(..., description="Last few lines of stderr if the build failed; empty on success.")


class ReloadLogsResponse(BaseModel):
    """Post-reload counts, so the caller can see the re-pull took effect (#165)."""
    questions: int
    feedback: int
    golds: int


class IndexInfoResponse(BaseModel):
    """Provenance of the live index, read from its manifest (all null before a
    stamped build exists)."""
    build_id: str | None = None
    built_at: str | None = None
    git_sha: str | None = None
    build_num: str | None = None
    count: int = 0
    dimension: int = 0
    domains: list[str] = Field(default_factory=list)
    gold_answers: int = 0
    gold_chunks: int = 0
    sources: list[dict] = Field(default_factory=list)
    golds: list[dict] = Field(default_factory=list)
    chunks_by_domain: dict[str, int] = Field(default_factory=dict)


class IndexBuildRow(BaseModel):
    build_id: str | None = None
    built_at: str | None = None
    git_sha: str | None = None
    build_num: str | None = None
    domains: list[str] = Field(default_factory=list, description="Domain(s) this build built (#128).")
    count: int = 0
    gold_answers: int = 0
    gold_chunks: int = 0
    sources: list[dict] = Field(default_factory=list)
    golds: list[dict] = Field(default_factory=list)


class IndexBuildsResponse(BaseModel):
    active_build_ids: list[str] = Field(
        default_factory=list,
        description="build_ids currently serving — one per built domain (#128). "
        "Each domain's index is live independently, so several builds are active at once.",
    )
    builds: list[IndexBuildRow] = Field(default_factory=list)


class DomainStatus(BaseModel):
    """Per-domain index status for the Indices tab (#128)."""
    slug: str
    display_name: str
    enabled: bool = Field(..., description="Registry enabled flag — disabled domains are hidden from the product.")
    built: bool = Field(..., description="Whether this domain has an index built.")
    chunks: int = Field(0, description="Chunk count in the built index (0 if unbuilt).")
    built_at: str | None = Field(default=None, description="ISO build time of this domain's index; null if unbuilt.")
    source_files: int = Field(0, description="Count of source files under rules/<domain>/.")


class DomainsResponse(BaseModel):
    domains: list[DomainStatus]


class MeResponse(BaseModel):
    recipient: str | None = Field(
        default=None,
        description="Guest label; null outside demo_mode / when unauthenticated.",
    )
    role: str = Field(..., description="Effective role — a descriptive id, suspended (no access) … superuser.")
    order: int = Field(..., description="Presentational sort order 0–8, for the role picker + badge. Not an authz rank.")
    fingerprint: str = Field(..., description="8-hex fingerprint of this role's capability set — changes iff its permissions change.")
    capabilities: list[str] = Field(
        default_factory=list,
        description="Sorted capability strings the effective role grants. The UI renders tabs/columns/buttons off these; the backend enforces them per-endpoint.",
    )
    allowed_domains: list[str] | None = Field(
        default=None,
        description="Domains this caller may ask against (#112); null = unrestricted (all, "
                    "including any added later). The picker filters to this set.",
    )
    demo_mode: bool = Field(..., description="Whether the invite gate is active.")


class RoleAssignmentOut(BaseModel):
    token: str
    role: str
    source: str = Field(..., description='"override" (roles.jsonl) or "seed" (env).')
    fingerprint: str = Field(..., description="8-hex fingerprint of the role's capability set.")


class AdminRolesResponse(BaseModel):
    roles: list[RoleAssignmentOut]
    ladder: list[str] = Field(..., description="Role tiers low→high.")


class RoleChangeRequest(BaseModel):
    token: str = Field(..., min_length=1, description="The guest token whose role is being set.")
    role: str = Field(..., description="One of the ladder tiers.")
    note: str | None = Field(default=None, max_length=2000, description="Optional audit note.")


class RoleChangeResponse(BaseModel):
    ok: bool = True
    token: str
    role: str = Field(..., description="Effective role after the change.")


class AllowedDomainsOut(BaseModel):
    token: str
    domains: list[str] | None = Field(
        default=None,
        description="Domains granted to this token; null = all (the '*' grant).",
    )
    source: str = Field(..., description='"override" (log) | "seed" (env) | "default".')


class AdminAllowedDomainsResponse(BaseModel):
    grants: list[AllowedDomainsOut]
    all_domains: list[str] = Field(
        ..., description="Every AVAILABLE domain (rules dirs ∪ registry ∪ built) — the grant menu (#128)."
    )
    built_domains: list[str] = Field(
        default_factory=list,
        description="Which of all_domains actually have an index built today (#128).",
    )
    default_domains: list[str] = Field(
        ..., description="The grant a new user gets by default (pre-checks the add-invite form)."
    )


class AllowedDomainsChangeRequest(BaseModel):
    token: str = Field(..., min_length=1, description="The guest token whose access is being set.")
    domains: list[str] = Field(
        ...,
        description="Exact domains to grant. [] revokes all; ['*'] grants all (incl. future).",
    )
    note: str | None = Field(default=None, max_length=2000, description="Optional audit note.")


class AllowedDomainsChangeResponse(BaseModel):
    ok: bool = True
    token: str
    domains: list[str] | None = Field(..., description="Effective allowlist after the change; null = all.")


class InviteTokenOut(BaseModel):
    token: str
    label: str = Field(..., description="Human-readable recipient label.")
    last_seen: str | None = Field(
        None,
        description="ISO timestamp of this user's most recent authenticated visit (/me) or question; null if never seen since tracking began.",
    )
    weekly_usd: float = Field(0.0, description="This user's spend this week (Mon-reset, USD).")
    weekly_tokens: int = Field(0, description="This user's input+output tokens this week (Mon-reset).")
    questions: int = Field(0, description="Lifetime count of questions this user has asked.")
    comments: int = Field(0, description="Lifetime count of answers this user has commented on.")
    golds: int = Field(0, description="Lifetime count of gold answers this user owns.")


class InviteTokensResponse(BaseModel):
    tokens: list[InviteTokenOut]


class AddInviteTokenRequest(BaseModel):
    label: str = Field(..., min_length=1, description="Recipient label, e.g. 'alice'.")
    token: str | None = Field(default=None, description="Optional explicit token; minted if omitted.")
    domains: list[str] | None = Field(
        default=None,
        description="Domains to grant the new user (#112), written as an explicit grant. "
                    "Omit to use the configured default (settings.default_allowed_domains).",
    )


class AddInviteTokenResponse(BaseModel):
    token: str
    label: str
    domains: list[str] = Field(
        default_factory=list, description="The explicit domain grant written for the new user."
    )


class RemoveInviteTokenResponse(BaseModel):
    ok: bool = True
    token: str
    label: str


class RenameInviteTokenRequest(BaseModel):
    label: str = Field(..., min_length=1, description="New recipient label for an existing token.")


class JoinStatusOut(BaseModel):
    open: bool = Field(..., description="Whether the public form accepts a request right now.")


class JoinSubmission(BaseModel):
    """What the public form sends. Anything else (`source`, `referred_by`) is ignored."""

    name: str
    email: str
    heard_about: str


class JoinSubmitted(BaseModel):
    """No request id: it doubles as a claim code in the iOS phase."""

    received: bool = True


class JoinRequestOut(BaseModel):
    id: str
    name: str
    email: str
    heard_about: str = Field(..., description='Answer to "How did you hear about Rulebook?".')
    created_at: str
    source: str = Field(..., description='"web" | "ios" | "referral".')
    referred_by: str | None = None
    status: str = Field(..., description='"pending" | "approved" | "declined".')
    decided_at: str | None = None
    decided_by: str | None = None
    invite_token: str | None = Field(default=None, description="The user created on approval.")
    granted_role: str | None = None
    granted_domains: list[str] | None = None


class JoinSettingsOut(BaseModel):
    mode: str = Field(..., description='"closed" | "referral-only" | "open".')
    pending_cap: int = Field(..., description="Public requests stop being accepted at this many pending.")
    default_role: str = Field(..., description="Role pre-filled on approval.")
    default_domains: list[str] = Field(..., description="Domains pre-filled on approval.")
    updated_at: str | None = None
    updated_by: str | None = None
    modes: list[str] = Field(default_factory=lambda: list(jr.MODES))
    accepting_public: bool = Field(..., description="Whether a public (web) request would be accepted now.")
    email_configured: bool = Field(..., description="Whether new-request emails can be sent.")


class JoinRequestsResponse(BaseModel):
    requests: list[JoinRequestOut]
    pending: int
    settings: JoinSettingsOut


class JoinSettingsUpdate(BaseModel):
    mode: str
    pending_cap: int
    default_role: str
    default_domains: list[str] = Field(..., min_length=1)


class ApproveJoinRequest(BaseModel):
    label: str | None = Field(default=None, description="User label; defaults to the request's name.")
    role: str | None = Field(default=None, description="Defaults to the join settings' default_role.")
    domains: list[str] | None = Field(default=None, description="Defaults to the join settings' default_domains.")


class ApproveJoinResponse(BaseModel):
    request: JoinRequestOut
    token: str
    label: str


class PurgeJoinResponse(BaseModel):
    purged: int


class TestEmailResponse(BaseModel):
    ok: bool = True
    to: str


class MetaResponse(BaseModel):
    domains: list[str]
    domain_labels: dict[str, str] = Field(
        default_factory=dict,
        description="Registry display names {slug: label} for the domains above (#113).",
    )
    domain_sources: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Registry source URLs {slug: [url, …]} — the authoritative documents each domain is built from, so the UI can link users to the real rules (#162). Empty list = none recorded.",
    )
    embedding_provider: str
    embedding_model: str
    claude_model: str
    build_sha: str = Field(..., description="Short git SHA at server start.")
    build_num: str = Field(..., description="Monotonic commit count (rev-list --count HEAD); '?' if unavailable.")
    build_dirty: bool = Field(..., description="True if the working tree had uncommitted changes at start.")
    started_at: str = Field(..., description="ISO 8601 UTC timestamp when the server process started.")


class DiagnosticsResponse(BaseModel):
    """Live runtime stats for the Diagnostics widget."""
    chunk_count: int
    dimension: int
    chunks_by_domain: dict[str, int]
    index_built_at: str | None = Field(
        default=None,
        description="ISO 8601 UTC mtime of the manifest.json; None if no index yet.",
    )
    gold_count: int = Field(..., description="Distinct qa_ids with a gold answer.")
    feedback_count: int = Field(..., description="Distinct qa_ids with any feedback.")
    source_file_count: int = Field(..., description="Files under rules/<domain>/ eligible for ingest.")


class UsageCaps(BaseModel):
    hourly_usd: float
    daily_usd: float
    weekly_usd: float
    per_token_usd: float


class UsageResponse(BaseModel):
    """Current CostCounter snapshot for the Usage widget."""
    hourly_usd: float
    daily_usd: float
    weekly_usd: float
    caps: UsageCaps
    caller_weekly_usd: float | None = Field(
        default=None,
        description="This caller's cumulative weekly spend against per_token_usd. Populated only when guest-auth identifies a caller (demo_mode=true + valid invite cookie); None otherwise.",
    )
    guardrails_enabled: bool = Field(
        ..., description="Whether the caps are actually being enforced (else the panel is informational only)."
    )
    per_provider_usd: dict[str, float] = Field(
        default_factory=dict,
        description="In-memory per-provider USD totals since the server started. Resets on restart.",
    )
    guest_recipient: str | None = Field(
        default=None,
        description="Human-readable label for the current invite token, if any. Powers the Demo widget's 'Signed in as ...' line.",
    )


@app.get("/meta", response_model=MetaResponse)
def meta() -> MetaResponse:
    """Small metadata endpoint the frontend hits on load — domains + models in use."""
    domains = list_domains(settings.resolved_index_path) or DEFAULT_DOMAINS
    # Registry is authoritative for identity + enabled (#113): drop domains the
    # registry disables before anything else sees them.
    domains = visible_domains(domains)
    # Scope the domain list to what the caller may ask against (#112), so a
    # restricted user's picker only offers their domains and they don't even
    # learn the others exist. None = unrestricted (public deploy / no identity).
    guest = get_current_guest()
    allowed = resolve_allowed_domains(guest.token if guest else None)
    if allowed is not None:
        domains = [s for s in domains if s in allowed]
    return MetaResponse(
        domains=domains,
        domain_labels=display_labels(domains),
        domain_sources=domain_sources(domains),
        embedding_provider=settings.embedding_provider,
        embedding_model=settings.embedding_model,
        claude_model=settings.claude_model,
        build_sha=BUILD_INFO.sha,
        build_num=BUILD_INFO.build_num,
        build_dirty=BUILD_INFO.dirty,
        started_at=BUILD_INFO.started_at,
    )


@app.get("/diagnostics", response_model=DiagnosticsResponse)
def diagnostics_endpoint() -> DiagnosticsResponse:
    """Live runtime stats for the Diagnostics widget.

    Reads index metadata, chunk log rows, and the source directory
    directly — no aggregation cache. Fast enough because the numbers
    are all small.
    """
    from datetime import datetime

    from rulebook.store import MANIFEST_FILE, domain_index_path, read_manifest
    from scripts.build_index import discover_sources

    index_path = settings.resolved_index_path

    # Aggregate across per-domain indices (#128): one manifest per built domain.
    chunk_count = 0
    dimension = 0
    chunks_by_domain: dict[str, int] = {}
    latest_mtime: float | None = None
    for domain in list_domains(index_path):
        dom_dir = domain_index_path(index_path, domain)
        manifest = read_manifest(dom_dir)
        chunk_count += int(manifest.get("count", 0))
        dimension = dimension or int(manifest.get("dimension", 0))
        chunks_by_domain[domain] = int(
            manifest.get("chunks_by_domain", {}).get(domain, manifest.get("count", 0))
        )
        mtime = (dom_dir / MANIFEST_FILE).stat().st_mtime
        latest_mtime = mtime if latest_mtime is None else max(latest_mtime, mtime)
    index_built_at = (
        datetime.fromtimestamp(latest_mtime, tz=UTC).isoformat(timespec="seconds")
        if latest_mtime is not None
        else None
    )

    gold_count = len(read_latest_golds())
    feedback_count = len(read_latest_feedback())
    source_file_count = len(
        discover_sources(settings.rules_dir, apply_curation=False)
    )

    return DiagnosticsResponse(
        chunk_count=chunk_count,
        dimension=dimension,
        chunks_by_domain=chunks_by_domain,
        index_built_at=index_built_at,
        gold_count=gold_count,
        feedback_count=feedback_count,
        source_file_count=source_file_count,
    )


@app.get("/usage", response_model=UsageResponse)
def usage_endpoint() -> UsageResponse:
    """Current spend snapshot from the llm-cost-governor CostCounter.

    Feeds the Usage floating widget. Passes the current guest's token
    (when demo_mode is on and the caller is identified) to
    snapshot_for(), so caller_weekly_usd populates against the
    per-guest weekly cap. Outside demo_mode / for unidentified
    callers, token is None and only the global windows are returned —
    same privacy boundary as before (no per-token detail leaks).
    """
    guest = get_current_guest()
    snap = app_state.cost_counter.snapshot_for(guest.token if guest else None)
    return UsageResponse(
        hourly_usd=snap["hourly_usd"],
        daily_usd=snap["daily_usd"],
        weekly_usd=snap["weekly_usd"],
        caps=UsageCaps(**snap["caps"]),
        caller_weekly_usd=snap.get("caller_weekly_usd"),
        guardrails_enabled=settings.guardrails_enabled,
        per_provider_usd=(app_state.provider_totals.snapshot() if app_state.provider_totals else {}),
        guest_recipient=(guest.recipient if guest else None),
    )


@app.exception_handler(app_state.RateLimitExceeded)
async def rate_limit_exceeded(_request, exc: app_state.RateLimitExceeded) -> JSONResponse:
    """Answer 429 when enforce_ip_rate_limit refuses a caller. Unhandled, it's a 500."""
    return JSONResponse(
        status_code=429,
        content={"detail": str(exc)},
        headers={"Retry-After": str(exc.retry_after)},
    )


@app.post(
    "/ask",
    response_model=AskResponse,
    dependencies=[
        Depends(app_state.enforce_ip_rate_limit),
        Depends(require_capability(CAP_ASK)),
    ],
)
def ask_endpoint(req: AskRequest) -> AskResponse:
    # Per-user domain access (#112): constrain the request to the caller's
    # allowlist BEFORE retrieval. The frontend already filters the picker, but
    # the boundary is enforced here regardless — a scoped caller must never
    # reach the unmasked global search. allowed=None means unrestricted.
    guest = get_current_guest()
    allowed = resolve_allowed_domains(guest.token if guest else None)
    call_domain, call_domains = req.domain, req.domains
    if allowed is not None:
        if req.domain is not None:
            if req.domain not in allowed:
                raise HTTPException(status_code=403, detail=f"domain '{req.domain}' not permitted")
        else:
            try:
                # Empty selection = "all I'm allowed" (a concrete list), never
                # the global all — so the domain=None search path stays unreached.
                call_domains = constrain_domains(req.domains, allowed)
            except PermissionError as e:
                raise HTTPException(status_code=403, detail=str(e)) from e

    try:
        result = ask(question=req.question, domain=call_domain, domains=call_domains, k=req.k)
    except RuntimeError as e:
        # e.g. "no index" — build_index.py hasn't been run yet
        raise HTTPException(status_code=503, detail=str(e)) from e

    qa_id = uuid.uuid4().hex
    chunks_out = [
        RetrievedChunkOut(
            text=c.text,
            source=c.source,
            domain=c.domain,
            rule_id=c.rule_id,
            page_start=c.page_start,
            page_end=c.page_end,
            distance=c.distance,
            defines=c.defines,
        )
        for c in result.chunks
    ]

    # Persist the full interaction so we can later mine downvoted answers
    # for corrections, upvoted ones for a "greatest hits" corpus, etc.
    # The exact domains this query ran against (post-allowlist constraint):
    # the effective subset, else the singular domain, else every domain.
    effective_domains = call_domains or (
        [call_domain] if call_domain else list_domains(settings.resolved_index_path)
    )
    log_qa(
        qa_id,
        question=result.question,
        domain=call_domain,
        domains=effective_domains,
        k=req.k,
        answer=result.answer,
        chunks=[asdict(c) for c in result.chunks],
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        model=settings.claude_model,
        stop_reason=result.stop_reason,
        author=(guest.recipient if guest else None),
    )

    # Engagement tally for the Users tab's "this week" column. USD is recorded
    # separately by the WindowedCapHook during generation; here we attribute
    # the raw token count to the caller. Updates last_seen too.
    if guest is not None and app_state.token_counter is not None:
        app_state.token_counter.record(
            result.input_tokens + result.output_tokens, token=guest.token
        )

    # #172: a citation that matches no retrieved chunk means the model cited a
    # passage it wasn't given (the goaltimate/poker hallucination). Surface it
    # rather than let it pass as verified; log for observability.
    if result.unverified_citations:
        log.warning(
            "ask %s: %d unverified citation(s) — %s",
            qa_id,
            len(result.unverified_citations),
            result.unverified_citations,
        )

    return AskResponse(
        qa_id=qa_id,
        question=result.question,
        answer=result.answer,
        chunks=chunks_out,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        model=settings.claude_model,
        stop_reason=result.stop_reason,
        unverified_citations=result.unverified_citations,
    )


@app.post(
    "/feedback",
    response_model=FeedbackResponse,
    dependencies=[Depends(require_capability(CAP_RATE))],
)
def feedback_endpoint(req: FeedbackRequest) -> FeedbackResponse:
    """Record a thumbs-up / thumbs-down on a prior answer.

    We don't validate that qa_id exists in the log — an unknown id just
    ends up as an orphan feedback row. That's fine for HITL work: the
    log is a data source to be joined and filtered, not a database with
    referential integrity to enforce.

    Partial permission (docs/rbac-capabilities.md §4): a bare rating is the
    casual tier (#1); issue *tags* need `feedback.tag` (also #1), a free-text
    *comment* needs `feedback.comment` (#2+). Enforced per-field so a lower rung
    can still tag without commenting.
    """
    guest = get_current_guest()
    if (req.tags or req.comment) and settings.demo_mode:
        role = resolve_role(guest.token if guest else None)
        if req.tags and not has_capability(role, CAP_FEEDBACK_TAG):
            raise HTTPException(
                status_code=403,
                detail="tags require the 'feedback.tag' capability; a bare rating is allowed",
            )
        if req.comment and not has_capability(role, CAP_FEEDBACK_COMMENT):
            raise HTTPException(
                status_code=403,
                detail="a comment requires the 'feedback.comment' capability; a rating (with tags) is allowed",
            )
    log_feedback(
        req.qa_id,
        rating=req.rating,
        comment=req.comment,
        tags=req.tags,
        author=(guest.recipient if guest else None),
    )
    return FeedbackResponse()


@app.post(
    "/gold",
    response_model=GoldResponse,
    dependencies=[Depends(require_capability(CAP_GOLD_AUTHOR))],
)
def gold_endpoint(req: GoldRequest) -> GoldResponse:
    """Author (or update) the caller's own gold for a qa_id.

    Ownership is intrinsic: this upserts the caller's *own* gold for the
    qa_id — it reuses their existing gold's id if they have one, else mints a
    new one, and never touches another author's gold. To fork someone else's
    gold, use POST /advanced/golds/{gold_id}/clone. Golds are picked up by
    scripts/build_index.py on the next rebuild.
    """
    guest = get_current_guest()
    author = guest.recipient if guest else None
    mine = next(
        (g for g in read_latest_golds() if g["qa_id"] == req.qa_id and g.get("author") == author),
        None,
    )
    gold_id = mine["gold_id"] if mine else uuid.uuid4().hex
    # Stamp the domains this gold applies to (#135), frozen from its originating
    # question's qa_log row — so a heading-less gold indexes only where it
    # belongs, not into every (growing) domain. Falls back to the legacy set for
    # an ambiguous pre-v4 "all" question.
    qa_row = next((r for r in read_qa_entries() if r["qa_id"] == req.qa_id), None)
    domains = (qa_row and _qa_domains(qa_row)) or list(settings.gold_legacy_domains)
    log_gold(
        req.qa_id,
        gold_id=gold_id,
        question=req.question,
        gold_answer=req.gold_answer,
        author=author,
        domains=domains,
    )
    return GoldResponse()


@app.get(
    "/me",
    response_model=MeResponse,
    dependencies=[Depends(require_capability(CAP_ASK))],
)
def me_endpoint() -> MeResponse:
    """Current guest's identity + effective role + capabilities — powers UI gating.

    Gated on `ask` (which every non-suspended role has), so a `suspended`
    guest gets 403 here — the frontend renders the suspended screen on that.
    Outside demo_mode there's no guest: recipient is null and role is the
    beginner default.
    """
    guest = get_current_guest()
    # "Last seen" (Option A): the frontend calls /me once per page load, so
    # touching the tally here (0 tokens) records a visit even for lurkers who
    # open their invite link but never ask — exactly who we want to spot.
    if guest is not None and app_state.token_counter is not None:
        app_state.token_counter.record(0, token=guest.token)
    role = resolve_role(guest.token if guest else None)
    return MeResponse(
        recipient=(guest.recipient if guest else None),
        role=role,
        order=role_order(role),
        fingerprint=role_fingerprint(role),
        capabilities=sorted(capabilities_for(role)),
        allowed_domains=resolve_allowed_domains(guest.token if guest else None),
        demo_mode=settings.demo_mode,
    )


def _require_gcs_for_roles() -> tuple[str, str]:
    if settings.state_backend_kind != "gcs" or not settings.gcs_state_bucket:
        raise HTTPException(
            status_code=400,
            detail="role changes require the gcs state backend (RULEBOOK_STATE_BACKEND=gcs).",
        )
    return settings.gcs_state_bucket, settings.roles_object


@app.get(
    "/advanced/roles",
    response_model=AdminRolesResponse,
    dependencies=[Depends(require_capability(CAP_USERS_VIEW))],
)
def admin_list_roles() -> AdminRolesResponse:
    """Merged role assignments (env seed ⊕ live roles.jsonl overrides)."""
    merged: dict[str, tuple[str, str]] = {
        tok: (role, "seed") for tok, role in settings.initial_roles.items()
    }
    if settings.state_backend_kind == "gcs" and settings.gcs_state_bucket:
        overrides = overrides_from_rows(
            read_role_rows(settings.gcs_state_bucket, settings.roles_object)
        )
        for tok, role in overrides.items():
            merged[tok] = (role, "override")
    rows = [
        RoleAssignmentOut(token=tok, role=role, source=src, fingerprint=role_fingerprint(role))
        for tok, (role, src) in sorted(merged.items())
    ]
    return AdminRolesResponse(roles=rows, ladder=list(ordered_roles()))


@app.post(
    "/advanced/roles",
    response_model=RoleChangeResponse,
    dependencies=[Depends(require_capability(CAP_USERS_CHANGE_ROLE))],
)
def admin_set_role(req: RoleChangeRequest) -> RoleChangeResponse:
    """Append a role change to roles.jsonl. Takes effect within the TTL."""
    if not is_valid_role(req.role):
        raise HTTPException(
            status_code=422,
            detail=f"invalid role '{req.role}'; one of {sorted(ROLE_CAPABILITIES)}",
        )
    bucket, obj = _require_gcs_for_roles()
    guest = get_current_guest()
    append_role_row(
        bucket,
        obj,
        {
            "v": 1,
            "timestamp": utc_now_iso(),
            "token": req.token,
            "role": req.role,
            "changed_by": (guest.recipient if guest else None),
            "note": req.note,
        },
    )
    _audit(CAP_USERS_CHANGE_ROLE, target=req.token, detail={"role": req.role})
    return RoleChangeResponse(token=req.token, role=req.role)


@app.post(
    "/advanced/roles/{token}/reset",
    response_model=RoleChangeResponse,
    dependencies=[Depends(require_capability(CAP_USERS_CHANGE_ROLE))],
)
def admin_reset_role(token: str) -> RoleChangeResponse:
    """Clear a token's override; role falls back to the env seed (or beginner)."""
    bucket, obj = _require_gcs_for_roles()
    guest = get_current_guest()
    append_role_row(
        bucket,
        obj,
        {
            "v": 1,
            "timestamp": utc_now_iso(),
            "token": token,
            "role": RESET_SENTINEL,
            "changed_by": (guest.recipient if guest else None),
            "note": None,
        },
    )
    _audit(CAP_USERS_CHANGE_ROLE, target=token, detail={"role": "reset"})
    return RoleChangeResponse(token=token, role=resolve_role(token))


def _require_gcs_for_allowed_domains() -> tuple[str, str]:
    if settings.state_backend_kind != "gcs" or not settings.gcs_state_bucket:
        raise HTTPException(
            status_code=400,
            detail="domain-access changes require the gcs state backend (RULEBOOK_STATE_BACKEND=gcs).",
        )
    return settings.gcs_state_bucket, settings.allowed_domains_object


def available_domains() -> list[str]:
    """Domains a user could be granted (#128) — the union of what has source
    files (``rules/<domain>/``), what the registry declares, and what's already
    built. Decouples 'grantable' from 'currently indexed', so a domain can be
    granted before its index is built (its rules dir / registry entry is enough).
    """
    from rulebook.registry import declared_domains
    from scripts.build_index import discover_sources

    dirs = {s.domain for s in discover_sources(settings.rules_dir, apply_curation=False)}
    built = set(list_domains(settings.resolved_index_path))
    return sorted(dirs | set(declared_domains()) | built)


@app.get(
    "/advanced/allowed-domains",
    response_model=AdminAllowedDomainsResponse,
    dependencies=[Depends(require_capability(CAP_USERS_VIEW))],
)
def admin_list_allowed_domains() -> AdminAllowedDomainsResponse:
    """Per-user domain allowlists (#112), one row per known user.

    Effective allowlist = override (allowed_domains.jsonl) ▸ seed (env) ▸
    default. Enumerates every invite token plus any token carrying an explicit
    grant, so the Users tab has a row to edit for each user. `all_domains` is the
    grantable menu — every AVAILABLE domain (#128), not just the built ones, so
    a domain can be granted before its index exists; `built_domains` marks which
    of those actually have an index today.
    """
    all_domains = available_domains()
    known: set[str] = set(settings.invite_tokens) | set(settings.initial_allowed_domains)
    overrides: dict[str, list[str] | str] = {}
    if settings.state_backend_kind == "gcs" and settings.gcs_state_bucket:
        overrides = grants_from_rows(
            read_allowed_domains_rows(settings.gcs_state_bucket, settings.allowed_domains_object)
        )
        known |= set(overrides)

    def _row(tok: str) -> AllowedDomainsOut:
        if tok in overrides:
            grant, source = overrides[tok], "override"
        elif tok in settings.initial_allowed_domains:
            grant, source = settings.initial_allowed_domains[tok], "seed"
        else:
            grant, source = list(settings.default_allowed_domains), "default"
        domains = None if grant == ALL_SENTINEL else list(grant)
        return AllowedDomainsOut(token=tok, domains=domains, source=source)

    return AdminAllowedDomainsResponse(
        grants=[_row(tok) for tok in sorted(known)],
        all_domains=all_domains,
        built_domains=list_domains(settings.resolved_index_path),
        default_domains=list(settings.default_allowed_domains),
    )


@app.post(
    "/advanced/allowed-domains",
    response_model=AllowedDomainsChangeResponse,
    dependencies=[Depends(require_capability(CAP_USERS_CHANGE_ROLE))],
)
def admin_set_allowed_domains(req: AllowedDomainsChangeRequest) -> AllowedDomainsChangeResponse:
    """Grant a token an exact domain allowlist. Takes effect within the TTL.

    Same capability as role assignment (#112). `['*']` stores the all-grant;
    otherwise every named domain must exist in the corpus (no granting a
    domain that isn't there).
    """
    bucket, obj = _require_gcs_for_allowed_domains()
    all_domains = set(available_domains())  # grantable = available, not just built (#128)
    if req.domains == [ALL_SENTINEL]:
        stored: list[str] | str = ALL_SENTINEL
    else:
        unknown = [s for s in req.domains if s not in all_domains]
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"unknown domain(s) {unknown}; one of {sorted(all_domains)}",
            )
        stored = list(req.domains)
    guest = get_current_guest()
    append_allowed_domains_row(
        bucket,
        obj,
        {
            "v": 1,
            "timestamp": utc_now_iso(),
            "token": req.token,
            "domains": stored,
            "changed_by": (guest.recipient if guest else None),
            "note": req.note,
        },
    )
    _audit(CAP_USERS_CHANGE_ROLE, target=req.token, detail={"domains": stored})
    return AllowedDomainsChangeResponse(
        token=req.token, domains=None if stored == ALL_SENTINEL else stored
    )


@app.post(
    "/advanced/allowed-domains/{token}/reset",
    response_model=AllowedDomainsChangeResponse,
    dependencies=[Depends(require_capability(CAP_USERS_CHANGE_ROLE))],
)
def admin_reset_allowed_domains(token: str) -> AllowedDomainsChangeResponse:
    """Clear a token's grant; allowlist falls back to the seed (or default)."""
    bucket, obj = _require_gcs_for_allowed_domains()
    guest = get_current_guest()
    append_allowed_domains_row(
        bucket,
        obj,
        {
            "v": 1,
            "timestamp": utc_now_iso(),
            "token": token,
            "domains": DOMAINS_RESET_SENTINEL,
            "changed_by": (guest.recipient if guest else None),
            "note": None,
        },
    )
    _audit(CAP_USERS_CHANGE_ROLE, target=token, detail={"domains": "reset"})
    return AllowedDomainsChangeResponse(token=token, domains=resolve_allowed_domains(token))


def _require_gcs_for_invite_tokens() -> tuple[str, str]:
    if settings.state_backend_kind != "gcs" or not settings.gcs_state_bucket:
        raise HTTPException(
            status_code=400,
            detail="invite-token management requires the gcs state backend.",
        )
    return settings.gcs_state_bucket, settings.invite_tokens_object


def _usage_by_token() -> dict[str, dict]:
    """Per-token engagement for the Users tab: this week's $ + tokens + last seen.

    This is a superuser-gated surface (the caller already sees every token),
    so keying by raw invite token here is acceptable — unlike the public
    /usage panel, which must never expose the per-token map.
    """
    per_usd: dict[str, float] = {}
    if app_state.cost_counter is not None:
        per_usd = app_state.cost_counter.current_usage().get("per_token", {})
    tok_table: dict[str, dict] = {}
    if app_state.token_counter is not None:
        tok_table = app_state.token_counter.to_dict().get("dimensions", {}).get("token", {})

    week = _week_of()
    out: dict[str, dict] = {}
    for tok in set(per_usd) | set(tok_table):
        stat = tok_table.get(tok, {})
        this_week = stat.get("week_of") == week
        out[tok] = {
            "weekly_usd": round(per_usd.get(tok, 0.0), 4),
            "weekly_tokens": int(stat.get("amount_cumulative_week", 0)) if this_week else 0,
            "last_seen": stat.get("last_seen"),
        }
    return out


@app.get(
    "/advanced/invite-tokens",
    response_model=InviteTokensResponse,
    dependencies=[Depends(require_capability(CAP_USERS_VIEW))],
)
def admin_list_invite_tokens() -> InviteTokensResponse:
    """Current GCS invite allowlist + per-user engagement. Powers the Users tab."""
    bucket, obj = _require_gcs_for_invite_tokens()
    tokens = read_tokens_object(bucket, obj)
    usage = _usage_by_token()
    # Activity counts key on the author *label*, not the token; join by label.
    questions = count_questions_by_author()
    comments = count_comments_by_author()
    golds = count_golds_by_author()
    return InviteTokensResponse(
        tokens=[
            InviteTokenOut(
                token=tok,
                label=label,
                last_seen=usage.get(tok, {}).get("last_seen"),
                weekly_usd=usage.get(tok, {}).get("weekly_usd", 0.0),
                weekly_tokens=usage.get(tok, {}).get("weekly_tokens", 0),
                questions=questions.get(label, 0),
                comments=comments.get(label, 0),
                golds=golds.get(label, 0),
            )
            for tok, label in sorted(tokens.items(), key=lambda kv: kv[1])
        ]
    )


@app.post(
    "/advanced/invite-tokens",
    response_model=AddInviteTokenResponse,
    dependencies=[Depends(require_capability(CAP_USERS_ADD))],
)
def admin_add_invite_token(req: AddInviteTokenRequest) -> AddInviteTokenResponse:
    """Create a user: mint (or accept) a token and add it to the allowlist.

    Takes effect within the token source's TTL — immediately on this
    instance (cache is dropped on write), within ~30s elsewhere.
    """
    bucket, obj = _require_gcs_for_invite_tokens()
    if req.token and req.token in read_tokens_object(bucket, obj):
        raise HTTPException(status_code=409, detail="token already exists.")
    # Assign domain access at creation (#112) — an EXPLICIT grant, not a
    # reliance on the resolver's default, so the new user's access is recorded
    # from day one. Default to the configured set; the creator can override.
    domains = req.domains if req.domains is not None else list(settings.default_allowed_domains)
    _check_grantable(domains)
    token = req.token or mint_token()
    _create_user(token, req.label, domains, note="assigned at user creation")
    _audit(CAP_USERS_ADD, target=token, detail={"label": req.label, "domains": domains})
    return AddInviteTokenResponse(token=token, label=req.label, domains=domains)


def _check_grantable(domains: list[str]) -> None:
    """422 unless every domain is available to grant (#128)."""
    all_domains = set(available_domains())  # grantable = available, not just built (#128)
    unknown = [s for s in domains if s not in all_domains]
    if unknown:
        raise HTTPException(
            status_code=422, detail=f"unknown domain(s) {unknown}; one of {sorted(all_domains)}"
        )


def _create_user(token: str, label: str, domains: list[str], *, note: str, role: str | None = None) -> None:
    """The one way to create a user: allowlist entry + explicit domain grant (+ role).

    Used by add-user and by approving a join request (#337). Callers validate
    first (`_check_grantable`, role validity) and audit after.
    """
    bucket, obj = _require_gcs_for_invite_tokens()
    tokens = read_tokens_object(bucket, obj)
    if token in tokens:
        raise HTTPException(status_code=409, detail="token already exists.")
    tokens[token] = label
    write_tokens_object(bucket, obj, tokens)
    guest = get_current_guest()
    changed_by = guest.recipient if guest else None
    append_allowed_domains_row(
        bucket,
        settings.allowed_domains_object,
        {
            "v": 1,
            "timestamp": utc_now_iso(),
            "token": token,
            "domains": domains,
            "changed_by": changed_by,
            "note": note,
        },
    )
    if role is not None:
        append_role_row(
            bucket,
            settings.roles_object,
            {
                "v": 1,
                "timestamp": utc_now_iso(),
                "token": token,
                "role": role,
                "changed_by": changed_by,
                "note": note,
            },
        )


@app.delete(
    "/advanced/invite-tokens/{token}",
    response_model=RemoveInviteTokenResponse,
    dependencies=[Depends(require_capability(CAP_USERS_REMOVE))],
)
def admin_remove_invite_token(token: str) -> RemoveInviteTokenResponse:
    """Remove a user from the allowlist (their cookie stops resolving).

    Note: this is hard removal. For a reversible, audit-preserving block,
    set the user's role to `suspended` via /advanced/roles instead.
    """
    bucket, obj = _require_gcs_for_invite_tokens()
    tokens = read_tokens_object(bucket, obj)
    if token not in tokens:
        raise HTTPException(status_code=404, detail="token not found.")
    label = tokens.pop(token)
    write_tokens_object(bucket, obj, tokens)
    _audit(CAP_USERS_REMOVE, target=token, detail={"label": label})
    return RemoveInviteTokenResponse(token=token, label=label)


@app.patch(
    "/advanced/invite-tokens/{token}",
    response_model=InviteTokenOut,
    dependencies=[Depends(require_capability(CAP_USERS_RENAME))],
)
def admin_rename_invite_token(token: str, req: RenameInviteTokenRequest) -> InviteTokenOut:
    """Rename a user's label, keeping the same token.

    The token (identity) is unchanged, so the person's access, cookie, and
    per-guest cost are unaffected — only the display label updates. Past log
    rows keep the old label (audit trail). To hand a token to a *different*
    person, remove it and mint a fresh one instead (see docs/demo-mode.md, #20).
    """
    bucket, obj = _require_gcs_for_invite_tokens()
    tokens = read_tokens_object(bucket, obj)
    if token not in tokens:
        raise HTTPException(status_code=404, detail="token not found.")
    tokens[token] = req.label
    write_tokens_object(bucket, obj, tokens)
    _audit(CAP_USERS_RENAME, target=token, detail={"label": req.label})
    return InviteTokenOut(token=token, label=req.label)


# ── Join requests (#337, #347) ────────────────────────────────────────────────
# The rules live in rulebook.join_requests, and the public endpoints' limits in
# rulebook.join_public.


def _join_store() -> jr.JoinStore:
    if settings.state_backend_kind != "gcs" or not settings.gcs_state_bucket:
        raise HTTPException(
            status_code=400,
            detail="join requests require the gcs state backend (RULEBOOK_STATE_BACKEND=gcs).",
        )
    return jr.GcsJoinStore(
        settings.gcs_state_bucket, settings.join_requests_prefix, settings.join_settings_object
    )


def _join_settings_out(js: jr.JoinSettings, pending: int) -> JoinSettingsOut:
    return JoinSettingsOut(
        mode=js.mode,
        pending_cap=js.pending_cap,
        default_role=js.default_role,
        default_domains=js.default_domains,
        updated_at=js.updated_at,
        updated_by=js.updated_by,
        accepting_public=jr.accepting(js, pending, jr.SOURCE_WEB),
        email_configured=email_configured(),
    )


# Public: the gate lets these two through with no invite (see public_paths).
# Never return counts, settings or request details from either.

# Held while checking the cap and saving, so two submissions at once can't both
# take the last place. Per process, which is enough at one instance; with more,
# the cap could be passed by one or two.
_join_submit_lock = threading.Lock()


def _public_join_open(store: jr.JoinStore) -> tuple[bool, int]:
    """(whether a public request would be accepted, how many are pending)."""
    js = jr.JoinSettings.from_raw(store.read_settings())
    if not jr.accepting(js, 0, jr.SOURCE_WEB):
        return False, 0  # off whatever the count, so don't read every request
    pending = jr.count_pending(store)
    return jr.accepting(js, pending, jr.SOURCE_WEB), pending


def _load_join_open() -> bool:
    try:
        store = _join_store()
    except HTTPException:
        return False  # no state bucket to keep requests in (local dev)
    return _public_join_open(store)[0]


@app.get(
    "/join/status",
    response_model=JoinStatusOut,
    dependencies=[Depends(join_public.limit_status)],
)
def join_status() -> JoinStatusOut:
    """Whether the public join form is open. Cached for a few seconds."""
    return JoinStatusOut(open=join_public.status_cache.get(_load_join_open))


@app.post("/join", response_model=JoinSubmitted, status_code=202)
async def join_submit(request: Request) -> JoinSubmitted:
    """Save a join request. It's only a record: no account exists until it's approved."""
    body = await join_public.read_submission(request)
    try:
        submission = JoinSubmission.model_validate_json(body)
    except ValidationError:
        raise HTTPException(
            status_code=422, detail="name, email and heard_about are required."
        ) from None
    await run_in_threadpool(_save_join_request, submission)
    return JoinSubmitted()


def _save_join_request(submission: JoinSubmission) -> None:
    try:
        record = jr.new_request(
            name=submission.name,
            email=submission.email,
            heard_about=submission.heard_about,
            source=jr.SOURCE_WEB,
        )
    except jr.JoinRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    closed = HTTPException(status_code=403, detail="Join requests are closed right now.")
    try:
        store = _join_store()
    except HTTPException:
        raise closed from None  # no state bucket to keep requests in (local dev)
    try:
        with _join_submit_lock:
            is_open, pending = _public_join_open(store)
            if is_open:
                store.put(record, version=0)
    except Exception:  # noqa: BLE001 — a visitor gets a plain message, not our error
        log.exception("join: couldn't save a request")
        raise HTTPException(
            status_code=503, detail="Your request couldn't be saved. Please try again later."
        ) from None
    join_public.status_cache.clear()
    if not is_open:
        raise closed
    # Before responding, not after: Cloud Run may pause the CPU once the
    # response is sent. Never raises, and gives up quickly on a slow server.
    notify_join_request(record, pending + 1)


def _check_approval_role(role: str) -> None:
    if not is_valid_role(role) or role == "suspended":
        raise HTTPException(
            status_code=422,
            detail=f"invalid role '{role}'; one of {[r for r in ordered_roles() if r != 'suspended']}",
        )


@app.get(
    "/advanced/join-requests",
    response_model=JoinRequestsResponse,
    dependencies=[Depends(require_capability(CAP_REQUESTS_VIEW))],
)
def admin_list_join_requests() -> JoinRequestsResponse:
    """Every request (pending first, newest first) plus the live join settings."""
    store = _join_store()
    rows = jr.list_requests(store)
    pending = sum(1 for r in rows if r.get("status") == jr.STATUS_PENDING)
    js = jr.JoinSettings.from_raw(store.read_settings())
    return JoinRequestsResponse(
        requests=[JoinRequestOut(**r) for r in rows],
        pending=pending,
        settings=_join_settings_out(js, pending),
    )


@app.post(
    "/advanced/join-requests/purge",
    response_model=PurgeJoinResponse,
    dependencies=[Depends(require_capability(CAP_REQUESTS_PURGE))],
)
def admin_purge_join_requests() -> PurgeJoinResponse:
    """Permanently delete every DECLINED request, and the emails they hold.

    Approved and pending requests are untouched. Can't be undone; the audit
    row records only how many went, not who.
    """
    purged = jr.purge_declined(_join_store())
    _audit(CAP_REQUESTS_PURGE, detail={"purged": purged})
    return PurgeJoinResponse(purged=purged)


@app.post(
    "/advanced/join-requests/{request_id}/approve",
    response_model=ApproveJoinResponse,
    dependencies=[Depends(require_capability(CAP_REQUESTS_DECIDE))],
)
def admin_approve_join_request(request_id: str, req: ApproveJoinRequest) -> ApproveJoinResponse:
    """Approve: create the user (token + role + domains) and mark the request approved.

    Role and domains default to the join settings. The request is claimed
    first (a versioned write), so two approvals of one request can't both
    create a user; if creating the user then fails, the claim is undone.
    """
    store = _join_store()
    try:
        record, version = jr.claim_pending(store, request_id)
    except jr.NotFound:
        raise HTTPException(status_code=404, detail="join request not found.") from None
    except jr.NotPending as exc:
        raise HTTPException(status_code=409, detail=f"join request already {exc}.") from None
    js = jr.JoinSettings.from_raw(store.read_settings())
    role = req.role or js.default_role
    domains = req.domains if req.domains is not None else list(js.default_domains)
    label = " ".join((req.label or record["name"]).split())
    if not label:
        raise HTTPException(status_code=422, detail="label is required.")
    _check_approval_role(role)
    _check_grantable(domains)
    bucket, obj = _require_gcs_for_invite_tokens()
    if label in read_tokens_object(bucket, obj).values():
        raise HTTPException(status_code=409, detail=f"a user labelled {label!r} already exists; pick another label.")

    guest = get_current_guest()
    token = mint_token()
    try:
        approved, new_version = jr.decide(
            store, record, version,
            status=jr.STATUS_APPROVED,
            decided_by=(guest.recipient if guest else None),
            invite_token=token, granted_role=role, granted_domains=domains,
        )
    except jr.Conflict:
        raise HTTPException(status_code=409, detail="join request changed; reload and try again.") from None
    try:
        _create_user(token, label, domains, role=role, note=f"approved join request {request_id}")
    except Exception:
        try:  # undo the claim so the request can be approved again
            store.put(record, version=new_version)
        except Exception:  # noqa: BLE001 — report the original failure, not this one
            log.exception("join: failed to revert request %s to pending", request_id)
        raise
    join_public.status_cache.clear()
    _audit(
        CAP_REQUESTS_DECIDE,
        target=request_id,
        detail={"decision": "approved", "token": token, "label": label, "role": role, "domains": domains},
    )
    return ApproveJoinResponse(request=JoinRequestOut(**approved), token=token, label=label)


@app.post(
    "/advanced/join-requests/{request_id}/decline",
    response_model=JoinRequestOut,
    dependencies=[Depends(require_capability(CAP_REQUESTS_DECIDE))],
)
def admin_decline_join_request(request_id: str) -> JoinRequestOut:
    """Decline: the record is kept (audit) until a purge removes it."""
    store = _join_store()
    guest = get_current_guest()
    try:
        record, version = jr.claim_pending(store, request_id)
        declined, _ = jr.decide(
            store, record, version,
            status=jr.STATUS_DECLINED,
            decided_by=(guest.recipient if guest else None),
        )
    except jr.NotFound:
        raise HTTPException(status_code=404, detail="join request not found.") from None
    except jr.NotPending as exc:
        raise HTTPException(status_code=409, detail=f"join request already {exc}.") from None
    except jr.Conflict:
        raise HTTPException(status_code=409, detail="join request changed; reload and try again.") from None
    join_public.status_cache.clear()
    _audit(CAP_REQUESTS_DECIDE, target=request_id, detail={"decision": "declined"})
    return JoinRequestOut(**declined)


@app.get(
    "/advanced/join-settings",
    response_model=JoinSettingsOut,
    dependencies=[Depends(require_capability(CAP_REQUESTS_VIEW))],
)
def admin_get_join_settings() -> JoinSettingsOut:
    store = _join_store()
    return _join_settings_out(jr.JoinSettings.from_raw(store.read_settings()), jr.count_pending(store))


@app.put(
    "/advanced/join-settings",
    response_model=JoinSettingsOut,
    dependencies=[Depends(require_capability(CAP_REQUESTS_CONFIGURE))],
)
def admin_set_join_settings(req: JoinSettingsUpdate) -> JoinSettingsOut:
    """Replace the live join settings. Reaches every instance on its next read."""
    try:
        jr.validate_settings(req.mode, req.pending_cap)
    except jr.JoinRequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    _check_approval_role(req.default_role)
    _check_grantable(req.default_domains)
    store = _join_store()
    guest = get_current_guest()
    js = jr.JoinSettings(
        mode=req.mode,
        pending_cap=req.pending_cap,
        default_role=req.default_role,
        default_domains=list(req.default_domains),
        updated_at=utc_now_iso(),
        updated_by=(guest.recipient if guest else None),
    )
    store.write_settings(js.to_raw())
    join_public.status_cache.clear()
    _audit(
        CAP_REQUESTS_CONFIGURE,
        detail={k: v for k, v in js.to_raw().items() if k not in ("updated_at", "updated_by")},
    )
    return _join_settings_out(js, jr.count_pending(store))


@app.post(
    "/advanced/join-settings/test-email",
    response_model=TestEmailResponse,
    dependencies=[Depends(require_capability(CAP_REQUESTS_CONFIGURE))],
)
def admin_test_email() -> TestEmailResponse:
    """Send a test message to the new-request recipient, to check the SMTP setup."""
    to = notify_recipient()
    if not email_configured() or not to:
        raise HTTPException(
            status_code=400,
            detail="email is not configured (RULEBOOK_SMTP_USER / RULEBOOK_SMTP_PASSWORD).",
        )
    try:
        send_email(
            to=to,
            subject="Rulebook test email",
            body="This is a test from Rulebook's Users tab. New join requests will be emailed here.\n",
        )
    except Exception as exc:  # noqa: BLE001 — surface the SMTP error to the operator
        log.exception("test email failed")
        raise HTTPException(status_code=502, detail=f"sending failed: {type(exc).__name__}: {exc}") from None
    return TestEmailResponse(to=to)


def _view_scope(view_all_cap: str) -> tuple[bool, str | None]:
    """Self/all scoping for an Advanced list (docs/rbac-capabilities.md §5).

    Returns (see_all, author): with the `.all` capability the caller sees
    everyone's rows (True, None); otherwise only their own, matched on the
    author label stored with each row (False, <recipient>).
    """
    guest = get_current_guest()
    role = resolve_role(guest.token if guest else None)
    if has_capability(role, view_all_cap):
        return True, None
    return False, (guest.recipient if guest else None)


# Domain scoping for admin views & actions (#156). Roles with CAP_DOMAINS_UNSCOPED
# (Admin/Superuser) see/act across every domain; Reviewer/Director are confined to
# their allowed_domains. An unrestricted ("*") allowlist also resolves to "all", so
# an ungranted admin keeps today's see-everything behavior — scoping only bites once
# a concrete allowlist is set.


def _admin_domain_scope() -> set[str] | None:
    """Domains the caller may see/act on in admin views; None = all domains."""
    guest = get_current_guest()
    role = resolve_role(guest.token if guest else None)
    if has_capability(role, CAP_DOMAINS_UNSCOPED):
        return None
    allowed = resolve_allowed_domains(guest.token if guest else None)
    return None if allowed is None else set(allowed)


def _in_scope(scope: set[str] | None, domains: list[str]) -> bool:
    """Visible when unscoped (None) or the row intersects the caller's scope —
    a multi-domain row shows if ANY of its domains is in scope."""
    return scope is None or any(d in scope for d in domains)


def _require_domain_in_scope(scope: set[str] | None, domain: str) -> None:
    """403 if a scoped caller tries to act on a domain outside their scope."""
    if scope is not None and domain not in scope:
        raise HTTPException(
            status_code=403,
            detail=f"domain '{domain}' is outside your assigned domains.",
        )


def _gold_row_domains(g: dict) -> list[str]:
    """Effective domains of a raw gold row — same resolution the golds list uses
    (persisted `domains` ▸ headings ▸ qa row ▸ legacy), for scope guards (#156)."""
    qa_index = {r["qa_id"]: r for r in read_qa_entries()}
    known = set(list_domains(settings.resolved_index_path)) | set(settings.gold_legacy_domains)
    return gold_target_domains(g, qa_index, legacy=settings.gold_legacy_domains, known=known)


def _audit(action: str, *, target: str | None = None, detail: dict | None = None) -> None:
    """Record a shared-state mutation to the audit trail (§5). Call AFTER the
    write succeeds so only committed actions are logged."""
    guest = get_current_guest()
    role = resolve_role(guest.token if guest else None)
    log_audit(
        actor=(guest.recipient if guest else None),
        action=action,
        target=target,
        detail=detail,
        actor_fingerprint=role_fingerprint(role),
    )


@app.get("/advanced/golds", response_model=AdminGoldListResponse, dependencies=[Depends(require_capability(CAP_GOLDS_VIEW))])
def admin_list_golds() -> AdminGoldListResponse:
    """Merged view of gold.jsonl + gold_curation.jsonl.

    Latest gold per qa_id joined with latest curation decision (default
    included=True when no curation row exists). Self-scoped without
    `golds.view.all`: the caller sees only golds they authored.
    """
    curation = read_latest_curation()
    guest = get_current_guest()
    me_author = guest.recipient if guest else None
    see_all = has_capability(resolve_role(guest.token if guest else None), CAP_GOLDS_VIEW_ALL)
    golds = read_latest_golds()
    if not see_all:
        golds = [g for g in golds if g.get("author") == me_author]
    # Effective domains per gold (#135): the persisted `domains`, else resolved
    # live (headings ▸ the question's frozen qa_log list ▸ legacy) — so the
    # Golds tab shows attribution even before the backfill stamps it.
    qa_index = {r["qa_id"]: r for r in read_qa_entries()}
    known = set(list_domains(settings.resolved_index_path)) | set(settings.gold_legacy_domains)
    rows = [
        AdminGoldRow(
            gold_id=g["gold_id"],
            qa_id=g["qa_id"],
            question=g["question"],
            gold_answer=g["gold_answer"],
            author=g.get("author"),
            is_own=g.get("author") == me_author,
            timestamp=g["timestamp"],
            included=curation.get(g["gold_id"], True),
            domains=gold_target_domains(
                g, qa_index, legacy=settings.gold_legacy_domains, known=known
            ),
        )
        for g in golds
    ]
    scope = _admin_domain_scope()  # #156: Reviewer/Director see only their domains
    rows = [r for r in rows if _in_scope(scope, r.domains)]
    return AdminGoldListResponse(golds=rows)


@app.post("/advanced/gold-curation", response_model=GoldCurationResponse, dependencies=[Depends(require_capability(CAP_GOLDS_CURATE))])
def admin_set_gold_curation(req: GoldCurationRequest) -> GoldCurationResponse:
    """Toggle whether a specific gold is included in the next index rebuild."""
    scope = _admin_domain_scope()  # #156: only curate golds in your domains
    if scope is not None:
        g = next((x for x in read_latest_golds() if x["gold_id"] == req.gold_id), None)
        if g is None:
            raise HTTPException(status_code=404, detail="gold not found.")
        if not _in_scope(scope, _gold_row_domains(g)):
            raise HTTPException(status_code=403, detail="this gold is outside your assigned domains.")
    log_gold_curation(req.gold_id, included=req.included)
    _audit(CAP_GOLDS_CURATE, target=req.gold_id, detail={"included": req.included})
    return GoldCurationResponse()


@app.post(
    "/advanced/golds/{gold_id}/clone",
    response_model=CloneGoldResponse,
    dependencies=[Depends(require_capability(CAP_GOLDS_CLONE))],
)
def admin_clone_gold(gold_id: str) -> CloneGoldResponse:
    """Fork a gold into a new one owned by the caller (docs/rbac-capabilities.md §5).

    Nothing is edited in place — the source gold is untouched; the caller gets
    their own copy (same qa_id + question + text, new id, author = caller),
    which they can then edit as their own. This is how #6 (operator) acts on
    another user's gold: clone, then edit the clone.
    """
    src = next((g for g in read_latest_golds() if g["gold_id"] == gold_id), None)
    if src is None:
        raise HTTPException(status_code=404, detail="gold not found.")
    scope = _admin_domain_scope()  # #156: only clone golds in your domains
    if not _in_scope(scope, _gold_row_domains(src)):
        raise HTTPException(status_code=403, detail="this gold is outside your assigned domains.")
    guest = get_current_guest()
    new_id = uuid.uuid4().hex
    log_gold(
        src["qa_id"],
        gold_id=new_id,
        question=src["question"],
        gold_answer=src["gold_answer"],
        author=(guest.recipient if guest else None),
        domains=src.get("domains"),  # carry the source gold's domain attribution (#135)
    )
    _audit(CAP_GOLDS_CLONE, target=gold_id, detail={"new_gold_id": new_id})
    return CloneGoldResponse(gold_id=new_id)


@app.get(
    "/advanced/audit",
    response_model=AuditListResponse,
    dependencies=[Depends(require_capability(CAP_ATTRIBUTION_VIEW))],
)
def admin_list_audit(limit: int = 200) -> AuditListResponse:
    """Recent shared-state mutations, newest-first.

    Gated on `attribution.view` (level 6+): seeing who did what is the same
    trust tier as seeing who authored what (the §5 attribution wall).
    """
    rows = [
        AuditRow(
            timestamp=r["timestamp"],
            actor=r.get("actor"),
            actor_fingerprint=r.get("actor_fingerprint"),
            action=r["action"],
            target=r.get("target"),
            detail=r.get("detail") or {},
        )
        for r in read_audit(limit=limit)
    ]
    return AuditListResponse(audit=rows)


def _effective_domains(qa_row: dict | None, legacy: list[str]) -> list[str]:
    """Domains a question ran against, always populated: the frozen `domains`
    list ▸ a single `domain` ▸ the legacy set (what an old, unrecorded "all"
    meant). Back-compat (#113): older rows key on `sport`/`sports`."""
    if qa_row:
        recorded = qa_row.get("domains") or qa_row.get("sports")
        if recorded:
            return list(recorded)
        single = qa_row.get("domain") or qa_row.get("sport")
        if single:
            return [single]
    return list(legacy)


@app.get("/advanced/feedback", response_model=AdminFeedbackListResponse, dependencies=[Depends(require_capability(CAP_FEEDBACK_VIEW))])
def admin_list_feedback() -> AdminFeedbackListResponse:
    """List the latest feedback event per qa_id, sorted newest-first.

    Joins with qa_log for the question text and with the gold log so the
    UI can flag which rated answers already have a curator-authored
    correction. Legacy v1 (binary up/down) feedback rows are filtered
    out — they don't have tag/comment fields and would render as noise.
    Self-scoped without `feedback.view.all`: the caller sees only feedback
    they authored.
    """
    questions = read_qa_questions()
    qa_index = {r["qa_id"]: r for r in read_qa_entries()}
    legacy = settings.gold_legacy_domains
    gold_qa_ids = {g["qa_id"] for g in read_latest_golds()}

    see_all, author = _view_scope(CAP_FEEDBACK_VIEW_ALL)
    # is_own compares against the caller's own label regardless of scope — a
    # view-all reader still only gets Edit on the rows they authored.
    guest = get_current_guest()
    me_author = guest.recipient if guest else None
    scope = _admin_domain_scope()  # #156
    rows: list[AdminFeedbackRow] = []
    for r in read_latest_feedback():
        if not see_all and r.get("author") != author:
            continue
        domains = _effective_domains(qa_index.get(r["qa_id"]), legacy)
        if not _in_scope(scope, domains):
            continue
        rows.append(
            AdminFeedbackRow(
                qa_id=r["qa_id"],
                timestamp=r["timestamp"],
                rating=int(r["rating"]),
                tags=list(r.get("tags") or []),
                comment=r.get("comment"),
                domains=domains,
                question=questions.get(r["qa_id"], ""),
                has_gold=r["qa_id"] in gold_qa_ids,
                is_own=r.get("author") == me_author,
                author=r.get("author"),
            )
        )
    return AdminFeedbackListResponse(feedback=rows)


@app.get("/advanced/questions", response_model=AdminQuestionListResponse, dependencies=[Depends(require_capability(CAP_ACTIVITY_VIEW))])
def admin_list_questions() -> AdminQuestionListResponse:
    """Asked questions, newest-first — the "my questions" history (#51).

    Self-scoped by default (`activity.view`, beginner+): you see only the
    questions you asked. With `questions.view.all` (Reviewer, level 5+) you
    see everyone's, each stamped with its author — the same self→all slice the
    feedback/gold lists use, and the tier where row authorship becomes visible.

    The rating / has_gold flags are the *caller's own* action status (have I
    rated / golded this), so `is_own` also gates the inline Add-gold action to
    your own questions.
    """
    see_all, _ = _view_scope(CAP_QUESTIONS_VIEW_ALL)
    guest = get_current_guest()
    me_author = guest.recipient if guest else None
    my_ratings = {
        f["qa_id"]: int(f["rating"])
        for f in read_latest_feedback()
        if f.get("author") == me_author
    }
    my_golds = {g["qa_id"] for g in read_latest_golds() if g.get("author") == me_author}
    legacy = settings.gold_legacy_domains  # what an old, unrecorded "all" meant
    scope = _admin_domain_scope()  # #156
    rows = [
        AdminQuestionRow(
            qa_id=r["qa_id"],
            question=r.get("question", ""),
            answer=r.get("answer", ""),
            domain=r.get("domain") or r.get("sport"),
            domains=_effective_domains(r, legacy),
            timestamp=r["timestamp"],
            rating=my_ratings.get(r["qa_id"]),
            has_gold=r["qa_id"] in my_golds,
            is_own=r.get("author") == me_author,
            author=r.get("author"),
        )
        for r in read_qa_entries()
        if (see_all or r.get("author") == me_author)
        and _in_scope(scope, _effective_domains(r, legacy))
    ]
    return AdminQuestionListResponse(questions=rows)


@app.get("/advanced/sources", response_model=AdminSourceListResponse, dependencies=[Depends(require_capability(CAP_SOURCES_VIEW))])
def admin_list_sources() -> AdminSourceListResponse:
    """List every source file under rules/<domain>/ with its inclusion state.

    Passes apply_curation=False to discover_sources so both included AND
    excluded files show up in the admin table — the exclusion is
    surfaced via the ``included`` field so the UI can render a toggle.
    """
    from datetime import datetime

    from scripts.build_index import discover_sources

    rules_root = settings.rules_dir
    curation = read_latest_source_curation()
    scope = _admin_domain_scope()  # #156

    rows: list[AdminSourceRow] = []
    for src in discover_sources(rules_root, apply_curation=False):
        if not _in_scope(scope, [src.domain]):
            continue
        # Identity is "rules/<domain>/<file>" (or rules/<game>/<edition>/<file>
        # for an edition) — kept stable (independent of
        # where rules_dir resolves) so source-curation keys keep matching.
        rel = (Path("rules") / src.path.relative_to(rules_root)).as_posix()
        st = src.path.stat()
        rows.append(
            AdminSourceRow(
                path=rel,
                domain=src.domain,
                size_bytes=st.st_size,
                modified_at=datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(timespec="seconds"),
                included=curation.get(rel, True),
            )
        )
    return AdminSourceListResponse(sources=rows)


def _source_path_domain(rel: str) -> str:
    """The slug that owns a "rules/…/<file>" curation path ("" if none).

    Nested editions (rules/<game>/<edition>/<file>) and moved folders mean the
    path's second segment is not necessarily the slug, so ask discovery; a path
    discovery doesn't know (e.g. a file not synced here) falls back to the
    flat-layout reading, rules/<slug>/<file>.
    """
    from scripts.build_index import discover_sources

    root = settings.rules_dir
    for src in discover_sources(root, apply_curation=False):
        if (Path("rules") / src.path.relative_to(root)).as_posix() == rel:
            return src.domain
    parts = rel.split("/")
    return parts[1] if len(parts) == 3 and parts[0] == "rules" else ""


@app.post("/advanced/source-curation", response_model=SourceCurationResponse, dependencies=[Depends(require_capability(CAP_SOURCES_CURATE))])
def admin_set_source_curation(req: SourceCurationRequest) -> SourceCurationResponse:
    """Toggle whether a source file is included in the next index rebuild."""
    scope = _admin_domain_scope()  # #156
    if scope is not None:
        _require_domain_in_scope(scope, _source_path_domain(req.path))
    log_source_curation(req.path, included=req.included)
    _audit(CAP_SOURCES_CURATE, target=req.path, detail={"included": req.included})
    return SourceCurationResponse()


@app.post("/advanced/rebuild-index", response_model=RebuildIndexResponse, dependencies=[Depends(require_capability(CAP_INDEX_REBUILD))])
def admin_rebuild_index(domain: str | None = None) -> RebuildIndexResponse:
    """Run scripts/build_index.py synchronously and return its outcome.

    Pass ``?domain=<slug>`` to rebuild just one domain's index (#128) —
    re-embeds only that domain, so the Indices tab can target a single-domain
    change instead of re-embedding the whole corpus. Omit it to rebuild every
    domain.

    Blocks while the build runs — typically 15s but occasionally 60-90s
    when Voyage is slow to respond. The 300s subprocess timeout is a
    backstop against a truly stuck rebuild, not a normal ceiling.
    Client-side UI should disable the trigger button until this returns.

    Concurrent /ask requests during a rebuild will read the store file
    mid-write in the worst case; on a single-user local tool that race
    is vanishingly unlikely — noted as a real concern only if this
    ever goes multi-user.
    """
    # #156: a specific domain must be in the caller's scope; "rebuild all" (no
    # domain) means the whole corpus for an unscoped caller (Admin/Superuser),
    # or just the caller's in-scope domains for a scoped Reviewer/Director — so
    # "all" reads as "all of *your* domains", never everything and never a 403.
    scope = _admin_domain_scope()
    if domain is not None:
        _require_domain_in_scope(scope, domain)
        targets: list[str] | None = [domain]
    elif scope is None:
        targets = None  # unscoped: a single build over every domain
    else:
        targets = sorted(d for d in available_domains() if d in scope)
        if not targets:
            raise HTTPException(status_code=400, detail="No domains in your assigned set to rebuild.")

    # api/main.py lives at <root>/api/main.py in both the repo and the /app
    # image, so derive the app root from __file__. settings.repo_root can't be
    # used here: once rulebook is pip-installed it resolves to a site-packages
    # ancestor (/opt/venv/…), where scripts/ doesn't exist — the rebuild button
    # failed with "can't open …/scripts/build_index.py".
    app_root = Path(__file__).resolve().parent.parent
    script = str(app_root / "scripts" / "build_index.py")

    def _run(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, cwd=str(app_root), capture_output=True, text=True, timeout=300)

    def _tail(s: str, lines: int = 20) -> str:
        return "\n".join(s.strip().splitlines()[-lines:])

    # #170: the rebuild subprocess reads the PDFs from settings.rules_dir, which
    # on a hosted deploy is a writable dir populated from GCS (not baked into
    # the image). Re-sync first so the rebuild uses the current corpus. No-op in
    # local dev, where rules_dir already points at the repo's rules/.
    sync_rules_from_gcs()

    started = time.monotonic()
    if targets is None:
        procs = [_run([sys.executable, script])]
    else:
        procs = [_run([sys.executable, script, "--domain", d]) for d in targets]
    elapsed = time.monotonic() - started

    ok = all(p.returncode == 0 for p in procs)
    _audit(
        CAP_INDEX_REBUILD,
        detail={"ok": ok, "duration_seconds": round(elapsed, 2), "domains": targets},
    )
    return RebuildIndexResponse(
        ok=ok,
        duration_seconds=round(elapsed, 2),
        stdout_tail="\n".join(_tail(p.stdout) for p in procs),
        stderr_tail="\n".join(_tail(p.stderr) for p in procs if p.returncode != 0),
    )


@app.post(
    "/advanced/reload-logs",
    response_model=ReloadLogsResponse,
    dependencies=[Depends(require_capability(CAP_INDEX_REBUILD))],
)
def admin_reload_logs() -> ReloadLogsResponse:
    """Re-pull the interaction logs from GCS into this instance (#165).

    Logs are otherwise synced only at startup, so an out-of-band backfill (e.g.
    the author retag) doesn't show until a redeploy. This refreshes the running
    instance on demand instead. Safe under the single-writer model: it overwrites
    the local copy with GCS, which already holds this instance's own writes.
    """
    sync_logs_from_gcs()
    counts = {
        "questions": len(read_qa_entries()),
        "feedback": len(read_latest_feedback()),
        "golds": len(read_latest_golds()),
    }
    _audit("logs.reload", detail=counts)
    return ReloadLogsResponse(**counts)


@app.get(
    "/advanced/index-info",
    response_model=IndexInfoResponse,
    dependencies=[Depends(require_capability(CAP_INDEX_REBUILD))],
)
def admin_index_info() -> IndexInfoResponse:
    """Provenance of the live index, aggregated across per-domain manifests
    (#128) — powers the 'Current index' line so the running index is
    self-describing (#77). 'Current build' is the most recently built domain."""
    from rulebook.store import domain_index_path, read_manifest

    root = settings.resolved_index_path
    domains = list_domains(root)
    manifests = [
        (dom, read_manifest(domain_index_path(root, dom))) for dom in domains
    ]
    manifests = [(dom, m) for dom, m in manifests if m]
    if not manifests:
        return IndexInfoResponse()

    _, latest = max(manifests, key=lambda dm: dm[1].get("built_at", ""))
    chunks_by_domain: dict[str, int] = {}
    for _dom, m in manifests:
        chunks_by_domain.update(m.get("chunks_by_domain", {}))
    return IndexInfoResponse(
        build_id=latest.get("build_id"),
        built_at=latest.get("built_at"),
        git_sha=latest.get("git_sha"),
        build_num=latest.get("build_num"),
        count=sum(int(m.get("count", 0)) for _, m in manifests),
        dimension=latest.get("dimension", 0),
        domains=domains,
        gold_answers=sum(int(m.get("gold_answers", 0)) for _, m in manifests),
        gold_chunks=sum(int(m.get("gold_chunks", 0)) for _, m in manifests),
        sources=[s for _, m in manifests for s in m.get("sources", [])],
        golds=[g for _, m in manifests for g in m.get("golds", [])],
        chunks_by_domain=chunks_by_domain,
    )


@app.get(
    "/advanced/index-builds",
    response_model=IndexBuildsResponse,
    dependencies=[Depends(require_capability(CAP_INDEX_REBUILD))],
)
def admin_index_builds() -> IndexBuildsResponse:
    """Durable index-build history (Indices tab list), newest first, active
    build flagged. Synthesizes a row for the live index if it predates history
    logging, so the list is never empty when an index exists."""
    from rulebook.interaction_log import read_index_builds

    def _row(d: dict) -> IndexBuildRow:
        return IndexBuildRow(
            build_id=d.get("build_id"),
            built_at=d.get("built_at"),
            git_sha=d.get("git_sha"),
            build_num=d.get("build_num"),
            domains=d.get("domains") or ([d["domain"]] if d.get("domain") else []),
            count=d.get("count", 0),
            gold_answers=d.get("gold_answers", 0),
            gold_chunks=d.get("gold_chunks", 0),
            sources=d.get("sources", []),
            golds=d.get("golds", []),
        )

    from rulebook.store import domain_index_path, read_manifest

    info = admin_index_info()
    rows = [_row(b) for b in read_index_builds(limit=50)]
    if info.build_id and not any(r.build_id == info.build_id for r in rows):
        rows.insert(
            0,
            IndexBuildRow(
                build_id=info.build_id,
                built_at=info.built_at,
                git_sha=info.git_sha,
                build_num=info.build_num,
                domains=info.domains,
                count=info.count,
                gold_answers=info.gold_answers,
                gold_chunks=info.gold_chunks,
                sources=info.sources,
                golds=info.golds,
            ),
        )
    # Every built domain serves its own index (#128), so the "active" set is the
    # current on-disk build_id per domain — not a single live build.
    root = settings.resolved_index_path
    scope = _admin_domain_scope()  # #156
    active_build_ids = [
        bid
        for dom in list_domains(root)
        if _in_scope(scope, [dom])
        and (bid := read_manifest(domain_index_path(root, dom)).get("build_id"))
    ]
    rows = [r for r in rows if _in_scope(scope, r.domains)]
    return IndexBuildsResponse(active_build_ids=active_build_ids, builds=rows)


@app.get(
    "/advanced/domains",
    response_model=DomainsResponse,
    dependencies=[Depends(require_capability(CAP_INDEX_REBUILD))],
)
def admin_domains() -> DomainsResponse:
    """Per-domain index status for the Indices tab (#128) — one row per available
    domain with its registry name, enabled flag, build status, chunk count, and
    source-file count. Powers the per-domain Build buttons + the grant menu's
    'not built yet' hints."""
    from collections import Counter

    from rulebook.registry import domain_info
    from rulebook.store import domain_index_path, read_manifest
    from scripts.build_index import discover_sources

    root = settings.resolved_index_path
    built = set(list_domains(root))
    src_counts = Counter(
        s.domain for s in discover_sources(settings.rules_dir, apply_curation=False)
    )
    scope = _admin_domain_scope()  # #156
    rows: list[DomainStatus] = []
    for slug in available_domains():
        if not _in_scope(scope, [slug]):
            continue
        info = domain_info(slug)
        manifest = read_manifest(domain_index_path(root, slug)) if slug in built else {}
        rows.append(
            DomainStatus(
                slug=slug,
                display_name=info.display_name,
                enabled=info.enabled,
                built=slug in built,
                chunks=int(manifest.get("count", 0)),
                built_at=manifest.get("built_at"),
                source_files=src_counts.get(slug, 0),
            )
        )
    return DomainsResponse(domains=rows)


# ── Web bundle (production only) ──────────────────────────────────────────────
# Mount LAST so all API routes take precedence. Vite dev serves the frontend
# itself and proxies /ask etc. back to this server; in that mode web/dist/
# doesn't exist and this mount is skipped silently. In the container, the
# multi-stage build produces web/dist/ and this mount hands its files to
# any non-API GET request. html=True serves index.html at the mount root.
#
# CWD-relative rather than settings.repo_root — an installed (non-editable)
# package resolves .repo_root to the site-packages ancestor, not the repo.
# Both `uv run` in dev and the container's WORKDIR=/app have web/dist
# under CWD, so this works in both modes.
from pathlib import Path  # noqa: E402

from fastapi.staticfiles import StaticFiles  # noqa: E402

_web_dist = Path("web/dist").resolve()
if _web_dist.is_dir():
    app.mount("/", StaticFiles(directory=_web_dist, html=True), name="web")

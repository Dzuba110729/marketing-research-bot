# Adaptive research v2 — stages 4–5

Implemented and offline-verified; no paid model/provider research has been live-verified. No domain or pilot budget is selected. The existing private `.env` stays unconfigured. All examples in tests are fictional.

## Execution and boundaries

The production worker calls `Research.collect(session=PaidSession(...))` → `AdaptiveResearch.collect()`. It bootstraps identity from the submitted site and up to three linked identity pages, then uses discovery tasks/markets/languages. Each round performs gap analysis, asks Codex to select a bounded JSON list of candidate **IDs**, executes the selected Python-owned actions, persists progress, and replans from new evidence. Search hits and page links add original-page candidates to the next round. There is no owner-business profile.

The planner has no shell, browser, MCP/apps/plugins, hooks or unrestricted commands. Candidate IDs map to deterministic search payloads, known public URLs and verified SEO location/language pairs. Free-form model URLs, endpoint names, commands, extra fields, duplicates, stale/unknown IDs and over-limit actions are rejected before selected actions execute. External instructions remain evidence text. Planner reasons are never executed. `planner=` dependency injection exists for offline tests; the worker does not supply it or fall back to it.

Production `Limits.configured`: default `deep` profile, 12 rounds, 144 actions, 6 per round, 24 per task, 180 semantic requests including bootstrap, 10,800 seconds (3 hours), 200 cards, 2 MB decoded response. `REA_RESEARCH_PROFILE=standard` retains 3 rounds/24 actions/30 requests/900 seconds/60 cards. `REA_RESEARCH_{ROUNDS,ACTIONS,PER_TASK,REQUESTS,SECONDS,SOURCES}` override bounds; hard maxima are 24/512/48/600/43,200 (12 hours)/400. Bare `Limits()` remains the standard profile for explicit programmatic use and regression fixtures. Per-request HTTP timeout is 45 seconds for treg and 25 seconds for direct Yandex; admission requires that full timeout to fit the collection deadline. A separate sum of admitted treg request reserves is capped at the smaller of 2,700,000 USD micros (deep; standard 750,000) and the explicit treg allocation; this is a ceiling, not an approved budget or a price. Hard maxima are validated by the dataclass, including owner continuations. Model calls have their own policy below.

Requests, intended plans and completed actions survive restart. A cached semantic request is never called again to replace its response. Ambiguous transport/model outcomes raise `DurablePause`; they retain reserves and prohibit automatic replay. Invalid action output reaches a durable boundary. Protocol/empty/access errors retain raw responses and become explicit coverage gaps. Time/request/action/source/cost boundaries pause; reaching the configured round limit yields partial evidence with a specific stop reason. The stage-5 worker gate persists substantial gaps/limits and pauses for an owner decision before final analysis.

The six-calendar-month window comes from the persisted Moscow run date; explicit requested windows remain supported. Query `after:`/`before:` expressions are hints, not historical access guarantees. Only Article/NewsArticle/BlogPosting publication-date declarations are separately retained as dated signals; dates are checked for period membership. These are publisher declarations requiring stage-5 review, not verified historical facts. Current pages, search snippets, external affiliation and SEO estimates remain distinct. No observation establishes complete six-month coverage.

## Real adapter allowlist and public checks

Public metadata was read without credentials or `/call` on 18 November 2026. The [pinned catalog](diagnostics/adaptive-catalog-2026-11-18.json) is metadata, not successful paid research. All actual research HTTP/model calls pass through `PaidSession`.

| Adapter | Fixed restrictions | Limits |
| --- | --- | --- |
| `treg.web.search` | Python query, `limit=6`, `contents=false`; TinyFish preference, waterfall disabled, positive 15,000-micro route reserve/header | Index completeness, localization and date filtering unverified; no free-use claim |
| `treg.web.extract` | One known public URL; same route controls; no user/model instructions in payload | Cleaned content may omit scripts, dates, forms; blocked/private archives unavailable; redirects checked when supplied, including `pages[0]` |
| `yandex.web.search.v2` | Evidence-supported RU market only; configured key/folder plus explicit reviewed positive `REA_YANDEX_REQUEST_RESERVE_USD` fitting allocation; fixed RU/225, flat eight-result XML, one synchronous request per action, 25-second timeout, 2 MB response bound | Separate `PaidSession` Яндекс `adaptive.web.search.v2` operation per query; current snippets/positions only; unknown actual reserve remains held |
| `dataforseo.google.domain.ranked_keywords` | Exactly one task; submitted domain; checked `location_code`+`language_code`; 15 rows; response market/language/target checked | Current regional Google estimate, not competitor analytics or complete history |

The real [official country/language CSV](https://cdn.dataforseo.com/v3/locations/locations_and_languages_dataforseo_labs_2026_11_02.csv) is bundled unchanged and SHA-256 checked against the manifest. Pairs are resolved from the file, not guessed from a country name or language. Examples verified in that catalog: US/en=2840, DE/de=2276, BR/pt=2076, MA/fr=2504. An unsupported pair yields a gap. [Official Labs documentation](https://docs.dataforseo.com/v3/dataforseo_labs_locations_and_languages/) explicitly excludes RU/BY. Language does not establish a market. Templates cover Russian, English, German, French and Spanish; other languages use a limited English discovery query.

Historical rank overview is disabled: catalog price is variable and may settle above its estimate. Backlinks is disabled in v2: catalog price metadata still describes endpoint verification as incomplete. No unknown route, multi-task array, unbounded pagination, asynchronous platform job is enabled. Account-side own-key billing remains unverified and is never inferred to be free. Direct Яндекс is now an explicit v2 SEO candidate for a confirmed RU market. Missing keys/reviewed reserve yields `yandex_missing_keys_or_reviewed_per_call_reserve`; v2 never falls back to a whole-allocation implicit call. The legacy adapter is not the v2 integration. The routing header is not treated as proof of final invoice control. Review and refresh snapshots and actual account terms before a live pilot.

Received complete provider JSON and captured HTTP bytes remain in the stage-2 ledger. Full selected page content is an immutable `document.v1:*` artifact. Cards/model contexts use bounded excerpts; raw evidence is not replaced by those excerpts. HTTP capture has a 5 MB ceiling with explicit truncation metadata; oversized decoded results are rejected before parsing into evidence. Model output overflow retains a marked prefix, never an unbounded action stream. No private metrics, screenshot archive or public report acceptance is claimed.

## Explicit multi-pass model policy

For a reviewed ChatGPT subscription pilot, set
`REA_CODEX_BILLING_MODE=chatgpt_subscription`, both Codex USD fields to `0`,
and `REA_CODEX_UNKNOWN_ACTUAL_ACK=subscription_quota_no_api_fallback`.
An explicit policy ID and cumulative call count remain required. The model
runner checks ChatGPT login, removes an inherited API key and forces the
ChatGPT authentication method and OpenAI provider. Zero-cash model calls still
use the durable journal, count limit, cached receipts and unknown-outcome pause.
The zero reserve describes additional authorized cash, not subscription usage
or a measured token price. Metered mode retains its positive reserve requirement.
Billing mode is held fixed during ordinary cumulative budget amendments.

`REA_ANALYSIS_TIMEOUT_SECONDS` optionally sets a separate 120–1800-second
final-analysis execution limit for the subscription mode. Planner timeout,
input/output bounds, cumulative model-call slots and money limits remain
unchanged. A nondefault timeout is included in the analysis request identity.
An operator may account for an already terminated local subscription attempt
using its captured-output artifact; it remains explicitly incomplete with
unknown quota use and cannot be presented as a successful analysis. A new
execution uses a new journal row and another existing call slot.

In addition to pilot approval/allocations, v2 requires four **unfilled** `.env.example` fields:

- `REA_CODEX_POLICY_ID`: reviewed local policy identity.
- `REA_CODEX_CALL_RESERVE_USD`: positive per-call exposure reserve, not a price.
- `REA_CODEX_MAX_CALLS`: explicit cumulative integer 2–1000000 for the entire DB, including final analyses; reserve × count must fit the Codex allocation. After first use, change only through `ops.py budget-preview` / `budget-apply` (OPERATIONS.md); counts/holds are never reset.
- `REA_CODEX_UNKNOWN_ACTUAL_ACK=reserve_is_not_price`: explicit acknowledgement of uncertain actual costs.

No default reserve fraction, subscription price or free-use assumption exists. `PaidSession.run_model` pins policy per job, journals every call through `run`, enforces global count atomically at reservation, and keeps `actual_micro=NULL` until evidenced reconciliation. Each unknown actual holds its own reserve indefinitely. Allocation/approval changes never reset history. Existing legacy analysis APIs retain their conservative full-allocation behavior; the production v2 planner and `analyze.v3` both use per-call admission.

Policy also fixes 160 KB input including instructions, 150 KB result and 120-second subprocess timeout. Oversized input is rejected before inference admission; partial/invalid output is retained; timeout/ambiguous execution stays paused. These are local limits, **not provider token or final USD caps**. The loop preserves the final model-call slot when admitting new planner rounds. Other jobs consume the same pilot count and ledger exposure. An exhausted pilot or unknown call cannot be bypassed by a new owner continuation. `doctor` diagnoses policy separately without model inference.

## Collection interfaces

- `adaptive.state.v2`: target, exact limits, deadline, generation, requested semantic calls/reserves, completed actions, pending immutable action plan, latest snapshot, status/boundary reason. `adaptive.planning.v2` points to a checksummed immutable context by round/generation before inference. Snapshot includes sources/coverage/raw pointers/discovery bundle.
- `collection.adaptive.v2`: final partial collection; has `collection_schema`, `evidence_metadata`, `coverage_gaps`, `billing_snapshot` (explicitly entire-pilot scope), executed plan and stop reason. `research-plan.executed.v2` points to its immutable plan. Old `collection.result.v1` never satisfies v2. Worker refuses a legacy `collect` checkpoint at `analyze` instead of silently claiming deep collection; an explicit stage-5/operator transition is required.
- `pause_collection(store, job, reason)` prevents collection at a saved boundary; no reply or a pending decision authorizes no additional collection. Stop the current worker task first; this is an internal API, not a concurrent cancellation mechanism.
- `continuation_scope(store, job, ...)` prepares bounded extra rounds/actions/per-task/requests/time tied to the exact state hash. Pass it to `Store.request_decision` on a durable task boundary; options include `finish`/`continue`. No budget amendment is implied.
- After owner validation through `Store.resolve_decision`, `resume_collection(store, job, decision_id)` checks current owner/job/scope/revision/expiry, rejects unknown outcomes and consumed decisions, and atomically advances generation and bounds. Old responses/completed actions remain. It does **not** schedule work or change the durable task phase.
- The production stage-5 worker implements quality thresholds, Telegram decisions, a bounded collect-task continuation and invalidation/revalidation of downstream analysis/render checkpoints. To finish, consume the saved snapshot/result without new provider calls. A resolved decision alone never publishes or changes billing. Existing `Store` approval/reconciliation APIs remain authoritative.

Verification: `.venv/bin/python -m unittest discover -s tests -v` passes 144 offline tests. `tests/test_adaptive.py` adds 34 tests for adaptive follow-up, real protocol shapes, bad actions, dates/markets, full capture, checkpoint failures, parallel per-call admission, exhausted bounds and scoped continuation. Real model/provider compatibility, billing, current site access and historical completeness remain unverified.

## Quality and owner contract (stage 5, offline verified)

`quality.collection.v1` pins evidence digest/generation, relevant/unknown-channel gaps and history limitations. `verify_captures` verifies immutable source fields and checksummed raw original content before analysis/render. Snippets, estimates, capture dates, publisher dates and affiliation remain distinct. Every substantial gap/collection boundary pauses; current adapters do not establish exhaustive historical coverage. Owner finish accepts limitations, never upgrades them to facts.

Final v2 model output uses `report.QUALITY_SCHEMA`. Each entry has `text,sources,date,claim_type,citations,confidence,rationale,alternative,limitations`. `citations` contains exact `{source,quote}` excerpts (12–1600 chars) from each referenced card. Facts are conservative literal extracts (`text` equals a checked quote); Russian paraphrases/causal interpretations belong to `hypothesis`, outside summary/timeline, with low/medium confidence, support, rationale and a competing explanation. Medium additionally requires an original and multiple domains; independence/entailment remain unverified. An exact quotation does not establish independent truth or official status. Events additionally require the date in the quote plus Article publication-date declaration within the period; renderer labels these publisher statements with an explicit historical-verification limitation. Search/capture date is never an event date.

`quality.analysis.v1:<digest>` keeps rejected original entries, accepted supporting fragments, source role/URL/capture/raw pointers and explicit limitations. Unsupported claims are excluded, replaced by gaps and a literal-source summary when possible; worker pauses again for an owner choice before rendering. Empty evidence can finish as an explicit insufficient-data report without model inference. Rendering refuses stale evidence digests/unsupported claims. Legacy non-v2 report API compatibility is retained; production v2 cannot bypass its gate.

`decisions.py`: `quality.waiting.v1` is durable before pause; recovery repairs a missing decision/notification. Callback data `q5:<decision_id>:<revision>:f|c` stays under 64 bytes. Polling accepts `message` and `callback_query`. Consume verifies private configured owner/chat, bound persisted message receipt, job/phase, latest revision, expiry, evidence/state hashes and options. Resolution, consumption, generation/scheduling changes are one SQLite transaction; duplicate/stale/concurrent callbacks cannot replay consent. Notifications persist attempt/receipt state, retry up to five automatic attempts with backoff and restore via `/status`; expired choices get a fresh revision while staying paused. Telegram has no idempotent send: a lost receipt can duplicate a notice, but only the stored bound message can authorize it.

Finish schedules analysis of the saved collect snapshot, or renders already sanitized pending analysis, without recollection/reanalysis. Continue offers one round, ≤6 actions, ≤8 semantic requests, ≤48 new cards, ≤15 minutes collection plus ≤120 seconds final analysis. Per-generation bounds prevent unused old rounds/time from expanding that offer. It checks unchanged approval/model policy, pilot freeze/legacy/unknown outcomes, provider/global remaining reserves and two model slots (planner plus final). Quote shows extra reserve, final-analysis reserve and remaining agreed budget. Unknown reserves stay held; no budget amendment/reset exists. PaidSession rechecks every actual call. New generation retains sources/paid calls but invalidates collect/analyze/render/publication checkpoints and document payload; archived artifacts remain immutable.

Stage 6 should consume only current `collect`/`analyze` with matching `_quality.evidence_digest`. Use entry `claim_type`, `citations`, confidence/rationale/alternative/limitations and `_quality.supports` to render attribution and supporting fragments. Use `evidence_metadata` for capture/publication semantics, not inferred historical completeness. Preserve all gaps and owner acceptance. Do not recollect while publishing; screenshot acquisition must use the same approved ledger/bounds and explicit access limits. Rich tables/charts/screenshots/Google publication are still stage 6; no real report has passed manual factual/visual acceptance.

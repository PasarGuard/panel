Adds a Persian-first assistant to the panel, plus the API and dashboard to configure it.
Supersedes #1358 (that PR was closed by mistake with an outdated head; this one carries the whole feature set and the review fixes).

## Summary

* **Agent runtime** — answers from a knowledge base built out of the curated guides, the repository docs, the panel OpenAPI schema and a live snapshot of hosts/groups; can sync remote docs on a schedule or on demand; works with the bundled offline planner or any OpenAI-compatible endpoint.
* **Tiered toolbelt** — read tools run directly, write tools are proposed as a pending action and only run after an explicit confirmation (`confirm_action_id`). Every tool is gated by the RBAC permissions of the calling admin and by a minimum tier.
* **Channels** — `/api/agent/*` for the dashboard and integrations, the Telegram bot (shared runtime, session keys and inline confirmation buttons) and a public, per-admin share landing page.
* **Smart Connection** — the client runs the probes, the panel scores them against the declared operator restrictions and returns a per-profile tuning recipe (fragment/noise/mux/ALPN/port) whose fingerprint can never be handed to two profiles.
* **Shop** — plans, wallets with held funds, card-to-card receipts awaiting admin approval, refunds, duplicate-receipt detection and fraud signals.
* **Shared subscription pool** — free Hiddify-style sources refreshed on a schedule, deduplicated by endpoint and filtered against SSRF targets.

### New in this PR compared to #1358

* **Editable operating principles** (`app/agent/instructions.py` + `app/agent/prompts/agent-principles-fa.md`): the principles every channel follows live in a Markdown file, are injected into each system prompt, and can be replaced or reset through the API. Security rules stay in code and cannot be overridden by text.
* **Settings API** — `GET|PUT /api/agent/settings` (partial merge, secrets masked as `***` and only replaced when a real value is sent) and `GET|PUT /api/agent/instructions` + `POST /api/agent/instructions/reset`.
* **Dashboard page** at `/agent` (sidebar entry, `agent:read` route guard) with five tabs: settings, operating principles (Markdown editor with the 20 000-character limit and the 6 000-character prompt budget), knowledge base (sources CRUD, sync, search, indexed documents), chat console (citations, suggestions, pending-action confirmation) and the tool list. Persian and English translations included.

## Type of change

- [ ] Bug fix
- [x] New feature
- [ ] Breaking change
- [x] Refactor / cleanup
- [ ] Documentation
- [x] Tests / CI

## Checklist

- [x] I added or updated tests for behavior changes.
- [x] I checked database migrations when models or schema changed (`alembic upgrade head` reports no pending operations; the new `instructions` field lives in the JSON settings column, so it needs no migration).
- [x] I did not include secrets, tokens, private keys, or unrelated changes.

## Review feedback from #1358 — addressed

Every P1 finding from the automated reviewers on the earlier PR is fixed here (commit `08d7bf6`):

* the unique `shared_sub_sources.url` index now fits MySQL/InnoDB (`VARCHAR(512)`, 2 048 bytes with `utf8mb4`);
* landing/subscription tokens resolve the user by `user_id` first (legacy payloads still fall back to `username`);
* checkout wallets always follow the authenticated identity — a `telegram_id` in the payload is accepted only when it is the caller's own, otherwise `403`;
* idempotent order lookups are scoped to the caller's wallet (a foreign key returns `409`, without leaking the order);
* `session_key` resolution enforces conversation ownership and hands a fresh conversation to anyone probing another identity's key;
* Smart Connection rejects tokens that do not resolve to a panel user or an already-issued profile before creating anything;
* refunding an unfulfilled (`paid`) order releases the reservation instead of crediting the wallet;
* administrative write tools additionally require `agent.execute` on top of their own RBAC permission;
* P2: `admin_create_user` turns `expire_days` into an absolute timestamp; a stale `confirm_action_id` no longer confirms whatever action happens to be pending.

The remaining review items are addressed in `37a1ad9`:

* **`app/agent/net.py`** — a dedicated `_PublicResolver` performs one lookup per fetch, rejects any private answer and returns exactly the validated addresses to the connector (DNS rebinding); an enclosing `asyncio.timeout` covers resolution, every redirect hop and the body read; `aiohttp.ClientError`/`TimeoutError` are mapped to `FetchError` so a source that drops the connection no longer escapes `sync_knowledge`/`sync_source`; `Location` is resolved with `urljoin(current, location)` (the operands were reversed and a normal redirect looped until "Too many redirects"); the body is read in a loop until EOF and oversized bodies are rejected instead of truncated.
* **Knowledge-base guides** (`app/agent/kb/*.md`) — corrected against the real contract: owner upgrade only while no owner exists, `NodeCreate` fields, `ConfigFormat` subscription suffixes (`clash_meta`, `sing_box`), HWID routes with a numeric `user_id` and `X-HWID` registration, the subscription link after manual approval, and the reusable (not single-use) smart-connection token.
* **Recipe exhaustion** — `_unique_recipe` now hands back the recipe the profile already owns (same seed → same `spider_x`) instead of consuming a new candidate on every test, so the seventeenth test no longer answers `409` forever. Cross-profile uniqueness is unchanged.

## Testing

* `uv run pytest tests/test_agent_instructions_unit.py tests/test_agent_text_unit.py tests/test_agent_tools_unit.py tests/test_shared_subs_unit.py tests/test_smart_connection_unit.py tests/test_agent_net_unit.py tests/test_agent_security_unit.py -q` — unit suites, all green. `test_agent_net_unit.py` (resolver pinning, redirect resolution, chunked/oversized body reads) and `test_agent_security_unit.py` (wallet identity on checkout, stale confirmation ids, conversation ownership, `agent.execute` gating) are new.
* `tests/api/test_agent.py`, `test_agent_security.py`, `test_agent_settings.py`, `test_shop.py`, `test_smart_connection.py`, `test_shared_subs.py` — API suites; they cover tier escalation, RBAC denial, secret masking, partial settings merge, instruction reset, tenant isolation and recipe reuse for a repeated profile test.
* `ruff check` + `ruff format --check` clean on the touched Python paths.
* Alembic migrations applied on SQLite in the test harness.
* Dashboard: `tsc -b`, `eslint` and `prettier --check` clean for the new page; the page was rendered against a mocked API and all five tabs were exercised (settings save, principles save/reset, source create/delete, knowledge search, chat with citations, pending action → confirm → executed).

## Notes for reviewers

* The dashboard has no backend in a plain dev sandbox, so the page is backend-agnostic and only talks to `/api/agent/*`.
* Security rules (confirmation for writes, RBAC, SSRF checks, tenant isolation) are enforced in code; the editable principles only shape tone and content, they can never loosen a check.
* Happy to split this into smaller PRs (agent runtime / dashboard / shop / smart connection) if that makes review easier.

## Summary

<!-- What changed and why? Keep this short and specific. -->

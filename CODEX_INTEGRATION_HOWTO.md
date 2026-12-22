# CODEX_INTEGRATION_HOWTO

**Status: discussion / proposal. Nothing here is implemented.**

Should Conduit be able to serve a turn through OpenAI's Codex when the Claude
backend can't? This doc lays out what that would buy us, what it would cost
(the "purity" loss), the plausible architectures, and a recommendation.

Codex facts below were checked against **Codex 0.156.1** (CLI, app-server
protocol, and `@openai/codex-sdk` at the same version). The app-server
protocol and `codex exec --json` output are experimental upstream — expect
churn.

---

## 0. TL;DR card

| Question | Answer |
|---|---|
| What problem does this solve | Claude Max/Pro **quota exhaustion**. Conduit already detects it and returns a clean 429 (`streaming.py`, `_QUOTA_MARKERS`) — but the user is still dead in the water until reset. A Codex fallback draws on a *second, independent* subscription pool (ChatGPT Plus/Pro). |
| Does the client-facing API change | No. The whole point is the Anthropic wire format stays; the backend becomes an implementation detail. Plus one new response header to stay honest (§6). |
| Can it describe images too | Yes. Codex accepts images in a user turn on both surfaces (verified on 0.156.1) — see §3 for the block-mapping. |
| What breaks / degrades | Custom tool pause/resume, hosted WebSearch/WebFetch, `include_thinking`, `effort` semantics, usage/cache metrics, stateful mid-session failover. Fallback is realistically **plain chat (text + image) only**. |
| Biggest engineering cost | Conduit currently *forwards* Anthropic SSE events verbatim from the Agent SDK. Codex speaks a different protocol, so Conduit would have to *synthesize* Anthropic SSE — a whole translation layer that exists only for the fallback path. |
| Recommended shape | Explicit opt-in first (route by model name), then automatic quota-failover behind a config flag, scoped to plain chat. Never silent: honest `model` field + `x-conduit-backend` header. |

---

## 1. Why consider it at all

Conduit is subscription-backed (Claude Max/Pro OAuth), not API-key-backed.
That gives it a hard failure mode API users don't have: the plan usage limit.
We already invested real code in making that failure *legible* — quota marker
sniffing, reset-timestamp extraction, a 429 that says "retrying will not help
until the quota resets." Legible, but still a dead end.

Codex has the same shape: a local agent CLI, driven programmatically, billed
against a ChatGPT subscription, with its own independent quota. Two pools,
one server. When Claude's pool is dry, a request that needs *an* answer (not
specifically a Claude answer) could still get one.

The trigger point already exists in the code: the exact place `_result_error`
maps a quota hit to `rate_limit_error` is where a fallback hook would go.

---

## 2. What Codex offers (as of 0.156.1)

Three programmatic surfaces:

| Surface | Transport | Input kinds | Notes |
|---|---|---|---|
| **app-server protocol** | JSON-RPC-style over stdio (`codex app-server`) | `turn/start` input array: `text`; `localImage` (path on disk); `image` (remote URL **or data URL**, optional `detail`) | Richest surface: streaming events, session continuity, approvals. Experimental. |
| **`codex exec --json`** | one-shot subprocess, JSONL on stdout | prompt string; images via `-i/--image` file paths | Simplest to drive from Python. Coarse streaming, new process per turn. |
| **`@openai/codex-sdk`** (TypeScript) | in-process, Node | `run()` takes a string, or array of `text` and `local_image` (path) items. **No URL variant.** | Would require a Node sidecar next to the Python server. |

Image support is the newly relevant part: Conduit just gained Anthropic
`image` block passthrough on the Claude path, and Codex can accept the same
payloads —

| Anthropic wire block (what Conduit receives) | app-server mapping | exec / TS SDK mapping |
|---|---|---|
| `{"type":"image","source":{"type":"base64","media_type":M,"data":D}}` | `image` with `data:{M};base64,{D}` URL — **clean, no disk I/O** | write temp file, pass path, clean up after the turn |
| `{"type":"image","source":{"type":"url","url":U}}` | `image` with `url: U` — clean | Codex would have to fetch? No — no URL variant; Conduit would have to download to a temp file itself (new network responsibility — probably decline instead) |

The data-URL path on app-server is the natural twin of what we just shipped:
no temp files, no cleanup, same base64 payload re-wrapped.

---

## 3. Integration architectures

**A. `codex exec --json` subprocess per turn.**
Pure Python, no persistent state, easiest to sandbox and reason about.
Costs: process spawn latency per request, coarse streaming (agent-message
granularity, not token deltas), sessions only via `codex exec resume`,
images via temp files.

**B. `codex app-server` over stdio (recommended if we do this at all).**
One long-lived child process, JSON-RPC framing, real streaming deltas, data-URL
images, session continuity. This is the closest analogue to how Conduit
already holds `ClaudeSDKClient` subprocesses. Costs: we implement a client for
an explicitly unstable protocol, and we own reconnect/restart logic.

**C. Node sidecar wrapping `@openai/codex-sdk`.**
Adds a second runtime and a Conduit↔sidecar IPC layer to get a *narrower*
input surface than app-server (no URL/data-URL images). Hard to justify. Skip.

Whatever the transport, the Codex side needs non-interactive settings pinned:
approval policy that never prompts, read-only/no-sandbox-escape config, and a
workspace directory that isn't the user's cwd (Codex is a *coding agent* —
by default it wants a repo to act on; Conduit wants a chat model).

---

## 4. Feature fidelity map

The honest core of the trade-off. "Fidelity" = how faithfully the Anthropic
wire contract survives when the turn runs on Codex.

| Conduit feature (Claude path today) | On Codex | Fidelity |
|---|---|---|
| Plain text chat, streaming + non-streaming | Supported; SSE must be **synthesized** from Codex events (`message_start`, `content_block_*`, `message_delta`) instead of forwarded | Good, with translation-layer effort |
| Image input (newest user turn) | Supported via data URL (app-server) or temp file | Good |
| Stateless history replay (Pattern A) | Works as-is — replay is just prompt text, backend-agnostic | Good |
| Stateful sessions (Pattern B, `session_id`) | Codex has its own session continuity, but a *mid-session* failover can't transfer Claude-side server state; only a fresh replay-from-history approximation | Poor — don't fail over live sessions |
| Custom tools (MCP bridge, pause/resume Futures) | No in-process `@tool` equivalent; would need a Conduit-hosted stdio MCP server per session — a second, different bridge | Poor / out of scope |
| Hosted `WebSearch` / `WebFetch` | Codex has its own web search; result block shapes (`web_search_tool_result`) would be fabricated | Poor / out of scope |
| `effort` (`low…max`) | Codex `model_reasoning_effort` (`minimal/low/medium/high`) — close but `xhigh`/`max` clamp | Approximate |
| `include_thinking` | Codex emits reasoning *summaries*, not signed `thinking` blocks; no `signature` | Approximate at best; probably just omit |
| Usage / prompt-cache visibility | Codex reports token usage per turn, but not Anthropic cache-metric semantics (`cache_creation_input_tokens` etc.) | Approximate; cache fields zeroed |
| `stop_reason`, `stop_sequences`, `temperature` | Mapped/ignored; `stop_sequences` unsupported | Approximate |
| `model` field in responses | **Must not claim a Claude model.** See §6 | — |

Reading the table bottom-up gives the scope decision for free: everything
below "stateless replay" argues for restricting fallback to **tool-less,
stateless (or first-turn) chat**, where fidelity is genuinely good.

---

## 5. Routing policy options

1. **No integration (status quo).** The 429 is clean and self-describing;
   a *client* wanting fallback can catch it and call Codex itself. Zero cost,
   zero purity loss — but every client reimplements the same fallback.
2. **Explicit routing only.** Client sends an OpenAI-ish model name (or a
   `codex:` prefix) and Conduit routes that request to Codex. No surprise
   substitution ever; Conduit becomes "local Anthropic-format gateway to both
   subscriptions." Cheapest way to get value and to shake out the
   translation layer under intentional use.
3. **Automatic quota failover (the "nice fallback").** Config-gated
   (`CONDUIT_FALLBACK_BACKEND=codex`), fires only when the Claude turn dies
   with the quota-classified 429, only for tool-less requests, and only when
   nothing has been streamed yet. The streaming caveat is small in practice:
   a quota-dead turn produces *no* content before its `ResultMessage`, so the
   failover point is reached before the first SSE byte goes out. Once any
   byte has streamed, the existing `guard_sse` error event stands — no
   mid-stream backend swap, ever.
4. **Full backend abstraction** (dual tool bridges, parity everywhere).
   The cost curve goes vertical for features (§4) that degrade to
   "approximate" at best. Not worth it.

---

## 6. Honesty requirements (non-negotiable if we build any of this)

- The response's `model` field carries the model that actually answered
  (e.g. `gpt-5-codex`), never the requested Claude model. Clients that pin
  behavior to model strings must be able to see the substitution.
- Every response gains `x-conduit-backend: claude | codex`.
- An automatic failover response should also surface *why* (e.g.
  `x-conduit-fallback-reason: claude_quota_exhausted`), so a 200 from Codex
  is distinguishable from a normal 200.
- When both pools are dry, the 429 must say both were tried — the current
  single-provider quota message would become misleading.

---

## 7. Pros

- **Availability**: converts the one hard, recurring, already-instrumented
  failure mode into degraded service instead of downtime.
- **Client simplicity preserved**: consumers keep one endpoint, one wire
  format, one SDK; fallback logic lives in one place instead of every client.
- **Image parity**: the just-shipped image passthrough survives the fallback
  (data-URL mapping is nearly free on app-server).
- **No new billing model**: both backends are subscription-backed; the
  fallback doesn't smuggle in per-token API costs.
- **Optionality**: explicit routing (§5.2) makes Conduit useful even outside
  failure scenarios — one local gateway, two subscriptions, model choice per
  request.

## 8. Cons — the purity cost, itemized

- **From forwarding to fabricating.** Today Conduit's SSE fidelity is cheap
  because the Agent SDK hands it genuine Anthropic events. The Codex path
  must synthesize them, and every synthesized field (usage, stop_reason,
  block indices, message ids) is a place to drift from the spec we currently
  match "byte-identically."
- **A second everything.** Second subprocess lifecycle, second quota
  detector (Codex's own rate-limit messages), second auth to diagnose
  (`codex login` state), second set of integration tests, second upstream
  whose releases can break us — on an *experimental* protocol.
- **Feature-matrix asterisks.** The clean sentence "Conduit is the Anthropic
  Messages API, locally" grows footnotes: *except on fallback, where tools
  don't exist, thinking is absent, cache metrics are zeroed, effort clamps…*
  Docs, tests, and support burden all absorb that conditionality.
- **Cross-model surprise.** Even with honest labeling, a pipeline built
  around Claude's behavior (formatting habits, refusal boundaries, JSON
  discipline) silently gets a different model's output mid-run. For some
  users that's worse than a clean 429 — which is why automatic mode must be
  opt-in, and per-request opt-out-able.
- **Codex is a coding agent, not a chat API.** Sandboxing, approvals, repo
  assumptions, and default system behavior all have to be actively
  suppressed/configured to make it act like a plain model endpoint; each of
  those knobs is version-sensitive.
- **Two subscriptions to babysit.** Conduit's single prerequisite ("be
  logged in to Claude") becomes a matrix, and quota accounting spreads
  across two vendors' dashboards.

---

## 9. Recommendation

Do it in two small steps, and stop there:

1. **Explicit routing first** (§5.2), plain chat + images only, via the
   app-server transport (§3.B). This builds and hardens the Codex client and
   the SSE-synthesis layer under deliberate, debuggable use — with zero risk
   to existing Claude-path behavior, because nothing routes to Codex unless
   asked.
2. **Then quota failover** (§5.3) as a thin policy on top: config-gated,
   tool-less stateless requests only, pre-first-byte only, honest headers
   always.

Skip the sidecar (§3.C) and full parity (§5.4) outright. If step 1 feels too
expensive once the app-server client is prototyped, the honorable retreat is
§5.1: keep the clean 429 and document a client-side fallback recipe instead —
purity intact, and this doc becomes that recipe's design notes.

## 10. Open questions

- App-server protocol stability: what actually breaks between Codex minor
  versions? Pin a version? Vendor the protocol types?
- Where does the Codex workspace/cwd point, and with which sandbox mode, so
  a "chat" turn can never touch the user's files?
- Does `max_tokens` have a faithful Codex-side mapping, or is it advisory?
- Model naming: pass through OpenAI names verbatim, or a `codex:` prefix
  namespace to keep routing unambiguous?
- ToS posture: both CLIs are built for exactly this kind of programmatic
  subscription use, but automated *fallback* volume differs from interactive
  use — worth a sanity check against both vendors' terms before shipping
  automatic mode.

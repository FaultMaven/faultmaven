---
name: brand-messaging
description: Triggers when modifying README positioning language, API description strings, product descriptions in config/settings, or any copy that describes FaultMaven as a product. Do NOT trigger on technical documentation, code comments, internal architecture docs, test fixtures, or runtime log messages.
---

# Skill: brand-messaging

**What this skill does:** Ensures consistent product positioning, terminology, value propositions, and audience framing when modifying brand-facing content. Also serves as the canonical source for cross-repo messaging sync (used by `/sync-brand`).

**Why this skill is different:** Unlike the other skills, this one *contains* the content rather than pointing to an external design doc. No upstream design doc governs brand messaging — the General Skill Requirement R-SK-05 explicitly permits this when a skill is itself the source of truth. Edits to this skill are the canonical way to change FaultMaven's product messaging.

---

## 1. Product Positioning

### Canonical one-line description
> **FaultMaven is an AI-powered troubleshooting copilot.**

That's the complete bare statement. The rule for audience qualifiers is: do not append qualifiers that *narrow* the audience to a single role — "for SRE teams", "for DevOps engineers", "for platform teams". Inclusive framings that describe a broad audience or use case are fine: "for Engineers, SREs, and DevOps professionals", "for modern engineering teams", "for technical troubleshooting". The rule is against shrinking the perceived audience, not against naming it.

### Extended description (when more context is needed)
> FaultMaven is an AI-powered troubleshooting copilot. It correlates the logs, metrics, and configs you share with runbooks, documentation, and past fixes to deliver contextual AI-driven incident investigation.

### Product character — the four traits
> **FaultMaven works a problem the way a seasoned engineer does — and never forgets what it learns.**

1. **Goal-driven** — it works toward a solution, not just a reply.
2. **Methodical** — it follows a proven diagnostic method; it doesn't jump to conclusions.
3. **Evidence-based** — every step is grounded in your data, and it shows its work.
4. **Self-learning** — every problem it solves becomes knowledge it reuses.

Use the traits wherever a surface explains *how* FaultMaven behaves (README opening, About blurbs, hero copy). Keep the trait names and their order; each surface may phrase the glosses in its own voice. The traits complement §2's value propositions — traits say how it behaves, value props say what you get (Evidence-based ↔ evidence-centric investigation; Self-learning ↔ knowledge flywheel).

### One-sentence version (for tight spots)
> FaultMaven is a troubleshooting copilot that's goal-driven, methodical, evidence-based, and self-learning — it reasons a problem to its solution the way a seasoned engineer would, and gets sharper every time it does.

### Approved taglines
- *Methodical. Evidence-based. Better every time.*
- *Troubleshoots like an engineer. Learns like a team.*

*Built to solve, not to chat* is **retired**: it defines FaultMaven by what it is not. Headlines and taglines say what FaultMaven is and where it runs — no puns, no definition by contrast, and never another product's name or brand.

### Deployment positioning

> **FaultMaven runs two ways, on the same engine: run it yourself, or let us run it for you.**

Both deployments are first-class, and neither is described as a step toward the other.

- **FaultMaven Cloud** is FaultMaven run for you — nothing to install or operate, team knowledge sharing, managed upgrades and model routing.
- **Standalone** is FaultMaven on your own hardware — fair source, free, single-user.

**The canonical Cloud explanation** — every surface that describes Cloud must agree with it in substance (each phrases it in its own voice):

> FaultMaven Cloud is FaultMaven run for you: the same engine as the self-hosted version, with nothing to install or operate, plus team knowledge sharing. It is in beta — free to use, with a daily limit on investigation turns — and pricing will be announced before general availability. If you would rather run it on your own hardware, the self-hosted version is free.

Rules for describing the deployments:

- **Never describe Cloud as a trial, demo or stepping stone.** ❌ "try it in your browser, then run it yourself", "the fastest way to try it first", "self-hosting is where it is meant to live". ✅ "Run it yourself, or let us run it for you — same engine." · "Start on FaultMaven Cloud" · "Self-host it".
- **On a page, both are prominent and named as the same engine.** Cloud carries the primary call to action; self-hosting sits beside it, equally visible — never below the fold or only in the footer.
- **Beta status and the usage limit are disclosed as a status** — on pricing, the FAQ and sign-in — not as a headline or card title.
- **No trial-funnel language** — no countdowns, "start your free trial", upgrade prompts, or anything implying a paywall on a set date.
- **Do not invent a different purpose for Cloud** (never internal, benchmarking or research infrastructure), and do not claim there is no commercial intent.
- **No uptime, SLA or high-availability claims.** Beta disclaimers stay.
- **Do not sell Cloud as the better home for sensitive data.** Where data handling is mentioned, be precise, and link a privacy policy that actually covers the surface being described.
- **"Same engine", never "same version".** Cloud is deployed on its own schedule and can run an older build than the current self-hosted image.
- **Team sharing is Cloud-only while Standalone is single-user.** Say so wherever "teams" come up.
- **Offer the two as a choice, not as an exit.** Say the reader can self-host FaultMaven or use FaultMaven Cloud. Do not raise lock-in in any form ("never locked in", "no lock-in", "Am I locked in?"): it implies one of the deployments is the one that locks you in. Do not promise data portability or migration between them.
- **Describe Cloud on its own terms.** A Cloud surface (sign-in, sign-up) says what Cloud is; comparing plan terms belongs on the pricing page.

**Local-model and air-gapped claims are gated.** "Runs on local open-weights models" and "runs air-gapped" (which implies a local model — an air-gapped host cannot reach a hosted provider) may be published only once a full investigation has been verified end to end on a named open-weights model, with the tested configuration linked. While no such run exists, surfaces say that the local provider exists and is not yet verified, and recommend a hosted provider with strict structured output. What *is* true without a local model: FaultMaven's store — cases, evidence and knowledge base — stays on the operator's hardware, and retrieval needs no network (the embedding model is baked into the image); prompts go to whichever model provider the operator configures.

---

## 2. Value Propositions

The four canonical value props, in priority order:

1. **Evidence-centric investigation** — logs, metrics, configs, past solutions; grounded in data the user provides or the system retrieves.
2. **Knowledge flywheel** — learns from resolved incidents; turns every resolution into reusable troubleshooting knowledge.
3. **Multi-LLM support** — 9 providers (Anthropic, OpenAI, Gemini, Fireworks, Groq, HuggingFace, Cohere, OpenRouter, Local Ollama/vLLM). Do not drop or reorder providers casually.
4. **Zero context-switching** — browser extension integrates into existing tools (the copilot, not a separate app).

---

## 3. Canonical Terminology

Use these exact terms. Do not substitute synonyms.

| Use | Not |
|---|---|
| troubleshooting copilot | AIOps tool, incident assistant, observability platform |
| investigation | debugging session, ticket, triage call |
| case | incident, ticket, issue |
| evidence | inputs, artifacts, data blobs |
| runbook | playbook, doc, KB article |
| knowledge base (KB) | vector store, document store |
| hypothesis | theory, guess, hunch |
| milestone | phase, step, stage *(reserved term — "stage" is the within-INVESTIGATING sub-level)* |
| status: **INQUIRY → INVESTIGATING → RESOLVED/CLOSED** | in-progress, open, done |
| FaultMaven API / Dashboard / Copilot / Website | the backend, the frontend, the plugin |

### Deployment terminology (per ADR-004)

| Use | Not |
|---|---|
| standalone *(deployment architecture)* | local deployment, on-prem edition, self-managed edition |
| cloud *(deployment architecture)* | SaaS-only / hosted *as an architecture name* |
| self-hosted ↔ FaultMaven-hosted *(operator)* | — |
| modular monolith | microservices, microservice backend |
| open core *(applies to both deployments)* | "Open Source" as a tier name implying Cloud isn't open |
| source-available / fair-source *(the backend license: FSL-1.1-ALv2)* | "open source" / "open-source" as a descriptor of the backend or the product |
| Standalone / Cloud *(the two deployments)* | Community Edition / Enterprise Edition (CE/EE) — retired tier names |

- `standalone`/`cloud` name the **deployment architecture**; `self-hosted`/`FaultMaven-hosted` name the **operator** (who runs it). These are independent axes.
- **"cloud" describes the architecture (cloud-native), not the location** — a cloud deployment can run in public cloud *or* on-prem as a private cloud. `cloud` and `on-prem` are not opposites.
- `local` is reserved for `AUTH_MODE=local` / `CHAT_PROVIDER=local` — **never** a deployment term.
- The Core is **open core in both deployments.** Do not label a tier "Open Source" as if Cloud were proprietary; name a tier by its architecture (Standalone) or operator (Self-Hosted).
- The backend/engine is **fair-source — FSL-1.1-ALv2 (source-available, converts to Apache-2.0 two years after each release)**, *not* OSI "open source." Describe the **backend or the product** as source-available or fair-source, never "open source." The **frontends stay permissively licensed (MIT/Apache)** and may be called open-source individually; third-party "open-source models" (e.g. via HuggingFace) keep the term too. The word is only wrong when it describes FaultMaven's backend/product/licensing.
- There is **one unified codebase** — no Community/Enterprise edition split and no core/cloud fork. Standalone and Cloud are the **same core**, differing only by configuration and composed modules; multi-tenancy lives in the core schema, and proprietary cloud-only concerns (billing, usage metering, hosted IAM/admin) are **composed modules outside the open core**, never feature flags in the open tree.

### Capitalization

The rule of thumb: lowercase as a common noun, Title Case only as a proper product/component name or a literal UI label.

| Form | Use when |
|---|---|
| `FaultMaven` (Title Case) | Always — the product name in prose, copy, headlines, UI |
| `faultmaven` (lowercase) | Repository names, directory names, package names, URL paths, code identifiers |
| `copilot` (lowercase) | Product-class noun in prose — "FaultMaven is a troubleshooting copilot" |
| `Copilot` (Title Case) | Proper product-component name — "FaultMaven Copilot", "the Copilot extension" |
| `runbook` (lowercase) | The concept — "the runbook for disk-full incidents", "ingest your runbooks" |
| `Runbooks` (Title Case) | Literal UI label / navigation tab in the Dashboard |
| `case` (lowercase) | The concept — "FaultMaven creates a case for each investigation" |
| `Cases` (Title Case) | Literal UI label / navigation tab in the Dashboard |
| `evidence` (lowercase) | Always — uncountable noun, no Title Case form |
| `hypothesis` (lowercase) | The concept |
| `Hypotheses` (Title Case) | Literal UI label / tab in the case detail view |

**Exception — H1 / bold marketing headlines.** Title Case for the canonical product-class noun is acceptable in H1 / hero / bold-tagline contexts (e.g., a README's bold subtitle, a landing-page hero `<h1>`). "The AI-Powered Troubleshooting Copilot" as a hero headline is fine. This is a near-universal convention in landing/README copy and matches the existing `faultmaven` README. The lowercase rule still applies in body prose.

This rule governs how to capitalize *the canonical terms listed in this skill*. It does not claim authority over UI copy more broadly (see Scope Boundaries).

### Naming architecture (scope discipline)

Two names each carry the master brand **and** double as a component — the main source of confusion. `FaultMaven` = the product *and* the API server; `copilot` = the category *and* the extension. Keep three layers distinct:

| Layer | Refers to | Use |
|---|---|---|
| **Identity** — what FaultMaven *is* | the value prop / category | "a troubleshooting **copilot**" *(lowercase common noun)* |
| **Product** — the whole system | the thing you adopt/run | **FaultMaven** *(bare proper noun)* |
| **Component** — a part you run/click | API server, web UI, extension | **FaultMaven API**, **FaultMaven Dashboard**, **FaultMaven Copilot** *(qualified proper nouns)* |

**Rules:**

1. **The whole product is "FaultMaven" — never "FaultMaven Copilot."** "FaultMaven Copilot" names the browser extension only. For copilot framing on the *product*, use apposition: *"FaultMaven — your AI troubleshooting copilot."*
2. **Qualify the backend: "FaultMaven API."** Bare "FaultMaven" means the product; when distinguishing the server, say "FaultMaven API" (or "the API"), not bare "FaultMaven."
3. **Lowercase `copilot` = the category; Title-Case `Copilot` = the extension.** Where casing is invisible (speech, headlines, logos), add the noun: *"the Copilot extension"* vs *"acts as your copilot."*
4. **"Copilot" names the extension, not the experience.** A future conversational surface (Dashboard chat, CLI, …) gets its own qualified name; describe the umbrella experience in the lowercase category ("the copilot experience"), so no term has to stretch.

**Substitution test:** *"the browser extension"* → **FaultMaven Copilot**; *"the product / the system"* → **FaultMaven**; *"a smart assistant for…"* (behavior) → lowercase **copilot**.

These are review / `/sync-brand` judgment rules, **not** grep patterns — "FaultMaven Copilot" is a legitimate string for the extension, so substring matching can't enforce them.

**Identifiers:** repos/packages use the lowercase kebab form of a component name — `faultmaven-copilot`, `faultmaven-dashboard` are correct. The backend repo is the bare `faultmaven` by the "flagship repo takes the project name" convention; in prose that component is still **FaultMaven API**.

---

## 4. Audience Framing

FaultMaven is positioned as a **capability**, not a role-specific tool. The rule is against *narrowing* the perceived audience to a single role — not against naming a broad audience.

- ✅ "FaultMaven helps engineers resolve incidents faster by…"
- ✅ "AI-powered troubleshooting copilot for Engineers, SREs, and DevOps professionals" (inclusive enumeration — names everyone who'd use it)
- ✅ "AI-powered troubleshooting copilot for modern engineering" (broad scope, not role-specific)
- ❌ "FaultMaven is designed for SRE teams who…" (narrows to one role)
- ❌ "Built for DevOps professionals dealing with…" (narrows to one role)

When a specific audience IS relevant (e.g., a blog post targeting one role), lead with the capability and qualify later: *"FaultMaven is an AI-powered troubleshooting copilot. For on-call engineers, that means…"*

---

## 5. Tone

- **Practitioner-to-practitioner**, not vendor-to-buyer.
- **Show, don't tell.** "Correlates telemetry with runbooks" > "Revolutionary AI-powered solution."
- **No superlatives** without evidence. Avoid "best-in-class", "industry-leading", "cutting-edge".
- **Concrete nouns over abstract ones.** "logs" and "metrics" over "telemetry signals" in user-facing copy (use "telemetry" sparingly, only when the collective noun is needed).
- **Precise verbs over corporate jargon.** Prefer plain mechanical verbs that name what the system actually does: `uses`, `reads`, `writes`, `queries`, `correlates`, `ingests`, `matches`, `links`, `retrieves`. Avoid `leverages`, `utilizes`, `empowers`, `harnesses`, `unlocks`, `drives` — they obscure rather than describe. If "use" feels too plain, that's usually a sign the sentence needs a more specific verb (e.g., "queries the KB"), not a fancier one.

---

## 6. Canonical References

These secondary documents reinforce the above but do NOT override this skill:

- **`CLAUDE.md` §Project Overview** — Product description and key value propositions. Mirrors this skill; if they diverge, this skill is canonical and CLAUDE.md should be updated.
- **`README.md`** (repo root) — Must conform to this skill for any positioning language.

---

## 7. Enforcement

Part of this is automated. `scripts/brand_lint.py` (this repo) and `scripts/brand-lint.mjs` (in `faultmaven-copilot`, `faultmaven-dashboard`, `faultmaven-website`) grep a fixed set of brand-facing files for retired terms; each repo runs its copy in a `brand-lint` CI workflow, and this repo also runs it as a pre-commit hook. The rest — capitalization, naming architecture, audience, tone — stays manual, via `/sync-brand`.

The checks carry two pattern classes, matching "Authority by rule type":
  - **Universal (terminology — runs on ALL brand-facing files, including marketing/website):** `troubleshooting assistant`, `live telemetry` (retired overclaim — FaultMaven has no reach into production; see #821), `microservices backend`, `Local Deployment`, `Deploy locally` (deployment context), `Enterprise SaaS` (as the Cloud tier name), `Community Edition` / `Enterprise Edition` / `CE/EE` (use Standalone/Cloud — one unified codebase), `faultmaven-deploy` / `fm-*-service` (obsolete repos — the check exempts `fm-provision-service-account`/`-accounts`, which is the live console entrypoint from #887, not a retired repo).
  - **Core surfaces only (positioning/audience/tone — README + product descriptions, NOT marketing copy):** `for SRE teams`, `designed for DevOps`, `leverages`, `utilizes`, etc.
  - **NOT grep-enforced (human / `/sync-brand` judgment only):** category terms like *AIOps platform*, *observability platform*, and *playbook*; **and `open source` / `open-source` describing the backend or product** (now fair-source/FSL — see §3). FaultMaven legitimately references the category terms by **contrast** ("not the predictive AIOps platform"), and "open source" legitimately appears for third-party models ("HuggingFace open-source models") and the permissively-licensed frontends — so a substring grep would false-positive. The §3 rules still apply — don't *label FaultMaven* a category platform, and don't call the *backend/product* "open source" — but enforce both by review, not regex.
**Search-cue maintenance** — when a violation pattern is added or retired in this skill, update **every** copy of the check in the same change: `scripts/brand_lint.py` here, and `scripts/brand-lint.mjs` in each of the three downstream repos. The skill remains the source of truth; the four scripts are downstream copies, exactly as `/sync-brand` treats this skill as canonical and downstream-repo copies as derivatives. A pattern added here and nowhere else silently exempts every other public surface.

**Not yet covered:** `faultmaven-slack-agent` is public and carries product copy, but has no brand-lint check.

Goal: prevent a contributor from ever successfully committing `<meta name="description" content="AIOps platform">` in the first place, rather than catching it in a quarterly audit.

---

## Scope Boundaries

### Authority by rule type

The skill's authority is **two-tiered**, because the surfaces differ:

- **Terminology (§3, including the deployment lexicon) is universal.** Canonical terms and the deployment lexicon apply to **every** brand-facing surface — README, product descriptions, **and** marketing copy, website pages, SEO meta. A factual term cannot differ across surfaces (you cannot say "microservices" on the website and "modular monolith" in the README). Retired terms are retired everywhere.
- **Positioning, value props, audience framing, tone, and specific claims (§1, §2, §4, §5) stop at the marketing boundary.** The website and other marketing surfaces own their own pitch, headlines, and claims; the skill does not dictate them. It requires only that they **not contradict** the canonical positioning.

**This skill governs:**
- Product positioning language (one-liners, elevator pitches, README opening)
- Canonical terminology for product concepts (universal — see above)
- Value proposition framing
- Audience framing (capability-first, not role-first)

**This skill does NOT govern:**
- UI copy, button labels, tooltip text — product design concern, not messaging
- Marketing **positioning, claims, ads, and SEO pitch** — the specific marketing message is the website's to own (but its **terminology** must still conform to §3, per "Authority by rule type")
- Visual design, logos, color
- Technical documentation (architecture, API reference, runbooks)
- Code comments, log messages, error messages shown to developers
- Internal design docs, ADRs, specs

---

## Cross-Repo Canonicality

This file in the `faultmaven` API repo is **canonical**. Copies in downstream repos (`faultmaven-copilot`, `faultmaven-dashboard`, `faultmaven-website`) must be treated as downstream. Use `/sync-brand` to diff this canonical version against those copies and produce a propagation checklist.

### Messages are not duplicated — they are consistent, aligned, and corroborative

Public surfaces do **not** repeat the same copy. Each says what fits its job — the API README is setup-and-architecture, the Copilot README is the in-browser extension, the Dashboard README is KB/case management, the website is the marketing pitch. The cross-surface requirement is:

- **Consistent** — no surface contradicts another. Same facts everywhere: modular monolith, standalone/cloud, open core in **both** deployments.
- **Aligned** — same canonical terminology (§3) and the same underlying positioning (§1), expressed in each surface's own voice.
- **Corroborative** — surfaces reinforce and cross-reference each other (the website links to the repo Quick Start; the Copilot README points to the API for the backend), so a reader moving between them gets **one coherent story**, not three overlapping ones.

`/sync-brand` propagates **terminology and positioning**, never copy. It must never make two repos say the same sentence.

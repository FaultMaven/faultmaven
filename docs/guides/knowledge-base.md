# Knowledge Base Guide

**Last Updated:** 2027-01-01

This guide is a navigation pointer. The previous content (template, taxonomy, three-system framing, ingestion model, directory layout) was materially out of date and has been superseded by the architecture documents listed below.

## What you probably want

| Goal | Where to look |
|------|---------------|
| Understand the 3-tier KB model (Global / Team / Personal) | [Knowledge Base Architecture](../architecture/knowledge-and-ai/knowledge-base-architecture.md) |
| Author a runbook (template, required frontmatter, quality gates) | [Runbook Content Architecture](../architecture/knowledge-and-ai/runbook-content-architecture.md) |
| Understand retrieval (hybrid search, reranker, staleness, scope safety) | [Vector Retrieval Architecture](../architecture/knowledge-and-ai/vector-retrieval-architecture.md) |
| Convert an existing document or resolved case into runbook drafts | [Document-to-Runbook Conversion](../architecture/knowledge-and-ai/document-to-runbook-conversion.md) |
| Bulk-author and validate runbooks via CLI | [`faultmaven-kb-toolkit`](https://github.com/FaultMaven/faultmaven-kb-toolkit) |
| Manage the KB through the web UI | Dashboard → KB page (Documents, Drafts, Convert) |
| Choose whether investigations use runbooks | [Runbooks in investigations](#runbooks-in-investigations) |

## Ingestion in one paragraph

There are two ingestion paths, by source. **Pre-deployed runbooks** ship in the **KB pack** (`resources/knowledge/pack`, or `KB_PACK_DIR`) — a bundle of runbooks + pre-computed vectors that the [KB bootstrap](../architecture/knowledge-and-ai/kb-ingestion-architecture.md) ingests automatically at API startup with **no embedding model** (so it takes seconds). The bootstrap is idempotent: a runbook is skipped on every restart until the pack carries a new version of it (the pack's content hash is compared with the one stamped on the row at ingest), so editing or unpublishing a shipped runbook survives restarts, with one exception: a *published* shipped runbook edited before the upgrade that added the stamp is compared by content on the first boot after the upgrade and re-ingested from the pack copy, so that edit is lost once. One edited and unpublished before the upgrade is kept unpublished. **Case-generated drafts** (from the Convert-from-Case feature) and **document-converted drafts** (from a file upload) land in the `conversion_drafts` table and require a human "Verify" click in the Dashboard Drafts tab before they reach the KB. Both paths produce chunks (structure-aware, 100–3000 chars), BGE-M3 embeddings (1024 dims), and rows in the single `faultmaven_kb` ChromaDB collection with metadata-based scope filtering.

## Built-in runbooks (the KB pack)

Investigations leave these runbooks out until they are [turned on](#runbooks-in-investigations). The built-in runbooks, each one verified against vendor documentation, ship pre-chunked and pre-embedded in the KB pack and are ingested automatically on startup — no Dashboard step is required. To add or update pre-deployed runbooks, rebuild the pack in the [KB Toolkit](../architecture/knowledge-and-ai/kb-pack-architecture.md) (`kb-build-pack`) and deliver it — either vendor it as the committed baseline (live only in an image built with it: `./faultmaven.sh stop && ./faultmaven.sh start --build` with `KB_PACK_DIR` unset, not a restart of the published image) or point a running deployment's `KB_PACK_DIR` at it (local bind-mount / Kubernetes MinIO) with no app-image rebuild. Under `TENANT_PROVIDER=multi` only the `kb_seed` Job ingests the pack, from its own image. See [KB Pack Architecture](../architecture/knowledge-and-ai/kb-pack-architecture.md) §Delivery.

## Runbooks in investigations

An investigation looks runbooks up when one could change its next step. They are not
added to every prompt. On a turn where the model has no tools, the engine searches once
in its place. Under each reply are the runbooks it used, and those found for a question
you asked about the knowledge base.

Two switches decide what a case's investigation may search. **Unless you change them, it
searches your own and your teams' runbooks, and leaves out the built-in ones.** That is
the safer default: the built-in ones were checked against vendor documentation, but their
commands were not run. With no runbooks of your own, an investigation then uses
none until you turn the built-in ones on.

| Switch | On | Off |
|---|---|---|
| Use runbooks | It searches the runbooks the case's driver can read | It searches none, and works from the case's evidence and the model's own knowledge |
| Include the built-in runbooks | That search includes the runbooks FaultMaven ships | It searches every runbook the driver can read except the ones FaultMaven ships |

- **For one case:** on the case's page in the Dashboard, the "Runbooks" line says what it
  uses. The case's driver can change it while the case is open, from the next message on.
- **For your new cases:** set your default in the Dashboard's account menu, under "New
  cases". Cases you already have keep their own setting.
- **For a deployment:** `INVESTIGATION_RUNBOOKS_DEFAULT` and
  `INVESTIGATION_BUILTIN_RUNBOOKS_DEFAULT` apply where a user saved no default. Unless
  you set them, the first is on and the second is off. They reach the cases created
  afterwards, not the ones that exist
  ([environment variables](../development/environment-variables.md)).

The switches are for the investigation only. If you ask what the knowledge base holds, it
is still searched, and the reply says which of the runbooks it names the case leaves out.
How it works: [Knowledge Base Architecture](../architecture/knowledge-and-ai/knowledge-base-architecture.md).

## Tools the agent uses during investigation

| Tool (registered name) | Purpose |
|-----------------------|---------|
| `kb_qa` | Searches global + personal + team runbooks via metadata `$or` filter and returns the matching sections. Not given on a case that uses no runbooks |
| `case_evidence_search` | Forensic Q&A on per-case evidence in the `case_{case_id}` collection |

The agent does not pick a tier — `KBToolAdapter` resolves the user's authorized scopes from `ToolContext` automatically.

# Phase 2 implementation checkpoint

> Native and shared web research were removed on 2026-12-12. The search sections below are historical.

## Search and image provider decision

The native-first research increment superseded the earlier Brave proposal. Native search is implemented for selected OpenAI and Claude routes and remains opt-in. Research can feed PDF, Word, PowerPoint, or Excel with Router-normalized citations. DeepSeek standalone Search is the candidate for a future shared tool. Shared search stays disabled until separate processor authorization, contractual checks and same-reservation accounting are complete. No paid search calls were made.

For photographs, Wikimedia Commons is a candidate for an initial curated source. Its API can return author, license, media type and file metadata where available. Metadata may be incomplete and may contain markup. General retrieval remains disabled until per-file attribution checks, authorized query egress and a fixed-host, redirect-safe, bounded image download path are available. Existing validated uploaded-image embedding is unchanged. No AI image generation or editing is included. [MediaWiki image information](https://www.mediawiki.org/wiki/API:Imageinfo/en) · [Commons metadata](https://commons.wikimedia.org/wiki/Commons:Machine-readable_data)

## Implemented Router increment

- Local `.docx`, `.xlsx`, `.pptx`, and UTF-8 `.csv` inspection returns bounded, structured, explicitly untrusted text and values. It includes native Excel formula text without calculation. Office files with external relationships, macros, active content, embedded objects, encrypted or oversized members, or XML DTDs are rejected. Charts, comments, notes, tracked changes, arbitrary drawings, and embedded data are outside the extraction contract. No editing, new document version, or layout preservation is promised for uploaded files.
- The authenticated limits endpoint reports the actual configured chat JSON limit and standalone inspection byte limit. The App's larger upload budget is a storage limit. The App still needs to enforce the serialized payload limit at quote and dispatch. No private object transport was added. Existing generating, validation, artifact storage and recovery contracts continue to apply.
- Generated Word tables repeat the first row as the page header and photographs stay with their captions. Existing formats and editable output remain available. Native research documents are covered by the separate native-first increment. Broader layout redesign, multi-artifact orchestration and worker replay remain open.
- Neither endpoint changes model routing, signed quotes, the ledger or workspace ownership. Only the trusted App server calls inspection after attachment authorization. It can forward a bounded excerpt later through the existing processor policy and request quote. Local inspection has zero provider cost. No environment variable or database migration is needed for this increment.

## App handoff and rollout

Use the two [attachment endpoints](app-integration.md#local-office-inspection-and-attachment-limits) from the backend after scope checks. Keep the uploaded file and any extracted or derived text private. Ask users to narrow an inspection when `truncated` is true. Keep unsupported tools disabled in the capability UI. Stage the Router first, verify the authenticated endpoints and existing quote and receipt contracts, then enable App calls in a separate release. Rollback consists of disabling App calls to these endpoints before restoring the preceding Router build. No deployed credentials, production data, or migrations need to change for this increment.

Recovery still uses durable receipt metadata and the App's saved partial response. A terminated worker cannot replay an output or artifact that was never persisted. Explicit continuation remains a separately authorized request. Durable replay, private attachment references, Office revisions, shared research, external image retrieval and completed artifact recovery after a hard interruption remain open Phase 2 milestones.

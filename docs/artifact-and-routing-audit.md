# Artifact workflow and Auto selection audit

## Production symptom and reproduced defects

The reported eight-slide Markdown reply and “Efficient model for a straightforward question” are consistent with the normal text branch. That literal explanation is the `straightforward` template in `resolty/lib/ai/routing.ts`. For file mode, the current chat handler overrides that explanation, the signed request includes `artifact_tool`, and OpenAI Responses forces one named function. The Router suppresses text deltas on that branch. When the tool call or render fails, it emits a structured error after any available usage. An outline alone cannot satisfy that contract.

The exact Bambu prompt selects PowerPoint in the current checkout when sent as plain chat. Before this repair, an explicit `capability` value skipped `requestedArtifact` entirely. A valid document request could lose its artifact intent before Auto and the quote machinery. The current source also detected inherited file revisions only for a reused PDF selected by the client. The attachment lookup excluded PPTX, XLSX, DOCX and CSV for reuse, and the renderer stored the final bytes without preserving structured content. A PDF revision without effective attachment reuse could enter generic text selection, where Nemotron Lightning is preferred for routine text. The app now resolves file intent even with a capability value, reuses the saved artifact data, gates candidates on file support, and labels the route as a file request.

The original PowerPoint and Nemotron request IDs and deployed payloads were unavailable. The exact deployed root cause remains unverified. For each incident, locate the app usage row by request ID and inspect `model_price_quote.artifactTool`, the saved routing reason and origin, and the Router's `/v1/generation` receipt. A missing `artifact_tool` proves the file operation never reached the Router. A populated tool and `artifact_count: 0` with `artifact_error` points to the tool or rendering stage. `artifact_count: 1` with no linked `message_attachments` row points to the app upload or settlement stage. The checkout already contains tool adapters and pinned renderer libraries. There was no evidence of a dependency failure in the reported plain-text path.

## Artifact architecture and format coverage

The app's `lib/ai/artifact-intent.ts` recognizes file creation and conversion requests and checks scoped prior artifacts for revisions. `app/api/chat/route.ts` checks workspace access, retrieves inputs, filters compatible models, sets `artifact_tool`, builds the exact provider payload, quotes it, and reserves the wallet. A manually selected compatible model stays fixed. OpenAI forces one named strict Responses tool. Anthropic exposes one strict tool in `auto` mode with parallel use disabled and instructs the model to call it once. Gemini uses `ANY` with one allowed function, and compatible adapters use their native named function. The Router requires exactly one complete tool result regardless of provider. Only catalog entries advertising document generation qualify. Paid requests remain direct, and a shared renderer creates the file within the same request.

| Format | Existing renderer | Repair and current behavior |
| --- | --- | --- |
| PDF | ReportLab sections, tables, page breaks and page number | Inline photos and rendered diagrams/charts, captions and source section. Vera fonts cover the tested Latin-script accents. Full-script font fallback remains open. |
| PowerPoint | python-pptx title and bullet slides | Widescreen, editable title/body, accents, different text/table/photo arrangements, real embedded photos or diagrams, and speaker notes. No external image relationship substitutes for an embedded visual. |
| Excel | openpyxl single sheet, frozen header, filters and local aggregate formulas | Multiple worksheets, bounded cross-sheet aggregate references, editable assumptions, number formats, conditional highlighting and native bar charts. Excel or compatible software evaluates formulas on open. The renderer writes formulas without evaluating them. |
| Word | python-docx headings, bullet lists, tables and breaks | Embedded photos, diagrams and charts with captions, plus source lists. |
| CSV | Python CSV writer, UTF-8 BOM, value escaping | Keeps spreadsheet-formula injection protections. CSV has no embedded visual format. |
| Chart and text | Pillow PNG chart and standard UTF-8 text file | Existing handlers remain available. The chart renderer can also supply actual image bytes for supported document formats. |

Uploaded images are revalidated and transcoded under a pixel and byte bound. The app can obtain a small, reviewed public photograph from a fixed catalog. The initial entry matches Bambu Lab A1 mini to a Wikimedia Commons photograph credited to NAS 238 WMMNO under CC0. The destination comes from a code constant, redirects are disabled, the response is size- and time-bounded, and JPEG signature and decoded format are checked. The file is added before preflight so visual input is included in the same quote. Other products need an uploaded photo or a reviewed catalog entry. Models cannot request arbitrary network locations. No general paid search or text-to-image provider is added. A missing visual can be reported in the completion message and a real diagram can be used when useful. [Reviewed photo and license](https://commons.wikimedia.org/w/index.php?oldid=1269257983)

The Router validates the render, returns bytes and structured source to the authenticated app, and records artifact count and usage without storing bytes or source in the Router ledger. The app keeps bytes in the existing private `chat-attachments` bucket. Source is stored on the same scoped attachment row, then the existing settlement RPC links the attachment and the assistant message atomically. The browser receives download metadata only. File mode suppresses model prose, and the assistant result comes from the successful storage and settlement path. On a render or upload failure, available actual provider usage is settled and the unused hold is released. Missing or ambiguous usage stays pending for existing reconciliation.

## Exact Auto selection algorithm

The decision is made by the **app**, in `app/api/chat/route.ts` and `lib/ai/routing.ts` (`resolveRoute`). The Router publishes metadata and enforces the selected route and quoted authorization. `lib/ai/capabilities.ts` classifies with deterministic keyword patterns and `lib/ai/artifact-intent.ts` detects requested output files. No classification provider call, embeddings, learned score, or latency estimate is used. Therefore there is no classifier model ID, prompt, inference charge, or model latency to report. Token counting for some quotes is a non-inference provider API call.

1. Normalize case, Unicode accents, courtesy prefixes, and simple corrections. With no explicit task category, transform or writing cues resolve to writing, then code cues resolve to coding, then analysis cues resolve to analysis, else general. Web capability implies research. On certain follow-up prefixes, inspect the latest six loaded history entries, take the most recent user text as inherited topic when allowed, and use the latest assistant model as a continuity preference. Artifact follow-ups also read the latest linked generated artifact in the same conversation and resolve a named source format before choosing the newest match. History otherwise affects prompt construction, token count and cost.
2. A task is demanding when a coding topic matches advanced/debug/stack patterns, an analysis topic matches advanced patterns, a writing topic matches professional proposal/report, legal brief, or grant proposal patterns, or a comparison/evaluation combines its keyword with a justification/recommendation/calculation/trade-off cue. A leading text transform suppresses the general demanding flag. File mode sets it explicitly. There is no prompt-length score or numeric complexity threshold. Image/PDF input requirements are hard filters. File mode requires a paid candidate with live catalog `document_generation`. Workspaces can restrict model IDs, disable models or deny paid usage. The catalog accepts `operational`, `metadata_accessible` and `unverified`; a free route also needs a verified-zero or unverified pricing flag, with the Router verifying the pin before execution. Explicit image generation and live web requests remain blocked when their feature is unavailable. The fixed photo lookup does not enable web research.
3. Rank compatible candidates provisionally. If the provisional winner is free, the existing paid quote pass is skipped. When the provisional winner is paid, get FX and quote eligible paid candidates in parallel, or the single manual choice. Consider the workspace's balance, workspace monthly allowance and member allowance both in the preflight USD header and app EUR authorization. The reserve must fit each applicable bound. The final pass includes verified quote candidates that fit plus eligible free models. Before dispatch, wallet admission rechecks funding and history. One changed-history response allows one fresh quote for the same selected model. A quote consuming at least 80% of effective funds can require explicit confirmation. No alternative provider dispatch is made after an ambiguous failure.
4. Sort lexicographically by `(quality tier, continuity, reserved EUR cost, preference index)`, all ascending. For the common non-web case, a demanding task's specialist has tier **0**; any free model or specialist otherwise has tier **1**; other paid models have tier **2**. The preserved web branch uses tier **1** only for demanding nonspecialists, and **0** otherwise. Continuity prefers an exact previous model within the same quality tier. Cost is zero for free and the signed quote reserve for paid, `Infinity` before a paid quote is present. Preference is the zero-based index of the first matching ID in the list or list length when absent. Full ties retain input order. These are ordered criteria, with no additive weights. If the candidate is manual, membership in the compatible list decides without ranking and the app shows no Auto rationale.

| Category | Paid specialist order |
| --- | --- |
| General | GPT‑6.2 Sol, DeepSeek V4 Flash |
| Writing | Claude Sonnet 5.5, Claude Haiku 5.5 |
| Coding | DeepSeek V4 Flash, GPT‑6.2 Astra, Qwen 3.8 Flash |
| Research | DeepSeek V4.1 Flash, DeepSeek V4 Flash, Claude Sonnet 5.5, DeepSeek V4 Pro 0813 |
| Analysis | GPT‑6.2 Astra, Claude Sonnet 5.5, DeepSeek V4 Flash |

For image input, Gemini 3.8 Flash and Llama 4 Scout are prepended to the paid specialist list and the free preference is Nemotron Super VL then Gemma. PDF, coding or analysis prefer ERNIE then Nemotron Lightning among free candidates. Other tasks prefer Lightning then ERNIE. Demanding or web tasks place the paid preference before the free preference. Other tasks reverse the preference list. This list is the final tie breaker, after quality tier, continuity and cost. No live quality benchmarking, provider latency, or probed source quality is part of the score. Quotes influence affordability and cost ordering. They do not measure semantic fit.

```mermaid
flowchart TD
  A[Read request and workspace policy] --> B[Classify task and resolve prior artifact]
  B --> C[Filter Router catalog by capability and permission]
  C --> D{Manual or provisional Auto result}
  D -->|Free| E[Use compatible free candidates]
  D -->|Paid| F[Quote eligible paid models and check allowances]
  F --> G[Rank funded and free candidates]
  E --> G
  G --> H{Compatible result and authorization}
  H -->|Unavailable| I[Return capability or funding error]
  H -->|Available| J[Reserve and dispatch the selected payload]
  J --> K{File requested}
  K -->|Yes| L[Tool result then render and verify file]
  L --> M[Store and link file while settling usage]
  K -->|No| N[Stream reply and settle usage]
```

For a separate routing improvement, log a structured decision record with candidate exclusions, resolved capability, reason code, quote ceiling and the winning comparison. Evaluate it against a corpus of multilingual explicit requests, reference follow-ups, descriptions, outlines and manual overrides before changing ranking. Model quality and observed latency could be measured offline and introduced as explainable inputs. An AI classifier or paid browsing would require a separately defined budget and evidence that it outperforms the current rules.

## API contract and release checks

Keep `POST /v1/chat/quote` and `POST /v1/chat/completions` payloads identical including `artifact_tool`, exact conversation, attached input images, output cap and streaming choice. Valid artifact responses emit `artifact_progress` (`generating`, `rendering`), provider usage, and one `artifact` object with `name`, `mime`, `size`, `base64`, `source`, `embedded_visuals`, and `missing_visuals`. The `source` string is renderer-validated JSON for backend reuse. The stream can instead emit `artifact_generation_failed` after usage. The app sends its own `uploading` event, then download metadata after the reply and file are linked. The application preserves exact usage even when a file fails.

Apply app migration `20261208160000_generated_artifact_sources.sql` to the intended app database before releasing the updated app. The prior artifact, ledger, and free-chat migrations are prerequisites as on the current app branch. No new Router ledger migration is required. Roll out the compatible Router and app together after stage verification. Existing historical Office files do not have saved structured source and are not transparently rewritten. A previously selected PDF can still be passed through the legacy attachment path. Curated photographs can be re-resolved for a matching subject. Previously embedded user photos require the original attachment when retaining the exact photograph matters.

The local Router acceptance cases use mocked providers and real renderers, stream responses and generation receipts. The app test suite runs the real route with external provider and storage boundaries mocked, covering automatic and manual decisions, stored-source continuity, authenticated quote dispatch, and actual-usage settlement. The example files are genuine downloadable formats produced by the Router. Production storage, live provider tool behavior, native Office formula evaluation, and the deployed Vercel bundle still require staging verification with authorized accounts and budget.

| Acceptance prompt | Expected tool | Locally generated check |
| --- | --- | --- |
| Create a PowerPoint about the A1 mini | `generate_pptx` | Editable widescreen deck, embedded CC0 photo, diagram, table and speaker notes |
| Create a PDF about the A1 mini with images | `generate_pdf` | PDF opens with the photograph and diagram embedded, pagination and credited source |
| Create an Excel workbook for printing expenses | `generate_xlsx` | Two sheets, cross-sheet and local formulas, editable expense figures and a chart |
| Create a Word maintenance document | `generate_docx` | Word package opens with headings, a table and an embedded maintenance diagram |
| Add more images to the previous PowerPoint | `generate_pptx` | Scoped PPTX source identified, changed file contains actual embedded visuals |
| Translate the previous presentation into Catalan | `generate_pptx` | Previous PPTX selected, regenerated deck preserves accented editable text |
| Convert the previous PDF into PowerPoint | `generate_pptx` | Source lookup selects the PDF even after a later PPTX, and the Router renders a PPTX |
| Export checklist as CSV | `generate_csv` | UTF-8 CSV bytes with separate column headings and rows |

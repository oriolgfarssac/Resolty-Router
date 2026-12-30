# Project file text extraction

`POST /v1/files/extract` (App token) takes `{ "url": <signed chat-attachments link>, "mime": <type> }`, downloads the
file like any attachment and returns its text by page. The App stores the result once per stored file
(`public.file_texts`, `public.file_chunks`) and reuses it for every project and message, so a file is extracted at most
once (up to three attempts if it fails; a busy Router costs no attempt).

## Where it runs

In the Router's Vercel function (region `dub1`), never on the database server. Each extraction is a separate Python
child process with lower CPU priority (`nice 10`), a memory ceiling (Linux), a time limit, and caps on pages
(300), characters (300,000), unzipped size (60 MB) and ZIP entries (3,000). XML with a DOCTYPE is refused. Nothing is
written to disk: the file goes to the child through stdin.

## Settings (Router Vercel project, all optional)

| Variable | Default | Range | Meaning |
|---|---|---|---|
| `EXTRACTION_MAX_CONCURRENT` | 2 | 1–8 | Extractions running at once per Router instance |
| `EXTRACTION_QUEUE_SECONDS` | 20 | 1–60 | How long one waits for a slot before answering `busy` (retried on the next request) |
| `EXTRACTION_TIMEOUT_SECONDS` | 25 | 5–60 | Deadline for one extraction; the child is killed after it |
| `EXTRACTION_MEMORY_MB` | 768 | 256–2048 | Address-space ceiling of each child (Linux only) |

With the defaults, extraction uses at most about 1.5 GB of an instance's memory while two run. If the Router's
functions are configured with less memory, lower `EXTRACTION_MAX_CONCURRENT` to 1.

## Logs

`file_extracted` with the status and character count only; never file names or text.

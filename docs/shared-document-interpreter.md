# Shared document interpreter pilot

The pilot uses the selected Resolty model to write a Python program, runs it in a fresh gVisor sandbox, and returns verified output through the existing private chat attachment flow. The model receives the request, scoped conversation context, and attachment names. Only the sandbox receives the original bytes. There is one normal model admission and settlement. A second, distinct script supplied in the same model response may run after an ordinary execution failure. The runtime can execute arbitrary Python with the installed libraries.

## Technology selection

| Candidate | Decision |
| --- | --- |
| gVisor | Selected for the pilot. Its Apache-2.0 OCI runtime provides a hardened userspace kernel behind the Docker interface. One Linux host can run the Router in its existing role and start short-lived containers. [gVisor architecture](https://gvisor.dev/docs/), [license](https://github.com/google/gvisor/blob/master/LICENSE) |
| E2B Code Interpreter and infrastructure | Reviewed the SDK, Firecracker isolation, no-network configuration, and self-hosting. It is an alternative when a maintained microVM control plane and KVM host are available. The managed service and API are outside this pilot. [E2B infrastructure](https://github.com/e2b-dev/E2B), [E2B interpreter](https://github.com/e2b-dev/code-interpreter) |
| Anthropic document skills | The model-writes-code pattern informed the pilot. No skill implementation or source-available document skill material is bundled. [Skills repository and licensing](https://github.com/anthropics/skills) |
| Direct Python, Jupyter-style kernels, and WASM | Direct host execution and a Python kernel by itself provide no isolation. Browser-oriented WASM reduces system access, with limitations for the native libraries and CLI tools this image needs. |

The image includes openpyxl, XlsxWriter, Calamine, DuckDB, python-docx, python-pptx, pypdf, ReportLab, Pillow, Matplotlib, Poppler and Tesseract. These provide spreadsheet analysis, formatted Office authoring, PDF reading and writing, charts, and local OCR capabilities. The image omits a general Office macro execution engine. Full Office-to-PDF rendering is outside the pilot. No paid document-processing API or model-weight download is required.

The Python libraries use MIT, BSD, HPND, or PSF-style licenses. Tesseract uses Apache-2.0. Poppler is GPL-licensed and runs as a standalone command inside the image. Self-hosting permits commercial operation. Distribution of the image requires the notices and corresponding source obligations applicable to its components. A final audit of transitive packages and Debian packages depends on building the image. [Calamine](https://pypi.org/project/python-calamine/0.10.0/), [Matplotlib](https://pypi.org/project/matplotlib/3.11.2/), [Tesseract](https://github.com/tesseract-ocr/tesseract/blob/main/LICENSE), [Poppler](https://poppler.freedesktop.org/)

## Isolation and deployment

Each attempt has its own network-disabled, read-only gVisor container with no mounts, Docker socket, app credentials, or persistent state. A trusted entrypoint stages read-only originals, drops the child process to UID 65532, and collects output from a separate quota-limited filesystem. Limits include one CPU, 768 MiB memory, 48 processes, a short execution deadline, an aggregate 3 MiB input budget, and no more than two 1 MiB output files. The Router checks generated Office containers, PDF graphs, PNGs, and text or CSV before returning them. The App validates file descriptors again before linking them to the chat. Originals stay in private App storage. Subsequent requests reopen authorized files instead of reusing a container.

The production Vercel functions do not provide the required local Docker daemon and runsc runtime. Use a dedicated Linux Router staging host, with an isolated Docker daemon and gVisor registered. The private Docker socket must never be mounted into a runner or exposed to the network. The model worker must never use Docker's default runtime as a fallback. [gVisor Docker setup](https://gvisor.dev/docs/user_guide/quick_start/docker/), [Vercel runtime constraints](https://vercel.com/docs/functions/runtimes)

Build the image from the Router repository on the staging host:

    docker build -t resolty-interpreter:local -f sandbox/Dockerfile .
    docker image inspect --format '{{.Id}}' resolty-interpreter:local

Set GATEWAY_INTERPRETER_IMAGE to that immutable local image ID. If the daemon uses a non-default Unix socket, set GATEWAY_INTERPRETER_DOCKER_SOCKET to the absolute socket path. Run the existing Router on that host. Apply the App migration 20261211160000_chat_document_interpreter.sql before setting RESOLTY_DOCUMENT_INTERPRETER_ENABLED=true on the isolated App. With pilot routing enabled, an unavailable sandbox or database migration blocks document execution before model dispatch. There is no per-request failover to document previews or worksheet commands.

## Verification gates

The App passed 43 unit tests and 90 integration tests with mock providers and local Router fixtures. It verifies a single interpreter model turn, one bounded repair, prompt and file separation, private artifact delivery, and zero-cost inference settlement. Three local PostgreSQL suites passed after applying 33 App migrations. The Router passed 193 tests, including authenticated activation, runner arguments, and validation of generated Excel, PDF, Word and PowerPoint files. The real sandbox fixture was skipped locally. Run it on a gVisor host:

    GATEWAY_TEST_REAL_INTERPRETER=1 python -m pytest -q tests/test_interpreter.py

Before removing the established production path, verify real gVisor isolation, cancellation, concurrent runs and resource ceilings on that host; then verify the browser flow across the supported document formats and test each intended model with explicit provider authorization. Time and infrastructure cost measurements, verified model compatibility, live browser outcomes, broad format-conversion fidelity, and dynamic model replanning after execution feedback remain open. The pilot has an in-program recovery option and one pre-supplied repair. A further model turn would need an individually authorized and settled inference attempt.

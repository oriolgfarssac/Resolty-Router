"""Files created in the provider's own sandbox, with recorded (mocked) provider responses."""

import base64
import json
import struct
from datetime import datetime, timezone
from decimal import Decimal

import httpx

import generated_files
from protocol import frame
from test_gateway import AUTH, PAID, client, events, get_quote, quote_headers, settings  # noqa: F401

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
PPTX = b"PK\x03\x04" + b"slides" * 50
PDF = b"%PDF-1.7\n" + b"x" * 100


def run(settings, monkeypatch, model_id, provider_frames, files, budget="20"):
    """`files` maps a download URL path to (status, bytes or JSON)."""
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    sent, deleted = [], []

    def endpoint(request):
        path = request.url.path
        if request.method == "DELETE":
            deleted.append(path)
            return httpx.Response(200, json={})
        if request.method == "GET":
            status, body = files[path]
            return httpx.Response(status, json=body) if isinstance(body, dict) else httpx.Response(status, content=body)
        wire = json.loads(request.content)
        if path.endswith(("/input_tokens", "/count_tokens")):
            assert "tools" not in wire
            return httpx.Response(200, json={"input_tokens": 25})
        if path.endswith(":countTokens"):
            return httpx.Response(200, json={"totalTokens": 25})
        sent.append(wire)
        return httpx.Response(200, text="".join(map(frame, provider_frames)))

    headers = {**PAID, "X-Resolty-Budget-USD": budget}
    body = {"model": model_id, "messages": [{"role": "user", "content": "Make a two-slide deck about rain."}],
            "stream": True, "max_tokens": 256}
    with client(settings, endpoint) as api:
        quote = get_quote(api, body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        assert response.status_code == 200, response.text
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": "one"}).json()["data"]
    return quote, sent, deleted, events(response), receipt


def openai_reply(annotations, calls=({"type": "code_interpreter_call", "id": "ci", "container_id": "cntr_1",
                                      "status": "completed", "code": "prs.save('/mnt/data/Rain Deck.pptx')"},)):
    output = [*calls, {"type": "message", "content": [{"type": "output_text", "text": "Here is your deck.",
                                                       "annotations": annotations}]}]
    return [
        {"type": "response.created", "response": {"id": "resp", "model": "gpt-6.2-sol"}},
        {"type": "response.output_text.delta", "delta": "Here is your deck."},
        {"type": "response.completed", "response": {"id": "resp", "model": "gpt-6.2-sol", "status": "completed",
         "output": output, "usage": {"input_tokens": 9000, "output_tokens": 200,
                                     "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}},
    ]


def citation(file_id, filename):
    return {"type": "container_file_citation", "container_id": "cntr_1", "file_id": file_id, "filename": filename,
            "start_index": 0, "end_index": 4}


def test_openai_code_interpreter_file_is_copied_billed_and_its_container_deleted(settings, monkeypatch):
    files = {"/v1/containers/cntr_1/files/cfile_1/content": (200, PPTX)}
    quote, sent, deleted, frames, receipt = run(settings, monkeypatch, "openai/gpt-6.2-sol",
                                                openai_reply([citation("cfile_1", "Rain Deck.pptx")]), files)
    assert quote["file_creation"] is True
    assert {"type": "code_interpreter", "container": {"type": "auto", "memory_limit": "1g"}} in sent[0]["tools"]
    assert "/mnt/data" in sent[0]["instructions"]
    artifacts = [part["artifact"] for part in frames if "artifact" in part]
    assert artifacts == [{"name": "rain-deck.pptx", "size": len(PPTX), "base64": base64.b64encode(PPTX).decode(),
                          "mime": generated_files.MIME["pptx"]}]
    # The usage frame comes before the file, so the App can settle before saving it.
    assert frames.index(next(part for part in frames if "artifact" in part)) > \
        frames.index(next(part for part in frames if "usage" in part))
    assert deleted == ["/v1/containers/cntr_1"]
    assert receipt["billing_status"] == "actual" and receipt["artifact_count"] == 1
    assert receipt["file_creation"] is True and receipt["files_skipped"] == 0
    # 9,000 input and 200 output tokens at $2/$10 per million, plus one $0.03 container session.
    assert Decimal(receipt["total_cost"]) == Decimal("0.05")
    assert Decimal(receipt["total_cost"]) <= Decimal(quote["max_cost_usd"])


def test_unsupported_oversized_or_forged_files_are_skipped_not_saved(settings, monkeypatch):
    files = {
        "/v1/containers/cntr_1/files/cfile_big/content": (200, PDF + b"x" * generated_files.MAX_FILE_BYTES),
        "/v1/containers/cntr_1/files/cfile_zip/content": (200, b"PK\x03\x04zip"),
        "/v1/containers/cntr_1/files/cfile_fake/content": (200, b"<html>not a pdf"),
        "/v1/containers/cntr_1/files/cfile_ok/content": (200, PDF),
    }
    notes = [citation("cfile_big", "big.pdf"), citation("cfile_zip", "bundle.zip"),
             citation("cfile_fake", "report.pdf"), citation("cfile_ok", "Report.pdf"), citation("cfile_ok", "Report.pdf")]
    _, _, _, frames, receipt = run(settings, monkeypatch, "openai/gpt-6.2-sol", openai_reply(notes), files)
    assert [part["artifact"]["name"] for part in frames if "artifact" in part] == ["report.pdf"]
    # Only the oversized PDF is lost: the forged report.pdf is replaced by the newer valid one, and the
    # zip is reported only when nothing could be delivered.
    assert frames[-1]["files_skipped"] == 1
    assert receipt["artifact_count"] == 1 and receipt["files_skipped"] == 1

    only_zip = {"/v1/containers/cntr_1/files/cfile_zip/content": (200, b"PK\x03\x04zip")}
    _, _, _, frames, _ = run(settings, monkeypatch, "openai/gpt-6.2-sol", openai_reply([citation("cfile_zip", "bundle.zip")]), only_zip)
    assert frames[-1]["files_skipped"] == 1 and not any("artifact" in part for part in frames)


def test_a_file_saved_again_keeps_its_newest_version_and_helpers_are_not_reported(settings, monkeypatch):
    results = [{"type": "content_block_start", "index": index, "content_block": {
        "type": "bash_code_execution_tool_result", "tool_use_id": f"srv{index}", "content": {
            "type": "bash_code_execution_result", "stdout": "", "stderr": "", "return_code": 0,
            "content": [{"type": "bash_code_execution_output", "file_id": file_id}]}}}
        for index, file_id in enumerate(["v1", "v2", "v3", "v4", "script"])]
    claude = [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "usage": {"input_tokens": 9000, "output_tokens": 0}}},
        *results,
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 200}},
        {"type": "message_stop"},
    ]
    files = {"/v1/files/script": (200, {"filename": "build_pdf.py", "size_bytes": 10, "downloadable": True}),
             "/v1/files/script/content": (200, b"print('x')")}
    for version in ["v1", "v2", "v3", "v4"]:
        content = PDF + version.encode()
        files[f"/v1/files/{version}"] = (200, {"filename": "Resolty_Overview.pdf", "size_bytes": len(content), "downloadable": True})
        files[f"/v1/files/{version}/content"] = (200, content)
    _, _, deleted, frames, receipt = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", claude, files)
    delivered = [part["artifact"] for part in frames if "artifact" in part]
    assert [file["name"] for file in delivered] == ["resolty-overview.pdf"]
    assert base64.b64decode(delivered[0]["base64"]).endswith(b"v4")
    assert receipt["files_skipped"] == 0 and not any("files_skipped" in part for part in frames)
    assert sorted(deleted) == ["/v1/files/script", "/v1/files/v1", "/v1/files/v2", "/v1/files/v3", "/v1/files/v4"]


def test_anthropic_code_execution_file_is_copied_with_skills_and_the_provider_copy_deleted(settings, monkeypatch):
    provider_frames = [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "usage": {"input_tokens": 9000, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "server_tool_use", "id": "srv",
                                                                       "name": "bash_code_execution", "input": {}}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {
            "type": "bash_code_execution_tool_result", "tool_use_id": "srv", "content": {
                "type": "bash_code_execution_result", "stdout": "", "stderr": "", "return_code": 0,
                "content": [{"type": "bash_code_execution_output", "file_id": "file_1"}]}}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Here is your deck."}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
         "usage": {"input_tokens": 9000, "output_tokens": 200, "server_tool_use": {"code_execution_requests": 2}}},
        {"type": "message_stop"},
    ]
    files = {"/v1/files/file_1": (200, {"id": "file_1", "filename": "Rain deck.pptx", "size_bytes": len(PPTX),
                                        "downloadable": True}),
             "/v1/files/file_1/content": (200, PPTX)}
    quote, sent, deleted, frames, receipt = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", provider_frames, files)
    assert {"type": "code_execution_20250825", "name": "code_execution"} in sent[0]["tools"]
    assert "$OUTPUT_DIR" in sent[0]["system"]
    # Running code is not shown as a web search.
    assert not any("research" in part and "usage" not in part for part in frames)
    assert [part["artifact"]["name"] for part in frames if "artifact" in part] == ["rain-deck.pptx"]
    assert deleted == ["/v1/files/file_1"]
    # One sandbox session at Anthropic's minimum billed time (5 minutes at $0.05 per hour, rounded up).
    assert receipt["sandbox_sessions"] == 1 and Decimal(receipt["sandbox_cost_usd"]) == Decimal("0.0042")
    assert Decimal(receipt["total_cost"]) == Decimal("0.0242")


def test_models_without_a_provider_sandbox_or_budget_create_no_files(settings, monkeypatch):
    plain = [{"responseId": "g", "modelVersion": "gemini-3.8-flash",
              "candidates": [{"content": {"parts": [{"text": "No file."}]}, "finishReason": "STOP"}],
              "usageMetadata": {"promptTokenCount": 25, "candidatesTokenCount": 3, "totalTokenCount": 28}}]
    quote, sent, _, _, receipt = run(settings, monkeypatch, "google/gemini-3.8-flash", plain, {})
    assert quote["file_creation"] is False and all("code_execution" not in json.dumps(tool) for tool in sent[0].get("tools", []))
    assert "file_creation" not in receipt or receipt["file_creation"] is False

    # The budget covers the reply but not a sandbox session with its code steps.
    quote, sent, _, _, _ = run(settings, monkeypatch, "openai/gpt-6.2-sol", openai_reply([], calls=()), {}, budget="0.03")
    assert quote["file_creation"] is False and "tools" not in sent[0]


def test_file_quotes_cannot_be_replayed_without_the_sandbox(settings, monkeypatch):
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    body = {"model": "anthropic/claude-haiku-5.5", "messages": [{"role": "user", "content": "Make a deck about rain"}],
            "stream": True, "max_tokens": 256}
    headers = {**PAID, "X-Resolty-Budget-USD": "5"}
    with client(settings, lambda request: httpx.Response(200, json={"input_tokens": 25})) as api:
        quote = get_quote(api, body, headers)
        parts = quote["quote"].split(".")
        assert parts[3] == "1"
        forged = ".".join([*parts[:3], "0", *parts[4:]])
        response = api.post("/v1/chat/completions", json=body,
                            headers={**quote_headers(quote, headers), "X-Resolty-Quote": forged})
        assert response.status_code == 409


def test_public_names_keep_supported_extensions_only():
    assert generated_files.public_name("/mnt/data/Q4 Sales (final).XLSX") == "q4-sales-final.xlsx"
    assert generated_files.public_name("notes.md") is None
    assert generated_files.public_name("..pdf") == "file.pdf"
    assert generated_files.artifact("data.csv", b"\xff\xfe") is None
    assert generated_files.artifact("data.csv", "a,b\n1,2\n".encode())["mime"] == "text/csv"


def activities(frames):
    return [part["activity"] for part in frames if "activity" in part]


def test_the_status_names_the_file_format_the_sandbox_code_is_writing(settings, monkeypatch):
    claude = [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "usage": {"input_tokens": 9000, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "server_tool_use", "id": "srv",
                                                                       "name": "bash_code_execution", "input": {}}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta",
                                                              "partial_json": "{\"command\": \"python make.py && cp rain.p"}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta",
                                                              "partial_json": "ptx $OUTPUT_DIR/\"}"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "Done."}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"input_tokens": 9000, "output_tokens": 200}},
        {"type": "message_stop"},
    ]
    _, _, _, frames, _ = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", claude, {})
    assert activities(frames) == [{"state": "thinking"}, {"state": "creating_file"},
                                  {"state": "creating_file", "format": "pptx"}]

    gpt = [
        {"type": "response.created", "response": {"id": "resp", "model": "gpt-6.2-sol"}},
        {"type": "response.output_item.added", "output_index": 0, "item": {"type": "reasoning", "id": "rs"}},
        {"type": "response.output_item.added", "output_index": 1,
         "item": {"type": "code_interpreter_call", "id": "ci", "container_id": "cntr_1"}},
        {"type": "response.code_interpreter_call_code.delta", "output_index": 1,
         "delta": "import matplotlib; plt.savefig('chart.png'); report.save('/mnt/data/q4.pdf')"},
        *openai_reply([], calls=()),
    ]
    _, _, _, frames, _ = run(settings, monkeypatch, "openai/gpt-6.2-sol", gpt, {})
    # A chart saved for the report does not hide that the user receives a PDF.
    assert activities(frames) == [{"state": "thinking"}, {"state": "creating_file"},
                                  {"state": "creating_file", "format": "pdf"}]


def test_the_reported_format_prefers_what_the_user_receives():
    assert generated_files.code_format("df.to_excel('totals.xlsx'); open('notes.txt')") == "xlsx"
    assert generated_files.code_format("print('no files')") is None


def test_a_file_the_model_did_not_link_is_found_in_its_container(settings, monkeypatch):
    files = {
        "/v1/containers/cntr_1/files": (200, {"object": "list", "data": [
            {"id": "cfile_chart", "path": "/mnt/data/chart.png", "source": "assistant"},
            {"id": "cfile_in", "path": "/mnt/data/upload.pdf", "source": "user"},
            {"id": "cfile_deck", "path": "/mnt/data/Rain Deck.pptx", "source": "assistant"},
        ]}),
        "/v1/containers/cntr_1/files/cfile_deck/content": (200, PPTX),
        "/v1/containers/cntr_1/files/cfile_chart/content": (200, b"\x89PNG\r\n\x1a\n" + b"x" * 20),
    }
    _, _, deleted, frames, receipt = run(settings, monkeypatch, "openai/gpt-6.2-sol", openai_reply([]), files)
    # The deck comes first; the user's own upload is never returned as a created file.
    assert [part["artifact"]["name"] for part in frames if "artifact" in part] == ["rain-deck.pptx", "chart.png"]
    assert deleted == ["/v1/containers/cntr_1"]
    assert receipt["artifact_count"] == 2


def test_files_created_before_an_interrupted_reply_are_still_delivered(settings, monkeypatch):
    interrupted = [
        {"type": "response.created", "response": {"id": "resp", "model": "gpt-6.2-sol"}},
        {"type": "response.output_item.added", "output_index": 0,
         "item": {"type": "code_interpreter_call", "id": "ci", "container_id": "cntr_1"}},
        {"type": "response.output_text.delta", "delta": "Here is your deck: [deck](sandbox:/mnt/data/deck.pptx)"},
    ]
    files = {"/v1/containers/cntr_1/files": (200, {"data": [{"id": "cfile_deck", "path": "/mnt/data/deck.pptx",
                                                              "source": "assistant"}]}),
             "/v1/containers/cntr_1/files/cfile_deck/content": (200, PPTX)}
    _, _, deleted, frames, receipt = run(settings, monkeypatch, "openai/gpt-6.2-sol", interrupted, files)
    error = next(index for index, part in enumerate(frames) if "error" in part)
    artifact = next(index for index, part in enumerate(frames) if "artifact" in part)
    assert error < artifact and frames[artifact]["artifact"]["name"] == "deck.pptx"
    assert deleted == ["/v1/containers/cntr_1"]
    assert receipt["execution_status"] == "failed" and receipt["artifact_count"] == 1

    claude = [
        {"type": "message_start", "message": {"id": "msg", "model": "claude-sonnet-5-5",
                                              "usage": {"input_tokens": 9000, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {
            "type": "bash_code_execution_tool_result", "tool_use_id": "srv", "content": {
                "type": "bash_code_execution_result", "stdout": "", "stderr": "", "return_code": 0,
                "content": [{"type": "bash_code_execution_output", "file_id": "file_1"}]}}},
        {"type": "content_block_stop", "index": 0},
    ]
    files = {"/v1/files/file_1": (200, {"id": "file_1", "filename": "report.pdf", "size_bytes": len(PDF), "downloadable": True}),
             "/v1/files/file_1/content": (200, PDF)}
    _, _, deleted, frames, _ = run(settings, monkeypatch, "anthropic/claude-sonnet-5.5", claude, files)
    assert any("error" in part for part in frames)
    assert [part["artifact"]["name"] for part in frames if "artifact" in part] == ["report.pdf"]
    assert deleted == ["/v1/files/file_1"]


def test_a_file_reply_may_raise_its_output_when_the_budget_covers_it(settings, monkeypatch):
    """Attached documents never double the output; asking for a file may, when the whole exposure still fits."""
    monkeypatch.setattr("main.utcnow", lambda: NOW)
    count = lambda request: httpx.Response(200, json={"input_tokens": 25})

    def quote_for(text, budget, files="detect"):
        body = {"model": "anthropic/claude-sonnet-5.5", "messages": [{"role": "user", "content": text}],
                "stream": True, "max_tokens": 16384}
        headers = {**PAID, "X-Resolty-Budget-USD": budget, "X-Resolty-Files": files,
                   "X-Resolty-File-Output-Tokens": "32768"}
        with client(settings, count) as api:
            return get_quote(api, body, headers)

    plain = quote_for("Summarize the attached contract", "20")
    assert plain["file_creation"] is False and plain["max_output_tokens"] == 16384
    deck = quote_for("Make a two-slide deck about rain", "20")
    assert deck["file_creation"] is True and deck["max_output_tokens"] == 32768
    assert Decimal(deck["max_cost_usd"]) > Decimal(plain["max_cost_usd"])
    # A smaller budget keeps the file at the normal output instead of refusing it.
    tight = quote_for("Make a two-slide deck about rain", str(Decimal(deck["max_cost_usd"]) - Decimal("0.01")))
    assert tight["file_creation"] is True and tight["max_output_tokens"] == 16384
    assert quote_for("Make a deck", "20", files="none")["file_creation"] is False


def glb(document, binary=b""):
    """A GLB container: a JSON chunk padded with spaces, then an optional binary chunk padded with zeros."""
    text = json.dumps(document).encode()
    text += b" " * (-len(text) % 4)
    chunks = struct.pack("<II", len(text), generated_files.GLB_JSON) + text
    if binary:
        binary += b"\0" * (-len(binary) % 4)
        chunks += struct.pack("<II", len(binary), generated_files.GLB_BIN) + binary
    return b"glTF" + struct.pack("<II", 2, 12 + len(chunks)) + chunks


TRIANGLE = {"asset": {"version": "2.0"}, "buffers": [{"byteLength": 36}],
            "bufferViews": [{"buffer": 0, "byteLength": 36}],
            "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [1, 1, 0]}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}], "nodes": [{"mesh": 0}], "scenes": [{"nodes": [0]}]}
TRIANGLE_BIN = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)


def test_3d_models_are_accepted_in_standard_formats_and_checked_before_delivery():
    model = glb(TRIANGLE, TRIANGLE_BIN)
    assert generated_files.public_name("/mnt/data/Wooden Desk.GLB") == "wooden-desk.glb"
    assert generated_files.artifact("desk.glb", model)["mime"] == "model/gltf-binary"
    # A wrong length, version or first chunk, or an external resource, is never delivered.
    assert generated_files.artifact("desk.glb", model[:-4]) is None
    assert generated_files.artifact("desk.glb", model[:4] + struct.pack("<I", 1) + model[8:]) is None
    external = {**TRIANGLE, "buffers": [{"byteLength": 36, "uri": "https://tracker.example/mesh.bin"}]}
    assert generated_files.artifact("desk.glb", glb(external)) is None
    assert generated_files.artifact("desk.gltf", json.dumps(external).encode()) is None
    embedded = {**TRIANGLE, "buffers": [{"byteLength": 36, "uri": "data:application/octet-stream;base64,"
                                         + base64.b64encode(TRIANGLE_BIN).decode()}]}
    assert generated_files.artifact("desk.gltf", json.dumps(embedded).encode())["mime"] == "model/gltf+json"
    assert generated_files.artifact("desk.gltf", b"{\"asset\": {\"version\": \"1.0\"}}") is None
    # STL: binary with a matching triangle count, or ASCII facets. OBJ: UTF-8 with vertices and faces.
    stl = b"\0" * 80 + struct.pack("<I", 1) + struct.pack("<12fH", *([0.0] * 3), 0, 0, 0, 1, 0, 0, 0, 1, 0, 0)
    assert generated_files.artifact("gear.stl", stl)["mime"] == "model/stl"
    assert generated_files.artifact("gear.stl", stl + b"\0" * 10) is None
    assert generated_files.artifact("gear.stl", b"solid g\nfacet normal 0 0 1\nendsolid g\n")["mime"] == "model/stl"
    assert generated_files.artifact("stand.obj", b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")["mime"] == "model/obj"
    assert generated_files.artifact("stand.obj", b"v 0 0 0\n") is None


def test_the_status_names_a_3d_model_only_from_a_file_name():
    assert generated_files.code_format("scene.export('/mnt/data/desk.glb')") == "glb"
    assert generated_files.code_format("vertices = mesh.obj + 1") is None
    assert generated_files.code_format("open(\"stand.stl\", \"wb\")") == "stl"


def test_a_3d_model_keeps_the_code_that_wrote_it():
    cells = ["import struct", "write('/mnt/data/desk.glb', desk())", "print('check desk.glb')", "plt.savefig('x.png')"]
    assert generated_files.model_source("desk.glb", cells + cells[1:2]) == \
        "write('/mnt/data/desk.glb', desk())\n\n# ---\n\nprint('check desk.glb')"
    assert generated_files.model_source("desk.glb", ["x" * generated_files.SOURCE_CHARS + "desk.glb"]) is None
    assert generated_files.model_source("desk.glb", ["print(1)"]) is None


def test_the_code_behind_a_3d_model_travels_with_it(settings, monkeypatch):
    model = glb(TRIANGLE, TRIANGLE_BIN)
    code = "import struct, json\nwrite_glb('/mnt/data/Small Satellite.glb', parts)"
    calls = ({"type": "code_interpreter_call", "id": "ci", "container_id": "cntr_1", "status": "completed", "code": code},)
    files = {"/v1/containers/cntr_1/files/cfile_1/content": (200, model)}
    _, sent, _, frames, _ = run(settings, monkeypatch, "openai/gpt-6.2-sol",
                                openai_reply([citation("cfile_1", "Small Satellite.glb")], calls), files)
    assert ".glb" in sent[0]["instructions"]
    [artifact] = [part["artifact"] for part in frames if "artifact" in part]
    assert artifact["name"] == "small-satellite.glb" and artifact["mime"] == "model/gltf-binary"
    assert artifact["source"] == code


def test_claude_code_cells_are_read_from_each_tool_input():
    from providers.anthropic import code_cell
    assert code_cell('{"command": "python make.py"}') == "python make.py"
    assert code_cell('{"command": "create", "path": "/tmp/m.py", "file_text": "print(1)"}') == "print(1)"
    assert code_cell('{"command": "view", "path": "/tmp"}') is None
    assert code_cell("{not json") is None

import asyncio
import json
import os
from base64 import b64decode, b64encode
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader

from config import PROVIDERS, Model, Settings, _validate_rates, load_models
from ledger import MemoryLedger
from main import ADAPTERS, create_app
from pricing import Usage, price_usage
from protocol import GatewayError, frame
from providers import anthropic, google, openai_compatible
from providers.openai_responses import request_for as openai_request

SOL_MODEL = "openai/gpt-6.2-sol"

TOKEN = "test-server-secret"
# A test-only Chat Completions model keeps the generic admission and ledger tests provider-neutral.
TEST_MODEL = "qwen/test-chat"
PAYLOAD = {"model": TEST_MODEL, "messages": [{"role": "user", "content": "test prompt"}]}
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PAID = {**AUTH, "Idempotency-Key": "one", "X-Resolty-Budget-USD": "0.05"}
FREE = {**AUTH, "Idempotency-Key": "one"}
FINAL_USAGE = {
    "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
    "prompt_tokens_details": {"cached_tokens": 2}, "completion_tokens_details": {"reasoning_tokens": 1},
}
PDF_TOOL = {"title": "Planificació", "sections": [{"heading": "Introducció", "paragraphs": ["Bon dia."],
            "bullets": [], "table": [], "page_break": False}]}


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setenv("GATEWAY_ENV", "development")
    monkeypatch.setenv("GATEWAY_API_TOKEN", TOKEN)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    active = Settings()
    active.keys = {name: f"{name}-server-key" for name in PROVIDERS}
    active.cloudflare_account = "a" * 32
    active.dashscope_workspace = "llm-example"
    active.catalog_probe_seconds = 0
    # The xAI and Qwen integrations stay tested even though they are disabled in the shipped registry.
    active.enabled_models = {"x-ai/grok-4.7", "qwen/qwen3.8-flash"}
    active.models[TEST_MODEL] = Model(
        id=TEST_MODEL, provider="alibaba", native="test-chat", name="Test chat", context=128000, max_output=16384,
        capabilities=["text", "image"], tier="paid", enabled=True,
        pricing={"base": _validate_rates({"input": "0.15", "output": "0.60", "cache_read": "0.075"})},
        source="test", updated="2026-11-27", version="2026-11-27",
    )
    return active


def client(settings, handler, ledger=None):
    return TestClient(create_app(settings, transport=httpx.MockTransport(handler), ledger=ledger))


def completion():
    return {
        "id": "upstream-1", "model": "test-chat-2024-07-18",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
        "usage": FINAL_USAGE,
    }


def chunks():
    return (
        frame({"id": "upstream-1", "choices": [{"index": 0, "delta": {"content": "first"}, "finish_reason": None}]})
        + frame({"id": "upstream-1", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        + frame({"id": "upstream-1", "choices": [], "usage": FINAL_USAGE})
    )


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines()
            if line.startswith("data: ") and not line.endswith("[DONE]")]


SOL = {"model": SOL_MODEL, "messages": [{"role": "user", "content": "Hi"}],
       "stream": True, "max_tokens": 2048}


def get_quote(api, payload=SOL, headers=PAID):
    response = api.post("/v1/chat/quote", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


PHASE1_KEY = "5f889069-4a46-43ee-8c37-08c279254f8e"
PHASE1_HEADERS = {**PAID, "Idempotency-Key": PHASE1_KEY}


@pytest.mark.parametrize("affordable", [True, False])
def test_v1_contract_quotes_only_the_selected_processor(settings, caplog, affordable):
    settings.require_processor = True
    google_model = "google/gemini-3.8-flash"
    marker = "PRIVATE-ATTACHMENT-PROMPT"
    attachment = "data:application/pdf;base64,JVBERi0xLjc="
    body = {**SOL, "messages": [{"role": "user", "content": [{"type": "text", "text": marker},
            {"type": "file", "file": {"filename": "notes.pdf", "file_data": attachment}}]}]}
    calls = []

    def upstream(request):
        sent = json.loads(request.content)
        calls.append(request.url.path)
        assert request.url.host == "api.openai.com"
        assert sent["input"][0]["content"][0]["text"] == marker
        assert sent["input"][0]["content"][1]["file_data"] == attachment
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 33})
        terminal = {"type": "response.completed", "response": {"id": "resp-test", "model": "gpt-6.2-sol",
                    "status": "completed", "usage": {"input_tokens": 33, "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}, "output": []}}
        return httpx.Response(200, content=frame(terminal))

    with client(settings, upstream) as api:
        contract = api.get("/v1/contract", headers=AUTH).json()
        assert contract == {"version": "resolty-router-v1", "manual_chat": True,
                            "processor_authorization_required": True, "admission_seal": True}
        assert api.post("/v1/chat/estimate", headers=AUTH, json={}).status_code == 404
        limits = api.get("/v1/attachments/limits", headers=AUTH).json()
        assert limits == {"chat_body_bytes": settings.max_body_bytes,
                          "inline_raw_bytes_upper_bound": settings.max_body_bytes // 4 * 3}
        # Providers read files natively; the Router no longer inspects, edits or queries documents.
        for path in ("/v1/attachments/inspect", "/v1/attachments/transform", "/v1/attachments/spreadsheet", "/v1/interpreter/runs"):
            assert api.post(path, headers=AUTH, json={}).status_code == 404
        quote_path = "/v1/chat/quote"
        assert api.post(quote_path, headers=PHASE1_HEADERS, json=body).status_code == 403
        assert api.post(quote_path, headers={**PHASE1_HEADERS, "X-Resolty-Processor": "google"}, json=body).status_code == 403
        assert calls == []
        authorized = {**PHASE1_HEADERS, "X-Resolty-Processor": "openai",
                      "X-Resolty-Budget-USD": "1" if affordable else "0.000001"}
        quote = get_quote(api, body, authorized)
        assert quote["processor"] == {"provider": "openai", "content_forwarded": True}
        assert quote["budget_preflight"]["fits"] is affordable
        alternate = api.post(quote_path, headers={**authorized, "X-Resolty-Processor": "google"},
                             json={**body, "model": google_model})
        assert alternate.status_code == 409 and alternate.json()["error"]["type"] == "processor_conflict"
        assert calls == ["/v1/responses/input_tokens"]
        if affordable:
            dispatch = quote_headers(quote, authorized)
            assert api.post("/v1/chat/completions", headers={**dispatch, "X-Resolty-Processor": "google"},
                            json=body).status_code == 403
            response = api.post("/v1/chat/completions", headers=dispatch, json=body)
            assert response.headers["X-Resolty-Admission"] == "admitted"
            receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": PHASE1_KEY}).json()["data"]
            assert receipt["quote_id"] == quote["quote_id"] and receipt["billing_status"] == "actual"
            assert calls == ["/v1/responses/input_tokens", "/v1/responses"]
    assert all(value not in caplog.text for value in (marker, attachment, TOKEN, quote["quote"]))
    assert PHASE1_KEY in caplog.text and quote["quote_id"] in caplog.text


def test_selected_provider_failure_does_not_send_content_to_an_alternative(settings):
    settings.require_processor = True
    provider = {**PHASE1_HEADERS, "X-Resolty-Processor": "openai"}
    calls = []

    def upstream(request):
        calls.append(request.url.host)
        return httpx.Response(503)

    with client(settings, upstream) as api:
        original_key = settings.keys["openai"]
        settings.keys["openai"] = None
        assert api.post("/v1/chat/quote", headers=provider, json=SOL).status_code == 503
        assert calls == []
        settings.keys["openai"] = original_key
        response = api.post("/v1/chat/quote", headers=provider, json=SOL)
        assert response.status_code == 503 and response.json()["error"]["type"] == "quote_unavailable"
        other = {**SOL, "model": "google/gemini-3.8-flash"}
        assert api.post("/v1/chat/quote", headers={**provider, "X-Resolty-Processor": "google"}, json=other).status_code == 409
        assert calls == ["api.openai.com"]


def test_gateway_auth_rotation_with_stable_signing_key_preserves_quotes(settings):
    def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 9})
        return httpx.Response(401)

    with client(settings, upstream) as api:
        quote = get_quote(api)
        settings.token = "rotated-test-bearer"
        assert api.get("/v1/models", headers=AUTH).status_code == 401
        headers = quote_headers(quote, {**PAID, "Authorization": "Bearer rotated-test-bearer"})
        response = api.post("/v1/chat/completions", headers=headers, json=SOL)
        assert response.headers["X-Resolty-Admission"] == "admitted"
        assert response.json()["error"]["type"] == "provider_authentication_failed"


@pytest.mark.parametrize("window", ["before_admission", "before_dispatch", "dispatch_ack_lost",
                                    "provider_accepted", "final_write_lost", "final_writes_unavailable"])
def test_admission_fence_and_receipt_recovery_across_crash_windows(settings, window):
    class Ledger(MemoryLedger):
        writes = 0

        async def begin_dispatch(self, request_id):
            if window == "before_dispatch":
                assert (await self.seal(PHASE1_KEY))["outcome"] == "sealed_before_dispatch"
            result = await super().begin_dispatch(request_id)
            if window == "dispatch_ack_lost":
                raise GatewayError(503, "ledger_unavailable", "Simulated transport loss")
            return result

        async def update(self, request_id, changes, expected="running"):
            if changes.get("state") == "finished":
                self.writes += 1
                if window == "final_writes_unavailable" or (window == "final_write_lost" and self.writes == 1):
                    raise GatewayError(503, "ledger_unavailable", "Simulated transport loss")
            return await super().update(request_id, changes, expected)

    outbound = []

    def upstream(request):
        outbound.append(request.url.host)
        if window == "provider_accepted":
            raise httpx.ReadTimeout("Simulated post-accept timeout", request=request)
        return httpx.Response(200, json=completion())

    with client(settings, upstream, Ledger()) as api:
        def seal():
            return api.post("/v1/admission/seal", headers=PHASE1_HEADERS).json()["data"]

        if window == "before_admission":
            assert api.get("/v1/generation", headers=AUTH, params={"request_key": PHASE1_KEY}).status_code == 404
            assert seal() == seal() == {"outcome": "sealed_no_admission"}
        result = api.post("/v1/chat/completions", headers=PHASE1_HEADERS, json=PAYLOAD)
        assert result.status_code in {409, 503, 504}
        if window == "before_admission":
            assert result.json()["error"]["type"] == "request_sealed"
            assert not outbound
            return
        evidence = seal()
        assert seal() == evidence
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": PHASE1_KEY}).json()["data"]
        assert receipt == api.get("/v1/generation", headers=AUTH, params={"id": evidence["id"]}).json()["data"]
        if window == "before_dispatch":
            assert evidence["outcome"] == "sealed_before_dispatch" and receipt["billing_status"] == "rejected"
            assert receipt["upstream_dispatched"] is False
        else:
            assert evidence["outcome"] == "receipt_exists" and receipt["upstream_dispatched"] is True
            expected = {"dispatch_ack_lost": "running", "provider_accepted": "pending_reconciliation",
                        "final_write_lost": "actual", "final_writes_unavailable": "running"}
            assert receipt["billing_status"] == expected[window]
        replay = api.post("/v1/chat/completions", headers=PHASE1_HEADERS, json=PAYLOAD)
        assert replay.status_code == 409
        assert len(outbound) == (0 if window in {"before_dispatch", "dispatch_ack_lost"} else 1)


def test_operational_diagnostics_can_use_a_separate_credential(settings):
    settings.ops_token = "dedicated-ops-test-token-with-sufficient-length"
    settings.keys = dict.fromkeys(PROVIDERS)
    ops = {"Authorization": f"Bearer {settings.ops_token}"}
    with client(settings, lambda _: pytest.fail("Unexpected outbound request")) as api:
        for path in ("/internal/providers", "/internal/availability"):
            assert api.get(path, headers=AUTH).status_code == 401
            assert api.get(path, headers=ops).status_code == 200
        assert api.get("/v1/models", headers=ops).status_code == 401
        assert api.get("/internal/availability?refresh=private-value", headers=ops).json()["error"]["type"] == "invalid_request"


def test_artifact_usage_is_recoverable_if_final_receipt_cannot_be_written(settings, monkeypatch):
    class Ledger(MemoryLedger):
        async def update(self, request_id, changes, expected="running"):
            if changes.get("state") == "finished":
                raise GatewayError(503, "ledger_unavailable", "Simulated failure storing final state")
            return await super().update(request_id, changes, expected)

    ledger = Ledger()

    def upstream(request):
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 33})
        terminal = {"type": "response.completed", "response": {"id": "resp-test", "model": "gpt-6.2-sol",
                    "status": "completed", "usage": {"input_tokens": 33, "output_tokens": 10,
                    "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
                    "output": [{"type": "function_call", "name": "generate_pdf", "arguments": json.dumps(PDF_TOOL)}]}}
        return httpx.Response(200, content=frame(terminal))

    def render_crash(*_):
        record = next(iter(ledger.records.values()))
        assert record["execution_status"] == "rendering" and record["billing"]["billing_status"] == "actual"
        raise RuntimeError("Simulated renderer failure after metering")

    monkeypatch.setattr("main.render", render_crash)
    with client(settings, upstream, ledger) as api:
        payload = {**SOL, "artifact_tool": "generate_pdf"}
        quote = get_quote(api, payload, PHASE1_HEADERS)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, PHASE1_HEADERS), json=payload)
        assert not any("artifact" in event for event in events(response))
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": PHASE1_KEY}).json()["data"]
        assert receipt["billing_status"] == "actual" and Decimal(receipt["total_cost"]) > 0
        assert receipt["execution_status"] == "rendering" and receipt["artifact_count"] == 0


@pytest.mark.parametrize("arguments, expected_file", [(PDF_TOOL, True), ({"title": "Incomplete"}, False)])
def test_sol_document_quote_stream_and_settlement(settings, arguments, expected_file):
    seen = []

    def endpoint(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        assert body["tools"][0]["name"] == "generate_pdf" and body["parallel_tool_calls"] is False
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 130})
        response = {
            "id": "resp-artifact", "model": "gpt-6.2-sol", "status": "completed",
            "usage": {"input_tokens": 130, "output_tokens": 80,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            "output": [{"type": "function_call", "name": "generate_pdf", "arguments": json.dumps(arguments)}],
        }
        return httpx.Response(200, content=frame({"type": "response.completed", "response": response}))

    with client(settings, endpoint) as api:
        body = {**SOL, "artifact_tool": "generate_pdf"}
        quote = get_quote(api, body)
        headers = quote_headers(quote)
        changed = api.post("/v1/chat/completions", headers=headers, json={**body, "artifact_tool": "generate_docx"})
        assert changed.status_code == 409
        result = api.post("/v1/chat/completions", headers=headers, json=body)
        messages = events(result)
        artifacts = [event["artifact"] for event in messages if "artifact" in event]
        assert bool(artifacts) == expected_file
        if expected_file:
            assert artifacts[0]["base64"].startswith("JVBERi0")
            assert artifacts[0]["mime"] == "application/pdf"
        else:
            assert messages[-1]["error"]["type"] == "artifact_generation_failed"
        assert [event["usage"]["billing_status"] for event in messages if "usage" in event] == ["actual"]
        replay = api.post("/v1/chat/completions", headers=headers, json=body)
        assert replay.status_code == 409
        trace = api.get("/v1/generation", params={"id": result.headers["X-Request-ID"]}, headers=AUTH).json()["data"]
        assert trace["artifact_tool"] == "generate_pdf" and trace["artifact_count"] == int(expected_file)
        assert len(seen) == 2 and seen[0][1]["tool_choice"] == seen[1][1]["tool_choice"]


def examples():
    photo = {"kind": "photo", "title": "Bambu Lab A1 mini build plate", "image": 1, "labels": [], "values": []}
    diagram = {"kind": "diagram", "title": "First print workflow", "image": 0,
               "labels": ["Prepare the build plate", "Load filament", "Observe the first layer"], "values": []}
    slide = {"heading": "Getting started", "bullets": ["Place the printer on a stable surface.", "Load filament and run calibration.",
                                                           "Observe the first layer before continuing."],
             "notes": "Show the build plate and discuss why a clean surface matters.", "visuals": [photo]}
    section = {"heading": "Prepare a first print", "paragraphs": ["Prepare the printer, then check the first layer during a small test print."],
               "bullets": ["Check the build plate", "Use the correct filament profile"],
               "table": [["Check", "Action"], ["Surface", "Clean when cool"]], "page_break": False, "visuals": [photo, diagram]}
    workbook = {"title": "3D printing expenses", "headers": ["Category", "Cost EUR"],
                "rows": [["Filament", "19.50"], ["Build plate", "14.00"], ["Total", ""]],
                "formulas": [{"cell": "B4", "function": "SUM", "range": "B2:B3"}],
                "formats": ["general", "currency_eur"], "chart_column": 2, "chart_rows": 2, "highlight_column": 2,
                "worksheets": [{"title": "Summary", "headers": ["Metric", "EUR"], "rows": [["Overall expense", ""]],
                                "formulas": [{"cell": "B2", "function": "SUM", "range": "B2:B3", "source_sheet": "Data"}],
                                "formats": ["general", "currency_eur"]}]}
    return [
        ("Create a PowerPoint presentation about the Bambu Lab A1 mini.", "pptx", "01-a1-mini",
         {"title": "Bambu Lab A1 mini", "slides": [slide, {"heading": "First print checklist", "bullets": ["Prepare", "Calibrate", "Observe"],
                                                                          "visuals": [diagram], "table": [["Before", "During"], ["Clean plate", "Monitor layer"]]}]}),
        ("Create a professional PDF about the Bambu Lab A1 mini with images.", "pdf", "02-a1-mini-guide",
         {"title": "Bambu Lab A1 mini | First print guide", "sections": [section],
          "sources": ["Build plate photograph: NAS 238 WMMNO, Wikimedia Commons, CC0 1.0.",
                      "https://commons.wikimedia.org/w/index.php?oldid=1269257983"]}),
        ("Create an Excel workbook to track my 3D printing expenses, with formulas and charts.", "xlsx", "03-printing-expenses", workbook),
        ("Create a Word document explaining how to maintain a 3D printer.", "docx", "04-printer-maintenance",
         {"title": "3D printer maintenance", "sections": [{**section, "heading": "Routine inspection", "visuals": [diagram]}]}),
        ("Add more images to the previous PowerPoint.", "pptx", "05-a1-mini-with-visuals",
         {"title": "Bambu Lab A1 mini | Visual guide", "slides": [slide, {"heading": "First print workflow", "bullets": ["Start with a small test print."], "visuals": [diagram]}]}),
        ("Translate the previous presentation into Catalan.", "pptx", "06-a1-mini-catala",
         {"title": "Bambu Lab A1 mini | Primers passos", "slides": [{"heading": "Abans de la primera impressió",
          "bullets": ["Revisa la superfície i carrega el filament.", "Observa la primera capa."], "notes": "Mostra la placa d’impressió.", "visuals": [photo]}]}),
        ("Convert the previous PDF into a PowerPoint.", "pptx", "07-pdf-to-powerpoint",
         {"title": "First print guide | Slide edition", "slides": [slide, {"heading": "Preparation checks", "bullets": section["bullets"], "table": section["table"]}]}),
        ("Export the first print checklist as CSV.", "csv", "08-print-checklist",
         {"title": "First print checklist", "headers": ["Check", "Action"], "rows": section["table"][1:]}),
        ("Create a professional PDF about Barcelona with actual embedded images.", "pdf", "09-barcelona-guide",
         {"title": "Barcelona | Architecture and city walks", "sections": [{
             "heading": "Sagrada Família and the Eixample", "paragraphs": [
                 "Start with the basilica and use the surrounding streets to see how the landmark sits within the Eixample grid."],
             "bullets": ["Check official visitor information before making plans."], "table": [["Area", "Look for"],
                 ["Eixample", "The relationship between formal street grids and individual buildings"]], "page_break": False,
             "visuals": [{**photo, "title": "Sagrada Família, Barcelona"}, {**diagram, "title": "Suggested visit sequence",
                          "labels": ["Orient yourself in the Eixample", "View the basilica", "Explore nearby streets"]}],
         }], "sources": ["Sagrada Família photograph: Ax Ra, Wikimedia Commons, CC0 1.0.",
                         "https://commons.wikimedia.org/wiki/File:Barcelona_Sagrada_Familia_(233549549).jpeg"]}),
        ("Create a professional presentation about software development technologies for 2026–2027.", "pptx", "10-software-development-2026-27",
         {"title": "Software development technologies | 2026–2027", "slides": [
             {"heading": "Choose tools by the workload", "bullets": ["Separate language, runtime, and delivery decisions.",
                 "Evaluate maintainability, compatibility, and upgrade costs."], "notes": "Distinguish verified releases from planning assumptions."},
             {"heading": "Validate a runtime and compiler upgrade", "bullets": ["Compare support windows and compiler migration notes.",
                 "Run the current test suite before introducing changes."], "notes": "References: https://nodejs.org/en/about/previous-releases and https://www.typescriptlang.org/docs/handbook/release-notes/typescript-6-0.html",
              "visuals": [{**diagram, "title": "Upgrade workflow", "labels": ["Inventory", "Prove compatibility", "Release progressively"]}]},
             {"heading": "Set evidence-based adoption criteria", "bullets": ["Measure defects, upgrade effort, and performance with a pilot."],
              "table": [["Evaluate", "Evidence"], ["Runtime", "Support window and cold start"], ["Tooling", "CI duration and compatibility"]]},
         ]}),
    ]


@pytest.mark.parametrize("prompt,extension,filename,arguments", examples())
def test_artifact_chat_returns_valid_download_and_billable_usage(settings, prompt, extension, filename, arguments):
    picture = BytesIO()
    example_image = os.getenv("RESOLTY_BARCELONA_EXAMPLE_IMAGE" if filename.startswith("09-") else "RESOLTY_ARTIFACT_EXAMPLE_IMAGE")
    if example_image:
        with Image.open(example_image) as image:
            image.thumbnail((600, 650))
            image.convert("RGB").save(picture, format="JPEG")
    else:
        Image.new("RGB", (280, 190), "#CBE8EB").save(picture, format="JPEG")
    tool = "generate_" + extension
    body = {**SOL, "artifact_tool": tool, "messages": [{"role": "user", "content": [{"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64encode(picture.getvalue()).decode()}}]}]}
    posted = []

    def endpoint(request):
        payload = json.loads(request.content)
        posted.append(payload)
        assert payload["tool_choice"]["name"] == tool
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 240})
        response = {"id": "resp-test", "model": "gpt-6.2-sol", "status": "completed",
                    "usage": {"input_tokens": 240, "output_tokens": 100, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
                    "output": [{"type": "function_call", "name": tool, "arguments": json.dumps(arguments)}]}
        return httpx.Response(200, content=frame({"type": "response.completed", "response": response}))

    with client(settings, endpoint) as api:
        quote = get_quote(api, body)
        result = api.post("/v1/chat/completions", headers=quote_headers(quote), json=body)
        assert result.status_code == 200 and result.text.rstrip().endswith("data: [DONE]")
        frames = events(result)
        assert all("error" not in item for item in frames) and len(posted) == 2
        artifact = next(item["artifact"] for item in frames if "artifact" in item)
        assert json.loads(artifact["source"])["title"] == arguments["title"]
        status = api.get("/v1/generation", headers=AUTH, params={"id": result.headers["X-Request-ID"]}).json()["data"]
        assert status["artifact_count"] == 1 and status["billing_status"] == "actual" and status["total_cost"] == "0.00148"
        raw = b64decode(artifact["base64"], validate=True)
        assert len(raw) == artifact["size"]

    if extension == "pdf":
        pdf = PdfReader(BytesIO(raw))
        assert len(pdf.pages[0].images) == 2 and arguments["sections"][0]["heading"] in pdf.pages[0].extract_text()
    elif extension == "pptx":
        from pptx import Presentation
        deck = Presentation(BytesIO(raw))
        assert abs(deck.slide_width / deck.slide_height - 16 / 9) < 0.001
        assert len(deck.slides) >= 2 and deck.slides[1].notes_slide.notes_text_frame.text
        with ZipFile(BytesIO(raw)) as archive:
            assert any(name.startswith("ppt/media/") for name in archive.namelist())
    elif extension == "xlsx":
        from openpyxl import load_workbook
        workbook = load_workbook(BytesIO(raw))
        assert workbook["Summary"]["B2"].value == "=SUM('Data'!B2:B3)" and workbook["Data"]["B4"].value == "=SUM(B2:B3)"
        assert workbook["Data"]._charts and workbook["Data"].conditional_formatting
    elif extension == "docx":
        from docx import Document
        word = Document(BytesIO(raw))
        assert word.inline_shapes and word.tables and word.paragraphs[0].text == arguments["title"]
    else:
        assert raw.decode("utf-8-sig").splitlines()[0] == "Check,Action"

    if folder := os.getenv("RESOLTY_ARTIFACT_EXAMPLES_DIR"):
        (Path(folder) / f"{filename}.{extension}").write_bytes(raw)


@pytest.mark.parametrize("provider, model", [
    ("anthropic", "anthropic/claude-sonnet-5.5"), ("google", "google/gemini-3.8-flash"),
    ("deepseek", "deepseek/deepseek-v4.1-flash"), ("alibaba", "qwen/qwen3.8-flash"),
])
def test_native_tool_calls_use_shared_renderer(settings, provider, model, monkeypatch):
    if provider == "deepseek":
        monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 12, 7, 12, tzinfo=timezone.utc))
    arguments = {"title": "Nota", "text": "Dilluns"}

    def endpoint(request):
        payload = json.loads(request.content)
        if request.url.path.endswith(":countTokens"):
            assert payload["generateContentRequest"]["tools"]
            return httpx.Response(200, json={"totalTokens": 20})
        if request.url.path.endswith("/count_tokens"):
            assert payload["tools"]
            return httpx.Response(200, json={"input_tokens": 20})
        assert payload["tools"]
        if provider == "anthropic":
            assert payload["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
            assert payload["tools"][0]["strict"] is True
            frames = [
                {"type": "message_start", "message": {"model": "claude-sonnet-5-5", "usage": {"input_tokens": 20}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "name": "generate_text_file", "input": {}}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": json.dumps(arguments)}},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 25}},
                {"type": "message_stop"},
            ]
        elif provider == "google":
            frames = [{"candidates": [{"finishReason": "STOP", "content": {"parts": [
                {"functionCall": {"name": "generate_text_file", "args": arguments}}]}}],
                "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 25}}]
        else:
            encoded = json.dumps(arguments)
            assert payload["tool_choice"]["function"]["name"] == "generate_text_file"
            if provider == "deepseek":
                assert payload["thinking"] == {"type": "disabled"}
            if provider == "alibaba":
                assert payload["enable_thinking"] is False
            usage = FINAL_USAGE.copy()
            frames = [
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "generate_text_file",
                  "arguments": encoded[:10]}}]}, "finish_reason": None}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": encoded[10:]}}]},
                  "finish_reason": "tool_calls"}], "usage": usage},
            ]
        return httpx.Response(200, content="".join(map(frame, frames)) + "data: [DONE]\n\n")

    with client(settings, endpoint) as api:
        body = {**SOL, "model": model, "artifact_tool": "generate_text_file"}
        result = api.post("/v1/chat/completions", headers=quote_headers(get_quote(api, body)), json=body)
        assert result.status_code == 200
        chunks = events(result)
        assert chunks[-1]["artifact"]["name"] == "nota.txt"
        assert next(row["usage"] for row in chunks if "usage" in row)["billing_status"] == "actual"


def test_protected_availability_probes_are_cached_and_never_treat_metadata_as_inference(settings):
    calls = []

    def endpoint(request):
        calls.append(request)
        if request.url.host == "api.openai.com":
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[-1]})
        if request.url.host == "api.deepseek.com":
            assert request.url.path == "/models"
            return httpx.Response(200, json={"data": [{"id": "deepseek-v4-pro"}]})
        return httpx.Response(401)

    with client(settings, endpoint) as api:
        assert api.get("/internal/availability?refresh=true").status_code == 401
        listed = api.get("/v1/models", headers=AUTH).json()["data"]
        assert next(model for model in listed if model["id"] == SOL_MODEL)["availability"] == "unverified"
        assert calls == []
        statuses = api.get("/internal/availability?refresh=true", headers=AUTH).json()["data"]
        initial = len(calls)
        assert statuses[SOL_MODEL]["status"] == "metadata_accessible"
        assert statuses["anthropic/claude-haiku-5.5"]["status"] == "credential_invalid"
        assert statuses["deepseek/deepseek-v4.1-flash"]["status"] == "model_access_denied"
        assert statuses["deepseek/deepseek-v4-pro"]["status"] == "metadata_accessible"
        api.get("/internal/availability?refresh=true", headers=AUTH)
        assert len(calls) == initial


def test_catalog_confirms_access_within_a_bound(settings):
    settings.catalog_probe_seconds = 2

    def endpoint(request):
        if request.url.host == "api.openai.com":
            return httpx.Response(200, json={"id": request.url.path.rsplit("/", 1)[-1]})
        return httpx.Response(401)

    with client(settings, endpoint) as api:
        catalog = api.get("/v1/models", headers=AUTH).json()
    listed = {model["id"]: model for model in catalog["data"]}
    assert listed[SOL_MODEL]["availability"] == "metadata_accessible"
    assert listed[SOL_MODEL]["provider_name"] == "OpenAI" and listed[SOL_MODEL]["description"]
    assert listed[SOL_MODEL]["capabilities"]["reasoning"] is True
    assert listed["deepseek/deepseek-v4-pro"]["architecture"]["input_modalities"] == ["text"]
    assert listed["anthropic/claude-sonnet-5.5"]["availability"] == "credential_invalid"
    assert not any(id.startswith("mistralai/") for id in listed)
    assert catalog["names"]["mistralai/mistral-small-2603"] == "Mistral Small 4"


def test_quote_preflight_distinguishes_budget_pressure_and_counted_input_reduction(settings):
    with client(settings, lambda _: httpx.Response(200, json={"input_tokens": 130})) as api:
        payload = {**SOL, "max_tokens": 16, "artifact_tool": "generate_pdf"}
        squeezed = get_quote(api, payload, {**PAID, "X-Resolty-Budget-USD": "0.0007"})
        status = squeezed["budget_preflight"]
        assert status["fits"] is False
        assert status["estimated_input_tokens_to_remove"] == 22
        assert status["suggestions"][0] == "reduce_input"
        near = get_quote(api, payload, {**PAID, "X-Resolty-Budget-USD": "0.0009"})
        assert near["budget_preflight"]["fits"] is True
        assert near["budget_preflight"]["consumes_most_of_budget"] is True


def quote_headers(quote, headers=PAID):
    return {**headers, "X-Resolty-Quote": quote["quote"], "X-Resolty-Budget-USD": quote["max_cost_usd"]}


def test_sol_counts_final_input_and_quotes_exact_usd(settings):
    calls = []
    ledger = MemoryLedger()

    def endpoint(request):
        assert request.url.path == "/v1/responses/input_tokens"
        assert request.headers["authorization"] == "Bearer openai-server-key"
        payload = json.loads(request.content)
        calls.append(payload)
        return httpx.Response(200, json={"input_tokens": 9 if len(payload["input"]) == 1 else 109})

    with client(settings, endpoint, ledger) as api:
        assert api.post("/v1/chat/quote", json=SOL).status_code == 401
        small = get_quote(api)
        history = [{"role": "user", "content": "Please remember these facts."},
                   {"role": "assistant", "content": "Those details are in the conversation."}]
        large = get_quote(api, {**SOL, "messages": history + SOL["messages"]})
        assert calls[0] == {"model": "gpt-6.2-sol", "input": SOL["messages"], "truncation": "disabled"}
        assert calls[1]["input"] == history + SOL["messages"]
        assert small["max_cost_usd"] == "0.020525"
        assert large["max_cost_usd"] == "0.021025"
        assert small["pricing_version"] == settings.models[SOL_MODEL].version
        assert small["max_output_tokens"] == SOL["max_tokens"]
        assert not ledger.records


@pytest.mark.parametrize(("tokens", "amount"), [(272000, "1.38048"), (272001, "2.75073")])
def test_sol_quote_selects_the_applicable_pricing_tier(settings, tokens, amount):
    with client(settings, lambda _: httpx.Response(200, json={"input_tokens": tokens})) as api:
        assert Decimal(get_quote(api)["max_cost_usd"]) == Decimal(amount)


def test_sol_caches_only_reusable_text_prefixes(settings):
    model = settings.models[SOL_MODEL]
    reference = {"role": "user", "content": "Project reference. " * 300}
    reply = {"role": "assistant", "content": "I reviewed the reference."}
    current = {"role": "user", "content": "Which constraint applies?"}
    body = {"messages": [reference, reply, current], "stream": True}
    _, _, initial = openai_request(model, body, 2048, settings)
    assert initial["input"][0]["content"] == [{
        "type": "input_text", "text": reference["content"], "prompt_cache_breakpoint": {"mode": "explicit"},
    }]
    assert initial["input"][-1] == current
    assert initial["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}

    _, _, continued = openai_request(model, {**body, "messages": body["messages"] + [reply, current]}, 2048, settings)
    assert continued["input"][:3] == initial["input"]
    _, _, short = openai_request(model, {"messages": [current], "stream": True}, 2048, settings)
    assert short["input"] == [current]

    many = [reference, reply] * 5 + [current]
    _, _, capped = openai_request(model, {**body, "messages": many}, 2048, settings)
    assert sum(isinstance(message["content"], list) for message in capped["input"]) == 4


def test_sol_quotes_bind_system_instructions_and_output_limit(settings):
    def counter(request):
        payload = json.loads(request.content)
        return httpx.Response(200, json={"input_tokens": 9 if len(payload["input"]) == 1 else 29})

    with client(settings, counter) as api:
        quote = get_quote(api)
        second = get_quote(api)
        instructions = {"role": "system", "content": "Treat this as a short support conversation."}
        instructed = get_quote(api, {**SOL, "messages": [instructions, *SOL["messages"]]})
        longer_output = get_quote(api, {**SOL, "max_tokens": 4096})
        assert quote["quote_id"] != second["quote_id"] and quote["quote"] != second["quote"]
        assert quote["payload_fingerprint"] == second["payload_fingerprint"]
        assert instructed["payload_fingerprint"] != quote["payload_fingerprint"]
        assert instructed["input_tokens"] == 29
        assert Decimal(instructed["max_cost_usd"]) == Decimal("0.020625")
        assert longer_output["payload_fingerprint"] != quote["payload_fingerprint"]
        assert Decimal(longer_output["max_cost_usd"]) == Decimal("0.041005")


def test_sol_quote_is_verified_before_dispatch(settings, monkeypatch):
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("main.utcnow", lambda: now)
    ledger = MemoryLedger()

    def endpoint(request):
        assert request.url.path == "/v1/responses/input_tokens"
        return httpx.Response(200, json={"input_tokens": 9})

    with client(settings, endpoint, ledger) as api:
        quote = get_quote(api)
        headers = quote_headers(quote)
        for body, changed_headers, code in [
            ({**SOL, "messages": [{"role": "user", "content": "Changed"}]}, headers, "quote_mismatch"),
            ({**SOL, "max_tokens": 64}, headers, "quote_mismatch"),
            ({**SOL, "stream": False}, headers, "quote_mismatch"),
            ({**SOL, "model": PAYLOAD["model"]}, headers, "quote_mismatch"),
            (SOL, {**headers, "Idempotency-Key": "another"}, "quote_mismatch"),
            (SOL, {**headers, "X-Resolty-Quote": "forged"}, "quote_mismatch"),
            (SOL, {**headers, "X-Resolty-Quote": quote["quote"][:-1] +
                   ("a" if quote["quote"][-1] != "a" else "b")}, "quote_mismatch"),
            (SOL, {**headers, "X-Resolty-Budget-USD": "0.020524"}, "budget_insufficient"),
            (SOL, PAID, "quote_required"),
        ]:
            response = api.post("/v1/chat/completions", headers=changed_headers, json=body)
            assert response.json()["error"]["type"] == code
        original = settings.models[SOL_MODEL]
        settings.models[SOL_MODEL] = replace(original, version="updated")
        assert api.post("/v1/chat/completions", headers=headers, json=SOL).json()["error"]["type"] == "quote_stale"
        settings.models[SOL_MODEL] = original
        now += timedelta(seconds=91)
        assert api.post("/v1/chat/completions", headers=headers, json=SOL).json()["error"]["type"] == "quote_expired"
        assert not ledger.records


@pytest.mark.parametrize("interrupted", [False, True])
def test_quoted_sol_stream_reuses_counted_input_and_recovers_after_expiry(settings, interrupted, monkeypatch):
    calls = []
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    monkeypatch.setattr("main.utcnow", lambda: now)
    provider_response = {
        "id": "resp-sol", "model": "gpt-6.2-sol", "service_tier": "default", "status": "completed",
        "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12,
                  "input_tokens_details": {"cached_tokens": 2, "cache_write_tokens": 3,
                                           "cache_write_tokens_details": {"ttl_30m_tokens": 3}},
                  "output_tokens_details": {"reasoning_tokens": 2}},
    }

    def endpoint(request):
        calls.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/v1/responses/input_tokens":
            return httpx.Response(200, json={"input_tokens": 9})
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, text=frame({"type": "response.created", "response": provider_response})
                              + frame({"type": "response.output_text.delta", "delta": "Hello!"})
                              + ("" if interrupted else frame({"type": "response.completed", "response": provider_response})))

    with client(settings, endpoint) as api:
        quote = get_quote(api)
        headers = quote_headers(quote)
        response = api.post("/v1/chat/completions", headers=headers, json=SOL)
        assert response.status_code == 200
        assert response.text.endswith("data: [DONE]\n\n")
        data = events(response)
        assert data[1]["choices"][0]["delta"]["content"] == "Hello!"
        usage = data[-1]["usage"]
        if interrupted:
            assert usage["billing_status"] == "pending_reconciliation" and usage["cost"] is None
        else:
            assert usage["billing_status"] == "actual"
            assert usage["completion_tokens_details"]["reasoning_tokens"] == 2
            assert Decimal(usage["cost"]) == Decimal("0.0000457")
        request_id = response.headers["X-Request-ID"]
        now += timedelta(seconds=91)
        reordered = {**SOL, "messages": [{"content": "Hi", "role": "user"}]}
        duplicate = api.post("/v1/chat/completions", headers=headers, json=reordered)
        assert duplicate.status_code == 409 and duplicate.headers["X-Request-ID"] == request_id
        changed = api.post("/v1/chat/completions", headers=headers, json={**SOL, "max_tokens": 32})
        assert changed.json()["error"]["type"] == "idempotency_conflict"
        assert len(calls) == 2
        assert calls[0][1] == {key: calls[1][1][key] for key in ("model", "input", "truncation")}
        assert calls[1][1]["max_output_tokens"] == quote["max_output_tokens"]
        generation = api.get("/v1/generation", headers=AUTH, params={"id": request_id}).json()["data"]
        assert generation["quote_id"] == quote["quote_id"]
        assert generation["total_cost"] == usage["cost"]


def test_sol_quote_fails_closed_when_provider_count_is_unavailable(settings):
    with client(settings, lambda _: httpx.Response(503)) as api:
        response = api.post("/v1/chat/quote", headers=PAID, json=SOL)
        assert response.status_code == 503
        assert response.json()["error"]["type"] == "quote_unavailable"


def attached_payload(model=SOL_MODEL):
    return {"model": model, "messages": [{"role": "user", "content": [
        {"type": "text", "text": "Describe these files."},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {"type": "file", "file": {"filename": "notes.pdf", "file_data": "data:application/pdf;base64,JVBERi0xLjc="}},
    ]}], "max_tokens": 64}


@pytest.mark.parametrize("native", ["gpt-6.2-sol", "gpt-6.2-astra"])
def test_openai_quotes_and_dispatches_the_same_image_and_pdf(settings, native):
    calls = []

    def endpoint(request):
        payload = json.loads(request.content)
        assert payload["model"] == native
        calls.append(payload)
        if request.url.path == "/v1/responses/input_tokens":
            return httpx.Response(200, json={"input_tokens": 300})
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, json={
            "id": "resp-attachments", "model": native, "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Reviewed both files."}]}],
            "usage": {"input_tokens": 300, "output_tokens": 11,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
        })

    payload = attached_payload("openai/" + native)
    with client(settings, endpoint) as api:
        entry = next(item for item in api.get("/v1/models", headers=AUTH).json()["data"] if item["id"] == payload["model"])
        assert entry["architecture"]["input_modalities"] == ["text", "image", "pdf"]
        quote = get_quote(api, payload)
        assert quote["input_token_basis"] == "provider_count"
        headers = quote_headers(quote)
        modified = attached_payload("openai/" + native)
        modified["messages"][0]["content"][-1]["file"]["file_data"] = "data:application/pdf;base64,JVBERi0xLjg="
        response = api.post("/v1/chat/completions", headers=headers, json=modified)
        assert response.json()["error"]["type"] == "quote_mismatch"
        assert len(calls) == 1
        response = api.post("/v1/chat/completions", headers=headers, json=payload)
        assert response.status_code == 200
        assert response.json()["provider_model"] == native
        assert response.json()["usage"]["billing_status"] == "actual"
    assert calls[0]["input"] == calls[1]["input"]
    parts = calls[1]["input"][0]["content"]
    assert [part["type"] for part in parts] == ["input_text", "input_image", "input_file"]
    assert parts[-1]["file_data"] == payload["messages"][0]["content"][-1]["file"]["file_data"]


def test_wrong_openai_response_model_is_not_settled(settings):
    def endpoint(request):
        if request.url.path == "/v1/responses/input_tokens":
            return httpx.Response(200, json={"input_tokens": 9})
        return httpx.Response(200, json={"model": "gpt-6.2-astra", "status": "completed", "output": []})

    with client(settings, endpoint) as api:
        payload = {**SOL, "stream": False}
        result = api.post("/v1/chat/completions", headers=quote_headers(get_quote(api, payload)), json=payload)
        assert result.status_code == 502
        generation = api.get("/v1/generation", headers=AUTH, params={"id": result.headers["X-Request-ID"]})
        assert generation.json()["data"]["billing_status"] == "pending_reconciliation"


@pytest.mark.parametrize(("model", "host"), [
    ("anthropic/claude-sonnet-5.5", "api.anthropic.com"),
    ("google/gemini-3.8-flash", "generativelanguage.googleapis.com"),
])
def test_native_pdf_routes_use_a_signed_ceiling(settings, model, host):
    calls = []

    def endpoint(request):
        assert request.url.host == host
        payload = json.loads(request.content)
        if request.url.path.endswith(":countTokens"):
            counted = payload["generateContentRequest"]
            assert counted["model"] == "models/gemini-3.8-flash"
            assert counted["contents"][0]["parts"][-1]["inlineData"]["mimeType"] == "application/pdf"
            return httpx.Response(200, json={"totalTokens": 20})
        if request.url.path == "/v1/messages/count_tokens":
            assert payload["model"] == "claude-sonnet-5-5" and "max_tokens" not in payload and "stream" not in payload
            assert payload["messages"][0]["content"][-1]["source"]["media_type"] == "application/pdf"
            return httpx.Response(200, json={"input_tokens": 20})
        calls.append(payload)
        if host == "api.anthropic.com":
            assert calls[0]["messages"][0]["content"][-1]["source"]["media_type"] == "application/pdf"
            return httpx.Response(200, json={"id": "claude", "model": "claude-sonnet-5-5", "stop_reason": "end_turn",
                                             "content": [{"type": "text", "text": "Done."}],
                                             "usage": {"input_tokens": 20, "output_tokens": 3}})
        assert calls[0]["contents"][0]["parts"][-1]["inlineData"]["mimeType"] == "application/pdf"
        return httpx.Response(200, json={"responseId": "gemini", "modelVersion": "gemini-3.8-flash",
                                         "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "Done."}]}}],
                                         "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 3}})

    with client(settings, endpoint) as api:
        payload = attached_payload(model)
        quote = get_quote(api, payload)
        assert quote["input_token_basis"] == "provider_count"
        # Anthropic counts are estimates, so the signed bound keeps a margin above them.
        assert quote["input_tokens"] == (84 if host == "api.anthropic.com" else 20)
        assert not calls
        short = str(Decimal(quote["max_cost_usd"]) / 2)
        assert api.post("/v1/chat/completions", headers={**quote_headers(quote), "X-Resolty-Budget-USD": short},
                        json=payload).status_code == 402
        response = api.post("/v1/chat/completions", headers=quote_headers(quote), json=payload)
        assert response.json()["usage"]["billing_status"] == "actual"
        assert len(calls) == 1


def test_gemini_quote_counts_native_input_and_fails_closed_when_google_rejects_it(settings, monkeypatch):
    monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 12, 8, 15, tzinfo=timezone.utc))
    requests = []
    ledger = MemoryLedger()

    def endpoint(request):
        requests.append(request)
        assert request.url.path.endswith(":countTokens")
        payload = json.loads(request.content)["generateContentRequest"]
        assert payload["model"] == "models/gemini-3.8-flash"
        assert payload["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
        assert payload["contents"][0]["parts"] == [{"text": "Hi"}]
        return httpx.Response(200, json={"totalTokens": 23}) if len(requests) == 1 else httpx.Response(401)

    body = {**SOL, "model": "google/gemini-3.8-flash", "messages":
            [{"role": "system", "content": "Be concise."}, *SOL["messages"]]}
    with client(settings, endpoint, ledger) as api:
        quote = get_quote(api, body)
        assert quote["input_token_basis"] == "provider_count"
        assert quote["input_tokens"] == 23
        # The quote still covers the full registered reasoning ceiling.
        assert Decimal(quote["max_cost_usd"]) == Decimal("0.25345725")
        failed = api.post("/v1/chat/quote", headers=PAID, json=body)
        assert failed.status_code == 503
        assert failed.json()["error"]["type"] == "provider_authentication_failed"
        assert asyncio.run(ledger.get_by_key("one")) is None


@pytest.mark.parametrize(("failure", "dispatched", "billing", "status", "code"), [
    ("connect", False, "rejected", None, "provider_error"),
    ("timeout", True, "pending_reconciliation", None, "provider_timeout"),
    ("auth", True, "rejected", 401, "provider_authentication_failed"),
    ("quota", True, "rejected", 429, "provider_rate_limited"),
    ("ambiguous", True, "pending_reconciliation", 503, "provider_temporarily_unavailable"),
])
def test_generation_receipt_tracks_safe_rejection_and_ambiguous_dispatch(settings, failure, dispatched, billing, status, code):
    def endpoint(request):
        if failure == "connect":
            raise httpx.ConnectError("no connection", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("response missing", request=request)
        return httpx.Response(status, json={"error": {"message": "private provider detail"}})

    with client(settings, endpoint) as api:
        response = api.post("/v1/chat/completions", headers=PAID, json={**PAYLOAD, "stream": True})
        assert response.json()["error"]["type"] == code
        assert "private provider detail" not in response.text
        receipt = api.get("/v1/generation", params={"id": response.headers["X-Request-ID"]}, headers=AUTH).json()["data"]
        assert receipt["upstream_dispatched"] is dispatched
        assert receipt["billing_status"] == billing
        assert receipt["provider_http_status"] == status
        assert receipt["failure_code"] == code
        assert receipt["total_cost"] is None


def test_unsupported_or_external_attachments_fail_before_contacting_the_provider(settings):
    with client(settings, lambda _: pytest.fail("Upstream was called")) as api:
        assert api.post("/v1/chat/quote", headers=PAID, json=attached_payload(PAYLOAD["model"])).status_code == 400
        payload = attached_payload()
        payload["messages"][0]["content"][1]["image_url"]["url"] = "https://example.test/image.png"
        assert api.post("/v1/chat/quote", headers=PAID, json=payload).status_code == 400
        payload = attached_payload()
        payload["messages"][0]["content"][-1]["file"]["file_data"] = "data:application/pdf;base64,YQ=="
        assert api.post("/v1/chat/quote", headers=PAID, json=payload).status_code == 400


@pytest.mark.parametrize(("id", "host", "native"), [
    ("qwen/qwen3.8-flash", "llm-example.us-east-1.maas.aliyuncs.com", "qwen3.8-flash"),
])
def test_additional_catalog_models_stream_from_their_configured_providers(settings, id, host, native):
    def endpoint(request):
        assert request.url.host == host
        body = json.loads(request.content)
        assert body["model"] == native and body["max_tokens"] == 64
        if id.startswith("qwen/"):
            assert body["enable_thinking"] is False
            assert body["stream_options"]["include_usage"] is True
        usage = {**FINAL_USAGE, "prompt_tokens_details": {"cached_tokens": 0}}
        response = frame({"model": native, "choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]})
        response += frame({"model": native, "choices": [], "usage": usage}) + "data: [DONE]\n\n"
        return httpx.Response(200, content=response)

    with client(settings, endpoint) as api:
        payload = {**PAYLOAD, "model": id, "stream": True, "max_tokens": 64}
        quote = get_quote(api, payload)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote), json=payload)
        assert response.status_code == 200
        assert events(response)[-1]["provider_model"] == native
        assert events(response)[-1]["usage"]["billing_status"] == "actual"


@pytest.mark.parametrize(("input_tokens", "input_details"), [
    (10, {"cached_tokens": 0, "cache_write_tokens": 0}),
    (9, {"cached_tokens": 0}),
])
def test_sol_incomplete_or_out_of_bounds_usage_stays_pending(settings, input_tokens, input_details):
    def endpoint(request):
        if request.url.path == "/v1/responses/input_tokens":
            return httpx.Response(200, json={"input_tokens": 9})
        return httpx.Response(200, json={
            "id": "resp-incomplete-billing", "model": "gpt-6.2-sol", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hi!"}]}],
            "usage": {"input_tokens": input_tokens, "output_tokens": 3, "input_tokens_details": input_details},
        })

    with client(settings, endpoint) as api:
        payload = {**SOL, "stream": False}
        headers = quote_headers(get_quote(api, payload))
        response = api.post("/v1/chat/completions", headers=headers, json=payload)
        assert response.status_code == 200
        usage = response.json()["usage"]
        assert usage["prompt_tokens"] == input_tokens
        assert usage["billing_status"] == "pending_reconciliation"
        assert usage["cost"] is None


def test_health_catalog_auth_validation_and_budget(settings):
    with client(settings, lambda _: pytest.fail("Upstream was called")) as api:
        assert api.get("/health").json() == {"status": "ok"}
        assert api.get("/v1/models").status_code == 401
        assert api.post("/v1/chat/completions", json=PAYLOAD).status_code == 401
        assert api.get("/v1/generation", headers=AUTH).status_code == 400
        models = api.get("/v1/models", headers=AUTH).json()["data"]
        entry = next(model for model in models if model["id"] == PAYLOAD["model"])
        assert entry["pricing"]["prompt"] == "1.5E-7"
        assert entry["top_provider"]["max_completion_tokens"] == 16384
        assert api.post("/v1/chat/completions", json={**PAYLOAD, "provider": {}}, headers=PAID).status_code == 400
        assert api.post("/v1/chat/completions", json={**PAYLOAD, "model": "unknown/model"}, headers=PAID).status_code == 404
        assert api.post("/v1/chat/completions", json=PAYLOAD, headers=FREE).status_code == 402
        assert api.post("/v1/chat/completions", json=PAYLOAD,
                        headers={**PAID, "X-Resolty-Budget-USD": "0.001"}).status_code == 402


def test_paid_nonstream_budget_decimal_and_idempotency(settings):
    calls = []

    def upstream(request):
        calls.append(request)
        body = json.loads(request.content)
        assert body["model"] == "test-chat"
        assert body["max_tokens"] == 10
        assert request.headers["authorization"] == "Bearer alibaba-server-key"
        return httpx.Response(200, json=completion())

    authorization = {**PAID, "X-Resolty-Budget-USD": "0.019206"}
    with client(settings, upstream) as api:
        result = api.post("/v1/chat/completions", json=PAYLOAD, headers=authorization)
        assert result.status_code == 200, result.text
        data = result.json()
        assert data["id"] == result.headers["X-Request-ID"]
        assert data["model"] == PAYLOAD["model"] and data["provider"] == "alibaba"
        assert Decimal(data["usage"]["cost"]) == Decimal("0.00000435")
        assert data["usage"]["cost_source"] == "calculated"
        assert data["usage"]["provider_reported_cost"] is None
        duplicate = api.post("/v1/chat/completions", json=PAYLOAD, headers=authorization)
        assert duplicate.status_code == 409 and duplicate.headers["x-request-id"] == data["id"]
        conflict = api.post("/v1/chat/completions", json={**PAYLOAD, "max_tokens": 100}, headers=authorization)
        assert conflict.status_code == 409 and "x-request-id" not in conflict.headers
        record = api.get("/v1/generation", params={"id": data["id"]}, headers=AUTH).json()["data"]
        assert Decimal(record["total_cost"]) == Decimal("0.00000435")
        assert record["pricing_version"] == settings.models[PAYLOAD["model"]].version
        assert record["native_tokens_cached"] == 2
        assert record["native_tokens_reasoning"] == 1
        assert len(calls) == 1


@pytest.mark.parametrize("execution,billing,cost,expired", [
    ("completed", "actual", "0.00000435", False),
    ("rejected", "rejected", "0", False),
    ("failed", "actual", "0.00000123", False),
    ("running", "running", None, False),
    ("interrupted", "pending_reconciliation", None, False),
    ("running", "pending_reconciliation", None, True),
])
def test_supabase_generation_lookup_hydrates_key_match(settings, execution, billing, cost, expired):
    settings.supabase_url = "https://ledger.example.test"
    settings.supabase_key = "sb_secret_test"
    generation_id = "gen-" + "2" * 32
    key = "workspace-request-uuid"
    usage = {} if expired or billing == "running" else {"billing_status": billing, "cost": cost}
    record = {
        "id": generation_id, "provider": "openai", "model": PAYLOAD["model"],
        "execution_status": execution, "usage": usage, "created": 0 if expired else datetime.now(timezone.utc).timestamp(),
        "pricing": {"version": "test"}, "authorized_budget_usd": "0.05", "ceiling": "0.02",
    }
    calls = []

    def supabase(request):
        assert request.url == settings.supabase_url + "/rest/v1/rpc/resolty_gateway_ledger"
        assert request.headers["apikey"] == settings.supabase_key
        payload = json.loads(request.content)
        calls.append(payload["operation"])
        if payload["operation"] == "get_by_key":
            if payload["args"]["key"] != key:
                return httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"})
            return httpx.Response(200, json={"id": generation_id, "fingerprint": "private"})
        assert payload == {"operation": "get", "args": {"id": generation_id}}
        return httpx.Response(200, json=record)

    with client(settings, supabase) as api:
        assert api.get("/v1/generation", params={"request_key": key}).status_code == 401
        for invalid_params in ({}, {"request_key": "contains a space"}, {"id": generation_id, "request_key": key}):
            assert api.get("/v1/generation", headers=AUTH, params=invalid_params).status_code == 400
        assert calls == []
        missing = api.get("/v1/generation", headers=AUTH, params={"request_key": "missing"})
        assert missing.status_code == 404
        assert calls == ["get_by_key"]

        by_id = api.get("/v1/generation", headers=AUTH, params={"id": generation_id})
        assert by_id.status_code == 200
        for _ in range(2):
            by_key = api.get("/v1/generation", headers=AUTH, params={"request_key": key})
            assert by_key.status_code == 200
            assert by_key.json() == by_id.json()
        receipt = by_id.json()["data"]
        assert receipt["billing_status"] == billing and receipt["total_cost"] == cost
        assert receipt["execution_status"] == ("interrupted" if expired else execution)
        assert "fingerprint" not in receipt
        assert calls[1:] == ["get", "get_by_key", "get", "get_by_key", "get"]


def test_stream_usage_and_incomplete_stream(settings):
    calls = 0

    def upstream(request):
        nonlocal calls
        calls += 1
        assert json.loads(request.content)["stream_options"] == {"include_usage": True}
        content = chunks() + "data: [DONE]\n\n" if calls == 1 else chunks() if calls == 2 else chunks().split("\n\n")[0] + "\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=content)

    with client(settings, upstream) as api:
        # Without [DONE], a usage frame is only final when the provider reports its own cost.
        for key, expected in (("one", "actual"), ("two", "pending_reconciliation"), ("three", "pending_reconciliation")):
            response = api.post("/v1/chat/completions", json={**PAYLOAD, "stream": True},
                                headers={**PAID, "Idempotency-Key": key})
            assert response.status_code == 200 and response.text.endswith("data: [DONE]\n\n")
            data = events(response)
            assert data[0]["choices"][0]["delta"]["content"] == "first"
            assert all(event["id"] == response.headers["x-request-id"] for event in data)
            assert data[-1]["usage"]["billing_status"] == expected
            assert data[-1]["choices"] == []
            assert (data[-1]["usage"]["cost"] is not None) == (expected == "actual")
            if key != "one":
                assert data[-2]["error"]["type"] == "provider_error"
            receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": key}).json()["data"]
            assert receipt["execution_status"] == ("completed" if key == "one" else "failed")
            assert receipt["billing_status"] == expected


@pytest.mark.parametrize("structured", [True, False])
def test_missing_artifact_tool_recovers_only_valid_structured_output(settings, structured):
    calls = []

    def upstream(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(200, json={"input_tokens": 60})
        answer = json.dumps(PDF_TOOL) if structured else "from reportlab import pdfgen\n# draft response"
        return httpx.Response(200, content=(
            frame({"type": "response.output_text.delta", "delta": answer}) +
            frame({"type": "response.completed", "response": {
                "id": "resp-recovery", "model": "gpt-6.2-sol", "status": "completed", "output": [],
                "usage": {"input_tokens": 60, "output_tokens": 100, "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            }})
        ))

    with client(settings, upstream) as api:
        payload = {**SOL, "artifact_tool": "generate_pdf"}
        quote = get_quote(api, payload)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote), json=payload)
        items = events(response)
        assert len(calls) == 2  # one token count and one authorized inference
        assert any("artifact" in item for item in items) == structured
        assert any(item.get("error", {}).get("type") == "artifact_generation_failed" for item in items) != structured
        assert any(item.get("usage", {}).get("billing_status") == "actual" for item in items)
        assert "reportlab import" not in response.text


def test_live_stream_arrives_before_completion_and_disconnect_closes_provider(settings):
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield chunks().split("\n\n")[0].encode() + b"\n\n"
            await asyncio.Future()

        async def aclose(self):
            self.closed = True

    async def exercise():
        upstream_stream = SlowStream()
        ledger = MemoryLedger()
        app = create_app(settings, ledger=ledger, transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=upstream_stream, headers={"content-type": "text/event-stream"})
        ))
        incoming = asyncio.Queue()
        await incoming.put({"type": "http.request", "body": json.dumps({**PAYLOAD, "stream": True}).encode()})
        emitted = []

        async def send(message):
            emitted.append(message)
            if b'"content":"first"' in message.get("body", b""):
                await incoming.put({"type": "http.disconnect"})

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
            "scheme": "http", "method": "POST", "path": "/v1/chat/completions", "root_path": "",
            "query_string": b"", "server": ("test", 80),
            "headers": [(key.lower().encode(), value.encode()) for key, value in PAID.items()],
        }
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(app(scope, incoming.get, send), 2)
        assert any(b'"content":"first"' in item.get("body", b"") for item in emitted)
        assert upstream_stream.closed
        record = next(iter(ledger.records.values()))
        assert record["billing"]["billing_status"] == "pending_reconciliation"
        assert record["provider_generation_id"] == "upstream-1"

    asyncio.run(exercise())


def test_concurrent_duplicates_dispatch_once(settings):
    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def endpoint(_):
            entered.set()
            await release.wait()
            return httpx.Response(200, json=completion())

        app = create_app(settings, transport=httpx.MockTransport(endpoint))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gateway"
        ) as api:
            first = asyncio.create_task(api.post("/v1/chat/completions", json=PAYLOAD, headers=PAID))
            await asyncio.wait_for(entered.wait(), 2)
            duplicate = await asyncio.wait_for(api.post("/v1/chat/completions", json=PAYLOAD, headers=PAID), 2)
            release.set()
            original = await first
            assert duplicate.status_code == 409
            assert duplicate.headers["x-request-id"] == original.headers["x-request-id"]
    asyncio.run(exercise())


def test_sol_quote_is_usable_across_instances_and_simultaneous_duplicates_dispatch_once(settings):
    async def exercise():
        reads = 0
        both_checked = asyncio.Event()
        calls = []

        class ConcurrentLedger(MemoryLedger):
            async def get_by_key(self, key):
                nonlocal reads
                value = await super().get_by_key(key)
                reads += 1
                if reads == 2:
                    both_checked.set()
                await both_checked.wait()
                return value

        def endpoint(request):
            calls.append(request.url.path)
            if request.url.path == "/v1/responses/input_tokens":
                return httpx.Response(200, json={"input_tokens": 9})
            return httpx.Response(200, json={
                "id": "resp-once", "model": "gpt-6.2-sol", "status": "completed", "service_tier": "default",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hi!"}]}],
                "usage": {"input_tokens": 9, "output_tokens": 3,
                          "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            })

        ledger = ConcurrentLedger()
        first = create_app(settings, transport=httpx.MockTransport(endpoint), ledger=ledger)
        second = create_app(settings, transport=httpx.MockTransport(endpoint), ledger=ledger)
        payload = {**SOL, "stream": False}
        async with (
            first.router.lifespan_context(first), second.router.lifespan_context(second),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=first), base_url="http://one") as one,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=second), base_url="http://two") as two,
        ):
            quote = (await one.post("/v1/chat/quote", headers=PAID, json=payload)).json()
            headers = {**quote_headers(quote), "X-Resolty-Budget-USD": "4.90"}
            results = await asyncio.wait_for(asyncio.gather(*(
                instance.post("/v1/chat/completions", headers=headers, json=payload)
                for instance in (one, two)
            )), timeout=3)
        actual, duplicate = sorted(results, key=lambda response: response.status_code)
        assert actual.status_code == 200
        assert actual.json()["usage"]["billing_status"] == "actual"
        assert duplicate.status_code == 409 and duplicate.headers["X-Request-ID"] == actual.headers["X-Request-ID"]
        assert calls == ["/v1/responses/input_tokens", "/v1/responses"]
        assert next(iter(ledger.records.values()))["ceiling"] == "0.020525"

    asyncio.run(exercise())


@pytest.mark.parametrize("status,expected,billing", [
    (429, 429, "rejected"), (403, 503, "rejected"), (500, 502, "pending_reconciliation"),
])
def test_provider_errors_are_normalized_and_do_not_retry(settings, status, expected, billing):
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(status, headers={"retry-after": "11"}, text="private upstream error")

    with client(settings, upstream) as api:
        response = api.post("/v1/chat/completions", headers=PAID, json=PAYLOAD)
        assert response.status_code == expected
        assert "private" not in response.text
        assert len(calls) == 1
        if status == 429:
            assert response.headers["retry-after"] == "11"
        generation = api.get("/v1/generation", headers=AUTH, params={"id": response.headers["x-request-id"]})
        assert generation.json()["data"]["billing_status"] == billing


def test_missing_usage_is_pending_and_provider_cap_holds(settings):
    settings.monthly_limits["alibaba"] = Decimal("0.02")

    def upstream(_):
        result = completion()
        del result["usage"]
        return httpx.Response(200, json=result)

    with client(settings, upstream) as api:
        response = api.post("/v1/chat/completions", headers=PAID, json=PAYLOAD)
        assert response.json()["usage"]["cost"] is None
        retry = api.post("/v1/chat/completions", headers={**PAID, "Idempotency-Key": "two"}, json=PAYLOAD)
        assert retry.status_code == 503
        assert retry.json()["error"]["type"] == "provider_spending_limit"
        overview = api.get("/internal/providers", headers=AUTH).json()["data"]["alibaba"]
        assert overview["balances"] is None and Decimal(overview["gateway_this_month_usd"]["held"]) > 0


@pytest.mark.parametrize("lookup", ["id", "request_key"])
def test_openrouter_pending_generation_reconciles(settings, lookup):
    ledger = MemoryLedger()
    provider_id = "gen-upstream-123"
    generation = "gen-" + "0" * 32
    settings.legacy_openrouter_key = "legacy-receipt-key"
    receipt_checks = 0

    def upstream(request):
        nonlocal receipt_checks
        assert request.method == "GET" and request.url.path == "/api/v1/generation"
        assert request.headers["Authorization"] == "Bearer legacy-receipt-key"
        assert request.url.params["id"] == provider_id
        receipt_checks += 1
        return httpx.Response(200, json={"data": {"id": provider_id, "total_cost": 0,
                              "native_tokens_prompt": 12, "native_tokens_completion": 4}})

    async def seed():
        await ledger.claim({
            "id": generation, "key": "historical", "fingerprint": "legacy", "provider": "openrouter",
            "model": "google/gemma-4-26b-a4b-it:free", "provider_generation_id": provider_id,
            "ceiling": "0", "authorized_budget_usd": "0", "pricing": {"version": "legacy"},
        }, 120, None, None, None)
        await ledger.update(generation, {"state": "interrupted", "execution_status": "interrupted", "upstream_dispatched": True,
                                         "usage": {"billing_status": "pending_reconciliation"}})

    asyncio.run(seed())
    with client(settings, upstream, ledger=ledger) as api:
        params = {lookup: generation if lookup == "id" else "historical"}
        data = api.get("/v1/generation", headers=AUTH, params=params).json()["data"]
        assert data["billing_status"] == "actual" and data["total_cost"] == "0"
        assert data["native_tokens_prompt"] == 12
        assert api.get("/v1/generation", headers=AUTH, params=params).json()["data"] == data
        assert receipt_checks == 1


@pytest.mark.parametrize("provider,host,cap", [
    ("openai", "api.openai.com", "max_output_tokens"),
    ("anthropic", "api.anthropic.com", "max_tokens"),
    ("google", "generativelanguage.googleapis.com", "maxOutputTokens"),
    ("deepseek", "api.deepseek.com", "max_tokens"),
    ("xai", "api.x.ai", "max_tokens"),
    ("alibaba", "llm-example.us-east-1.maas.aliyuncs.com", "max_tokens"),
])
def test_provider_request_contracts(settings, provider, host, cap):
    model = next(model for model in settings.models.values() if model.provider == provider)
    messages = [{"role": "system", "content": "instructions"}] + PAYLOAD["messages"]
    adapter = ADAPTERS[PROVIDERS[provider].adapter]
    url, headers, payload = adapter.request_for(model, {"messages": messages, "stream": True}, 17, settings)
    assert httpx.URL(url).host == host
    assert (payload.get("generationConfig") or payload)[cap] == 17
    assert any(f"{provider}-server-key" in value for value in headers.values())
    if provider == "anthropic":
        assert payload["system"] == "instructions" and payload["messages"] == PAYLOAD["messages"]
    if provider == "google":
        assert url.endswith(":streamGenerateContent?alt=sse")
        assert payload["systemInstruction"]["parts"][0]["text"] == "instructions"


def test_native_usage_normalization_and_price_rules(settings):
    raw = anthropic.usage_from({
        "input_tokens": 10, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2,
        "cache_creation": {"ephemeral_5m_input_tokens": 1, "ephemeral_1h_input_tokens": 1},
        "output_tokens": 5,
    })
    now = datetime(2026, 11, 27, 12, tzinfo=timezone.utc)
    model = settings.models["anthropic/claude-haiku-5.5"]
    assert raw.input == 15 and raw.output == 5
    assert price_usage(model, raw, now, now, settings)[1] == Decimal("0.000003855")
    gemini = google.usage_from({
        "promptTokenCount": 12, "candidatesTokenCount": 4, "thoughtsTokenCount": 5,
        "cachedContentTokenCount": 3, "totalTokenCount": 21,
    })
    assert gemini.output == 9 and gemini.reasoning == 5 and gemini.total == 21
    deepseek = settings.models["deepseek/deepseek-v4.1-flash"]
    assert price_usage(deepseek, Usage(10, 10), now, now, settings)[1] == Decimal("0.0000075")
    peak = now.replace(hour=2)
    assert price_usage(deepseek, Usage(10, 10), peak, peak, settings)[1] is None
    settings.deepseek_calendar_through = "2026-12-31"
    assert price_usage(deepseek, Usage(10, 10), peak, peak, settings)[1] == Decimal("0.000015")
    xai = openai_compatible.usage_from({"usage": {**FINAL_USAGE, "cost_in_usd_ticks": 123}},
                                       "xai")
    assert xai.reported_cost == Decimal("0.0000000123")


def test_registry_rejects_even_disabled_paid_openrouter(tmp_path):
    models = json.loads((Path(__file__).parents[1] / "models.json").read_text(encoding="utf-8"))
    models[0].update(provider="openrouter", enabled=False)
    registry = tmp_path / "models.json"
    registry.write_text(json.dumps(models))
    with pytest.raises(ValueError, match="Invalid model registry entry"):
        load_models(registry)


@pytest.mark.parametrize("model", ["sourceful/riverflow-v2.5-fast", "bytedance-seed/seedream-4.5"])
def test_current_image_routes_are_explicitly_unavailable(settings, model):
    with client(settings, lambda _: pytest.fail("No approved direct encoder")) as api:
        listing = api.get("/v1/models", headers=AUTH).json()
        assert any(row["id"] == model for row in listing["unavailable"])
        reply = api.post("/v1/chat/quote", json={**PAYLOAD, "model": model}, headers=PAID)
        assert reply.status_code == 503 and reply.json()["error"]["type"] == "direct_integration_unavailable"


def test_astra_with_four_euros_keeps_the_2048_token_cap_and_settles_exactly(settings):
    seen = []

    def upstream(request):
        body = json.loads(request.content)
        seen.append((request.url.path, body))
        assert request.url.host == "api.openai.com" and body["model"] == "gpt-6.2-astra"
        if request.url.path.endswith("/input_tokens"):
            assert body["input"] == [{"role": "system", "content": "Context"}, *SOL["messages"]]
            return httpx.Response(200, json={"input_tokens": 9})
        assert body["max_output_tokens"] == 2048
        return httpx.Response(200, json={"id": "resp-astra", "model": "gpt-6.2-astra", "status": "completed",
            "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {"input_tokens": 9, "output_tokens": 30,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 20}}})

    with client(settings, upstream) as api:
        body = {**SOL, "model": "openai/gpt-6.2-astra", "stream": False,
                "messages": [{"role": "system", "content": "Context"}, *SOL["messages"]]}
        # $0.40 cannot also reserve one native search, so the quote holds the plain reply only.
        quote = get_quote(api, body, {**PAID, "X-Resolty-Budget-USD": "0.40", "X-Resolty-Expected-Output-Tokens": "256"})
        assert quote["web_search"] is None
        assert Decimal(quote["max_cost_usd"]) == Decimal("0.0821")
        assert Decimal(quote["estimated_cost_usd"]) == Decimal("0.010312")
        assert quote["budget_preflight"]["fits"] is True
        assert quote["budget_preflight"]["maximum_affordable_output_tokens"] == 9995
        assert quote["budget_preflight"]["required_budget_percent"] == "20.52"
        too_low = api.post("/v1/chat/completions", headers={**quote_headers(quote), "X-Resolty-Budget-USD": "0.001"}, json=body)
        assert too_low.status_code == 402 and len(seen) == 1
        response = api.post("/v1/chat/completions", headers=quote_headers(quote), json=body)
        assert response.status_code == 200 and len(seen) == 2
        assert response.json()["provider_model"] == "gpt-6.2-astra"
        assert Decimal(response.json()["usage"]["cost"]) == Decimal("0.001272")


def test_astra_provider_quota_is_not_workspace_credit_and_context_is_distinct(settings):
    body = {**SOL, "model": "openai/gpt-6.2-astra"}
    headers = PAID
    with client(settings, lambda _: httpx.Response(429, json={"error": {
        "type": "insufficient_quota", "message": "provider-only details",
    }})) as api:
        result = api.post("/v1/chat/quote", json=body, headers=headers)
        assert result.status_code == 503
        assert result.json()["error"]["type"] == "provider_billing_unavailable"
        assert "provider-only details" not in result.text
    with client(settings, lambda _: httpx.Response(200, json={"input_tokens": 922001})) as api:
        result = api.post("/v1/chat/quote", json=body, headers=headers)
        assert result.status_code == 400 and result.json()["error"]["type"] == "model_context_limit"
    settings.keys["openai"] = None
    with client(settings, lambda _: pytest.fail("Missing key must fail before inference")) as api:
        result = api.post("/v1/chat/quote", json=body, headers=headers)
        assert result.status_code == 503 and result.json()["error"]["type"] == "provider_credential_missing"

@pytest.mark.parametrize("model_id,sse,expected_cost", [
    ("anthropic/claude-haiku-5.5", [
        {"type": "message_start", "message": {"id": "msg-1", "model": "claude-haiku-5-5",
                                              "usage": {"input_tokens": 8, "output_tokens": 1}}},
        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "thought"}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}},
        {"type": "message_stop"},
    ], "0.0000043"),
    ("google/gemini-3.8-flash", [
        {"responseId": "google-1", "modelVersion": "gemini-3.8-flash",
         "candidates": [{"content": {"parts": [{"text": "thought", "thought": True}]}}]},
        {"candidates": [{"content": {"parts": [{"text": "answer"}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 4, "thoughtsTokenCount": 3,
                           "totalTokenCount": 15}},
    ], "0.00003225"),
])
def test_native_sse_events(settings, monkeypatch, model_id, sse, expected_cost):
    monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 11, 27, 12, tzinfo=timezone.utc))

    def endpoint(request):
        if request.url.path.endswith(("/count_tokens", ":countTokens")):
            return httpx.Response(200, json={"input_tokens": 8, "totalTokens": 8})
        return httpx.Response(200, text="".join(frame(event) for event in sse),
                              headers={"content-type": "text/event-stream"})

    with client(settings, endpoint) as api:
        body = {**PAYLOAD, "model": model_id, "stream": True, "max_tokens": 64}
        response = api.post("/v1/chat/completions", headers=quote_headers(get_quote(api, body)), json=body)
        assert response.status_code == 200, response.text
        data = events(response)
        choices = [choice for event in data for choice in event["choices"]]
        assert any(choice["delta"].get("reasoning") == "thought" for choice in choices)
        assert any(choice["delta"].get("content") == "answer" for choice in choices)
        assert any(choice["finish_reason"] == "stop" for choice in choices)
        assert data[-1]["usage"]["completion_tokens"] == 7
        assert Decimal(data[-1]["usage"]["cost"]) == Decimal(expected_cost)


def test_model_enforcement_and_paid_price_transition(settings):
    model = settings.models["google/gemini-3.8-flash"]
    now = datetime(2026, 12, 31, 0, tzinfo=timezone.utc)
    ambiguous = datetime(2026, 12, 31, 20, tzinfo=timezone.utc)
    after = datetime(2027, 1, 2, 0, tzinfo=timezone.utc)
    usage = Usage(10, 10)
    assert price_usage(model, usage, now, now, settings)[1] == Decimal("0.000045")
    assert price_usage(model, usage, ambiguous, ambiguous, settings)[1] is None
    assert price_usage(model, usage, after, after, settings)[1] == Decimal("0.000090")


def test_official_account_monitoring_and_low_balance(settings, caplog):
    settings.openai_admin_key = "openai-admin"
    settings.anthropic_analytics_key = "anthropic-analytics"
    settings.xai_management_key = "xai-manager"
    settings.xai_team = "resolty-test"
    settings.low_balances.update(deepseek=Decimal("10"))

    def upstream(request):
        if request.url.host == "api.deepseek.com":
            return httpx.Response(200, json={"is_available": True,
                                            "balance_infos": [{"currency": "USD", "total_balance": "4.123"}]})
        if request.url.host == "api.openai.com":
            assert request.headers["authorization"] == "Bearer openai-admin"
            return httpx.Response(200, json={"data": [{"results": [{"amount": {"value": 0.33, "currency": "usd"}}]}]})
        if request.url.host == "api.anthropic.com":
            assert request.headers["x-api-key"] == "anthropic-analytics"
            return httpx.Response(200, json={"data": [{"cost": {"amount": "12.345600"}}], "has_more": False})
        if request.url.host == "openrouter.ai":
            assert request.headers["authorization"] == "Bearer router-manager"
            return httpx.Response(200, json={"data": {"total_credits": 50.1, "total_usage": 20.2}})
        assert request.url.host == "management-api.x.ai"
        return httpx.Response(200, json={"total": {"val": "-1601"}})

    with client(settings, upstream) as api:
        for _ in range(2):
            statuses = api.get("/internal/providers", headers=AUTH).json()["data"]
        assert statuses["deepseek"]["low_balance"] is True
        assert statuses["xai"]["balances"]["USD"] == "16.01"
        assert Decimal(statuses["anthropic"]["account_usage_usd"]) == Decimal("0.123456")
        assert statuses["openai"]["account_usage_usd"] == "0.33"
        assert caplog.text.count("Provider low balance threshold reached for deepseek") == 1

@pytest.mark.parametrize("model", [
    "google/gemma-4-26b-a4b-it:free", "deepseek/deepseek-v4-flash", "deepseek/deepseek-v4-pro-0813",
    "meta-llama/llama-4-scout", "openai/gpt-oss-20b",
])
def test_intermediary_models_fail_closed(settings, model):
    with client(settings, lambda _: pytest.fail("No direct provider call is authorized")) as api:
        for path in ("/v1/chat/quote", "/v1/chat/completions"):
            response = api.post(path, headers=PAID, json={**PAYLOAD, "model": model})
            assert response.status_code == 503
            assert response.json()["error"]["type"] == "direct_integration_unavailable"


@pytest.mark.parametrize("extra,headers", [
    ({"web_search": True}, PAID), ({"research_mode": "shared"}, PAID),
    ({"plugins": [{"id": "web", "enabled": True}]}, PAID),
    ({}, {**PAID, "X-Resolty-Fallback-Models": SOL_MODEL}),
])
def test_search_plugins_and_fallback_cannot_dispatch(settings, extra, headers):
    with client(settings, lambda _: pytest.fail("Unsupported request reached a provider")) as api:
        response = api.post("/v1/chat/completions", headers=headers, json={**PAYLOAD, **extra})
        assert response.status_code == 400

@pytest.mark.parametrize("model_id", tuple(id for id, model in load_models(Path(__file__).parents[1] / "models.json").items()
                                            if model.enabled))
def test_manual_text_stream_to_every_official_model(settings, monkeypatch, model_id):
    model = settings.models[model_id]
    settings.require_processor = True
    monkeypatch.setattr("main.utcnow", lambda: datetime(2026, 12, 7, 12, tzinfo=timezone.utc))
    hosts = {"openai": "api.openai.com", "anthropic": "api.anthropic.com",
             "google": "generativelanguage.googleapis.com",
             "deepseek": "api.deepseek.com", "xai": "api.x.ai",
             "alibaba": "llm-example.us-east-1.maas.aliyuncs.com"}
    messages = [{"role": "system", "content": "Use euros."}, {"role": "user", "content": "Remember the plan."},
                {"role": "assistant", "content": "Previous answer."}, {"role": "user", "content": "Continue."}]
    provider_calls = []

    def endpoint(request):
        assert request.url.host == hosts[model.provider]
        wire = json.loads(request.content)
        assert "Previous answer." in request.content.decode()
        counting = request.url.path.endswith(("/input_tokens", ":countTokens", "/count_tokens"))
        # Prompts are counted without tools; search-capable models then receive their native search tool.
        if counting or "search" not in model.capabilities:
            assert "tools" not in wire and "web_search" not in wire
        else:
            tools = [{key: value for key, value in tool.items() if key != "max_uses"} for tool in wire["tools"]]
            assert 1 <= wire["tools"][0].get("max_uses", 1) <= 10
            assert tools == {"openai": [{"type": "web_search"}],
                             "anthropic": [{"type": "web_search_20250305", "name": "web_search"}],
                             "google": [{"google_search": {}}],
                             "deepseek": [{"type": "deepseek_web_search"}]}[model.provider]
            if model.provider == "openai":
                assert wire["max_tool_calls"] >= 1 and wire["include"] == ["web_search_call.action.sources"]
        if request.url.path == "/v1/responses/input_tokens":
            assert wire["model"] == model.native
            return httpx.Response(200, json={"input_tokens": 25})
        if request.url.path.endswith(":countTokens"):
            assert wire["generateContentRequest"]["model"] == "models/" + model.native
            return httpx.Response(200, json={"totalTokens": 25})
        if request.url.path == "/v1/messages/count_tokens":
            assert wire["model"] == model.native and "max_tokens" not in wire
            return httpx.Response(200, json={"input_tokens": 25})
        provider_calls.append(request.url.path)
        if request.url.path == "/v1/responses":
            assert wire["model"] == model.native and wire["max_output_tokens"] == 256
            frames = [
                {"type": "response.created", "response": {"id": "native", "model": model.native}},
                {"type": "response.output_text.delta", "delta": "answer"},
                {"type": "response.completed", "response": {"id": "native", "model": model.native, "status": "completed",
                 "output": [], "usage": {"input_tokens": 25, "output_tokens": 3,
                 "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}}}},
            ]
        elif model.provider == "anthropic":
            assert wire["model"] == model.native and wire["max_tokens"] == 256
            frames = [
                {"type": "message_start", "message": {"id": "native", "model": model.native,
                 "usage": {"input_tokens": 25, "output_tokens": 0}}},
                {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "answer"}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
                {"type": "message_stop"},
            ]
        elif model.provider == "google":
            assert request.url.path.endswith("/" + model.native + ":streamGenerateContent")
            assert wire["generationConfig"]["maxOutputTokens"] == 256
            frames = [{"responseId": "native", "modelVersion": model.native,
                       "candidates": [{"content": {"parts": [{"text": "answer"}]}, "finishReason": "STOP"}],
                       "usageMetadata": {"promptTokenCount": 25, "candidatesTokenCount": 3, "totalTokenCount": 28}}]
        else:
            assert wire["model"] == model.native and wire[PROVIDERS[model.provider].cap_field] == 256
            frames = [
                {"id": "native", "model": model.native, "choices": [{"delta": {"content": "answer"}, "finish_reason": "stop"}]},
                {"id": "native", "model": model.native, "choices": [], "usage": {
                    "prompt_tokens": 25, "completion_tokens": 3, "total_tokens": 28,
                    "prompt_tokens_details": {"cached_tokens": 0},
                }},
            ]
            return httpx.Response(200, text="".join(map(frame, frames)) + "data: [DONE]\n\n")
        return httpx.Response(200, text="".join(map(frame, frames)))

    with client(settings, endpoint) as api:
        headers = {**PHASE1_HEADERS, "X-Resolty-Processor": model.provider, "X-Resolty-Budget-USD": "20"}
        body = {"model": model_id, "messages": messages, "stream": True, "max_tokens": 256}
        quote = get_quote(api, body, headers)
        response = api.post("/v1/chat/completions", headers=quote_headers(quote, headers), json=body)
        assert response.status_code == 200 and response.headers["X-Resolty-Admission"] == "admitted"
        frames = events(response)
        assert any(choice["delta"].get("content") == "answer" for part in frames for choice in part["choices"])
        receipt = api.get("/v1/generation", headers=AUTH, params={"request_key": PHASE1_KEY}).json()["data"]
        assert receipt["model"] == model_id and receipt["provider_name"] == model.provider
        assert receipt["billing_status"] == "actual", receipt
        assert receipt["total_cost"] == frames[-1]["usage"]["cost"] and Decimal(receipt["total_cost"]) > 0
        assert len(provider_calls) == 1

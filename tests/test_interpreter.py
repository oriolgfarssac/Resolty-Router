import asyncio
import os
from base64 import b64encode

import pytest

from interpreter import Interpreter, valid_request, valid_result
from protocol import GatewayError, encode
from test_document_workflows import fixture_pdf, fixture_slides, fixture_word, fixture_xlsx
from test_gateway import AUTH, client, settings as settings


def no_provider(_):
    pytest.fail("The interpreter must not call a model or network service")


@pytest.mark.parametrize("attack", ["../secret.xlsx", "/tmp/input.pdf", "secret.exe"])
def test_backend_rejects_noncanonical_input_names(attack):
    with pytest.raises(GatewayError):
        valid_request({"code": "print('hello')", "files": [{"name": attack, "base64": "YQ=="}]})


def test_command_requires_gvisor_and_uses_no_bind_mounts(monkeypatch):
    monkeypatch.setenv("GATEWAY_INTERPRETER_IMAGE", "sha256:" + 64 * "a")
    runtime = Interpreter()
    command = runtime.command("resolty-fixture")
    assert "--runtime=runsc" in command
    assert "--network=none" in command and "--read-only" in command and "--pull=never" in command
    assert all(part not in command for part in {"--volume", "-v", "--mount", "--privileged"})
    assert "--memory=768m" in command and "--pids-limit=48" in command and "--cpus=1" in command


def test_output_rejects_csv_formulas_and_accepts_literal_numbers():
    def artifact(cell):
        return encode({"answer": "Here is the result.", "files": [
            {"name": "output.csv", "base64": b64encode(f"amount\n{cell}".encode()).decode()},
        ]})

    with pytest.raises(GatewayError):
        valid_result(artifact("=1+1"))
    assert valid_result(artifact("-3.5"))["files"][0]["mime"] == "text/csv"


@pytest.mark.parametrize(("extension", "build"), [
    ("xlsx", fixture_xlsx), ("docx", fixture_word), ("pptx", fixture_slides), ("pdf", fixture_pdf),
])
def test_generated_documents_pass_download_validation(extension, build):
    name = f"result.{extension}"
    content = build()
    result = valid_result(encode({"answer": "Completed.", "files": [
        {"name": name, "base64": b64encode(content).decode()},
    ]}))
    assert result["files"][0]["name"] == name
    assert result["files"][0]["size"] == len(content)


def test_disabled_and_authenticated_interpreter(settings, monkeypatch):
    call = {"files": [], "code": "print(2+2)"}
    monkeypatch.delenv("GATEWAY_INTERPRETER_IMAGE", raising=False)
    with client(settings, no_provider) as api:
        assert api.post("/v1/interpreter/runs", json=call).status_code == 401
        assert api.post("/v1/interpreter/runs", headers=AUTH, json=call).status_code == 503
    events = []

    async def execute(self, payload):
        events.append(payload)
        return {"answer": "4", "files": []}

    monkeypatch.setenv("GATEWAY_INTERPRETER_IMAGE", "sha256:" + 64 * "a")
    monkeypatch.setattr(Interpreter, "execute", execute)
    with client(settings, no_provider) as api:
        response = api.post("/v1/interpreter/runs", headers=AUTH, json=call)
        assert response.status_code == 200 and response.json()["data"]["answer"] == "4"
        assert events == [call]


def test_rejects_invalid_image_before_execution(monkeypatch):
    monkeypatch.setenv("GATEWAY_INTERPRETER_IMAGE", "python:latest")
    with pytest.raises(GatewayError) as failure:
        asyncio.run(Interpreter().execute({"code": "should not run", "files": []}))
    assert failure.value.code == "interpreter_unavailable"


@pytest.mark.skipif(os.environ.get("GATEWAY_TEST_REAL_INTERPRETER") != "1", reason="requires a verified Linux runsc host")
def test_real_sandbox_can_read_but_not_overwrite_original_and_returns_an_excel_file():
    program = """
import csv
import os
import pathlib
import socket
from openpyxl import Workbook

source = pathlib.Path('/inputs/file-1.csv')
assert os.geteuid() == 65532 and not os.getenv('GATEWAY_API_TOKEN')
assert not pathlib.Path('/var/run/docker.sock').exists()
try:
    source.write_text('mutated')
    raise AssertionError('original was writable')
except PermissionError:
    pass
try:
    socket.create_connection(('192.0.2.1', 443), timeout=0.25)
    raise AssertionError('external network available')
except OSError:
    pass
with source.open() as file:
    total = sum(int(row['amount']) for row in csv.DictReader(file))
book = Workbook()
book.active['A1'] = total
book.save('/output/result.xlsx')
print('The verified total is', total)
"""
    runner = Interpreter()
    result = asyncio.run(runner.execute({"code": program, "files": [
        {"name": "file-1.csv", "base64": b64encode(b"amount\n9\n36\n").decode()},
    ]}))
    from io import BytesIO
    from base64 import b64decode
    from openpyxl import load_workbook

    assert result["answer"].strip() == "The verified total is 45"
    assert load_workbook(BytesIO(b64decode(result["files"][0]["base64"])), read_only=True).active["A1"].value == 45

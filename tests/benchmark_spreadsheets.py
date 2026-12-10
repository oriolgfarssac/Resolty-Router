"""Reproduce the local benchmark with no remote calls.

python -c "import runpy; runpy.run_path('tests/benchmark_spreadsheets.py', run_name='__main__')" 100000
"""

import ctypes
import os
import statistics
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import perf_counter

sys.path.insert(0, str(Path(__file__).parent))

import httpx

from config import Settings
from protocol import encode, read_json
from test_gateway import FREE, TOKEN, client, completion, free_metadata
from test_spreadsheet_analysis import api_call, data, stats, xlsx


def rss_mib():
    if sys.platform != "win32":
        from resource import RUSAGE_SELF, getrusage

        return getrusage(RUSAGE_SELF).ru_maxrss / (1024 if sys.platform == "linux" else 1024**2)

    class ProcessMemory(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in ("peak", "current", "peak_paged", "paged",
                                               "peak_nonpaged", "nonpaged", "page", "peak_page")
        ]

    value = ProcessMemory()
    value.cb = ctypes.sizeof(value)
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    if not ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.c_void_p(kernel.GetCurrentProcess()), ctypes.byref(value), value.cb,
    ):
        raise OSError("Could not read the process working-set peak.")
    return value.peak / 1024**2


def measured(call):
    start = perf_counter()
    return call(), 1000 * (perf_counter() - start)


def benchmark(size):
    content = xlsx(size, width=7 if size == 200 else 2, noisy=size == 200)
    peak_before = rss_mib()
    os.environ.update(GATEWAY_ENV="development", GATEWAY_API_TOKEN=TOKEN)
    os.environ.pop("SUPABASE_URL", None)
    os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
    settings = Settings()
    free = "google/gemma-4-26b-a4b-it:free"
    settings.enabled_models.add(free)
    settings.keys["openrouter"] = "mock-key"
    forwarded = []

    def upstream(request):
        if request.method == "GET":
            return free_metadata(settings.models[free])
        forwarded.append(read_json(request.content)["messages"][-1]["content"])
        return httpx.Response(200, json=completion())

    with client(settings, upstream) as api:
        opened, ingest_ms = measured(lambda: data(api_call(api, book=content)))
        handle = opened["dataset_id"]
        query = [stats("count", "sum")]

        def repeat_lookup():
            return data(api_call(api, handle=handle, queries=query))["results"][0]["groups"][0]["values"]

        exact, query_ms = measured(repeat_lookup)
        assert exact == [size, str(size * (size + 1) // 2)]
        repeats = [measured(repeat_lookup)[1] for _ in range(3)]
        with ThreadPoolExecutor(max_workers=2) as threads:
            results, parallel_ms = measured(lambda: list(threads.map(lambda _: repeat_lookup(), range(2))))
        assert results == [exact, exact]
        # Repeat from upload to final chat using the existing verified free, text-only path.
        def end_to_end():
            computed = data(api_call(api, book=content, queries=query))
            summary = computed["results"][0]["groups"][0]["values"]
            return api.post("/v1/chat/completions", headers=FREE, json={
                "model": free, "max_tokens": 64,
                "messages": [{"role": "user", "content": f"Report this verified aggregate (row count, exact sum): {summary}."}],
            })

        chat, end_ms = measured(end_to_end)
        assert chat.status_code == 200, chat.text
        usage = chat.json()["usage"]
        assert len(forwarded) == 1
        print(encode({"rows": size, "file_bytes": len(content), "ingest_ms": round(ingest_ms, 1),
                      "query_ms": round(query_ms, 1), "repeat_median_ms": round(statistics.median(repeats), 1),
                      "parallel_wall_ms": round(parallel_ms, 1), "mocked_end_to_end_ms": round(end_ms, 1),
                      "process_peak_mib": round(rss_mib(), 1), "before_ingest_peak_mib": round(peak_before, 1),
                      "model_prompt_bytes": len(forwarded[0].encode()), "mock_reported_prompt_tokens": usage["prompt_tokens"]}))


if __name__ == "__main__":
    benchmark(int(sys.argv[1]))

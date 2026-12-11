"""Container entrypoint. User programs run with no capabilities as nobody."""

import base64
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,69}\.[a-z0-9]{2,4}")
LIMIT = 1_048_576


def main():
    job = json.loads(sys.stdin.buffer.read(4_300_000))
    for file in job["files"]:
        if not NAME.fullmatch(file["name"]):
            return 2
        path = Path("/inputs", file["name"])
        path.write_bytes(base64.b64decode(file["base64"], validate=True))
        path.chmod(0o444)
    entry = Path("/inputs/.program.py")
    entry.write_text(job["code"], encoding="utf-8")
    entry.chmod(0o444)
    env = {"HOME": "/tmp", "TMPDIR": "/tmp", "PATH": "/usr/local/bin:/usr/bin:/bin",
           "LANG": "C.UTF-8", "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
    with tempfile.TemporaryFile(dir="/inputs") as result:
        Path("/inputs").chmod(0o555)
        subprocess.run(["python", "-I", str(entry)], stdin=subprocess.DEVNULL, stdout=result, stderr=subprocess.DEVNULL,
                       user=65532, group=65532, extra_groups=[], env=env, cwd="/output", timeout=17, check=True)
        result.seek(0)
        answer = result.read(10_001).decode("utf-8", errors="replace")
    if len(answer.encode()) > 10_000:
        return 2
    files = []
    for item in sorted(Path("/output").iterdir()):
        if not NAME.fullmatch(item.name) or item.suffix[1:] not in {"pdf", "docx", "xlsx", "pptx", "csv", "txt", "png"}:
            continue
        with os.fdopen(os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or not 1 <= metadata.st_size <= LIMIT or len(files) == 2:
                return 2
            files.append({"name": item.name, "base64": base64.b64encode(file.read(LIMIT + 1)).decode()})
    print(json.dumps({"answer": answer, "files": files}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

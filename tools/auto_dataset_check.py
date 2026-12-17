"""Checks the Auto datasets: parse errors, groups or identical texts shared across splits, and label balance.

    .venv/Scripts/python.exe -m tools.auto_dataset_check
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from auto import dataset  # noqa: E402


def main():
    problems = dataset.check_splits()
    for split in dataset.SPLITS:
        examples = dataset.load(split)
        print(f"{split}: {len(examples)} examples, {len({e.group for e in examples})} groups")
        for field in ("lang", "task", "difficulty", "search", "output", "domain"):
            counts = Counter(getattr(example, field) for example in examples)
            print(f"  {field}: " + ", ".join(f"{key}={value}" for key, value in sorted(counts.items(), key=lambda item: str(item[0]))))
        extras = Counter()
        for example in examples:
            extras["attachments"] += bool(example.attachments)
            extras["follow_up"] += bool(example.previous)
            extras["explicit_request"] += bool(example.request)
        print("  flags: " + ", ".join(f"{key}={value}" for key, value in extras.items()))
    if problems:
        print("\nProblems:\n" + "\n".join(problems))
        raise SystemExit(1)
    print("\nNo split leakage found.")


if __name__ == "__main__":
    main()

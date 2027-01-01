"""Reads the hand-written routing datasets (format in datasets/auto/README.md)."""
from dataclasses import dataclass, field
from pathlib import Path

from auto.taxonomy import ATTACHMENTS, OUTPUT_CODES, SEARCH_CODES, TASK_CODES

ROOT = Path(__file__).resolve().parent.parent / "datasets" / "auto"
# "evaluation" is the Phase 1 held-out set, kept for regression comparison; it was inspected in Phase 1.
# "holdout" is the fresh Phase 1.5 set for final verification only.
# "multilingual" (auto-data-3) is a regression set: the same request in English, Spanish and Catalan.
SPLITS = ("train", "validation", "evaluation", "holdout", "multilingual")


@dataclass
class Example:
    id: str
    group: str
    lang: str
    domain: str
    task: str
    difficulty: int
    search: str
    output: str
    text: str
    attachments: list = field(default_factory=list)
    previous: dict | None = None
    request: str | None = None
    maximum: int | None = None

    @property
    def acceptable(self):
        return self.difficulty, self.maximum or min(4, self.difficulty + 1)


def parse_line(line, number, split):
    parts = [part.strip() for part in line.split("|", 8)]
    if len(parts) != 9:
        raise ValueError(f"{split}:{number}: expected 9 fields")
    group, lang, domain, task, difficulty, search, output, flags, text = parts
    if lang not in {"en", "es", "ca", "mix"} or task not in TASK_CODES or difficulty not in {"1", "2", "3", "4"} \
            or search not in SEARCH_CODES or output not in OUTPUT_CODES or not text:
        raise ValueError(f"{split}:{number}: invalid label")
    example = Example(id=f"{split}:{number}", group=group, lang=lang, domain=domain, task=TASK_CODES[task],
                      difficulty=int(difficulty), search=SEARCH_CODES[search], output=OUTPUT_CODES[output],
                      text=text.replace("\\n", "\n"))
    for flag in ([] if flags == "-" else flags.split(";")):
        key, _, value = flag.partition("=")
        if key == "att":
            example.attachments = value.split("+")
            if not set(example.attachments) <= set(ATTACHMENTS):
                raise ValueError(f"{split}:{number}: unknown attachment")
        elif key == "prev":
            task_code, level, search_code, output_code = value.split("/")
            example.previous = {"task": TASK_CODES[task_code], "difficulty": int(level),
                                "search": SEARCH_CODES[search_code], "output": OUTPUT_CODES[output_code]}
        elif key == "req":
            example.request = value
        elif key == "max":
            example.maximum = int(value)
        else:
            raise ValueError(f"{split}:{number}: unknown flag {key}")
    return example


def load(split, root=ROOT):
    if split not in SPLITS:
        raise ValueError(split)
    # A split may span several files: train.txt, then train-2.txt, train-3.txt… in order.
    files = [root / f"{split}.txt"] + sorted(root.glob(f"{split}-*.txt"), key=lambda path: int(path.stem.split("-")[-1]))
    examples = []
    for path in files:
        tag = split if path.stem == split else path.stem
        lines = path.read_text(encoding="utf-8").splitlines()
        examples += [parse_line(line, number, tag) for number, line in enumerate(lines, 1)
                     if line.strip() and not line.lstrip().startswith("#")]
    return examples


def check_splits(root=ROOT):
    """Groups never cross splits, so a translation or paraphrase can't leak into evaluation."""
    seen = {}
    problems = []
    for split in SPLITS:
        for example in load(split, root):
            other = seen.setdefault(example.group, split)
            if other != split:
                problems.append(f"group {example.group} is in {other} and {split}")
    texts = {}
    for split in SPLITS:
        for example in load(split, root):
            key = " ".join(example.text.lower().split())
            if key in texts and texts[key] != split:
                problems.append(f"identical text in {texts[key]} and {split}: {example.text[:60]}")
            texts.setdefault(key, split)
    return problems

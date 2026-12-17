"""Multinomial logistic regression over hashed sparse features, in pure Python.

Scoring is a few hundred dictionary lookups per head, so it adds no dependency and runs in about a
millisecond. Training lives here too so the offline tool and the tests share one implementation.
"""
import json
import math
import random
from pathlib import Path

HEADS = ("task", "difficulty", "search", "output")


def softmax(scores, temperature=1.0):
    top = max(scores)
    exps = [math.exp((score - top) / temperature) for score in scores]
    total = sum(exps)
    return [value / total for value in exps]


class Head:
    """Weights are dense rows of integer thousandths keyed by hashed feature: parsing the file is the whole load."""

    def __init__(self, classes, weights=None, temperature=1.0, scale=1000):
        self.classes = list(classes)
        self.weights = weights or {}
        self.temperature = temperature
        self.scale = scale

    def scores(self, vector):
        totals = [0.0] * len(self.classes)
        width = len(totals)
        for index, value in vector.items():
            row = self.weights.get(index)
            if row:
                for position in range(width):
                    totals[position] += row[position] * value
        return [total / self.scale for total in totals]

    def probabilities(self, vector):
        return softmax(self.scores(vector), self.temperature)

    def fit(self, vectors, labels, epochs=30, rate=0.5, l2=1e-4, class_weight=None, seed=7):
        """AdaGrad on cross-entropy with L2; deterministic for a given seed."""
        dense = {}
        squares = {}
        order = list(range(len(vectors)))
        shuffle = random.Random(seed)
        targets = [self.classes.index(label) for label in labels]
        for _ in range(epochs):
            shuffle.shuffle(order)
            for item in order:
                vector, target = vectors[item], targets[item]
                totals = [0.0] * len(self.classes)
                for index, value in vector.items():
                    row = dense.get(index)
                    if row:
                        for position in range(len(self.classes)):
                            totals[position] += row[position] * value
                probabilities = softmax(totals)
                scale = class_weight[self.classes[target]] if class_weight else 1.0
                for index, value in vector.items():
                    row = dense.setdefault(index, [0.0] * len(self.classes))
                    square = squares.setdefault(index, [1e-8] * len(self.classes))
                    for position in range(len(self.classes)):
                        gradient = scale * (probabilities[position] - (1.0 if position == target else 0.0)) * value
                        gradient += l2 * row[position]
                        square[position] += gradient * gradient
                        row[position] -= rate * gradient / math.sqrt(square[position])
        self.weights = {}
        for index, row in dense.items():
            quantized = [round(weight * self.scale) for weight in row]
            if any(quantized):
                self.weights[index] = quantized
        return self

    def calibrate(self, vectors, labels):
        """Temperature that minimizes validation log-loss, so confidences mean what they say."""
        targets = [self.classes.index(label) for label in labels]
        raw = [self.scores(vector) for vector in vectors]
        best = (float("inf"), 1.0)
        for step in range(2, 61):
            temperature = step / 10
            loss = -sum(math.log(max(1e-12, softmax(scores, temperature)[target])) for scores, target in zip(raw, targets))
            best = min(best, (loss, temperature))
        self.temperature = best[1]
        return self

    def prune(self, minimum):
        """Zero weights too small to change a decision and drop empty rows; keeps the file small."""
        limit = round(minimum * self.scale)
        rows = {index: [value if abs(value) >= limit else 0 for value in row] for index, row in self.weights.items()}
        self.weights = {index: row for index, row in rows.items() if any(row)}
        return self

    def to_json(self):
        return {"classes": self.classes, "temperature": self.temperature, "scale": self.scale,
                "weights": {str(index): row for index, row in self.weights.items()}}

    @classmethod
    def from_json(cls, data):
        return cls(data["classes"], {int(index): row for index, row in data["weights"].items()},
                   data["temperature"], data.get("scale", 1000))


class Model:
    def __init__(self, heads, meta=None):
        self.heads = heads
        self.meta = meta or {}

    def predict(self, vector):
        # The error detector reads a different input (meta_vector), so it is scored separately.
        return {name: dict(zip(head.classes, head.probabilities(vector))) for name, head in self.heads.items()
                if name != "error"}

    def save(self, path):
        data = {"meta": self.meta, "heads": {name: head.to_json() for name, head in self.heads.items()}}
        Path(path).write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")

    @classmethod
    def load(cls, path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls({name: Head.from_json(head) for name, head in data["heads"].items()}, data.get("meta"))

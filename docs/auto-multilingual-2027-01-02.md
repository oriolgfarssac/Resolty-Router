# Auto: multilingual consistency and stable facts (2027-01-02)

Offline, no network, no paid calls. Numbers are the Router's own offline evaluation (`tools/auto_eval.py`,
`tools/auto_multilingual.py`), not production traffic. "Acceptable" means the chosen model's benchmark-prior level
meets the labelled need, not that its answer was good.

## What changed

- `datasets/auto/multilingual.txt` (new, regression only): 48 requests, each in English, Spanish and Catalan with
  identical labels. Any difference in routing between a group's three lines is a language inconsistency.
- `datasets/auto/train-8.txt` (new, training): 50 other parallel groups (150 lines): stable facts without search,
  live facts with search, and everyday writing, support, transforms, code, data and maths at their usual levels.
  One-line stable facts are labelled research, level 1, no search, as in the existing train and holdout data.
- `auto/weights.json`: retrained with `tools/auto_train.py` on train (1,255 examples), tuned on validation with
  the recorded Haiku labels (`docs/auto-mode-v1-phase1-5-llm-haiku.json`, deadline 1,500 ms), as before.
  Evaluation and holdout were never read by the trainer.

Retraining on the unchanged data no longer reproduces the previous weights exactly (features changed after they
were trained), so part of any difference comes from the retrain itself; every number below compares the shipped
previous weights with the new ones on the same code.

## Results

Hybrid path with recorded LLM labels where available (`tools/auto_eval.py`, "full" scenario):

| Split | Acceptable | Under-provisioned | Unnecessary escalation | LLM classifier calls | Mean est. cost (USD) |
|---|---|---|---|---|---|
| evaluation (100) | 0.940 → 0.960 | 0.050 → 0.020 | 0.010 → 0.020 | 0.110 → 0.130 | 0.01747 → 0.01916 |
| holdout (200) | 0.975 → 0.980 | 0.015 → 0.010 | 0.010 → 0.010 | 0.080 → 0.075 | 0.01381 → 0.01504 |

Multilingual set, decision path without the LLM classifier (`tools/auto_multilingual.py`):

| Metric | Before | After |
|---|---|---|
| Acceptable | 0.944 | 0.958 |
| Under-provisioned | 0.014 | 0.014 |
| Web search required without need | 0.062 | 0.014 |
| Web search missed | 0.014 | 0.007 |
| Sent to the LLM classifier | 0.160 | 0.097 |
| Mean est. cost (USD) | 0.01254 | 0.01230 |
| Groups whose languages get a different difficulty | 15 of 48 | 11 of 48 |
| … a different search decision | 6 | 3 |
| … a different model | 14 | 15 |

"What is the capital of France?" no longer requires web search in any of the three languages (search probability
0.45 → 0.04 in English); weather, prices, scores, news and "population of Spain" still do.

The estimated cost rises about 10% on evaluation and holdout because the new weights pick one level higher more
often (within the acceptable range: "over" stays at 1–2%), which is where under-provisioning fell. On the
multilingual set, where unnecessary searches fell, it is 2% lower.

## Not solved

- Model choice still differs between languages in 15 groups: many are neighbouring models of the same level and
  price, but some are real level differences (difficulty differs in 11 groups).
- One author (Claude) wrote and labelled every example, including these. Real, consented traffic and a human
  labeller remain the way to know how this generalises.

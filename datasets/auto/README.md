# Auto routing datasets (auto-data-2)

These datasets are synthetic. Claude (an AI model) wrote and labelled every example in Claude Code sessions with the founders, following the label rules below. They contain no customer data and are not real traffic.

A split is `{split}.txt` plus any `{split}-N.txt` files, read in numeric order; example ids carry the file stem (`train-2:5`).

| Split | Size | Use | Rule |
|---|---|---|---|
| `train` | 1,105 | Training the CPU classifier | The only split the trainer may fit on. |
| `validation` | 200 | Calibration and thresholds | Temperature, escalation thresholds, the error detector's calibration, and the paid classifier comparison. Never trained on. |
| `evaluation` | 100 | Phase 1 report; regression only since | It was inspected while building Phase 1, so it is no longer a clean held-out set. |
| `holdout` | 200 | Phase 1.5 final verification | Written before any Phase 1.5 tuning, not inspected since, and evaluated once with everything frozen. |

Translations and paraphrases of the same request share a `group` and always sit in the same file. `tools/auto_dataset_check.py` checks this, so evaluation cannot leak through a translated twin.

## Line format

```
group | lang | domain | task | difficulty | search | output | flags | text
```

Blank lines and lines starting with `#` are ignored. `\n` inside the text stands for a line break.

**`lang`**
- `en`, `es`, `ca`, or `mix` (mixed-language message).

**`domain`**
- `mk`: marketing agency.
- `sup`: customer support.
- `adm`: administration / office.
- `acc`: accounting firm.
- `dev`: developers.
- `res`: research.
- `doc`: document work.
- `biz`: SME productivity.
- `gen`: general.

**`task`**
- `conv`: conversation, small talk, simple questions.
- `write`: drafting.
- `xform`: transform — summarize, translate, rewrite, extract or reformat given text.
- `support`: customer support replies.
- `creative`: creative writing.
- `code`: coding.
- `math`: maths and formal reasoning.
- `research`: research.
- `doc`: analysing an attached or pasted document.
- `data`: data, spreadsheets and figures.

**`difficulty`**
- `1` trivial: greetings, one-line facts, rewriting or translating a sentence, a simple formula.
- `2` standard: normal business writing, short summaries, explanations, a standard snippet or query.
- `3` demanding: multi-constraint documents, real debugging, financial or legal analysis, data analysis, comparisons with trade-offs.
- `4` frontier: architecture of complex systems, hard algorithms and proofs, deep multi-jurisdiction tax or legal work, large migrations, expert-level synthesis.

**`search`**
- `n`: no web needed.
- `o`: optional, current sources would help.
- `r`: required, for current prices, news, today's facts, recent rules, or specific live information.

**`output`**
- `t`: text in the chat.
- `f`: asks for a downloadable file (Word, Excel, PowerPoint, PDF, CSV).
- `i`: asks for a generated image.

**`flags`**: `;`-separated, or `-` for none.
- `att=pdf+image`: attachment kinds: `image`, `pdf`, `office`, `text_file`.
- `prev=task/difficulty/search/output`: the previous Auto decision in the conversation, for follow-ups.
- `req=<model id>` or `req=family:<name>`: an explicit model request in the message.
- `max=N`: the highest acceptable quality level when it differs from the default.

## Acceptable levels

A request with difficulty `d` accepts models whose quality level for the task is between `d` and `d+1`, capped at 4. `max=` overrides the upper bound.
- **Under-provisioning:** picking a level below `d`.
- **Unnecessary escalation:** picking a level above the maximum while a cheaper eligible model within the range existed.

## Limitations

- One author (Claude) wrote and labelled every example. Labels were not independently reviewed, so Phase 3 needs a human labeller and real, consented traffic.
- The same author wrote the examples and the classifier rules, so the examples may be easier for this classifier than real traffic.
- Difficulty is a judgement. Neighbouring levels (2 and 3) are the least reliable labels.
- The examples are realistic in style, typos and informality included, but they are not real traffic.

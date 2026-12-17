# Auto routing datasets (auto-data-1)

These datasets were written by hand for Resolty Auto mode routing. They contain no customer data, and no model generated them.

| File | Use | Rule |
|---|---|---|
| `train.txt` | Training the CPU classifier | Only file the trainer may fit on |
| `validation.txt` | Calibration and thresholds | Used to tune temperature, escalation thresholds and risk quantiles. Never trained on. |
| `evaluation.txt` | Held-out reporting | Never used for training or tuning, and not used to tune ranking parameters. Report only. |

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

- One author wrote and labelled every example. Labels were not independently reviewed, so Phase 3 needs a second labeller.
- Difficulty is a judgement. Neighbouring levels (2 and 3) are the least reliable labels.
- The examples are realistic in style, typos and informality included, but they are not real traffic.

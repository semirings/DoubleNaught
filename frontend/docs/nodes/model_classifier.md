# Model Classifier

Scores each chunk of text against labels you define. It is **zero-shot**: nothing
is trained, and the same model can score any label set.

## Ports

| Port | Direction | What it takes or gives |
|---|---|---|
| `documentsIn` | in | An AA with a `text` column (rows = chunk ids). Usually **Chunk**'s output. |
| `modelIn` | in | A **Load Model** row. Press **Execute** on Load Model first. The classifier never downloads a model. |
| `categoryIn` | in | A **Categorize** AA: rows `cat:<id>`, columns `label`, `hypothesis_template`, `threshold`. |
| `classificationScores` | out | Every original triple from `documentsIn`, plus one `score:<label>` column per category per chunk. |

All three inputs are required. The output adds a `passed` column only when the
categories carry thresholds.

## How it runs

- It runs by itself about 400 ms after the last input changes, and skips the run
  if the inputs are unchanged. The play button on the card runs it by hand.
- The backend uses a local `transformers` zero-shot pipeline. Each label becomes
  a sentence from its `hypothesis_template`, and the model scores how well the
  text fits it.
- Without thresholds the scores for a chunk are one competing set (they sum to 1).
  With thresholds, each label is scored on its own, so several can be high.
- Each chunk is truncated to 10,000 characters before scoring.

## What comes out

- `score:<label>`: a number from 0 to 1 per label.
- `passed`: the labels whose score met their threshold, comma-joined. Present only
  when thresholds are set.
- Everything else on the chunk row (ids, positions, source keys) passes through,
  so you can slice the scores in **D4M** by row-key prefix.

## Gotchas

- If `torch` or `transformers` is missing, or the model will not load, the backend
  falls back to a **stub** that scores by word overlap with the label. It looks
  plausible but is not a model. Check that your results change when you swap the
  model before trusting them.
- Zero-shot scores depend heavily on the label wording and template. Test on
  chunks you have labeled yourself.

## Status

Written from the node's source and the backend's `classify.py` on 2026-12-21.
Not run from the canvas.

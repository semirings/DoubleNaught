# DN current state — caption + ontology pipeline

Last verified: 2026-10-31 (read from the checkout; nothing was run).
Update this file in the same change as any edit to the nodes, prompts or
ontology files named below. Keep it to one page.

## Graph (as of the Oct 2026 screenshot)

Load File (page image) -> Seg Forge (`image`)
Load File -> Prompt -> Seg Forge (`segment prompt`, `panel prompt`)
Seg Forge `llmPayload` -> LLM Documenter (`astIndex`)
Secure Settings (Gemini) -> Documenter `authInput`
Load File -> Prompt (annotator, ~85 lines) -> Documenter `promptInput`
Documenter `panelPromptInput` -> NOT CONNECTED (errors if any panel has a caption)
Documenter `documented` -> Preview, Save Antelora (`captions`, set `mccay`)

Prompt nodes read their text from `*.md` files via Load File
(`storage/prompts/`).

## LLM Documenter (caption task)

Source: `frontend/lib/widgets/nodes/implementations/llm_documenter_node_widget.dart`,
`.../llm/caption_task.dart` (has uncommitted changes). The task is chosen by
the data: payload schema `sf.llm_payload/v1`.

Rounds per segment/panel row:
1. Improve (Gemini, vision) -> `better_caption`
2. Extract (Gemini, text) -> class (Character/Creature/Prop/Setting/null) + has_entity_name
3. Validate -> backend `POST /ontology/validate` (OntologyAnvil.jl)
4. Correct (Gemini) only for flagged rows -> `best_caption`

Output columns: `good_caption` (input `caption` column), `better_caption`,
`best_caption`, `kind`, `panel_id`, `pass`.
Save Antelora writes `best_caption`, else `better_caption`.
Max Tokens is raised to 2048 for improve/correct; temperature applies to all rounds.

Known limits: class label is model-self-reported (unparseable -> check skipped);
correction is not re-validated; output has no valid/violations column;
panel captions often extract as null/Setting and skip the check.

## Ontology

- Authoring: `ontologies/prompt_governance_ontology.yaml` (LinkML), plus `.owl.ttl`.
- Compiled to an AA of (rowKey, colKey, val) triples:
  `storage/ontologies/prompt_governance_ontology.parquet` (+ `.tsv` mirror).
- Runtime: backend `ontology_ops.py` reads the PARQUET, builds the engine once
  per path (cached, no invalidation: restart backend after recompiling).
- Engine: `OntologyAnvil.jl` — checks `disjointWith|` (class exclusivity) and
  `requires|` (only `entity_name`) triples. Range checks (`carried_by`) not done.
- Verified 2026-10-31: YAML and parquet are in sync (47 triples; Creature present).
- `dn_prompt_ontology.*` is about prompting Claude about DN; not used in this graph.
- Blender ontology (separate, not in this graph): `ontologies/blender_domain_ontology1.yaml`
  -> `storage/ontologies/blender_domain_ontology.parquet` via
  `scripts/compile_linkml_to_aa.py ... --extras`. Not read by any backend endpoint yet.

## Seg Forge captioner (Qwen) — found 2026-10-31 in the SegForge repo

`SegForge/backend/captioner.py`: Qwen2-VL-2B (+ optional LoRA adapter) via
`mlx_vlm generate`, run by the "Run captioner" button (`POST /captioner/run`).
Prompt comes from `storage/prompts/qwen_caption.md` (re-read each run; `{{text_tag}}` filled per segment; falls back to "Describe this image.") Results are stored as `draft_caption`,
never `caption`. Only a person's edit/approve (`/mask/caption`) sets `caption`
and `keep`. The export (`sf.llm_payload/v1`, include=keep) sends only `caption`,
so DN's `good_caption` = the human-approved Qwen draft (or the human's edit).
Panels: the SF export has no panel `caption`, so panel rows reach the Documenter
with no caption and are skipped (panel captions are not improved today).

## Not implemented / unverified

- No node uses the ontology to constrain image generation (Hi3D inputs).
- Qwen prompt change and `segment.md` name rule are untested end to end.

## Prompt ontologies (2026-11-04)
- `ontologies/prompt_structure_ontology.yaml` -> `storage/ontologies/prompt_structure_ontology.parquet` (49 triples): Core intents.
- `ontologies/dn_prompt_ontology.yaml` -> `storage/ontologies/dn_prompt_ontology.parquet` (117 triples): Core + DN layer. Prior YAML kept as `dn_prompt_ontology.pre-split.yaml`. Old `DN_Prompt_Ontology.parquet` left in place, unused by the new files.
- Checked in Python only (a port of validate_entity's logic), NOT with OntologyAnvil/Julia: run the engine on the Mac before relying on these.
- Nothing yet maps a prompt's headings to slots; the prompt editor is not started. See DECISIONS.md.

## JSONL Formatter, ChatML mode (2026-12-08)
- Reads `raw_code` + `better_docstring`. If the input has no `better_docstring` column at all, it reads the source `docstring` instead (no LLM needed).
- Needs a code index: wire Load File -> Function Extraction -> JSONL Formatter.
- The assistant turn is the docstring alone, with surrounding triple quotes stripped. The system prompt asks for a signature line and a concise description.
- Unverified: not run on the Mac with Julia/D4M or from the canvas.

## Load File: folder of parquet AAs (2026-12-08)
- A folder (or glob) with parquet AAs and no source-code files loads as one AA. Row keys are `<file URI>#<row key>`. Non-parquet files are skipped and logged.
- A folder containing source code, or `raw_table` mode, keeps the previous behaviour.
- Unverified: tested with a stand-in for D4M.jl, not with Julia or from the canvas.

## LLM Documenter prompt (2026-12-10)
- Code only: the existing `docstring` column is no longer included in the prompt. Optional Prompt-node hint still appended.
- Unverified: not run against a live model from the canvas.

## Node docs (2026-12-21)
- `frontend/docs/nodes/<node type>.md` is a node's documentation; a "?" in its title bar
  opens it (only if the file exists). Only `model_classifier.md` exists so far.
- Model Classifier, from its source and `backend/src/double_touch/classify.py`: runs
  itself ~400 ms after inputs change; per-chunk text truncated to 10,000 chars; falls back
  to a word-overlap stub if torch/transformers or the model are unavailable.
- Unverified: none of this was compiled or run from the canvas.


# secqc – developer handover (v0.4.0)

Automated quality checks on SEC (Saudi Electricity Company) meter maintenance tickets. For each ticket,
the tool checks whether the contractor's photos support the work they reported, and whether that work
was done on the IFS meter.

**Status: prototype for shadow mode.** Run it alongside the existing SEC inspection process and compare
its results with the inspectors' decisions. Do not act on its results yet. It has been tested on one
real ticket (4 photos) and on hand-built cases; the model step has only been run against the mock.

**Default mode: on-disk checks only (no model).** `secqc batch <cases> -o <out> --sort-to <sorted>` checks
every case folder on disk and sorts it into `pass`, `fail` or `referral`; results are final. Answers only a
look at the photos can judge are accepted as recorded and flagged "not checked by code" (§6.2). Everything
below about the model applies only when `--endpoint` or `--mock` is given.

**What changed in v0.4.0.** The review now follows SEC's proposed *AI-Based Quality Assurance for Meter
Tasks* framework (`Meter_Maintenance_Phase_2_1_1.pdf`; a proposal, subject to SEC's technical approval) and
targets one model only: **Qwen3-VL-235B-A22B-Instruct**.
- **One new prompt** (`secqc/prompts/judgment_v2.md`) and answer schema (`judgment_v2.schema.json`), kept
  as files so they can be reviewed and edited without code changes. Their hash is recorded in every result.
- **Every distinct photo goes to the model**, resized to fit an image-token budget (was: up to 8–12 chosen
  photos). Duplicates are sent once; any photo left out is recorded.
- **Framework outcomes**: approve, return for correction, request more evidence, hold for suspected hazard,
  human review. The worst finding decides. Five approval gates (section 6 below).
- **Per-finding records** with the original answer (never replaced), component, photo and place in it,
  comparison result, confidence and visibility limits, risk, follow-up, and an empty reviewer decision.
  One record per terminal and cable route.
- **Tightening is flagged, not blocked**: "not verifiable from photographs; approved supporting record
  required". Torque values in the form are never treated as acceptance limits.
- The **v0.3 decision (D1–D21) still runs** and is reported under `legacy`, for shadow comparison.
- `result.json` schema is now `secqc-result/2`.
- **Sorting into folders**: `--sort-to DIR` puts each ticket into `pass` (approve), `fail` (return for
  correction), `referral` (request more evidence, hazard hold, human review) or `retry` (not final), and
  `batch` can now run tickets end to end with the model (§4.1).

---

## 1. Quick start

```bash
conda env create -f environment.yml          # Python 3.11 (3.10–3.13 supported; 3.14+ has no onnxruntime)
conda activate secqc
pip install -e .                             # installs the `secqc` command
python -m pytest -q tests                    # 115 tests, about 2 minutes (tested on Python 3.11 and 3.13)
secqc batch tests/fixtures -o out --sort-to out/sorted        # on-disk checks, every case sorted (default)
secqc preprocess tests/fixtures/33559518 -o out/33559518      # readings only, evidence.json
```

Against SEC's model server: `secqc run <ticket> -o out/x --endpoint http://<server>:8000/v1 --model
<served model name>`. The prompt is written and tuned for Qwen3-VL-235B-A22B-Instruct only. For plumbing
tests on a laptop a small Qwen3-VL through Ollama works (`--endpoint http://localhost:11434/v1 --model
qwen3-vl:8b --timeout 600`), but its answers say nothing about the 235B model's quality.

**macOS note:** if `python --version` shows the wrong version inside the conda environment, check
`~/.zshrc` for an `alias python=…` line. An alias overrides conda's PATH.

**Windows** (64-bit, Python 3.11; every dependency has a ready-made Windows build):

```powershell
# Anaconda Prompt, or PowerShell after a one-off `conda init powershell`
conda env create -f environment.yml
conda activate secqc
pip install -e .
$env:PYTHONUTF8 = "1"          # cmd.exe: set PYTHONUTF8=1  (keeps Arabic text safe in redirected output)
python -m pytest -q tests
secqc preprocess tests\fixtures\33559518 -o out\33559518
```

- **Without conda:** `py -3.11 -m venv .venv`, then `.venv\Scripts\Activate.ps1`, then
  `pip install -r requirements.txt` and `pip install -e .`. If PowerShell blocks the activate script, run
  `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.
- **"DLL load failed"** when importing onnxruntime: install the Microsoft Visual C++ Redistributable (x64).
- **Paths with spaces:** quote them. Keep commands on one line, or end lines with a backtick (`` ` ``) in
  PowerShell or `^` in cmd.
- **Offline install:** `scripts\build_wheelhouse.ps1` builds the wheelhouse.
- **Local model:** Ollama has a Windows installer. Without a GPU, a vision model on a laptop is slow, so
  raise `--timeout`.

---

## 2. Design in one paragraph

There are two tiers. The **deterministic tier** runs on CPU while the photos are on disk. It reads the
SEC watermark, barcodes and printed text, and checks the task, date, location, meter, plate and
breaker. It also maps the Arabic survey and settles every question code can settle. The **model tier** is
one call per ticket to Qwen3-VL-235B-A22B-Instruct with every distinct photo. It reports what it sees,
following the framework's three dimensions: documentation (coverage of each component), consistency (the
questions code could not settle) and technical condition (every visible defect, with its photo, place,
confidence and whether the contractor reported it). **The model looks and reports; code compares and
decides.** A serial, plate or breaker rating the model reads is compared with IFS by the same functions used
for OCR readings; the outcome, gates and findings are computed in `outcome.py`. A mismatch needs two
independent sources plus evidence tying the reading to the target meter before it can return a ticket;
otherwise the ticket goes to human review.

```
ticket folder ──► ticket.py (load, normalise) ──► photo.py ×N (parallel, per photo)
                                                   │  EXIF, quality, hashes, OCR, barcode,
                                                   │  watermark parse, crops, model copies
                                                   ▼
              checks.py (ticket-level facts) ──► questions.py (settle in code / mark pending)
                                                   ▼
              decision.py + outcome.py (provisional) ──► evidence.json   ← end of `preprocess`
                                                   ▼
              judgment.py (all distinct photos in budget, prompts/judgment_v2, one call,
                           validate, merge) ◄── llm.py
                                                   ▼
              decision.py (legacy D1–D21) + outcome.py (framework) ──► report.py ──► result.json
```

---

## 3. Input contract

One folder per ticket:

```
<ticket_dir>/
├── input.json        # or ticket.json / any single .json
└── *.jpg|png|…       # photos, directly in the folder (no subfolders)
```

`input.json` has two blocks, as SEC sends them:

```json
{
  "ifs_record": { "case_id": "...", "METER_NO": "...", "SUBS_NBR": "...", "BREAKER_CAPACITY": "50",
                  "TASK_TYPE": "METER REPLACEMENT", "category": "METER MAINTENANCE",
                  "date_time": "2026-03-05 00:19:32", "METER_TYPE": "SMD", "request_id": "REQ-...", "...": "..." },
  "question_&_answer_inspection_data": { "<Arabic or English question>": "<answer>", "...": "..." }
}
```

- **IFS field aliases** are handled in `ticket.normalise_ifs`. The task ID is `TASK_ID` or `case_id`. The
  work day is `COMPLETE_TIME`, else `date_time`, else `CLOSED_TIME`. The location is `LAT`/`LNG` if
  present. An optional `NEW_METER_NO` gives the agreed new-meter reference.
- **If the key names differ**, the loader falls back on order: the first block is IFS, the second is the
  survey.
- **The photo set is the folder.** If the input JSON ever carries a photo list, it becomes the
  authority. The list is found under keys such as `images` or `photos`, or as any list of rows naming
  image files, with names in `image_name`, `fileName` or similar fields. Every row is then validated:
  missing, extra, duplicate, invalid and checksum- or size-mismatched files are recorded, and
  `total_images` is reconciled. **Whether SEC's real export contains such a list is still open (§11).**
- **Photo order** comes from the 14-digit timestamp in the file name
  (`task_<id>_<id>_YYYYMMDDHHMMSS.jpg`), then the watermark time.

---

## 4. Output contract

| File | Written by | Purpose |
|---|---|---|
| `evidence.json` | `preprocess` and `run` | Full audit record: per-photo readings (OCR lines, barcodes, watermark, quality, hashes), every check, question results, verifications, the model request and answer, decision details and timings. |
| `result.json` | `run` only | The client-facing result (schema `secqc-result/2`). |
| `model/` | `preprocess` | Photo copies at 1280 px on the long side, for the model. |
| `crops/` | `preprocess` | Close-ups of the deciding text (serial line, breaker rating, plate, CT ratio). |
| `<sort-to>/pass, fail, referral, retry/<ticket>/` | `run` or `batch` with `--sort-to` | The ticket's files, `result.json` and `summary.txt`, in the folder for its outcome (§4.1). |
| `<sort-to>/sort_log.csv` | same | One line per sorting: task, folder, outcome, result status, reasons, legacy decision. |

**`result.json` → `result_status` decides what a consumer may do:**

| Value | Meaning | Act on it? |
|---|---|---|
| `final` | Every check is complete and the real model's photo review ran. | Yes, once out of shadow mode. |
| `provisional` | Checks are still pending, or the model step failed (see `error`). | No. Re-run. |
| `simulated` | The mock model was used. `simulated: true`, and the summary starts "SIMULATED RUN". | Never. |

### 4.1 Sorting into folders (`--sort-to DIR`)

| Folder | Outcome | Why |
|---|---|---|
| `pass` | approve | Every gate passed. |
| `fail` | return for correction | The contractor must correct the record or the work. |
| `referral` | request more evidence, hold for suspected hazard, human review | A person at SEC acts: asks for photos or records, refers a hazard to the specialist, or decides. |
| `retry` | anything not final | The photo review failed or did not run; run the ticket again (from `retry/` it moves out). |
| `simulated/<folder>` | any `--mock` run | Never mixed with real results. |

`--sort-mode copy` (default) leaves the ticket where it is, which suits shadow mode; `move` moves it. A
ticket is in one folder only: sorting it again removes the earlier placement. Hazard holds share the
`referral` folder; their `summary.txt` starts with the outcome and lists the specialist referral, and
`sort_log.csv` gives the outcome per ticket. The mapping is `config.SortConfig.folders`.

`batch` with `--endpoint` (or `--mock`) runs tickets end to end: photos are processed in chunks of 50 in the
worker pool while model calls for earlier chunks run, and a ticket that cannot be read is reported and
skipped. Output folders are named after the ticket folder, so two submissions of one task stay apart.

### 4.2 Main fields of `result.json`

| Field | Content |
|---|---|
| `outcome` | `approve`, `return_for_correction`, `request_more_evidence`, `hold_suspected_hazard`, `human_review`, or `pending` (photo review not done; `provisional_outcome` shows what is known so far). |
| `outcome_final`, `outcome_summary`, `outcome_reasons` | Whether the outcome can still change; plain-English summary; the finding or gate IDs that set the outcome. |
| `approval_gates` | G1 components documented, G2 meter identity, G3 no unresolved hazard, G4 no measurement check approved from photos, G5 survey form approved. `passed` is true, false or null (pending). |
| `dimensions` | Documentation completeness, answer consistency counts, technical condition. |
| `findings` | One record per question, component, terminal, cable route, observation and integrity check: `id`, `dimension`, `task_ref`, `form_ref`, `original_answer`, `answer_english`, `component`, `side`, `evidence` (`image`, `bbox_2d`, `location`), `comparison_result`, `observation`, `visibility_limits`, `confidence`, `risk`, `follow_up`, `outcome`, `source`, `review` (empty `reviewer_decision` and `resolution` for the human reviewer). |
| `actions_for_contractor`, `specialist_referrals` | What the contractor must provide or correct; suspected hazards for the specialist. |
| `legacy` | The v0.3 result: `decision` (approve/reject/refer), `decision_rule`, `rules_true`, `decision_summary`. |
| `rules` | Package version, prompt ID and hash, framework document. |
| `photo_review` | Photos sent, duplicates sent once, photos left out, long side, image-token estimate, validation warnings. |
| `question_results` | All survey questions with `original_answer` and English `answer`, `result` (pass, fail, not_verifiable, not_asked), evidence photo and box. |

Also kept: `input`, `survey_definition`, `critical_observations`, `observation_not_reported_by_tech`,
`extracted_visual_data`.

---

## 5. Module map (`secqc/`)

| Module | Responsibility | Typical reason to change it |
|---|---|---|
| `ticket.py` | Load the input JSON and photos; normalise IFS; the photo-list (manifest) logic. | A new IFS field name or photo-list shape. |
| `arabic.py` | Arabic normalisation: digits, alef/yaa forms, spacing. | A new spelling variant breaks matching. |
| `catalogue.py` | Survey questions (MM and I&E master lists), answer dictionary, work-claim keywords, survey-definition loading. | A new question key, answer word or claim phrase. |
| `survey_definitions.json` | Required questions per **TASK_TYPE** (explicit mapping), with `approved` flags. | SEC confirms a question set → edit this file, not the code. |
| `photo.py` | Per-photo processing (runs in worker processes); rule-based photo typing. | Plugging in a trained photo classifier (`_photo_type`). |
| `ocr.py` | OCR backend: RapidOCR (ONNX, offline), Tesseract fallback. | Changing the OCR engine or adding an Arabic model. |
| `textparse.py` | Regex parsing of watermark fields and equipment text, with exclusions. | New label formats, or OCR misreads seen in real photos. |
| `identity.py` | Serial format rules; subscription-number grouping and comparison. | SEC confirms the 11-digit plate format. |
| `checks.py` | Ticket-level checks, the R0–R8 meter rules, replacement, distinct-source counting, foreign photos. | Check logic. |
| `questions.py` | Settles questions in code, or marks them pending with a model task; `fail_class` per failure. | Question logic. |
| `prompts/judgment_v2.md`, `prompts/judgment_v2.schema.json` | The system prompt and the answer schema for Qwen3-VL-235B-A22B-Instruct. | Prompt wording, new components or observation types. Re-run the tests: they check the schema, the mock answer and key prompt rules. |
| `judgment.py` | Loads the prompt; photo plan (all distinct photos within the image budget); message with photo IDs (P1, P2 …); validation (photo IDs, boxes); merge into question results; Good-vs-defect comparison. | Merge rules, photo budget logic. |
| `outcome.py` | Framework findings, approval gates and the ticket outcome (worst finding decides). | Outcome mapping, gates, follow-up wording. |
| `llm.py` | OpenAI-compatible client with adaptive concurrency (AIMD); `MockBackend` (simulated). | Auth, transport or retries. |
| `decision.py` | Legacy D1–D21 plus safeguards; finality logic. Its integrity rules (photo set, task, date, location) feed `outcome.py`. | Legacy rules. |
| `report.py` | `result.json` (`secqc-result/2`): outcome summary, findings, actions, legacy block. | Wording, Arabic templates, contract fields. |
| `pipeline.py` | Orchestration, the worker pool (per photo), file writing; `run_ticket`, `run_many` (batch end to end). | Integration as a service or queue worker. |
| `sorting.py` | Puts each ticket into pass, fail, referral or retry; `summary.txt`; `sort_log.csv`. | Folder names or what is copied. |
| `cli.py` | Commands: `preprocess`, `run`, `batch` (code only, or end to end with a model and `--sort-to`), `bench-photos`, `bench-model`. | New commands or flags. |
| `config.py` | **Every threshold**: watermark crop, distances, blur, photo caps, model settings, confidences. | Tuning. |

---

## 6. Outcome rules (framework) and legacy decision rules

### 6.1 Framework outcome (`outcome.py`)

Every check becomes a finding with its own outcome. **The worst finding decides** the ticket, in this
order (`FrameworkConfig.outcome_order`): hold for suspected hazard → human review → return for correction →
request more evidence → approve. Flags are recorded but never block.

| Finding | Outcome |
|---|---|
| Burn mark, charring, melting, arcing, exposed conductor or strands, cracked or cut insulation, not shown corrected | **hold** at high confidence; **human review** below it |
| Photo set incomplete or mixed, model evidence citing photos it was not given, a mismatch from one source only, a component claimed not applicable, task number or GPS unconfirmed, photo date differs, no watermark | **human review** |
| Answer contradicted by the photos (including "Good" with a clearly visible crack or burn on that component), verified meter/plate/breaker/task/location mismatch, required question unanswered, visible defect the contractor did not record, defect still present after the work on a maintenance-type task | **return for correction** |
| Required component (meter box, meter, breaker, utility and customer terminals, cables on both sides; CTs on CT meters) partly shown or not shown; a terminal not clear; required view missing; check the photos cannot support; corrective work whose after-photo does not show the place | **request more evidence** |
| Tightening and torque answers, supply source, reading mismatch from one OCR reading, yellow questions that fail, side not determined, low-confidence non-critical defects | **flag** |

**Approval gates** (all must pass for approve): G1 every required component documented and none claimed
not applicable; G2 meter identity resolved (meter question passed, or replacement confirmed); G3 no
unresolved burning, exposed conductor or insulation damage at any confidence; G4 no measurement check
approved from photos (always true by design: such checks are flagged); G5 survey form approved for this
task type. A gate that fails when no finding is worse than approve gives request more evidence (G1) or
human review (G2, G3, G5).

**Confidence.** A model observation returns or holds a ticket on its own only at `act_confidence`
("high"). Below it, a suspected hazard goes to human review and other defects are flagged. The framework
says thresholds must be set after validation (section 9); this is the starting point.

**Task types** (`FrameworkConfig.correction_tasks`): on METER MAINTENANCE, IMPROVE AND EXTRACT and METER
REPLACEMENT the after-photos must show each defect corrected; inspection-type tasks only report.

### 6.2 On-disk mode (default, no model)

Code settles every question it can; what is left is settled without a model (`questions.settle_on_disk`):

| Left open | On disk |
|---|---|
| Visual answers: box, meter, breaker and CT condition, stickers, site cleaning, box material and type, photo questions, action taken, remarks, "meter can be reached: Yes" | `not_checked`: accepted as recorded, flagged, listed in the summary; never blocks |
| Meter serial, subscription plate, breaker rating or CT ratio that code could not read or confirm | `cannot_check` → request more evidence → `referral` |
| "Meter cannot be reached" | `cannot_check` → `referral` (a claim about the visit; a person confirms) |
| A task number or meter reading seen by one OCR reading only | stays unconfirmed → `referral` (task) or a flag (reading) |
| A replacement whose old and new serials were read in separate photos in time order | accepted; position in the box not checked |

Gates G1 (components documented) and G3 (no unresolved hazard) read `not_checked` and do not block. Burns,
cracks and exposed conductors in the photos are not seen on disk. A label read for another meter goes to
referral, never fail: code cannot rule out that the IFS meter sits unread next to it in a multi-meter box.

### 6.3 Legacy decision rules (v0.3, reported under `legacy`)

Rules are evaluated in this order; the first true rule decides (`decision.ORDER`):

| Rule | Decision | Meaning |
|---|---|---|
| `INPUT_INCOMPLETE` | refer | Missing, unreadable or mismatched photos; photo-list rows invalid or duplicated; declared count not met. |
| `FOREIGN_PHOTOS` | refer | A photo's watermark shows another task while the other photos show this one (a one-digit difference counts as an OCR misread). |
| `D1` / `D1B` / `D1C` | reject / refer / approve | No equipment in any photo; the outcome depends on the GPS distance (>50 m, 10–50 m, ≤10 m and confirmed). |
| `D2` / `D2U` | reject / refer | Photos from another task: verified by two distinct photos or OCR plus model (D2), or one source only (D2U). |
| `D3` / `D3U` | reject / refer | The meter in the photo is not the IFS meter: corroborated (D3) or one source only (D3U). |
| `MODEL_EVIDENCE_INVALID` | refer | The model cited a photo it was not given; its item was dropped. |
| `D5` / `D5U` | reject / refer | Plate mismatch: OCR and model agree on a printed, certain plate in the IFS meter's compartment (D5), otherwise D5U. |
| `D6` / `D6U` | reject / refer | Breaker mismatch: the model ties the breaker to the confirmed IFS meter and OCR read the same value in that photo (D6), otherwise D6U. |
| `D7` / `D7B` | reject / refer | Contractor said the meter can't be reached: photos agree (D7) or show work done (D7B). |
| `D8`–`D18` | refer | Phase order, safety, contradicted answer, 2+ required questions unanswered, item not shown, meter not confirmed, no watermark, wrong photo day, plate not confirmed, other required failure, sticker-task sticker failure. |
| `D20` / `D20U` / `D21` | reject / refer / refer | Photo GPS far from IFS: confirmed by two photos (D20), unconfirmed (D20U), or 10–30 m (D21). |
| `DEFINITION_NOT_APPROVED` | refer | Everything passed, but this task type's survey definition is not approved by SEC. |
| `D19` | approve | Every required question passed, the meter is confirmed, and nothing above applies. |

**Principles enforced in code:**
- **Rejects need evidence from two independent sources.** Sources are counted by distinct picture
  (sha256 and dhash), not by file. A rejected reading must also be tied to the target meter.
- **Finality.** `decision_final` is false while any pending check could still change the decision. A
  mock run is never final.
- **Replacement** is confirmed only by its own structured answer (`replacement_position`), naming exactly
  the two photos code chose (old meter, new meter), with "yes" and a reason. The old and new serials
  must be in different photos, in time order, and the new serial must match the agreed reference.
- **Reachability** branches on the contractor's actual Yes/No answer before applying D7 or D7B.

---

## 7. Configuration

- **`secqc/config.py`** holds every number: watermark crop (`crop_x0/y0`); location thresholds
  (10/30/50 m, haversine or the prompt formula); blur and darkness limits; `require_manifest`; question
  policy (`strict_missing`, `allow_approve_with_unapproved_definition`); confidences per legacy rule.
- **Model settings (`ModelConfig`)**: `model` = `Qwen/Qwen3-VL-235B-A22B-Instruct` (use the name SEC's
  server publishes, e.g. the `-FP8` build), `timeout_s` = 150, `max_tokens` = 4096, `temperature` = 0 and
  `seed` = 0 (same ticket, same answer), `top_p`/`top_k`/`presence_penalty` unset (Qwen's chat defaults
  0.8/20/1.5 suit open text, not JSON), `structured_output`, `image_token_budget` = 36,000,
  `max_long_side` = 1280, `min_long_side` = 640, `max_photos` = 60, `duplicate_bits` = 4, concurrency
  4/1/64, `target_p95_s` = 45, `retries` = 2.
- **Framework settings (`FrameworkConfig`)**: `outcome_order`, `required_components`, `required_views`,
  `act_confidence`, `correction_tasks`, `yellow_is_flag`. A survey definition may set its own
  `required_components`.
- **`secqc/survey_definitions.json`**: `task_types` maps each TASK_TYPE to a definition. An unmapped
  type gets `unknown_task_type` (every question required, never approved). METER MAINTENANCE and
  IMPROVE AND EXTRACT are approved; they come from the master lists in the validator prompt. **METER
  REPLACEMENT is not approved**: it was derived from the one sample ticket.
- **CLI flags:** `--workers N`, `--strict-missing`, `--require-manifest`, `--endpoint`, `--model`,
  `--api-key`, `--structured json_schema|structured_outputs|guided_json|none`, `--timeout`, `--max-tokens`, `--image-budget`,
  `--mock`, `--sort-to DIR`, `--sort-mode copy|move`.
  `run` refuses to start without `--endpoint` or `--mock`.
- **Environment variables:**
  - `SECQC_OCR` (`rapidocr` | `tesseract` | `auto`): choose the OCR engine.
  - `SECQC_OCR_THREADS`: ONNX threads per worker; set to 1 automatically in worker processes.
  - `SECQC_TESS_LANG`: Tesseract language.
  - `SECQC_MP_START=spawn`: reproduces macOS/Windows worker start-up on Linux.

---

## 8. Model integration

- **Model: Qwen3-VL-235B-A22B-Instruct only.** The prompt, schema and settings are written for it. Use the
  Instruct model, not Thinking (latency). Any OpenAI-compatible `/v1/chat/completions` server works (vLLM,
  SGLang). The schema goes in `response_format` (`json_schema`, default), or vLLM's own
  `structured_outputs` field (vLLM 0.12 and later), or `guided_json` (vLLM before 0.12; removed in 0.12),
  or `none`. It uses only basic JSON-schema keywords (type, properties, required, enum, items), which every
  structured-output backend accepts; list lengths and value ranges are enforced in code.
- **Prompt files.** `secqc/prompts/judgment_v2.md` (system prompt, identical for every ticket so the server
  can cache it) and `judgment_v2.schema.json`. `judgment.PROMPT_VERSION` is a hash of both, recorded in
  `evidence.json` and `result.json`.
- **One call per ticket, always** (the framework needs the component and condition review on every
  ticket). The user message holds the task facts and required components, the contractor's record as
  recorded (English plus the original), the open questions (`[qid:…]`), verification items (`[vid:…]`:
  task number, meter reading), the replacement check, Arabic texts to translate, then every distinct photo
  labelled **P1, P2 …** with its time. The model answers with photo IDs; code maps them back to file names.
  Short IDs save output tokens and remove copying errors.
- **Photos.** Every distinct photo is sent. The long side is the largest size (640–1280 px) at which all of
  them fit the image-token budget (Qwen3-VL: one token per 32×32 pixels). Only if they do not fit at 640 px
  are photos left out, lowest priority first, and each one is recorded.
- **Places in photos** are `bbox_2d` = [x1, y1, x2, y2] in Qwen3-VL's relative 0–1000 coordinates. Code
  checks the range and turns it into words ("upper right of the photo"). **Check on the deployed server**
  that boxes land where expected: draw a few on the photos.
- **Validation (`judgment.validate`)**: an item citing a photo or ID that was not sent is dropped and gives
  MODEL_EVIDENCE_INVALID (human review). An invalid box is dropped with a warning. A component the model
  left out is treated as not reported (human review), never as documented.
- **Answer length.** A typical answer is about 2,000 output tokens (11 components, ~10 terminals and cable
  routes, a few observations, ~10 questions). Output speed therefore sets the time per ticket: at 30–50
  tokens per second per request, 40–70 seconds. Measure it on SEC's server with `bench-model`, which now
  reports completion tokens per call. If it is too slow: enable speculative decoding (MTP) or FP8 on the
  server, or cut connection records to terminals only.
- **Adaptive concurrency** (`llm.AdaptiveLimiter`) finds the endpoint's capacity without knowing its
  hardware. `secqc bench-model <evidence.json> --endpoint … --tickets 200` reports tickets per day, P95
  latency, image tokens and completion tokens per call.
- **Truncated answers** (`finish_reason: length`) are an error, not a partial result: raise `--max-tokens`.

---

## 9. Tests (`tests/`, 115 tests)

| File | Covers |
|---|---|
| `test_rules.py` | Serial validation, OCR noise in serials, R0–R8, subscription groupings (≤10, 14 and 11 digits, reversed, Arabic digits, leading zeros, 2-group plates), plate exclusions, watermark parsing of glued OCR text, equipment text, distances, survey mapping variants, answers. |
| `test_sample_ticket.py` | End-to-end on the real sample: identity checks, replacement not shown, reading mismatch, missing survey photos, D12, mock run marked simulated, block-order loading. |
| `test_multimeter.py` | 4-meter boxes: IFS meter among neighbours, IFS label unread (R0, never reject), several breakers (sent to the model). |
| `test_review_findings.py` | Review round 1: manifest, unverified task-ID reject, empty survey, unapproved definition, replacement evidence, model evidence validation, photo selection, provisional results; plus foreign-photo checks. |
| `test_review_round2.py` | Review round 2: `image_name` rows and `total_images`, the four reachability branches, explicit mock mode, distinct-source corroboration, breaker tie to the target meter, structured replacement, explicit task-type mapping, **clean wheel install** (builds a wheel, installs it in a fresh venv, checks the definitions and prompt files ship). |
| `test_disk_mode.py` | On-disk mode: a clean maintenance case passes with its visual answers listed as not checked; unreadable plate, another meter's label, "meter cannot be reached" and a one-reading task number go to referral; unanswered questions and a contractor's "Incorrect" fail; `run` and `batch` without a model are on disk, never a mock. |
| `test_sorting.py` | Outcome-to-folder mapping, retry for results that are not final, copy and move modes, one folder per ticket on re-runs (including from `retry/`), mock runs kept apart, batch end to end with a broken ticket and two folders sharing a task ID. |
| `test_framework.py` | v0.4 framework: each outcome, the five gates, worst-finding precedence, confidence threshold, required components (CTs on CT meters), not-applicable claims, per-terminal records, after-photos on maintenance tasks, Good-vs-defect comparison, original answers kept, photo IDs, invalid boxes, schema keywords, mock answer against the schema, prompt versioning, every distinct photo sent. |

Run `pytest -q tests -k "not wheel"` to skip the slow packaging test.

**Test fixture:** `tests/fixtures/33559518` is a **real SEC ticket**. The technician's and dispatcher's
names are redacted, but the meter, subscription and GPS data are real. Keep it inside the engagement and
out of public repositories.

---

## 10. Performance (measured, small sample)

- **Photo tier:** about **1.1 s per photo per worker**, measured on a 2-vCPU sandbox with 768×1024
  photos. Almost all of that is OCR; barcode decoding takes about 0.1 s.
- **Sizing at that speed:** 40,000 tickets a day at 20 photos each needs about 10 workers, or about 15
  with 1.5× headroom. Re-measure on the target hardware with
  `secqc bench-photos tests/fixtures/33559518 --repeat 10`.
- **Model tier:** not measured. Per ticket: about 2,600 system-prompt tokens (cacheable), 1,500 of
  facts and record, up to 36,000 image tokens, about 2,000 output tokens (see §8).

---

## 11. Open questions for SEC

1. **Photo list.** Does the real IFS export carry one? The reviewer reports `image_name` and
   `total_images`; the business said no. Get one real export to confirm where it sits and its shape.
2. **`survey_result_*.jpg` photos** (taken about 15 minutes after the task photos). Can they be
   delivered? For replacements they are probably the only "after" photos.
3. **Question sets per TASK_TYPE.** Approve the METER REPLACEMENT definition, and list the other task
   types.
4. **11-digit `SUBS_NBR`.** How is it written on the plate? Today both groupings are tried and a
   mismatch never rejects.
5. **`LAT`/`LNG` and `COMPLETE_TIME`.** Are they ever present in IFS? Without them the location check is
   skipped and `date_time` is the work day.
6. **Multi-meter boxes.** Is the watermark "Meter No" always the IFS meter? A sample 4-meter ticket is
   needed.
7. **File-name IDs** (e.g. `2554731022_370103`). What are they, and are they fixed per ticket? If so,
   the name check can affect the decision (today it is an observation only).
8. **Photo resolution as delivered.** At 768×1024 the barcode does not decode and printed-label OCR is
   used instead.
9. **Model and hardware.** SEC provides the model but has not shared CPU/GPU details. Use
   `bench-photos` and `bench-model` to measure capacity.
10. **Framework approval.** The framework is a proposal. Confirm: the required components per task type
    (today all seven for every type); whether "return for correction" should follow a defect still present
    after the work on maintenance tasks; the confidence threshold after validation; whether "human review"
    as a fifth outcome is acceptable.
11. **Hazardous-wires question.** The framework compares a "customer wires hazardous" answer with the
    photos, but no such question appears in the sample survey. If the form has it, add its Arabic key to
    `catalogue.QUESTIONS`. Visible hazards are caught by the observations either way.
12. **Supporting records.** Tightening and supply source need an approved record (torque value, unit,
    terminal; system data). Where will these come from, so the flags can be closed automatically?

---

## 12. Known limitations and suggested next steps

- **Shadow-mode comparison tool (not built).** Compare `result.json` files with inspectors'
  decisions, reporting agreement per rule and per question. This is the main way to build trust.
- **Real-model evaluation.** Run Qwen3-VL-235B-A22B-Instruct on 300–500 historical tickets reviewed by
  specialists, covering box types, lighting and defects. Measure missed defects and false alerts,
  especially burning and insulation damage (framework section 9), then set `act_confidence`. Only the mock
  has been used so far.
- **Photo typing is rule-based**, so box, cable and site photos all fall into "context". Train or
  zero-shot a classifier (SigLIP) in `photo._photo_type`.
- **Output length.** The per-terminal records the framework asks for make the answer long (§8). If the
  server cannot produce ~2,000 tokens inside the time target, decide with SEC which records to drop.
- **OCR is Latin-script only** (RapidOCR default). Arabic-digit and handwritten plates go to the model;
  consider the PaddleOCR Arabic model.
- **Summaries are English only.** No Arabic templates yet.
- **Tuned on one ticket.** The regexes and watermark crop region were tuned on 4 photos. Expect fixes
  once more real tickets are seen.
- **Confidences are copied from the prompts**, not calibrated.
- **No service layer.** It is a CLI and a library. The integration (queue worker or REST) is still to
  be designed.

---

## 13. Deliberate deviations from the original three prompts

| Prompt behaviour | Code behaviour | Why |
|---|---|---|
| Three LLM stages read every photo three times | Code does all reading and comparing it can; one model call for the rest | Speed (target under 60 s per ticket) and auditability |
| The LLM does arithmetic twice (distance, plate grouping) | Exact code | Removes arithmetic slips |
| On replacement, the new meter is the target | IFS is checked against the **old** meter; the new meter is verified separately | Otherwise a correct replacement is rejected under R4 |
| A missing question counts as unanswered | Per task-type survey definition | Otherwise D11 refers almost every ticket |
| Distance by `big + small/2` with fixed constants | Haversine (the prompt formula is recorded) | Accuracy across Saudi latitudes |
| One clear reading can reject | Two independent sources plus a tie to the target, else a `…U` refer | Review findings |
| Stage 3 re-checks everything | Targeted verification (task-ID and meter-reading re-reads, replacement position) | Cost, and to aim checks where errors are expensive |
| Torque wrench photo and lug-screw answers accepted | Flagged "not verifiable from photographs; supporting record required" (framework) | Tightness cannot be seen; flag, don't block (agreed) |
| Approve / reject / refer | Approve / return / request evidence / hold / human review (legacy kept for comparison) | Framework outcomes (agreed) |

---

## 14. Review history

- **Round 1 (5 findings)**: photo manifest; false D2 reject and false D19 approve; replacement from two
  serials in one photo; model evidence (unlinked breaker, unsupplied photo, photo selector); provisional
  results written as final. All fixed; see `test_review_findings.py`.
- **Round 2 (6 findings)**: `image_name` rows and count reconciliation; "Yes, reachable" becoming D7;
  silent mock giving a final approve; corroboration from one photo listed twice; replacement confirmed
  from an unrelated photo; definitions missing from the wheel and task types inheriting approval. All
  fixed; see `test_review_round2.py`.
- **Reviewer's recommendation**: keep it in shadow mode alongside the existing SEC process.
- **v0.4.0**: prompts rewritten for SEC's proposed AI-QA framework and Qwen3-VL-235B-A22B-Instruct;
  framework outcomes, gates and findings; all distinct photos within a token budget. Not yet reviewed
  externally.

---

## 15. Air-gapped deployment

1. On a machine with internet and the same OS and Python as the servers, run
   `scripts/build_wheelhouse.sh`, which creates `wheelhouse/`.
2. Copy the repository and `wheelhouse/` across the air gap.
3. On the server: `pip install --no-index --find-links wheelhouse -r requirements.txt && pip install --no-deps .`
4. RapidOCR's ONNX models ship inside its wheel, so no download is needed at run time. The vision model
   is served by SEC's endpoint; point `--endpoint` at it.

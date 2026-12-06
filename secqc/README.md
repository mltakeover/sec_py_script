# secqc – SEC meter ticket checks (v0.4.0)

> **Developers: start with [HANDOVER.md](HANDOVER.md).** It covers the design, the input and output
> contracts, the outcome and decision rules, the review history, open questions and known limits.

**Default: on-disk checks only, no model.** `run` and `batch` read the case folders, check everything code
can check on disk (photo set, task number, dates, location, meter serial, subscription plate, breaker
rating, meter reading, survey answers) and sort each case into `pass`, `fail` or `referral`. Answers only
a look at the photos can judge (box, meter and breaker condition, stickers, site cleaning, box type and
material, photos present) are accepted as recorded and listed as "not checked by code" in each summary.
The model step below is optional and used only with `--endpoint` or `--mock`.

**Run in shadow mode only**, alongside the existing SEC inspection process. Compare its results with the
inspectors' decisions before any result is used.

Two tiers:

1. **Deterministic tier** (CPU only, runs while the photos are on disk). It covers watermark OCR and a
   majority vote across photos; the task, request, date and location checks; meter serials (barcode
   and printed label); the R0–R8 meter rules; the replacement check; the subscription grouping and
   compare; the breaker rating; the meter display reading against the reading the contractor
   entered; duplicate photos; photo quality; survey mapping (Arabic variants) and answer
   translation; settling every question code can decide; and the report.
2. **Model tier**: one call per ticket to **Qwen3-VL-235B-A22B-Instruct** (OpenAI-compatible server:
   vLLM or SGLang), with **every distinct photo**, resized to fit an image-token budget. The prompt
   (`secqc/prompts/judgment_v2.md`) follows SEC's proposed AI-Based Quality Assurance framework: coverage of
   every component, one record per terminal and cable route, every visible defect with its photo, place
   (`bbox_2d`, 0–1000), confidence and visibility limits, and the questions code left open. **The model
   looks and reports, code compares and decides**: serials, plates and breaker ratings the model reads are
   compared with IFS by the same functions used for OCR readings.

**Ticket outcome (v0.4, framework):** approve, return for correction, request more evidence, hold for
suspected hazard, or human review; the worst finding decides, and five approval gates must pass for
approve. Tightening is flagged as "not verifiable from photographs; supporting record required" and never
blocks on its own. The v0.3 decision (approve/reject/refer, D1–D21) is still computed and reported under
`legacy` for shadow comparison. `result.json` schema: `secqc-result/2`.

## Install

Python 3.10–3.13 (3.11 recommended). `onnxruntime` has no wheels for newer Python yet.

```bash
conda env create -f environment.yml && conda activate secqc   # or any 3.11 venv + pip install -r requirements.txt
pip install -e .                                                # adds the `secqc` command
scripts/build_wheelhouse.sh                                     # offline wheels for the air-gapped servers
pip install --no-index --find-links wheelhouse -r requirements.txt   # on the air-gapped server
```

## Run

```bash
python -m secqc batch <folder_of_case_folders> -o out --sort-to sorted      # on disk: every case, sorted
python -m secqc run tests/fixtures/33559518 -o out/33559518 --sort-to sorted  # on disk: one case
python -m secqc preprocess tests/fixtures/33559518 -o out/33559518          # readings only -> evidence.json
python -m secqc run <ticket_dir> --mock                                     # optional: SIMULATED model step
python -m secqc batch <inbox> -o out --endpoint http://gpu:8000/v1 --model <name> --sort-to sorted   # optional: with the model
python -m secqc bench-photos tests/fixtures/33559518 --repeat 10 --avg-photos 20   # CPU sizing
python -m secqc bench-model out/33559518/evidence.json --endpoint ... --tickets 200  # endpoint capacity
python -m pytest -q tests
```

**Sorting.** With `--sort-to DIR` (on `run` or `batch`), each ticket goes into one folder:

| Folder | Outcome |
|---|---|
| `DIR/pass` | approve |
| `DIR/fail` | return for correction |
| `DIR/referral` | request more evidence, hold for suspected hazard, human review |
| `DIR/retry` | not final (only with a model: the model step failed): run it again |
| `DIR/simulated/...` | any `--mock` run, kept apart from real results |

Each sorted folder holds the ticket's files, `result.json` and a plain `summary.txt`; `DIR/sort_log.csv` has
one line per ticket (outcome and legacy decision side by side). `--sort-mode copy` (default) leaves the
original folder in place, for shadow mode; `--sort-mode move` moves it. Re-running a ticket moves it to its
new folder, so a ticket is only ever in one place. The mapping is in `config.SortConfig`.

A ticket folder holds the input JSON (`ifs_record` and `question_&_answer_inspection_data`, as SEC sends
them) and the photos. Every threshold is in `secqc/config.py`.

## Safeguards added in v0.2 (review findings)

| Finding | Behaviour now |
|---|---|
| Photo set | **Confirmed: the input has no photo list; the ticket folder is the photo set.** Two checks catch a photo from another job in the folder. (1) A photo whose watermark shows a different task while the other photos show this one gives `FOREIGN_PHOTOS` (refer); a one-digit difference is treated as an OCR misread. (2) The file-name IDs (e.g. `2554731022_370103`) must match the survey's `survey_result_…` references; a photo that differs is recorded as an observation. |
| Photo manifest (if SEC ever adds a list) | When the input JSON has a photo list (`images`, `photos`, … in `ifs_record` or at the top level), only listed files are processed. Missing, unlisted, unreadable and checksum/size-mismatched files are recorded. Any problem gives `INPUT_INCOMPLETE` (refer). With no list, the folder is scanned and `photo_source: folder_scan` is recorded; `--require-manifest` makes that incomplete. |
| Unverified rejects | A reject needs two independent sources: two photos, OCR plus barcode, or OCR plus the model reading the same value. One source gives `D2U`, `D3U`, `D5U`, `D6U` or `D20U` (refer). A single OCR task number becomes a verification task for the model. |
| Survey definitions | `secqc/survey_definitions.json` lists the required questions for each task type. A required question that is missing counts as unanswered; one the definition doesn't list counts as not asked. An approve needs an approved definition, otherwise the result is `DEFINITION_NOT_APPROVED` (refer). METER REPLACEMENT is derived from the sample and is **not approved**. |
| Replacement | The new serial must equal the agreed reference (the IFS `NEW_METER_NO` if present, else the survey). The old and new meters must be in different photos, with capture times showing the old one first. The model must confirm the new meter sits in the old meter's position. Two serials in one photo, or photos without times, are never treated as a replacement. |
| Model evidence | Any model item that cites a photo it wasn't given is dropped and logged, giving `MODEL_EVIDENCE_INVALID` (refer). Only breaker and plate readings tied to the IFS meter count. Photos are chosen for each pending check, so every view a check needs is included. If a view can't fit, that check is marked as insufficient evidence instead of being judged on the wrong photos. |
| Provisional results | Preprocessing writes `evidence.json` only. `result.json` is written after the model step and always carries `schema_version`, `result_status` (`final`/`provisional`), `decision_final`, `pending_checks` and `error`. **Act only on `result_status == "final"`.** |

## Fixed in v0.3 (second review)

| Finding | Behaviour now |
|---|---|
| SEC `image_name` rows | Rows are recognised by `image_name` (and other name fields, any case), under known list keys or any list of image-file rows. Every row is validated: rows with no image name are reported as invalid, and duplicate rows are reported and processed once. `total_images` is reconciled against the listed rows and the available files. Any problem gives `INPUT_INCOMPLETE`. |
| "Yes, reachable" | The merge branches on the contractor's actual answer. Yes and confirmed gives a pass. Yes but blocked gives D10. No and agreed gives D7. No but contradicted gives D7B. |
| Mock evidence | `run` and `bench-model` need `--endpoint` or `--mock`; there is no silent fallback. A mock run gives `result_status: "simulated"` and `simulated: true`, never final, and the summary starts "SIMULATED RUN". |
| Corroboration | Sources are counted by distinct picture: identical bytes or near-identical images count once. A breaker or plate mismatch found by code alone never rejects. D6 needs the model to tie the breaker to the IFS meter, the IFS meter to be confirmed, and OCR to have read the same value in the same photo. |
| Replacement | Confirmed only by its own structured answer (`replacement_position`), which must name exactly the two photos code chose and say "yes" with a reason. A generic Action Taken pass can never confirm it. |
| Definitions and wheel | Each TASK_TYPE must be mapped explicitly in `survey_definitions.json` → `task_types`; an unmapped type is never approved. The JSON ships in the wheel, and a test installs a clean wheel in a fresh venv. |

## Framework settings (v0.4, proposed, subject to SEC approval)

| Setting | Default (`config.FrameworkConfig`) |
|---|---|
| Outcome order (worst first) | hold for suspected hazard, human review, return for correction, request more evidence, approve |
| Required components | meter box, meter, circuit breaker, utility terminals, customer terminals, utility cables, customer cables; current transformers on CT meters |
| Required views | overall exterior, overall interior |
| Confidence for the model alone to return or hold | high (set after validation, framework section 9) |
| Tasks whose after-photos must show corrections | METER MAINTENANCE, IMPROVE AND EXTRACT, METER REPLACEMENT |

## Defaults waiting for SEC answers

| Point | Default |
|---|---|
| Question sets per task type | `survey_definitions.json`; METER REPLACEMENT is provisional and not approved (`--strict-missing` requires every master-list question). |
| Work day | `COMPLETE_TIME`, else `date_time`, else `CLOSED_TIME`. |
| Location | Skipped when IFS has no `LAT`/`LNG`. Haversine is used; the prompt's formula is recorded alongside it. |
| 11-digit `SUBS_NBR` | Both groupings (3/2/3 and 2/2/6) are tried; a mismatch is never reject-level. |
| Meter replacement | The meter check compares IFS with the **old** meter. The new meter (from the survey) must appear in a later photo. The prompt instead makes the new meter the target, which would reject a correct replacement under R4. |
| Photo type | Rule-based from OCR text. Box, cable and site photos show as `unknown` until a classifier is trained. |

## Measured on the sample (768×1024 photos, 2-core sandbox)

- Photo tier: about 1.1 s per photo per worker, almost all of it OCR. Barcode decoding takes 0.1 s
  but finds nothing at this size; the printed "Meter ID" line is read instead.
- 40,000 tickets a day at an average of 20 photos needs about 10 workers at this speed, or about 15
  with 1.5× headroom. Re-measure on SEC hardware with `bench-photos`.
- Model tier (estimate, not measured): about 2,000 output tokens per ticket, so output speed sets the
  time per ticket. Measure on SEC's server with `bench-model`.

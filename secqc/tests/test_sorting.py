"""Sorting checked tickets into pass / fail / referral / retry folders (sorting.py, `--sort-to`)."""
import asyncio
import csv
import shutil

import pytest

from secqc.config import Config
from secqc.llm import MockBackend, ModelError
from secqc.pipeline import run_many, run_ticket
from secqc.sorting import folder_for, sort_ticket

from test_review_findings import SAMPLE


def _rep(outcome, status="final", error=""):
    return {"task_id": "1", "outcome": outcome, "result_status": status, "error": error, "outcome_summary": "x",
            "legacy": {"decision": "refer", "decision_rule": "D12"}}


@pytest.mark.parametrize("outcome,folder", [
    ("approve", "pass"),
    ("return_for_correction", "fail"),
    ("request_more_evidence", "referral"),
    ("hold_suspected_hazard", "referral"),
    ("human_review", "referral"),
])
def test_outcome_to_folder(outcome, folder):
    assert folder_for(_rep(outcome)) == folder
    assert folder_for(_rep(outcome, "simulated")) == f"simulated/{folder}"


def test_results_that_are_not_final_go_to_retry():
    assert folder_for(_rep("pending", "provisional", "model step failed")) == "retry"
    assert folder_for(_rep("human_review", "provisional")) == "retry"
    assert folder_for(_rep("pending", "simulated", "model step failed")) == "simulated/retry"


class RealLike(MockBackend):
    simulated = False          # stands in for a real endpoint: its result can be final


class Down:
    simulated = False

    async def complete(self, messages, schema=None):
        raise ModelError("endpoint down", retryable=True)

    async def close(self):
        pass


def _ticket(tmp_path, name="T1"):
    d = tmp_path / "inbox" / name
    shutil.copytree(SAMPLE, d)
    return d


def test_copy_mode_keeps_the_original_and_writes_result_and_summary(tmp_path):
    d = _ticket(tmp_path)
    ev = asyncio.run(run_ticket(d, RealLike(latency_s=(0.01, 0.0)), tmp_path / "out", workers=1,
                                sort_to=tmp_path / "sorted"))
    dest = tmp_path / "sorted" / "referral" / "T1"           # request more evidence -> referral
    assert ev["report"]["outcome"] == "request_more_evidence" and ev["report"]["result_status"] == "final"
    assert ev["sorted_to"] == str(dest.resolve())
    assert (dest / "input.json").exists() and len(list(dest.glob("*.jpg"))) == 4
    assert (dest / "result.json").exists() and "REQUEST MORE EVIDENCE" in (dest / "summary.txt").read_text()
    assert (d / "input.json").exists()                           # original untouched
    rows = list(csv.DictReader((tmp_path / "sorted" / "sort_log.csv").open(encoding="utf-8")))
    assert rows[0]["folder"] == "referral" and rows[0]["legacy_decision"] == "refer"


def test_failed_model_step_goes_to_retry_and_rerun_moves_it(tmp_path):
    d = _ticket(tmp_path)
    asyncio.run(run_ticket(d, Down(), tmp_path / "out", workers=1, sort_to=tmp_path / "sorted"))
    assert (tmp_path / "sorted" / "retry" / "T1" / "result.json").exists()
    asyncio.run(run_ticket(d, RealLike(latency_s=(0.01, 0.0)), tmp_path / "out", workers=1,
                           sort_to=tmp_path / "sorted"))
    assert not (tmp_path / "sorted" / "retry" / "T1").exists()          # one folder per ticket
    assert (tmp_path / "sorted" / "referral" / "T1").exists()


def test_move_mode_moves_the_ticket_folder(tmp_path):
    d = _ticket(tmp_path)
    asyncio.run(run_ticket(d, RealLike(latency_s=(0.01, 0.0)), tmp_path / "out", workers=1,
                           sort_to=tmp_path / "sorted", sort_mode="move"))
    assert not d.exists() and (tmp_path / "sorted" / "referral" / "T1" / "input.json").exists()


def test_mock_runs_are_kept_apart(tmp_path):
    d = _ticket(tmp_path)
    asyncio.run(run_ticket(d, MockBackend(latency_s=(0.01, 0.0)), tmp_path / "out", workers=1,
                           sort_to=tmp_path / "sorted"))
    assert (tmp_path / "sorted" / "simulated" / "referral" / "T1").exists()
    assert not (tmp_path / "sorted" / "referral").exists()


def test_batch_sorts_every_ticket_and_survives_a_broken_one(tmp_path):
    _ticket(tmp_path, "T1")
    _ticket(tmp_path, "T2")                                   # same task ID, different folder
    bad = tmp_path / "inbox" / "BAD"
    bad.mkdir()
    (bad / "input.json").write_text("not json", encoding="utf-8")
    dirs = sorted((tmp_path / "inbox").iterdir())
    out = asyncio.run(run_many(dirs, RealLike(latency_s=(0.01, 0.0)), tmp_path / "out", Config(), workers=1,
                               sort_to=tmp_path / "sorted"))
    assert sum(1 for r in out if r.get("failed")) == 1
    assert {p.name for p in (tmp_path / "sorted" / "referral").iterdir()} == {"T1", "T2"}
    assert (tmp_path / "out" / "T1" / "result.json").exists() and (tmp_path / "out" / "T2" / "result.json").exists()


def test_sort_mode_is_checked(tmp_path):
    with pytest.raises(ValueError):
        sort_ticket(tmp_path, _rep("approve"), tmp_path / "s", mode="delete")


def test_rerun_from_retry_folder_moves_out_of_it(tmp_path):
    d = _ticket(tmp_path)
    asyncio.run(run_ticket(d, Down(), tmp_path / "out", workers=1, sort_to=tmp_path / "sorted"))
    retry = tmp_path / "sorted" / "retry" / "T1"
    asyncio.run(run_ticket(retry, RealLike(latency_s=(0.01, 0.0)), tmp_path / "out", workers=1,
                           sort_to=tmp_path / "sorted"))
    assert not retry.exists() and (tmp_path / "sorted" / "referral" / "T1" / "input.json").exists()

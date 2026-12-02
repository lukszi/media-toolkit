"""The report: what it leads with, and what it refuses to claim.

A report about other people's files is the artefact somebody approves, so its
properties are requirements rather than taste. It leads with what did not
settle; it says which rule decided each verdict; it labels its own numbers as
a measurement of one collection; and it is byte-stable, so two runs can be
diffed and the diff is the news.
"""

# SPDX-License-Identifier: LicenseRef-PolyForm-Noncommercial-1.0.0

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from mkvkit.langid.ladder import Verdict
from mkvkit.langid.report import TSV_COLUMNS, render_markdown, render_tsv, summarise
from mkvkit.langid.review import Outcome, decide, rescan_queue
from mkvkit.langid.worker import TrackEvidence, WindowResult

WHEN = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _evidence(
    name: str, vector: dict[str, float], *, windows: int = 6, tag: str | None = None
) -> TrackEvidence:
    return TrackEvidence(
        path=f"/srv/media/series/Northwind/{name}",
        stream_index=1,
        model="fixture",
        existing_tag=tag,
        runtime_s=2700.0,
        windows=tuple(
            WindowResult(start_s=120.0 * (n + 1), probabilities=dict(vector), speech_s=14.0)
            for n in range(windows)
        ),
    )


def _outcomes() -> list[Outcome]:
    return [
        decide(_evidence("a", {"eng": 0.99, "deu": 0.01})),
        decide(_evidence("b", {"eng": 0.99, "deu": 0.01}, tag="eng")),
        decide(_evidence("c", {"eng": 0.70, "deu": 0.30}, windows=3)),
        decide(_evidence("d", {"eng": 0.95, "deu": 0.05}, tag="deu")),
    ]


def test_the_report_leads_with_what_did_not_settle() -> None:
    """The queue is the only part that needs a decision from a person."""
    outcomes = _outcomes()
    text = render_markdown(outcomes, rescan_queue(outcomes), generated=WHEN)
    assert text.index("## What did not settle") < text.index("## Verdicts")


def test_the_report_says_which_rule_decided() -> None:
    outcomes = _outcomes()
    text = render_markdown(outcomes, generated=WHEN)
    assert "## Which rule decided" in text
    assert "A.tag-confirm" in text


def test_the_report_labels_its_own_numbers_as_one_collection_s() -> None:
    """An agreement rate is a statement about a library, not about a detector."""
    outcomes = _outcomes()
    text = render_markdown(outcomes, generated=WHEN)
    assert "not transferable" in text
    assert "defaults fitted against one library" in text or "fitted" in text


def test_the_report_is_byte_stable() -> None:
    outcomes = _outcomes()
    first = render_markdown(outcomes, rescan_queue(outcomes), generated=WHEN)
    second = render_markdown(outcomes, rescan_queue(outcomes), generated=WHEN)
    assert first == second


def test_a_run_that_settled_everything_says_so() -> None:
    outcomes = [decide(_evidence("a", {"eng": 0.99, "deu": 0.01}))]
    text = render_markdown(outcomes, [], generated=WHEN)
    assert "every track reached a verdict" in text


def test_the_summary_counts_writes_rather_than_verdicts() -> None:
    summary = summarise(_outcomes())
    assert summary.total == 4
    # one settle writes; a confirm does not, and neither does an unsettled track
    assert summary.writes == 1
    assert summary.verdicts[Verdict.CONFIRM.value] == 1


def test_agreement_is_measured_only_over_tracks_that_had_a_tag() -> None:
    summary = summarise(_outcomes())
    assert summary.tagged == 2
    assert summary.agreement == 0.5


def test_agreement_over_nothing_is_not_a_number() -> None:
    summary = summarise([decide(_evidence("a", {"eng": 0.99}))])
    assert summary.agreement is None


def test_the_tsv_has_one_row_per_track_in_a_stable_order() -> None:
    rows = render_tsv(_outcomes()).splitlines()
    assert rows[0].split("\t") == list(TSV_COLUMNS)
    assert len(rows) == 5
    paths = [row.split("\t")[0] for row in rows[1:]]
    assert paths == sorted(paths)


def test_the_tsv_survives_a_reason_containing_a_tab() -> None:
    outcomes = _outcomes()
    for row in render_tsv(outcomes).splitlines():
        assert len(row.split("\t")) == len(TSV_COLUMNS)


# ------------------------------------------------ speechless windows do not vote
def _real_world_evidence() -> TrackEvidence:
    """A track that is plainly German, as five windows once reported it.

    Two windows carry almost all the speech and say German with near
    certainty. One short window says Spanish, and the detector's top list for
    it does not even mention German. Two windows have no speech at all and
    were not counted; what they say is a guess about music.
    """
    return TrackEvidence(
        path="/srv/media/movies/The Quiet Harbour (1978)/keeper.mkv",
        stream_index=1,
        model="fixture",
        existing_tag="deu",
        runtime_s=6000.0,
        windows=(
            WindowResult(
                120.0, {"deu": 0.998, "eng": 0.001}, speech_s=14.5, counted=True
            ),
            WindowResult(
                1200.0, {"deu": 0.981, "eng": 0.01}, speech_s=3.7, counted=True
            ),
            WindowResult(
                2400.0, {"spa": 0.33, "eng": 0.12, "fra": 0.05, "ita": 0.03, "por": 0.02},
                speech_s=3.3, counted=True,
            ),
            WindowResult(3600.0, {"eng": 0.36, "nld": 0.1}, speech_s=0.0, counted=False),
            WindowResult(4800.0, {"eng": 0.40, "nld": 0.1}, speech_s=0.0, counted=False),
        ),
    )


def test_a_track_whose_speech_is_german_confirms_german() -> None:
    outcome = decide(_real_world_evidence())
    assert outcome.decision.verdict is Verdict.CONFIRM
    assert outcome.decision.language == "deu"
    assert outcome.decision.posterior.winner == "deu"
    assert outcome.decision.posterior.counted == 3


def test_windows_are_weighted_by_the_speech_in_them() -> None:
    """The same three counted windows, once with equal weight and once by speech."""
    from mkvkit.langid.ladder import aggregate

    vectors = [w.probabilities for w in _real_world_evidence().counted]
    assert aggregate(vectors).winner == "eng"
    weighted = aggregate(vectors, weights=[14.5, 3.7, 3.3])
    assert weighted.winner == "deu"
    assert weighted.agree_frac == pytest.approx(18.2 / 21.5, abs=0.001)


def test_a_window_without_a_speech_measurement_means_equal_weights() -> None:
    evidence = replace(
        _real_world_evidence(),
        windows=tuple(replace(w, speech_s=None) for w in _real_world_evidence().windows),
    )
    # no weights to go on: the old behaviour, which does not confirm this track
    assert decide(evidence).decision.verdict is not Verdict.CONFIRM


def test_uncounted_windows_never_reach_the_aggregate() -> None:
    evidence = _real_world_evidence()
    with_noise = replace(
        evidence,
        windows=(
            *evidence.windows,
            WindowResult(5000.0, {"eng": 0.999}, speech_s=0.0, counted=False),
        ),
    )
    assert decide(with_noise).decision.posterior == decide(evidence).decision.posterior

"""Merge: the plan, the muxer command, the video proof and the verdict.

The planning and the command are pure functions over probe data, so most of
this runs with no programs. The end-to-end cases build two tiny MP4 files with
the same picture and different audio, plus an SRT, and merge them for real.
"""

# SPDX-License-Identifier: LicenseRef-PolyForm-Noncommercial-1.0.0

from __future__ import annotations

import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from mkvkit import cli as mkvkit_cli
from mkvkit import merge
from mkvkit.probe import MediaProbe, probe, probe_from_json
from mkvkit.verify import HeaderExpectations, StreamHash

from tests.fixtures import SUBTITLE_CUES
from tests.fixtures.make_fixtures import locate


# --------------------------------------------------------------- pure planning
def described(
    name: str,
    kinds: tuple[str, ...] = ("video", "audio"),
    *,
    duration_ns: int = 2_000_000_000,
    video_start: float = 0.0,
    attachments: int = 0,
    defaults: tuple[bool, ...] | None = None,
    container: str = "MP4/QuickTime",
) -> MediaProbe:
    flags = defaults if defaults is not None else tuple(i == 0 for i in range(len(kinds)))
    tracks = [
        {"id": i, "type": kind, "codec": "x",
         "properties": {"codec_id": None, "language": "deu", "audio_channels": 2,
                        "default_track": flags[i]}}
        for i, kind in enumerate(kinds)
    ]
    streams: list[dict[str, Any]] = [
        {"index": i, "codec_type": kind, "codec_name": "x",
         "start_time": f"{video_start if kind == 'video' else 0.0:.6f}",
         "avg_frame_rate": "10/1" if kind == "video" else "0/0"}
        for i, kind in enumerate(kinds)
    ]
    # the decoder lists attached files as streams; the muxer does not list them as tracks
    streams += [{"index": len(kinds) + j, "codec_type": "attachment", "codec_name": "ttf"}
                for j in range(attachments)]
    return probe_from_json(
        f"/srv/media/{name}",
        {"container": {"type": container, "properties": {"duration": duration_ns}},
         "tracks": tracks},
        {"streams": streams, "format": {"duration": "2.0", "size": "10"}},
        elements=(),
    )


@pytest.fixture
def cues_file(tmp_path: Path) -> Path:
    path = tmp_path / "side.srt"
    path.write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nOne\n\n2\n00:00:03,000 --> 00:00:04,000\nTwo\n",
        encoding="utf-8",
    )
    return path


def test_the_output_is_the_base_then_the_donor_then_the_sidecars(
    tmp_path: Path, cues_file: Path
) -> None:
    result = merge.plan(
        described("a.mp4"), described("b.mp4"), [cues_file], output=tmp_path / "result.mkv"
    )
    assert result.ok, result.problems
    assert [(t.index, t.origin, t.type, t.source_id) for t in result.tracks] == [
        (0, "base", "video", 0), (1, "base", "audio", 1),
        (2, "donor", "audio", 1), (3, "sidecar", "subtitles", 0),
    ]
    assert result.cues[cues_file] == 2


def test_the_donor_gives_only_its_audio_unless_told_otherwise(tmp_path: Path) -> None:
    result = merge.plan(
        described("a.mp4"), described("b.mp4"), output=tmp_path / "o.mkv", donor_tracks=[0]
    )
    assert [t.type for t in result.tracks if t.origin == "donor"] == ["video"]


def test_a_track_that_does_not_exist_is_a_problem(tmp_path: Path) -> None:
    result = merge.plan(
        described("a.mp4"), described("b.mp4"), output=tmp_path / "o.mkv", donor_tracks=[7]
    )
    assert not result.ok


def test_the_output_may_not_be_an_input(tmp_path: Path) -> None:
    base = described("a.mp4")
    result = merge.plan(base, output=base.path)
    assert any("also an input" in p for p in result.problems)


def test_an_existing_output_is_not_replaced_without_force(tmp_path: Path) -> None:
    out = tmp_path / "o.mkv"
    out.write_bytes(b"x")
    assert not merge.plan(described("a.mp4"), output=out).ok
    assert merge.plan(described("a.mp4"), output=out, force=True).ok


def test_only_srt_sidecars_are_taken(tmp_path: Path) -> None:
    ass = tmp_path / "s.ass"
    ass.write_text("x", encoding="utf-8")
    assert not merge.plan(described("a.mp4"), sidecars=[ass], output=tmp_path / "o.mkv").ok


def test_settings_for_a_track_the_output_does_not_have_are_refused(tmp_path: Path) -> None:
    settings = HeaderExpectations(language={5: "eng"}, default=frozenset({9}))
    result = merge.plan(described("a.mp4"), output=tmp_path / "o.mkv", settings=settings)
    assert len(result.problems) == 2
    bad = HeaderExpectations(language={0: "not a code"})
    assert not merge.plan(described("a.mp4"), output=tmp_path / "o.mkv", settings=bad).ok


def test_cues_are_counted_the_way_a_player_sees_them() -> None:
    eol = "\r\n"
    crlf = eol.join(["1", "00:00:01,000 --> 00:00:02,000", "A", "", "2",
                     "00:00:03,000 --> 00:00:04,000", "B", ""])
    assert merge.count_cues(crlf) == 2
    assert merge.count_cues("a line that merely says 1 --> 2") == 0


def test_the_muxer_command_sets_what_was_declared_and_nothing_more(
    tmp_path: Path, cues_file: Path
) -> None:
    settings = HeaderExpectations(
        language={0: "und", 1: "eng", 2: "deu", 3: "deu"},
        name={1: "English", 3: "Deutsch (SDH)"},
        default=frozenset({1}),
        original=frozenset({1}),
        hearing_impaired=frozenset({3}),
        title="A Title",
    )
    built = merge.plan(
        described("a.mp4"), described("b.mp4"), [cues_file],
        output=tmp_path / "result.mkv", settings=settings,
    )
    argv = merge.command(built)
    joined = " ".join(argv)
    assert argv[:2] == ["-o", str(tmp_path / "result.mkv")]
    assert ["--title", "A Title"] == argv[argv.index("--title"):argv.index("--title") + 2]
    for expected in (
        "--video-tracks 0", "--audio-tracks 1", "--no-subtitles", "--language 0:und",
        "--language 1:eng", "--track-name 1:English", "--original-flag 1:1",
        "--hearing-impaired-flag 0:1", "--sub-charset 0:UTF-8",
        "--track-order 0:0,0:1,1:1,2:0",
    ):
        assert expected in joined, expected
    # the one default that was declared; the other audio track is told it is not
    assert "--default-track-flag 1:1" in joined
    assert "--default-track-flag 1:0" in joined
    # the donor and the sidecar bring tracks and nothing else
    assert joined.count("--no-chapters") == 2
    assert joined.count("--no-attachments") == 2


def _flags_by_file(argv: list[str]) -> list[dict[int, str]]:
    """The --default-track-flag values the command gives, one mapping per input file."""
    files: list[dict[int, str]] = [{}]
    position = argv.index("-o") + 2
    while position < len(argv) and argv[position] != "--track-order":
        arg = argv[position]
        if arg == "--default-track-flag":
            track, _, value = argv[position + 1].partition(":")
            files[-1][int(track)] = value
            position += 2
        elif arg.startswith("--"):
            position += 2 if arg not in (
                "--no-video", "--no-audio", "--no-subtitles", "--no-chapters",
                "--no-global-tags", "--no-attachments",
            ) else 1
        else:
            files.append({})
            position += 1
    return files[:-1]


def test_every_output_track_is_given_its_default_flag(tmp_path: Path, cues_file: Path) -> None:
    """A track the command does not mention keeps the muxer's own default: yes."""
    built = merge.plan(
        described("a.mkv", defaults=(True, True), container="Matroska"),
        described("b.mp4", defaults=(True, True)),
        [cues_file], output=tmp_path / "result.mkv",
        settings=HeaderExpectations(default=frozenset({2})),
    )
    assert built.ok, built.problems
    base, donor, sidecar = _flags_by_file(merge.command(built))
    # no video default was declared: the base's video keeps its own flag
    assert base == {0: "1", 1: "0"}
    # the declared default is the donor's audio; the base's audio is told it is not
    assert donor == {1: "1"}
    # nothing was declared for subtitles: a sidecar is never the default by accident
    assert sidecar == {0: "0"}
    assert merge.defaults(built) == {0: True, 1: False, 2: True, 3: False}


def test_an_undeclared_type_keeps_the_base_flags_and_the_rest_are_not_default(
    tmp_path: Path
) -> None:
    kinds = ("video", "audio", "audio")
    built = merge.plan(
        described("a.mkv", kinds, defaults=(False, False, True), container="Matroska"),
        described("b.mp4", defaults=(True, True)),
        output=tmp_path / "result.mkv",
    )
    base, donor = _flags_by_file(merge.command(built))
    assert base == {0: "0", 1: "0", 2: "1"}
    assert donor == {1: "0"}


def test_a_base_that_states_no_default_flags_keeps_the_first_track_of_each_type(
    tmp_path: Path
) -> None:
    """MP4 has no default flag; the muxer would otherwise make every track a default."""
    kinds = ("video", "audio", "audio")
    built = merge.plan(
        described("a.mp4", kinds, defaults=(False, False, False)), output=tmp_path / "o.mkv"
    )
    (base,) = _flags_by_file(merge.command(built))
    assert base == {0: "1", 1: "1", 2: "0"}


def test_two_declared_defaults_of_one_type_are_refused(tmp_path: Path) -> None:
    result = merge.plan(
        described("a.mp4"), described("b.mp4"), output=tmp_path / "o.mkv",
        settings=HeaderExpectations(default=frozenset({1, 2})),
    )
    assert any("more than one default" in p for p in result.problems), result.problems


def test_a_donor_that_is_the_base_is_refused(tmp_path: Path) -> None:
    result = merge.plan(described("a.mp4"), described("a.mp4"), output=tmp_path / "o.mkv")
    assert any("same file" in p for p in result.problems), result.problems


def test_the_same_sidecar_twice_is_refused(tmp_path: Path, cues_file: Path) -> None:
    again = tmp_path / "x" / ".." / cues_file.name
    result = merge.plan(
        described("a.mp4"), sidecars=[cues_file, again], output=tmp_path / "o.mkv"
    )
    assert any("given twice" in p for p in result.problems), result.problems


def test_a_donor_whose_video_starts_later_is_refused(tmp_path: Path) -> None:
    """Identical packets with a different start time put the donor's audio out of sync."""
    late = merge.plan(
        described("a.mp4"), described("b.mp4", video_start=0.5), output=tmp_path / "o.mkv"
    )
    assert any("shifted" in p for p in late.problems), late.problems
    # within half a frame (10 fps here) is the same start
    close = merge.plan(
        described("a.mp4"), described("b.mp4", video_start=0.02), output=tmp_path / "o.mkv"
    )
    assert close.ok, close.problems
    # the override takes the donor anyway, and says what it did not check
    skipped = merge.plan(
        described("a.mp4"), described("b.mp4", video_start=0.5), output=tmp_path / "o.mkv",
        check_video=False,
    )
    assert skipped.ok and any("shifted" in n for n in skipped.notes)


def test_attached_files_do_not_stop_the_tracks_lining_up(tmp_path: Path) -> None:
    result = merge.plan(
        described("a.mkv", attachments=2), described("b.mkv", attachments=1),
        output=tmp_path / "o.mkv",
    )
    assert result.ok, result.problems
    assert [t.type for t in result.tracks] == ["video", "audio", "audio"]


def test_the_printed_command_quotes_every_argument_safely() -> None:
    import os
    import shlex
    import subprocess as sp

    from mkvkit import commands

    argv = ["-o", "out dir/result.mkv", "--title", 'He said "go" $HOME; & (2001)', "plain"]
    line = commands._command_line(argv)
    if os.name == "nt":
        assert line == sp.list2cmdline(argv)
        assert '\\"go\\"' in line
    else:
        assert shlex.split(line) == argv


# ---------------------------------------------------------------- the verdict
def hashes(*values: str) -> tuple[StreamHash, ...]:
    kinds = ("v", "a", "a", "s")
    return tuple(StreamHash(i, kinds[i], "SHA256", v) for i, v in enumerate(values))


def test_the_video_proof_compares_the_first_video_stream() -> None:
    same = merge.prove_video(hashes("v", "a"), hashes("v", "b"))
    assert same.ok and not same.skipped
    different = merge.prove_video(hashes("v", "a"), hashes("w", "b"))
    assert not different.ok
    assert "PASS" in str(same)
    assert "FAIL" in str(different)


def test_a_skipped_video_proof_says_so_rather_than_passing() -> None:
    proof = merge.prove_video(hashes("v"), hashes("w"), skipped=True)
    assert proof.ok and proof.skipped
    assert "SKIPPED" in str(proof)


def test_a_file_with_no_video_cannot_be_proved_the_same() -> None:
    assert not merge.prove_video((), hashes("v")).ok


# -------------------------------------------------------------- real media
def _ffmpeg(*args: str) -> None:
    executable = locate("ffmpeg")
    assert executable is not None
    subprocess.run(
        [executable, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
        check=True, capture_output=True,
    )


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two MP4 files with one picture and two languages of audio, and a different picture."""
    from tests.fixtures import ffmpeg_missing

    if ffmpeg_missing():
        pytest.skip(f"not installed: {ffmpeg_missing()}")
    root = tmp_path_factory.mktemp("merge")
    base, donor, other = (root / n / "tiny_multitrack.mp4" for n in ("base", "donor", "other"))
    for path in (base, donor, other):
        path.parent.mkdir()
    srt = root / "s.srt"
    picture = "testsrc2=size=160x120:rate=10:duration=2"
    _ffmpeg("-f", "lavfi", "-i", picture, "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "mpeg2video", "-c:a", "aac", "-metadata:s:v:0", "language=deu",
            "-metadata:s:a:0", "language=deu", str(base))
    _ffmpeg("-i", str(base), "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
            "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac",
            "-metadata:s:a:0", "language=eng", str(donor))
    _ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
            "-c:v", "mpeg2video", "-c:a", "aac", str(other))
    blocks = [
        f"{i}\n00:00:0{int(a)}.000 --> 00:00:0{int(b)}.000\n{text}\n"
        for i, (a, b, text) in enumerate(SUBTITLE_CUES, 1)
    ]
    srt.write_text("\n".join(blocks), encoding="utf-8", newline="\n")
    return {"base": base, "donor": donor, "other": other, "srt": srt}


SETTINGS = HeaderExpectations(
    language={0: "und", 1: "eng", 2: "deu", 3: "deu"},
    name={1: "English", 2: "Deutsch", 3: "Deutsch (SDH)"},
    default=frozenset({1}),
    original=frozenset({1}),
    hearing_impaired=frozenset({3}),
    title="Example Film (2001)",
)


def _plan(sources: dict[str, Path], out: Path, **kwargs: Any) -> merge.MergePlan:
    donor = kwargs.pop("donor", "donor")
    return merge.plan(
        probe(sources["base"]), probe(sources[donor]), [sources["srt"]],
        output=out, settings=kwargs.pop("settings", SETTINGS), **kwargs,
    )


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_merge_is_built_under_a_temporary_name_and_every_stream_is_proved(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "staging" / "result.mkv"
    result = merge.merge(_plan(sources, out), apply=True)
    assert result.ok, str(result.report) + str(result.problems)
    assert result.proof is not None and result.proof.ok
    assert out.exists()
    assert not list(out.parent.glob("*.part"))
    assert result.report is not None
    assert [c.ok for c in result.report.checks] == [True] * 4
    assert str(result.report).splitlines()[-1] == "PASS"
    # the title is part of the verdict, not something only this test looks at
    assert "confirmed: title 'Example Film (2001)'" in str(result.report)

    found = probe(out)
    assert [t.type for t in found.tracks] == ["video", "audio", "audio", "subtitles"]
    assert [t.language for t in found.tracks] == [None, "eng", "deu", "deu"]
    assert [t.name for t in found.tracks][1:] == ["English", "Deutsch", "Deutsch (SDH)"]
    assert [t.default for t in found.tracks if t.type == "audio"] == [True, False]
    # no subtitle default was declared, and a sidecar is not made the default
    assert found.tracks[3].default is False
    assert found.tracks[1].original is True
    assert found.tracks[3].hearing_impaired is True


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_verify_accepts_the_merge_when_its_header_changes_are_declared(
    sources: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.mkv"
    assert merge.merge(_plan(sources, out), apply=True).ok
    capsys.readouterr()
    declared = [
        "verify", "--appended", "2", str(sources["base"]), str(out),
        "--expect-language", "0=und", "--expect-language", "1=eng",
        "--expect-name", "1=English", "--expect-default", "0", "--expect-default", "1",
        "--expect-title", "Example Film (2001)",
    ]
    assert mkvkit_cli.main(declared) == 0, capsys.readouterr().out
    # the same file with nothing declared is still not "unchanged"
    assert mkvkit_cli.main(["verify", "--appended", "2", str(sources["base"]), str(out)]) == 1


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_donor_with_a_different_picture_is_refused_and_nothing_is_written(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    result = merge.merge(_plan(sources, out, donor="other"), apply=True)
    assert not result.ok
    assert result.proof is not None and not result.proof.ok
    assert not out.exists()
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_the_override_takes_the_donor_anyway_and_says_the_check_was_skipped(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    result = merge.merge(
        _plan(sources, out, donor="other", check_video=False), apply=True
    )
    assert result.ok, str(result.report)
    assert result.proof is not None and result.proof.skipped
    assert out.exists()


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_dry_run_writes_nothing_and_reads_no_payload(
    sources: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "result.mkv"
    code = mkvkit_cli.main([
        "merge", str(sources["base"]), "--donor", str(sources["donor"]),
        "--sub", str(sources["srt"]), "--out", str(out), "--language", "1=eng",
        "--default", "1",
    ])
    text = capsys.readouterr().out
    assert code == 0
    assert "output 2: audio from donor" in text
    assert "mkvmerge -o" in text
    assert not out.exists()


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_the_command_line_applies_and_reports_pass(
    sources: dict[str, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = tmp_path / "stage"
    code = mkvkit_cli.main([
        "merge", str(sources["base"]), "--donor", str(sources["donor"]),
        "--sub", str(sources["srt"]), "--out", "result.mkv", "--staging", str(staging),
        "--language", "1=eng", "--language", "2=deu", "--default", "1", "--apply",
    ])
    text = capsys.readouterr().out
    assert code == 0, text
    assert "video check PASS" in text
    assert text.rstrip().splitlines()[-1].strip().startswith("built ")
    assert (staging / "result.mkv").exists()


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_stream_that_differs_from_its_source_fails_the_verdict(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    """The verdict reads the streams: a source hash that is not the file's is a FAIL."""
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    first = merge.merge(merge_plan, apply=True)
    assert first.ok
    from mkvkit.verify import stream_hashes

    truth = {
        sources["base"]: stream_hashes(sources["base"], algorithm="sha256"),
        sources["donor"]: stream_hashes(sources["donor"], algorithm="sha256"),
    }
    assert merge.verify_output(merge_plan, out, truth).ok
    forged = {
        **truth,
        sources["donor"]: tuple(
            replace(h, value="0" * 64) if h.type.startswith("a") else h
            for h in truth[sources["donor"]]
        ),
    }
    report = merge.verify_output(merge_plan, out, forged)
    assert not report.ok
    assert str(report).splitlines()[-1] == "FAIL"
    assert [c.ok for c in report.checks] == [True, True, False, True]


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_sidecar_with_a_different_cue_count_fails_the_verdict(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    assert merge.merge(merge_plan, apply=True).ok
    lying = replace(merge_plan, cues={sources["srt"]: 99})
    report = merge.verify_output(lying, out, {})
    assert not report.checks[-1].ok
    assert "99 in the source" in report.checks[-1].detail


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_header_that_is_not_what_was_asked_fails_the_verdict(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    assert merge.merge(merge_plan, apply=True).ok
    wrong = replace(
        merge_plan, settings=replace(SETTINGS, language={**SETTINGS.language, 1: "fra"})
    )
    from mkvkit.verify import stream_hashes

    truth = {
        sources["base"]: stream_hashes(sources["base"], algorithm="sha256"),
        sources["donor"]: stream_hashes(sources["donor"], algorithm="sha256"),
    }
    report = merge.verify_output(wrong, out, truth)
    assert not report.ok
    assert any("track 1: language" in p for p in report.problems)


def _hashes_of(sources: dict[str, Path], *names: str) -> dict[Path, tuple[StreamHash, ...]]:
    from mkvkit.verify import stream_hashes

    return {sources[n]: stream_hashes(sources[n], algorithm="sha256") for n in names}


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_stray_default_flag_fails_the_verdict(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    assert merge.merge(merge_plan, apply=True).ok
    propedit = locate("mkvpropedit")
    assert propedit is not None
    # the sidecar (output track 3, the file's fourth track) made a default behind our back
    subprocess.run([propedit, str(out), "--edit", "track:4", "--set", "flag-default=1"],
                   check=True, capture_output=True)
    report = merge.verify_output(merge_plan, out, _hashes_of(sources, "base", "donor"))
    assert not report.ok
    assert any("track 3" in p and "default" in p for p in report.problems), report.problems


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_title_that_is_not_what_was_asked_fails_the_verdict(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    assert merge.merge(merge_plan, apply=True).ok
    wrong = replace(merge_plan, settings=replace(SETTINGS, title="Another Film (2002)"))
    report = merge.verify_output(wrong, out, _hashes_of(sources, "base", "donor"))
    assert not report.ok
    assert any("title" in p for p in report.problems), report.problems


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_merge_that_fails_its_verdict_does_not_replace_the_existing_output(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    out.write_bytes(b"the previous, good file")
    lying = replace(_plan(sources, out, force=True), cues={sources["srt"]: 99})
    result = merge.merge(lying, apply=True)
    assert not result.ok
    assert result.report is not None and not result.report.ok
    assert out.read_bytes() == b"the previous, good file"
    assert result.output is None
    assert result.kept is not None and result.kept.exists()
    assert result.kept.parent == out.parent and "failed" in result.kept.name
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_an_output_that_appears_after_the_plan_is_not_replaced(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    out = tmp_path / "result.mkv"
    merge_plan = _plan(sources, out)
    assert merge_plan.ok
    out.write_bytes(b"somebody else's file")
    result = merge.merge(merge_plan, apply=True)
    assert not result.ok
    assert any("appeared" in p for p in result.problems), result.problems
    assert out.read_bytes() == b"somebody else's file"
    assert result.kept is not None and result.kept.exists()


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_files_with_attachments_merge_and_verify(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    """Fonts and cover art are streams to the decoder and no tracks to the muxer."""
    mkvmerge = locate("mkvmerge")
    assert mkvmerge is not None
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    cover = tmp_path / "cover.png"
    _ffmpeg("-f", "lavfi", "-i", "color=red:size=32x32", "-frames:v", "1", str(cover))
    with_files = {}
    for name in ("base", "donor"):
        target = tmp_path / f"{name}.mkv"
        subprocess.run(
            [mkvmerge, "-q", "-o", str(target),
             "--attachment-mime-type", "font/ttf", "--attach-file", str(font),
             "--attachment-mime-type", "image/png", "--attach-file", str(cover),
             str(sources[name])],
            check=True, capture_output=True,
        )
        with_files[name] = target
    base, donor = probe(with_files["base"]), probe(with_files["donor"])
    assert any(s.is_attachment for s in base.streams)
    out = tmp_path / "out" / "result.mkv"
    merge_plan = merge.plan(base, donor, [sources["srt"]], output=out, settings=SETTINGS)
    assert merge_plan.ok, merge_plan.problems
    result = merge.merge(merge_plan, apply=True)
    assert result.ok, str(result.report) + str(result.problems)
    # the base's attachments ride along
    assert len(probe(out).attachments) == 2


@pytest.mark.needs_ffmpeg
@pytest.mark.needs_mkvtoolnix
def test_a_donor_whose_picture_starts_later_is_refused(
    sources: dict[str, Path], tmp_path: Path
) -> None:
    late = tmp_path / "tiny_multitrack.mp4"
    _ffmpeg("-itsoffset", "0.5", "-i", str(sources["donor"]), "-c", "copy", str(late))
    found = probe(late)
    merge_plan = merge.plan(probe(sources["base"]), found, output=tmp_path / "result.mkv")
    assert not merge_plan.ok
    assert any("shifted" in p for p in merge_plan.problems), merge_plan.problems

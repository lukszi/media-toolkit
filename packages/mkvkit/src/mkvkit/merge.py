"""mkvkit.merge -- one file from a base, the tracks of a donor, and sidecar subtitles.

Some sources serve one programme as several files that share a picture: two
downloads with byte-identical video and one audio language each, plus a
subtitle file beside one of them. Putting them in one Matroska file is easy to
do and easy to get wrong in a way that only shows when somebody plays it, so
the work is split the way every rebuild in this package is: :func:`plan`
decides and can be read, :func:`command` writes the muxer invocation,
:func:`build` runs it into a part file, and :func:`verify_output` proves that
file against the streams it was made from before :func:`merge` puts it in
place.

The rules, none of them optional:

**The donor's picture must be the base's picture.** Taking an audio track from
another file is only safe if both files are the same cut, and the one thing a
tool can check cheaply is that the video packets are identical -- a stream
copy hashed on both sides -- and that both pictures start at the same time,
which the hash cannot see. A donor whose video differs is refused. The one
way past that is an explicit override, and the report then says the check was
skipped rather than passed.

**The output is written under a temporary name and renamed only when it has
been verified**, so an interrupted run never leaves something that looks
finished and a file that fails never replaces anything: it is kept next to the
target under a ``.failed`` name. An existing output is never replaced without
``--force`` (checked again just before the rename), and the output is never
one of the inputs, nor is the donor the base or a sidecar given twice.

**Headers are the caller's to set, by the output's own track index.** Language,
name, default, original and hearing-impaired flags, and the container title
are all given for the file that comes out, because that is the only numbering
that exists once three sources are one. Every output track is given its
default flag explicitly, because one left unset is a default to the muxer:
where a default is given for one track, every other track of its type is not
the default (two declared for one type are refused); for a type with none
declared, the base's tracks keep their own flags and everything else is not the
default. The verdict holds every track to the flag it was given.

**Every output stream is proved against the stream it came from.** Streams
taken from the base or the donor are compared by hash with the source stream;
a sidecar subtitle is compared by its cue count. The verdict is PASS only if
all of them are, the headers and the container title are what was asked for,
and nothing extra or missing is in the file. "The muxer exited zero" is not a verdict.

Not verified, on purpose: the base's chapters, tags and attachments ride along
unchanged (they are the base's), the donor and the sidecars contribute tracks
only, and a sidecar must be SRT, the one text format whose cues can be counted
the same way on both sides.
"""

# SPDX-License-Identifier: LicenseRef-PolyForm-Noncommercial-1.0.0

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from .config import Config
from .probe import MediaProbe, Stream, Track, probe
from .run import Runner, default_runner
from .verify import (
    Evidence,
    HeaderExpectations,
    StreamHash,
    check_expectations,
    stream_hashes,
)

__all__ = [
    "HASH_ALGORITHM",
    "MergePlan",
    "MergeReport",
    "MergeResult",
    "OutputTrack",
    "StreamCheck",
    "VideoProof",
    "build",
    "command",
    "count_cues",
    "defaults",
    "failed_path",
    "merge",
    "part_path",
    "plan",
    "prove_video",
    "verify_output",
]

log = logging.getLogger(__name__)

#: The hash every stream comparison here uses.
HASH_ALGORITHM: Final = "sha256"

#: The muxer's exit code for "it worked, with warnings".
_MUX_OK: Final = (0, 1)

_LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$")
_CUE = re.compile(r"^\d+[ \t]*\r?\n\d\d:\d\d:\d\d[,.]\d\d\d --> ", re.MULTILINE)


def count_cues(text: str) -> int:
    """How many cues an SRT document holds: a number line, then a time range."""
    return len(_CUE.findall(text))


# ------------------------------------------------------------------------ plan
@dataclass(frozen=True)
class OutputTrack:
    """One track of the file that will exist, and where it comes from."""

    index: int
    origin: str  # "base", "donor" or "sidecar"
    source: Path
    #: The track's id in its source: the muxer's id, which is also the index
    #: of the stream in that file (checked in the plan). 0 for a sidecar.
    source_id: int
    type: str
    description: str = ""
    #: the default flag the track carries in its source (False for a sidecar).
    #: A container with no such flag (MP4) states none; there the first track
    #: of each type taken from it counts as its default, as a player takes it.
    default: bool = False

    def __str__(self) -> str:
        return (
            f"output {self.index}: {self.type} from {self.origin} "
            f"{self.source.name} #{self.source_id}"
            + (f" ({self.description})" if self.description else "")
        )


@dataclass(frozen=True)
class MergePlan:
    """What the merge will do, in a form a person can read before it runs."""

    base: Path
    output: Path
    donor: Path | None = None
    sidecars: tuple[Path, ...] = ()
    tracks: tuple[OutputTrack, ...] = ()
    settings: HeaderExpectations = field(default_factory=HeaderExpectations)
    check_video: bool = True
    force: bool = False
    problems: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    #: sidecar -> cue count, read when the plan was made
    cues: Mapping[Path, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.problems

    def of_type(self, kind: str) -> tuple[OutputTrack, ...]:
        return tuple(t for t in self.tracks if t.type == kind)

    def __str__(self) -> str:
        lines = [f"merge -> {self.output}"]
        lines += [f"  {track}" for track in self.tracks]
        lines += [f"  problem: {problem}" for problem in self.problems]
        lines += [f"  note: {note}" for note in self.notes]
        return "\n".join(lines)


def _describe(track: Track) -> str:
    bits = [track.codec or track.codec_id or "", track.language_raw or ""]
    if track.channels:
        bits.append(f"{track.channels} ch")
    return ", ".join(bit for bit in bits if bit)


def _ids_line_up(found: MediaProbe) -> bool:
    """The muxer's track ids are the decoder's stream indexes for this file.

    Attached files and cover pictures are streams to the decoder and no tracks
    to the muxer; they are left out of the comparison.
    """
    return [t.id for t in found.tracks] == [
        s.index for s in found.streams if not s.is_attachment
    ]


#: Where neither file states a frame rate, how far apart two video starts may be.
_START_TOLERANCE_S: Final = 0.02


def _first_video_stream(found: MediaProbe) -> Stream | None:
    return next(
        (s for s in found.streams if s.type == "video" and not s.is_attachment), None
    )


def _start_problem(base: MediaProbe, donor: MediaProbe) -> str | None:
    """The donor's picture starts at another time than the base's, by over half a frame.

    The packet hash cannot see this: it ignores timestamps. The muxer keeps
    each input's timestamps, so the donor's audio would land shifted by the
    same amount against the base's picture.
    """
    left, right = _first_video_stream(base), _first_video_stream(donor)
    if left is None or right is None:
        return None
    if left.start_time_s is None or right.start_time_s is None:
        return None
    rate = left.frame_rate or right.frame_rate
    tolerance = 0.5 / rate if rate else _START_TOLERANCE_S
    gap = right.start_time_s - left.start_time_s
    if abs(gap) <= tolerance:
        return None
    return (
        f"the donor's video starts at {right.start_time_s:.3f} s and the base's at "
        f"{left.start_time_s:.3f} s; the donor's audio would be shifted by {gap:+.3f} s "
        "against the base's picture"
    )


def plan(
    base: MediaProbe,
    donor: MediaProbe | None = None,
    sidecars: Sequence[Path] = (),
    *,
    output: Path | str,
    base_tracks: Sequence[int] | None = None,
    donor_tracks: Sequence[int] | None = None,
    settings: HeaderExpectations | None = None,
    check_video: bool = True,
    force: bool = False,
) -> MergePlan:
    """Decide the layout of the output, with every problem found before any I/O.

    ``base_tracks`` and ``donor_tracks`` are track ids as ``mkvkit probe``
    lists them. The base keeps all of its tracks unless told otherwise; the
    donor contributes its audio tracks unless told otherwise. The output is
    the base's tracks, then the donor's, then the sidecars, in that order.
    """
    target = Path(output)
    wanted = settings if settings is not None else HeaderExpectations()
    problems: list[str] = []
    notes: list[str] = []
    inputs = [base.path, *( [donor.path] if donor else [] ), *sidecars]

    for path in inputs:
        if target.resolve() == path.resolve():
            problems.append(f"the output is also an input ({path.name}); it is never overwritten")
    if donor is not None and donor.path.resolve() == base.path.resolve():
        problems.append(
            f"the donor is the same file as the base ({base.path.name}); "
            "a file is not merged with itself"
        )
    seen: set[Path] = set()
    for sidecar in sidecars:
        resolved = sidecar.resolve()
        if resolved in seen:
            problems.append(f"{sidecar.name}: the same sidecar is given twice")
        seen.add(resolved)
    if target.exists() and not force:
        problems.append(f"{target} already exists and is not replaced; pass --force to replace it")

    tracks: list[OutputTrack] = []

    def take(
        found: MediaProbe, origin: str, ids: Sequence[int] | None, default_type: str | None
    ) -> None:
        if not _ids_line_up(found):
            problems.append(
                f"{found.path.name}: the muxer's track ids and the decoder's stream "
                "indexes do not line up, so streams cannot be matched to tracks"
            )
            return
        by_id = {t.id: t for t in found.tracks}
        if ids is None:
            chosen = [t for t in found.tracks if default_type in (None, t.type)]
        else:
            missing = [i for i in ids if i not in by_id]
            if missing:
                problems.append(f"{found.path.name} has no track {missing}")
            chosen = [by_id[i] for i in dict.fromkeys(ids) if i in by_id]
        if not chosen:
            problems.append(f"nothing is taken from {found.path.name}")
        stated = found.container.is_matroska
        for track in chosen:
            own = track.default if stated else not any(
                t.type == track.type for t in tracks if t.source == found.path
            )
            tracks.append(
                OutputTrack(
                    index=len(tracks), origin=origin, source=found.path,
                    source_id=track.id, type=track.type, description=_describe(track),
                    default=own,
                )
            )

    take(base, "base", base_tracks, None)
    if donor is not None:
        take(donor, "donor", donor_tracks, "audio")
        base_s, donor_s = base.container.duration_s, donor.container.duration_s
        if base_s is not None and donor_s is not None and abs(base_s - donor_s) > 1.0:
            notes.append(
                f"the donor runs {donor_s - base_s:+.1f} s against the base; "
                "if the video is identical that is the audio, not the picture"
            )
    elif donor_tracks:
        problems.append("tracks were asked for from a donor and there is no donor")

    cues: dict[Path, int] = {}
    for sidecar in sidecars:
        if sidecar.suffix.lower() != ".srt":
            problems.append(
                f"{sidecar.name}: only SRT sidecars are supported, because only their "
                "cues can be counted the same way on both sides"
            )
            continue
        try:
            text = sidecar.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"{sidecar.name}: cannot be read as UTF-8 text: {exc}")
            continue
        cues[sidecar] = count_cues(text)
        if cues[sidecar] == 0:
            problems.append(f"{sidecar.name}: no cues were found in it")
        tracks.append(
            OutputTrack(
                index=len(tracks), origin="sidecar", source=sidecar, source_id=0,
                type="subtitles", description=f"{cues[sidecar]} cues",
            )
        )

    base_has_video = any(t.type == "video" for t in tracks if t.origin == "base")
    if donor is not None and check_video and not base_has_video:
        problems.append("the base has no video, so the donor's video cannot be compared with it")
    if donor is not None:
        shifted = _start_problem(base, donor)
        if shifted is not None and check_video:
            problems.append(shifted)
        elif shifted is not None:
            notes.append(f"{shifted} (not refused: --skip-video-check)")
    problems += _settings_problems(wanted, tracks)
    if check_video and donor is not None:
        notes.append(
            "the donor's video is compared with the base's by hash before anything "
            "is written; that reads both files in full"
        )
    elif donor is not None:
        notes.append("the donor's video is NOT compared with the base's (--skip-video-check)")

    return MergePlan(
        base=base.path, output=target, donor=donor.path if donor else None,
        sidecars=tuple(sidecars), tracks=tuple(tracks), settings=wanted,
        check_video=check_video, force=force, problems=tuple(problems),
        notes=tuple(notes), cues=cues,
    )


def _settings_problems(settings: HeaderExpectations, tracks: Sequence[OutputTrack]) -> list[str]:
    count = len(tracks)
    out: list[str] = []
    named = (
        ("language", settings.language), ("name", settings.name),
        ("default", dict.fromkeys(settings.default)),
        ("original", dict.fromkeys(settings.original)),
        ("hearing-impaired", dict.fromkeys(settings.hearing_impaired)),
    )
    for label, keyed in named:
        out += [
            f"--{label}: there is no output track {index} (the output has {count})"
            for index in sorted(keyed) if not 0 <= index < count
        ]
    out += [
        f"--language {index}={code}: not a language code"
        for index, code in sorted(settings.language.items()) if not _LANGUAGE.match(code)
    ]
    by_type: dict[str, list[int]] = {}
    for track in tracks:
        if track.index in settings.default:
            by_type.setdefault(track.type, []).append(track.index)
    out += [
        f"--default: {kind} tracks {indexes} are each declared the default; "
        f"a type has at most one, and more than one default plays whichever "
        "a player meets first"
        for kind, indexes in sorted(by_type.items()) if len(indexes) > 1
    ]
    return out


def defaults(merge_plan: MergePlan) -> dict[int, bool]:
    """The default flag every output track gets, by output index.

    A type with a declared default: that track yes, every other track of the
    type no. A type with none: the base's tracks keep the flag they have in the
    base, and a donor's track or a sidecar is not the default -- left unset,
    the muxer would make every one of them a default.
    """
    declared = merge_plan.settings.default
    declared_types = {t.type for t in merge_plan.tracks if t.index in declared}
    return {
        t.index: (
            t.index in declared if t.type in declared_types
            else (t.default if t.origin == "base" else False)
        )
        for t in merge_plan.tracks
    }


# --------------------------------------------------------------------- command
def command(merge_plan: MergePlan, *, output: Path | None = None) -> list[str]:
    """The muxer invocation, as a list of arguments.

    One input per source file, in the order base, donor, sidecars; the
    ``--track-order`` at the end pins the output to the order the plan printed,
    so the indexes the caller used are the indexes the file has.
    """
    settings = merge_plan.settings
    target = output if output is not None else merge_plan.output
    argv: list[str] = ["-o", str(target)]
    if settings.title is not None:
        argv += ["--title", settings.title]

    # every track is given its default flag explicitly: one the command does
    # not mention is a default as far as the muxer is concerned
    flags = defaults(merge_plan)

    files: list[Path] = [merge_plan.base]
    if merge_plan.donor is not None:
        files.append(merge_plan.donor)
    files += list(merge_plan.sidecars)

    kinds = {"video": "--video-tracks", "audio": "--audio-tracks",
             "subtitles": "--subtitle-tracks"}
    absent = {"video": "--no-video", "audio": "--no-audio", "subtitles": "--no-subtitles"}
    for position, path in enumerate(files):
        mine = [t for t in merge_plan.tracks if t.source == path]
        if path not in merge_plan.sidecars:
            for kind, flag in kinds.items():
                ids = [str(t.source_id) for t in mine if t.type == kind]
                argv += [flag, ",".join(ids)] if ids else [absent[kind]]
        if position > 0:
            # a donor or a sidecar contributes tracks, nothing else of its own
            argv += ["--no-chapters", "--no-global-tags", "--no-attachments"]
        for track in mine:
            i = track.source_id
            if track.origin == "sidecar":
                argv += ["--sub-charset", f"{i}:UTF-8"]
            if track.index in settings.language:
                argv += ["--language", f"{i}:{settings.language[track.index]}"]
            if track.index in settings.name:
                argv += ["--track-name", f"{i}:{settings.name[track.index]}"]
            argv += ["--default-track-flag", f"{i}:{int(flags[track.index])}"]
            if track.index in settings.original:
                argv += ["--original-flag", f"{i}:1"]
            if track.index in settings.hearing_impaired:
                argv += ["--hearing-impaired-flag", f"{i}:1"]
        argv.append(str(path))

    order = []
    for track in merge_plan.tracks:
        order.append(f"{files.index(track.source)}:{track.source_id}")
    argv += ["--track-order", ",".join(order)]
    return argv


# ----------------------------------------------------------------------- proof
@dataclass(frozen=True)
class VideoProof:
    """Whether the donor's picture is the base's picture."""

    ok: bool
    skipped: bool = False
    detail: str = ""

    def __str__(self) -> str:
        word = "SKIPPED" if self.skipped else ("PASS" if self.ok else "FAIL")
        return f"video check {word}: {self.detail}"


def _first_video(hashes: Sequence[StreamHash]) -> StreamHash | None:
    return next((h for h in hashes if h.type.startswith("v")), None)


def prove_video(
    base: Sequence[StreamHash], donor: Sequence[StreamHash], *, skipped: bool = False
) -> VideoProof:
    """Compare the first video stream of each side, from hashes already taken."""
    if skipped:
        return VideoProof(True, skipped=True, detail="skipped on request")
    left, right = _first_video(base), _first_video(donor)
    if left is None or right is None:
        return VideoProof(False, detail="one of the files has no video stream to compare")
    if left.value != right.value:
        return VideoProof(
            False,
            detail="the donor's video stream is not the base's "
                   f"({HASH_ALGORITHM} {right.value[:12]}... against {left.value[:12]}...)",
        )
    return VideoProof(
        True, detail=f"identical video streams ({HASH_ALGORITHM} {left.value[:12]}...)"
    )


# ---------------------------------------------------------------- verification
@dataclass(frozen=True)
class StreamCheck:
    """One output stream against the stream it came from."""

    index: int
    ok: bool
    detail: str

    def __str__(self) -> str:
        return f"stream {self.index}: {'PASS' if self.ok else 'FAIL'} -- {self.detail}"


@dataclass(frozen=True)
class MergeReport:
    """The verdict on a finished merge, and every reason behind it."""

    checks: tuple[StreamCheck, ...] = ()
    problems: tuple[str, ...] = ()
    #: header values that were declared and found, for the record
    confirmed: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems and bool(self.checks) and all(c.ok for c in self.checks)

    def __str__(self) -> str:
        lines = [str(check) for check in self.checks]
        lines += [f"confirmed: {line}" for line in self.confirmed]
        lines += [f"problem: {problem}" for problem in self.problems]
        lines.append("PASS" if self.ok else "FAIL")
        return "\n".join(lines)


def verify_output(
    merge_plan: MergePlan,
    built: Path,
    source_hashes: Mapping[Path, Sequence[StreamHash]],
    *,
    runner: Runner | None = None,
    config: Config | None = None,
) -> MergeReport:
    """Prove every stream of the output against the one it was made from.

    ``source_hashes`` are the hashes of the base and the donor, taken before
    the merge; the output is read once. A sidecar's cues are counted in the
    output by extracting the track and counted again in the source.
    """
    run = runner if runner is not None else default_runner(config)
    problems: list[str] = []
    found = probe(built, runner=run)
    # the base's attachments ride along; they are streams to the decoder, not tracks
    attached = {s.index for s in found.streams if s.is_attachment}
    out_hashes = tuple(
        h for h in stream_hashes(built, algorithm=HASH_ALGORITHM, runner=run)
        if h.index not in attached
    )
    wanted = len(merge_plan.tracks)
    if len(found.tracks) != wanted or len(out_hashes) != wanted:
        problems.append(
            f"{wanted} track(s) were planned and the file has {len(found.tracks)} "
            f"track(s) and {len(out_hashes)} stream(s)"
        )
    checks: list[StreamCheck] = []
    by_index = {h.index: h for h in out_hashes}
    types = {t.id: t.type for t in found.tracks}
    for track in merge_plan.tracks:
        got = by_index.get(track.index)
        what = f"{track.type} from {track.origin} {track.source.name} #{track.source_id}"
        if types.get(track.index) != track.type:
            checks.append(StreamCheck(track.index, False, f"{what}: the file has a "
                                      f"{types.get(track.index)!r} track there"))
        elif track.origin == "sidecar":
            checks.append(_check_cues(merge_plan, track, built, what, run))
        else:
            source = next(
                (h for h in source_hashes.get(track.source, ()) if h.index == track.source_id),
                None,
            )
            if got is None or source is None:
                checks.append(StreamCheck(track.index, False, f"{what}: no hash to compare"))
            elif got.value != source.value:
                checks.append(StreamCheck(track.index, False, f"{what}: the payload differs"))
            else:
                checks.append(StreamCheck(track.index, True, f"{what}: payload identical"))

    evidence = Evidence(path=built, probe=found, hashes=out_hashes)
    header: list[str] = []
    check_expectations(evidence, merge_plan.settings, header)
    problems += header
    confirmed: list[str] = []
    title = merge_plan.settings.title
    if title is not None:
        if found.container.title != title:
            problems.append(
                f"the container title is {found.container.title!r}, {title!r} was asked for"
            )
        else:
            confirmed.append(f"title {title!r}")
    problems += _default_problems(merge_plan, found)
    return MergeReport(
        checks=tuple(checks), problems=tuple(problems), confirmed=tuple(confirmed)
    )


def _default_problems(merge_plan: MergePlan, found: MediaProbe) -> list[str]:
    """Every output track carries exactly the default flag the command gave it."""
    out: list[str] = []
    flags = {t.id: t.default for t in found.tracks}
    for index, wanted in sorted(defaults(merge_plan).items()):
        if index in flags and flags[index] != wanted:
            out.append(
                f"track {index}: the default flag is {'set' if flags[index] else 'not set'}, "
                f"the command {'set' if wanted else 'cleared'} it"
            )
    return out


def _check_cues(
    merge_plan: MergePlan, track: OutputTrack, built: Path, what: str, run: Runner
) -> StreamCheck:
    wanted = (merge_plan.cues or {}).get(track.source, -1)
    with tempfile.TemporaryDirectory(dir=built.parent, prefix=".merge-check-") as work:
        target = Path(work) / "cues.srt"
        run("mkvextract", [str(built), "tracks", f"{track.index}:{target}"], ok=(0, 1))
        got = (
            count_cues(target.read_text(encoding="utf-8-sig", errors="replace"))
            if target.exists() else -1
        )
    ok = got == wanted and wanted > 0
    return StreamCheck(
        track.index, ok,
        f"{what}: {got} cue(s) in the file, {wanted} in the source",
    )


# ------------------------------------------------------------------------ build
@dataclass(frozen=True)
class MergeResult:
    """What the merge did, or would have done."""

    plan: MergePlan
    command: tuple[str, ...] = ()
    #: the muxer ran and its file was verified (whatever the verdict)
    applied: bool = False
    #: the verified file at its target; None unless it passed and was placed
    output: Path | None = None
    proof: VideoProof | None = None
    report: MergeReport | None = None
    problems: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    #: a built file that was not put at the target -- one that failed its
    #: verdict, or a verified one whose target appeared in the meantime
    kept: Path | None = None

    @property
    def ok(self) -> bool:
        if self.problems:
            return False
        if self.proof is not None and not self.proof.ok:
            return False
        return self.report.ok if self.report is not None else True


def part_path(target: Path) -> Path:
    """Where the muxer writes before the file is verified."""
    return target.with_suffix(target.suffix + ".part")


def failed_path(target: Path) -> Path:
    """Where a build that failed its verdict is kept, next to the target.

    No media extension, so nothing that scans for videos takes it for one.
    """
    return target.with_suffix(target.suffix + ".failed")


def build(
    merge_plan: MergePlan, *, runner: Runner | None = None, config: Config | None = None
) -> tuple[Path | None, tuple[str, ...], tuple[str, ...]]:
    """Mux into a part file next to the output. The part file is not renamed here.

    Returns the part file (None when nothing was produced), problems, notes.
    The caller verifies the part file and only then puts it at the target;
    see :func:`merge`.
    """
    run = runner if runner is not None else default_runner(config)
    target = merge_plan.output
    part = part_path(target)
    if part.exists():
        return None, (
            f"{part} already exists and is not replaced; remove it if it is a "
            "leftover nobody needs",
        ), ()
    target.parent.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    try:
        result = run("mkvmerge", command(merge_plan, output=part), ok=_MUX_OK)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    if result.returncode == 1:
        lines = result.tail.splitlines()
        notes.append(f"the muxer warned: {lines[-1][:200] if lines else '(no message)'}")
    if not part.exists() or part.stat().st_size == 0:
        part.unlink(missing_ok=True)
        return None, ("the muxer produced nothing",), tuple(notes)
    return part, (), tuple(notes)


def merge(
    merge_plan: MergePlan,
    *,
    apply: bool = False,
    runner: Runner | None = None,
    config: Config | None = None,
) -> MergeResult:
    """Prove, mux, verify, place. A dry run says what would happen and reads nothing big.

    The muxed file is verified under its part name and put at the target only
    on PASS. On FAIL it is kept next to the target under :func:`failed_path`
    and an existing target is left as it was.
    """
    argv = tuple(command(merge_plan))
    if not merge_plan.ok:
        return MergeResult(merge_plan, command=argv, problems=merge_plan.problems)
    if not apply:
        return MergeResult(
            merge_plan, command=argv, notes=("dry run: nothing was written",),
        )
    run = runner if runner is not None else default_runner(config)

    hashes: dict[Path, tuple[StreamHash, ...]] = {
        merge_plan.base: stream_hashes(merge_plan.base, algorithm=HASH_ALGORITHM, runner=run)
    }
    proof: VideoProof | None = None
    if merge_plan.donor is not None:
        hashes[merge_plan.donor] = stream_hashes(
            merge_plan.donor, algorithm=HASH_ALGORITHM, runner=run
        )
        proof = prove_video(
            hashes[merge_plan.base], hashes[merge_plan.donor],
            skipped=not merge_plan.check_video,
        )
        if not proof.ok:
            return MergeResult(
                merge_plan, command=argv, proof=proof,
                problems=("the donor's video is not the base's; nothing was written",),
            )

    part, problems, notes = build(merge_plan, runner=run)
    if part is None:
        return MergeResult(
            merge_plan, command=argv, proof=proof, problems=problems, notes=notes
        )
    try:
        report = verify_output(merge_plan, part, hashes, runner=run)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    target = merge_plan.output
    if not report.ok:
        failed = failed_path(target)
        part.replace(failed)
        return MergeResult(
            merge_plan, command=argv, applied=True, proof=proof, report=report,
            notes=notes, kept=failed,
        )
    if target.exists() and not merge_plan.force:
        return MergeResult(
            merge_plan, command=argv, applied=True, proof=proof, report=report,
            notes=notes, kept=part,
            problems=(
                f"{target} appeared after the plan was made and is not replaced "
                "without --force; the verified merge is left under its part name",
            ),
        )
    part.replace(target)
    return MergeResult(
        merge_plan, command=argv, applied=True, output=target, proof=proof,
        report=report, notes=notes,
    )

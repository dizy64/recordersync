"""공개 CLI 인자 계약."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import socket
import stat
import sys
import threading
import unicodedata
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from recordersync.audio_levels import OutputChannelLayout
from recordersync.cli import PROCESS_REPORT_NAME, build_parser, main
from recordersync.media import VideoInfo
from recordersync.mix_analysis import MixProfile
from recordersync.models import AudioChunk, AudioMatch, AudioMatchSegment, MatchStatus, RecordingSession
from recordersync.pipeline import AnalysisBundle
from recordersync.report import MatchReport
from recordersync.video_processing import (
    VideoDecisionReason,
    VideoMethod,
    VideoMode,
    VideoProcessingDecision,
)


def test_모든_공개_CLI_인자는_도움말을_제공한다() -> None:
    def is_missing_help(value: object) -> bool:
        return value is None or value == argparse.SUPPRESS or (isinstance(value, str) and not value.strip())

    pending = [("recordersync", build_parser())]
    missing: list[str] = []

    while pending:
        command, parser = pending.pop()
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                missing.extend(
                    f"{command} {choice.dest}" for choice in action._choices_actions if is_missing_help(choice.help)
                )
                pending.extend((f"{command} {name}", child) for name, child in action.choices.items())
                continue
            if is_missing_help(action.help):
                argument = action.option_strings[0] if action.option_strings else action.dest
                missing.append(f"{command} {argument}")

    assert sorted(missing) == []


def test_인자_없는_메인은_도움말을_출력하고_성공을_반환한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == 0

    stdout = capsys.readouterr().out
    assert "usage: recordersync" in stdout
    assert "권장 작업 흐름:" in stdout
    assert "recordersync analyze VIDEO_DIR --report ANALYSIS.json" in stdout
    assert "출력된 권장 명령을 검토한 뒤 실행" in stdout
    assert "recordersync process VIDEO_DIR --mode mix --mix-profile auto --dry-run" in stdout


def test_처리_도움말은_주요_처리_옵션을_안내한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["process", "--help"])

    assert exit_info.value.code == 0
    stdout = capsys.readouterr().out
    assert "--camera-audio-volume" in stdout
    assert "원본 영상 오디오 볼륨" in stdout
    assert "--external-audio-volume" in stdout
    assert "외부 보이스레코더 오디오 볼륨" in stdout
    assert "--mix-profile {conservative,auto}" in stdout
    assert "측정 기반 추천" in stdout
    assert "--mode {replace,mix,fallback}" in stdout
    assert "--min-partial-seconds" in stdout
    assert "--recommended-only" in stdout
    assert "--analysis-report" in stdout
    assert "--target-lufs" in stdout
    assert "[-70, -5]" in stdout
    assert "--max-true-peak-dbtp" in stdout
    assert "[-99, 0] dBTP" in stdout
    assert "--output-channel-layout" in stdout
    assert "--loudness-tolerance-lu" in stdout
    assert "(0, 10] LU" in stdout
    assert "--overwrite" in stdout
    assert "기존 출력 파일 덮어쓰기" in stdout
    assert "처리 방식:" in stdout
    assert "음량 안전:" in stdout
    assert "사용 예시:" in stdout
    assert "recordersync process VIDEO_DIR --analysis-report ANALYSIS.json" in stdout
    assert "recordersync process VIDEO_DIR --mode mix --mix-profile auto --dry-run" in stdout
    assert "recordersync process VIDEO_DIR --mode fallback --recommended-only" in stdout
    assert "원본 영상은 수정하지 않습니다." in stdout


def test_분석_도움말은_처리_모드_추천을_안내한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args(["analyze", "--help"])

    assert exit_info.value.code == 0
    stdout = capsys.readouterr().out
    assert "fallback 추천을 분석합니다(기본 동작)" in stdout
    assert "--full-only" in stdout
    assert "분석 출력:" in stdout
    assert "사용 예시:" in stdout
    assert "recordersync analyze VIDEO_DIR --audio-dir AUDIO_DIR" in stdout
    assert "recordersync analyze VIDEO_DIR --report ANALYSIS.json" in stdout
    assert "영상과 외부 오디오가 같은 디렉터리에 있으면 --audio-dir를 생략합니다." in stdout


def test_처리_CLI는_안전한_교체_정책을_기본값으로_사용한다() -> None:
    args = build_parser().parse_args(["process", "/video", "--audio-dir", "/audio"])

    assert args.command == "process"
    assert args.video_dir == Path("/video")
    assert args.audio_dir == Path("/audio")
    assert args.output_dir is None
    assert args.mode == "replace"
    assert args.mix_profile == "conservative"
    assert args.camera_audio_volume is None
    assert args.external_audio_volume is None
    assert args.external_highpass_hz is None
    assert args.min_confidence == pytest.approx(0.75)
    assert args.min_peak_margin == pytest.approx(0.05)
    assert args.session_gap_seconds == pytest.approx(10.0)
    assert args.report_language == "ko"
    assert args.output_prefix == ""
    assert args.output_suffix == ""
    assert args.analysis_report is None
    assert args.target_lufs is None
    assert args.max_true_peak_dbtp is None
    assert args.output_channel_layout is None
    assert args.loudness_tolerance_lu is None
    assert not args.recommended_only
    assert not args.json
    assert not args.overwrite


def test_처리_CLI는_overwrite를_명시하면_덮어쓰기를_활성화한다() -> None:
    args = build_parser().parse_args(["process", "/video", "--overwrite"])

    assert args.overwrite


def test_부분_분석과_폴백_처리는_구간_매칭을_활성화한다() -> None:
    default_analyze_args = build_parser().parse_args(["analyze", "/video"])
    analyze_args = build_parser().parse_args(["analyze", "/video", "--partial"])
    full_only_args = build_parser().parse_args(["analyze", "/video", "--full-only"])
    process_args = build_parser().parse_args(["process", "/video", "--mode", "fallback"])

    assert default_analyze_args.partial
    assert analyze_args.partial
    assert not full_only_args.partial
    assert process_args.mode == "fallback"
    assert process_args.camera_audio_volume is None


def test_추천_전용_처리는_폴백_모드에서만_허용한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["process", "/video", "--recommended-only"])

    assert exit_info.value.code == 2
    assert "--recommended-only requires --mode fallback" in capsys.readouterr().err


def test_처리_CLI는_오디오_디렉터리_생략을_허용한다() -> None:
    args = build_parser().parse_args(["process", "/media"])

    assert args.video_dir == Path("/media")
    assert args.audio_dir is None


def test_처리_CLI는_기존_분석_리포트를_입력으로_허용한다() -> None:
    args = build_parser().parse_args(["process", "/media", "--analysis-report", "/tmp/analysis.json"])

    assert args.analysis_report == Path("/tmp/analysis.json")


def test_처리_CLI는_출력_이름의_접두사와_접미사를_허용한다() -> None:
    args = build_parser().parse_args(["process", "/media", "--output-prefix", "final_", "--output-suffix", "_synced"])

    assert args.output_prefix == "final_"
    assert args.output_suffix == "_synced"


def test_분석_CLI는_JSON_리포트_경로를_허용한다() -> None:
    args = build_parser().parse_args(["analyze", "/video", "--audio-dir", "/audio", "--report", "/tmp/report.json"])

    assert args.command == "analyze"
    assert args.report == Path("/tmp/report.json")
    assert not args.json


def test_분석_CLI는_JSON_표준_출력_플래그를_허용한다() -> None:
    args = build_parser().parse_args(["analyze", "/video", "--json"])

    assert args.json


def test_분석_CLI는_지원하지_않는_리포트_언어를_거부한다() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["analyze", "/video", "--report-language", "ja"])


def test_처리_CLI는_단위_구간_밖의_카메라_볼륨을_거부한다() -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(
            [
                "process",
                "/video",
                "--audio-dir",
                "/audio",
                "--camera-audio-volume",
                "1.1",
            ]
        )


def test_처리_CLI는_외부_오디오_볼륨을_허용한다() -> None:
    args = build_parser().parse_args(
        [
            "process",
            "/video",
            "--mode",
            "mix",
            "--external-audio-volume",
            "0.8",
            "--external-highpass-hz",
            "100",
        ]
    )

    assert args.external_audio_volume == pytest.approx(0.8)
    assert args.external_highpass_hz == pytest.approx(100)


def test_처리_CLI는_믹스_highpass를_명시적으로_해제할_수_있다() -> None:
    args = build_parser().parse_args(["process", "/video", "--mode", "mix", "--external-highpass-hz", "0"])

    assert args.external_highpass_hz == pytest.approx(0)


@pytest.mark.parametrize("frequency", ["-1", "10", "20001"])
def test_처리_CLI는_지원_범위_밖의_highpass를_거부한다(frequency: str) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["process", "/video", "--mode", "mix", "--external-highpass-hz", frequency])


def test_처리_CLI는_믹스_외의_highpass를_거부한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["process", "/video", "--external-highpass-hz", "80"])

    assert exit_info.value.code == 2
    assert "--external-highpass-hz requires --mode mix" in capsys.readouterr().err


def test_처리_CLI는_자동_mix를_mix_모드에서만_허용한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["process", "/video", "--mix-profile", "auto"])

    assert exit_info.value.code == 2
    assert "--mix-profile auto requires --mode mix" in capsys.readouterr().err


@pytest.mark.parametrize(
    "options",
    [
        ["--camera-audio-volume", "0.5"],
        ["--external-audio-volume", "0.5"],
        ["--external-highpass-hz", "100"],
        [
            "--target-lufs",
            "-16",
            "--max-true-peak-dbtp",
            "-1",
            "--output-channel-layout",
            "stereo",
            "--loudness-tolerance-lu",
            "0.5",
        ],
    ],
)
def test_처리_CLI는_자동_mix와_수동_mix_정책을_함께_허용하지_않는다(
    options: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["process", "/video", "--mode", "mix", "--mix-profile", "auto", *options])

    assert exit_info.value.code == 2
    assert "--mix-profile auto cannot be combined with manual mix options" in capsys.readouterr().err


def test_처리_CLI는_음량_안전_옵션을_모두_명시해야_한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["process", "/video", "--target-lufs", "-16"])

    assert exit_info.value.code == 2
    assert "loudness safety options must be provided together" in capsys.readouterr().err


def test_처리_CLI는_음량_안전_모드와_수동_외부_볼륨을_함께_허용하지_않는다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "process",
                "/video",
                "--target-lufs",
                "-16",
                "--max-true-peak-dbtp",
                "-1",
                "--output-channel-layout",
                "stereo",
                "--loudness-tolerance-lu",
                "0.5",
                "--external-audio-volume",
                "0.8",
            ]
        )

    assert exit_info.value.code == 2
    assert "--external-audio-volume cannot be combined" in capsys.readouterr().err


def test_처리_CLI는_음량_안전_모드를_fallback에서_허용하지_않는다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "process",
                "/video",
                "--mode",
                "fallback",
                "--target-lufs",
                "-16",
                "--max-true-peak-dbtp",
                "-1",
                "--output-channel-layout",
                "stereo",
                "--loudness-tolerance-lu",
                "0.5",
            ]
        )

    assert exit_info.value.code == 2
    assert "loudness safety requires --mode replace or mix" in capsys.readouterr().err


def test_처리_CLI는_믹스_음량_안전_출력을_stereo로_제한한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "process",
                "/video",
                "--mode",
                "mix",
                "--target-lufs",
                "-16",
                "--max-true-peak-dbtp",
                "-1",
                "--output-channel-layout",
                "mono",
                "--loudness-tolerance-lu",
                "0.5",
            ]
        )

    assert exit_info.value.code == 2
    assert "mix loudness safety requires --output-channel-layout stereo" in capsys.readouterr().err


def test_메인_믹스는_기본_음량_정책과_필터_결정을_렌더_계층에_맡긴다(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    pipeline.process.return_value = MatchReport(sessions=(), matches=bundle.matches)

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--mode", "mix"])

    assert exit_code == 0
    kwargs = pipeline.process.call_args.kwargs
    assert kwargs["mix_profile"] is MixProfile.CONSERVATIVE
    assert kwargs["camera_audio_volume"] is None
    assert kwargs["external_audio_volume"] is None
    assert kwargs["external_highpass_hz"] is None
    assert kwargs["audio_level_policy"] is None
    assert json.loads(capsys.readouterr().out)["summary"]["matched"] == 1


def test_메인_자동_mix_dry_run은_추천만_분석하고_렌더를_요청하지_않는다(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    pipeline.process.return_value = MatchReport(sessions=(), matches=bundle.matches)

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                str(tmp_path),
                "--mode",
                "mix",
                "--mix-profile",
                "auto",
                "--dry-run",
            ]
        )

    assert exit_code == 0
    kwargs = pipeline.process.call_args.kwargs
    assert kwargs["mix_profile"] is MixProfile.AUTO
    assert kwargs["recommend_mix_only"]
    assert json.loads(capsys.readouterr().out)["summary"]["matched"] == 1


def test_처리_CLI는_음량_안전_모드와_dry_run을_함께_허용하지_않는다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "process",
                "/video",
                "--dry-run",
                "--target-lufs",
                "-16",
                "--max-true-peak-dbtp",
                "-1",
                "--output-channel-layout",
                "stereo",
                "--loudness-tolerance-lu",
                "0.5",
            ]
        )

    assert exit_info.value.code == 2
    assert "loudness safety cannot be combined with --dry-run" in capsys.readouterr().err


def test_메인_처리는_명시한_음량_안전_정책을_파이프라인에_전달한다(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    pipeline.process.return_value = MatchReport(sessions=(), matches=bundle.matches)

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                str(tmp_path),
                "--target-lufs",
                "-16",
                "--max-true-peak-dbtp",
                "-1",
                "--output-channel-layout",
                "stereo",
                "--loudness-tolerance-lu",
                "0.5",
            ]
        )

    assert exit_code == 0
    policy = pipeline.process.call_args.kwargs["audio_level_policy"]
    assert policy.target_lufs == pytest.approx(-16)
    assert policy.maximum_true_peak_dbtp == pytest.approx(-1)
    assert policy.output_channel_layout is OutputChannelLayout.STEREO
    assert policy.loudness_tolerance_lu == pytest.approx(0.5)
    assert json.loads(capsys.readouterr().out)["summary"]["matched"] == 1


def test_메인_믹스는_수동_볼륨과_음량_안전_정책을_함께_전달한다(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    pipeline.process.return_value = MatchReport(sessions=(), matches=bundle.matches)

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                str(tmp_path),
                "--mode",
                "mix",
                "--camera-audio-volume",
                "0.25",
                "--external-audio-volume",
                "0.8",
                "--external-highpass-hz",
                "100",
                "--target-lufs",
                "-18",
                "--max-true-peak-dbtp",
                "-2",
                "--output-channel-layout",
                "stereo",
                "--loudness-tolerance-lu",
                "0.7",
            ]
        )

    assert exit_code == 0
    kwargs = pipeline.process.call_args.kwargs
    assert kwargs["camera_audio_volume"] == pytest.approx(0.25)
    assert kwargs["external_audio_volume"] == pytest.approx(0.8)
    assert kwargs["external_highpass_hz"] == pytest.approx(100)
    policy = kwargs["audio_level_policy"]
    assert policy.target_lufs == pytest.approx(-18)
    assert policy.maximum_true_peak_dbtp == pytest.approx(-2)
    assert policy.output_channel_layout is OutputChannelLayout.STEREO
    assert policy.loudness_tolerance_lu == pytest.approx(0.7)
    assert json.loads(capsys.readouterr().out)["summary"]["matched"] == 1


def test_메인_분석은_기본적으로_사람용_요약을_출력한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/video", "--audio-dir", "/audio"])

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "분석 결과: 1/1개 매칭 (100.0%)" in stdout
    assert "- clip.mov | 매칭 여부: 성공 | 매칭률: 0.0% | 추천: replace" in stdout
    assert "추천 실행:\n  recordersync process /video --audio-dir /audio" in stdout
    assert '"matched"' not in stdout
    assert pipeline.analyze.call_args.kwargs["match_options"].enable_partial


def test_메인_분석은_요청할_때만_JSON을_출력한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["matched"] == 1
    assert payload["matches"][0]["recommended_mode"] == "replace"
    assert payload["recommended_command"] == ["recordersync", "process", "/media"]


def test_메인_부분_분석은_안전한_구간에_fallback을_추천한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    match = AudioMatch(
        Path("clip.mov"),
        100,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(
            AudioMatchSegment(
                "session-001",
                10,
                20,
                30,
                confidence=0.9,
                peak_margin=0.1,
            ),
        ),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), (match,))

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media"])

    assert exit_code == 2
    stdout = capsys.readouterr().out
    assert "매칭 여부: 부분" in stdout
    assert "추천: fallback" in stdout
    assert (
        "추천 실행:\n  recordersync process /media --mode fallback "
        "--recommended-only --min-partial-seconds 25" in stdout
    )
    assert pipeline.analyze.call_args.kwargs["match_options"].enable_partial


def test_메인_분석은_입력_옵션과_배치_상태에_맞는_JSON_명령을_추천한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    partial = AudioMatch(
        Path("partial.mov"),
        100,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment("session-001", 10, 20, 30, confidence=0.9),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle(
        (),
        (),
        (AudioMatch(Path("full.mov"), 100, MatchStatus.MATCHED), partial),
    )

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "analyze",
                "/video dir",
                "--audio-dir",
                "/audio dir",
                "--output-dir",
                "/output dir",
                "--min-confidence",
                "0.8",
                "--min-peak-margin",
                "0.1",
                "--session-gap-seconds",
                "20",
                "--json",
            ]
        )

    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["recommended_command"] == [
        "recordersync",
        "process",
        "/video dir",
        "--audio-dir",
        "/audio dir",
        "--output-dir",
        "/output dir",
        "--min-confidence",
        "0.8",
        "--min-peak-margin",
        "0.1",
        "--session-gap-seconds",
        "20",
        "--mode",
        "fallback",
        "--recommended-only",
        "--min-partial-seconds",
        "25",
    ]


def test_메인_분석은_처리할_매칭이_없으면_명령을_추천하지_않는다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle(
        (),
        (),
        (AudioMatch(Path("clip.mov"), 100, MatchStatus.UNMATCHED),),
    )

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media"])

    assert exit_code == 2
    assert "추천 실행 명령 없음" in capsys.readouterr().out


def test_메인_분석은_사람용_요약을_출력하면서_JSON_리포트를_작성한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED, confidence=0.9),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    report_path = tmp_path / "analysis.json"

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media", "--report", str(report_path)])

    assert exit_code == 0
    assert "분석 결과: 1/1개 매칭 (100.0%)" in capsys.readouterr().out
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["matched"] == 1


def test_메인_분석은_저장한_리포트를_재사용하는_명령을_추천한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    video_path = video_dir / "clip.mov"
    video_path.write_bytes(b"video")
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(video_path, 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    report_path = tmp_path / "analysis.json"

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.write_analysis_report") as write_report,
    ):
        exit_code = main(["analyze", str(video_dir), "--report", str(report_path)])

    assert exit_code == 0
    expected_command = shlex.join(
        (
            "recordersync",
            "process",
            str(video_dir),
            "--analysis-report",
            str(report_path.resolve()),
        )
    )
    assert expected_command in capsys.readouterr().out
    write_report.assert_called_once()


def test_메인_처리는_분석_리포트를_사용하면_재분석하지_않는다(
    tmp_path: Path,
) -> None:
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    report_path = tmp_path / "analysis.json"
    bundle = AnalysisBundle((), (), ())
    pipeline = MagicMock()
    pipeline.process.return_value = MatchReport(sessions=(), matches=())

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.load_analysis_report", return_value=bundle) as load_report,
    ):
        exit_code = main(
            [
                "process",
                str(video_dir),
                "--analysis-report",
                str(report_path),
            ]
        )

    assert exit_code == 0
    load_report.assert_called_once_with(report_path, expected_video_dir=video_dir)
    pipeline.analyze.assert_not_called()
    pipeline.process.assert_called_once()


def test_메인_처리는_분석_리포트와_분석_옵션의_혼용을_거부한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "process",
                "/video",
                "--analysis-report",
                "/tmp/analysis.json",
                "--audio-dir",
                "/audio",
            ]
        )

    assert exit_info.value.code == 2
    assert "--analysis-report cannot be combined with analysis options" in capsys.readouterr().err


def test_메인_처리는_입력_분석_리포트_덮어쓰기를_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    analysis_path = tmp_path / "analysis.json"
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                str(tmp_path),
                "--analysis-report",
                str(analysis_path),
                "--report",
                str(analysis_path),
            ]
        )

    # 종료 코드 2는 부분 결과로 안내되므로 그 경로에 남은 분석 리포트를 처리 결과로 읽지 않도록 실행 오류로 끝낸다.
    assert exit_code == 1
    assert "--analysis-report and --report must use different paths" in capsys.readouterr().err


def _source_media(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    video_dir = tmp_path / "video"
    audio_dir = tmp_path / "audio"
    video_dir.mkdir()
    audio_dir.mkdir()
    video = video_dir / "clip.mov"
    audio = audio_dir / "REC001.WAV"
    video.write_bytes(b"source video")
    audio.write_bytes(b"source audio")
    return video_dir, audio_dir, video, audio


def test_메인_분석은_심볼릭_링크_리포트를_링크_경로로_재사용하도록_추천한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, _, video, _ = _source_media(tmp_path)
    previous = tmp_path / "archive" / "previous.json"
    previous.parent.mkdir()
    previous.write_text("{}", encoding="utf-8")
    report_path = tmp_path / "latest.json"
    report_path.symlink_to(previous)
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), (AudioMatch(video, 5, MatchStatus.MATCHED),))

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.write_analysis_report"),
    ):
        exit_code = main(["analyze", str(video_dir), "--report", str(report_path), "--json"])

    assert exit_code == 0
    command = json.loads(capsys.readouterr().out)["recommended_command"]
    assert command[command.index("--analysis-report") + 1] == str(report_path.parent.resolve() / report_path.name)


@pytest.mark.parametrize(
    ("command", "target"),
    [
        (("analyze",), "video/clip.mov"),
        (("analyze",), "video/CLIP.MOV"),
        (("process", "--dry-run"), "video/clip.mov"),
        (("process", "--dry-run"), "audio/REC001.WAV"),
        (("process",), "video/not-analyzed.mp4"),
    ],
)
def test_메인은_영상이나_오디오_확장자의_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    target: str,
) -> None:
    video_dir, audio_dir, video, audio = _source_media(tmp_path)
    pipeline = MagicMock()

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        pytest.raises(SystemExit) as exit_info,
    ):
        main(
            [
                command[0],
                str(video_dir),
                "--audio-dir",
                str(audio_dir),
                *command[1:],
                "--report",
                str(tmp_path / target),
            ]
        )

    assert exit_info.value.code == 2
    assert "--report must not use a video or audio file extension" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert video.read_bytes() == b"source video"
    assert audio.read_bytes() == b"source audio"


@pytest.mark.parametrize(
    ("command", "target", "exists"),
    [
        (("analyze",), "video/clip.LRV", True),
        (("analyze",), "video/clip.THM", True),
        (("process", "--dry-run"), "video/clip.XML", True),
        (("process",), "report.txt", True),
        (("analyze",), "report", False),
        (("analyze",), "report.json.bak", False),
    ],
)
def test_메인은_json_확장자가_아닌_일반_파일_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: tuple[str, ...],
    target: str,
    exists: bool,
) -> None:
    video_dir, audio_dir, video, audio = _source_media(tmp_path)
    report_path = tmp_path / target
    if exists:
        report_path.write_bytes(b"camera sidecar")
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [command[0], str(video_dir), "--audio-dir", str(audio_dir), *command[1:], "--report", str(report_path)]
        )

    assert exit_code == 1
    assert "--report must use the .json extension" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    pipeline.process.assert_not_called()
    if exists:
        assert report_path.read_bytes() == b"camera sidecar"
    else:
        assert not report_path.exists()
    assert video.read_bytes() == b"source video"
    assert audio.read_bytes() == b"source audio"


def test_메인은_대문자_JSON_확장자의_리포트_경로를_허용한다(tmp_path: Path) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    report_path = tmp_path / "REPORT.JSON"
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), (AudioMatch(video, 5, MatchStatus.MATCHED),))

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.write_analysis_report") as write_report,
    ):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(report_path)])

    assert exit_code == 0
    assert write_report.call_args.args[2] == report_path


def test_메인_처리는_json_확장자가_아닌_FIFO_리포트_경로에_결과를_직접_쓴다(tmp_path: Path) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    fifo = tmp_path / "report.fifo"
    os.mkfifo(fifo, 0o600)
    chunks: list[bytes] = []

    def receive() -> None:
        with fifo.open("rb") as reader_file:
            chunks.append(reader_file.read())

    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                ["process", str(video_dir), "--audio-dir", str(audio_dir), "--dry-run", "--report", str(fifo)]
            )
    finally:
        # 거부되어 쓰는 쪽이 열리지 않았으면 기다리는 읽는 쪽을 EOF로 풀어 테스트가 멈추지 않게 한다.
        # 확인 직후 읽는 쪽이 끝나면 FIFO를 연 쪽이 없어 ENXIO가 나므로 무시한다.
        if reader.is_alive():
            with contextlib.suppress(OSError):
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        reader.join(timeout=5)

    assert exit_code == 0
    assert json.loads(b"".join(chunks).decode("utf-8"))["summary"]["total"] == 0
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


# .json이 아닌 링크 이름도 확장자 사유보다 원본 보호 사유를 먼저 받아야 한다.
@pytest.mark.parametrize("report_name", ["report.json", "source-link"])
@pytest.mark.parametrize("link", ["hard", "symbolic"])
@pytest.mark.parametrize(
    ("command", "source_name"),
    [
        (("analyze",), "video/clip.mov"),
        (("process", "--dry-run"), "audio/REC001.WAV"),
        (("process",), "video/not-analyzed.mkv"),
    ],
)
def test_메인은_원본_미디어와_같은_파일인_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    link: str,
    command: tuple[str, ...],
    source_name: str,
    report_name: str,
) -> None:
    video_dir, audio_dir, video, audio = _source_media(tmp_path)
    (video_dir / "not-analyzed.mkv").write_bytes(b"other source")
    source = tmp_path / source_name
    original = source.read_bytes()
    report_path = tmp_path / "reports" / report_name
    report_path.parent.mkdir()
    if link == "hard":
        report_path.hardlink_to(source)
    else:
        report_path.symlink_to(source)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                command[0],
                str(video_dir),
                "--audio-dir",
                str(audio_dir),
                *command[1:],
                "--report",
                str(report_path),
            ]
        )

    assert exit_code == 1
    assert "Report path must not replace source media" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert source.read_bytes() == original
    assert video.read_bytes() == b"source video"
    assert audio.read_bytes() == b"source audio"


def test_메인_처리는_재사용_분석_리포트의_원본_오디오와_같은_리포트_경로를_렌더_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, _, video, audio = _source_media(tmp_path)
    session = RecordingSession("session-001", (AudioChunk(audio, 30, 48_000, 2, "pcm_s16le", None),))
    bundle = AnalysisBundle(
        sessions=(session,),
        videos=(_copyable_video(video),),
        matches=(AudioMatch(video, 5, MatchStatus.MATCHED, session_id=session.id),),
    )
    report_path = tmp_path / "reports" / "report.json"
    report_path.parent.mkdir()
    report_path.hardlink_to(audio)
    pipeline = MagicMock()

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.load_analysis_report", return_value=bundle),
    ):
        exit_code = main(
            [
                "process",
                str(video_dir),
                "--analysis-report",
                str(tmp_path / "analysis.json"),
                "--report",
                str(report_path),
            ]
        )

    assert exit_code == 1
    assert "Report path must not replace source media" in capsys.readouterr().err
    pipeline.process.assert_not_called()
    assert audio.read_bytes() == b"source audio"


@pytest.mark.parametrize("through_linked_folder", [False, True])
def test_메인_처리는_재사용_분석_리포트의_확장자_없는_원본_오디오를_리포트_경로로_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    through_linked_folder: bool,
) -> None:
    video_dir = tmp_path / "video"
    video_dir.mkdir()
    video = video_dir / "clip.mov"
    video.write_bytes(b"source video")
    store = tmp_path / "store"
    store.mkdir()
    recording = store / "rec001"
    recording.write_bytes(b"source audio")
    session = RecordingSession("session-001", (AudioChunk(recording, 30, 48_000, 2, "pcm_s16le", None),))
    bundle = AnalysisBundle(
        sessions=(session,),
        videos=(_copyable_video(video),),
        matches=(AudioMatch(video, 5, MatchStatus.MATCHED, session_id=session.id),),
    )
    # 일반 파일 리포트는 .json 이름만 허용하므로, 원본과 같은 파일인 .json 하드 링크로 식별자 비교를 검증한다.
    (store / "rec001.json").hardlink_to(recording)
    report_path = store / "rec001.json"
    if through_linked_folder:
        linked_store = tmp_path / "store-link"
        linked_store.symlink_to(store, target_is_directory=True)
        report_path = linked_store / "rec001.json"
    pipeline = MagicMock()

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.load_analysis_report", return_value=bundle),
    ):
        exit_code = main(
            [
                "process",
                str(video_dir),
                "--analysis-report",
                str(tmp_path / "analysis.json"),
                "--report",
                str(report_path),
            ]
        )

    assert exit_code == 1
    assert "Report path must not replace source media" in capsys.readouterr().err
    pipeline.process.assert_not_called()
    assert recording.read_bytes() == b"source audio"


def test_메인_처리는_원본과_같은_파일인_기본_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    (output_dir / "recordersync-report.json").hardlink_to(video)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(video_dir), "--audio-dir", str(audio_dir), "--output-dir", str(output_dir)])

    assert exit_code == 1
    assert "Report path must not replace source media" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert video.read_bytes() == b"source video"


def test_메인_처리는_기본_처리_리포트_경로인_입력_분석_리포트를_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    analysis_path = output_dir / "recordersync-report.json"
    analysis_path.write_text("{}", encoding="utf-8")

    exit_code = main(
        ["process", str(tmp_path), "--analysis-report", str(analysis_path), "--output-dir", str(output_dir)]
    )

    assert exit_code == 1
    assert "--analysis-report must not be the default process report path" in capsys.readouterr().err
    assert analysis_path.read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(
    "target", [".", "video/clip.mov/report.json", "video/clip.mov/sub/report.json", "dangling/report.json"]
)
def test_메인은_폴더이거나_파일_아래인_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(tmp_path / target)])

    assert exit_code == 1
    assert "--report must be a file path" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert video.read_bytes() == b"source video"


def test_메인_처리는_폴더인_기본_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    output_dir = tmp_path / "out"
    (output_dir / "recordersync-report.json").mkdir(parents=True)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(video_dir), "--audio-dir", str(audio_dir), "--output-dir", str(output_dir)])

    assert exit_code == 1
    assert "default process report path must be a file path" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


@pytest.mark.parametrize(
    ("use_output_dir", "report_name"), [(False, "recordersync-report.json"), (True, "RecorderSync-Report.json")]
)
def test_메인_분석은_기본_처리_리포트_경로에_분석_리포트를_저장하지_않는다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    use_output_dir: bool,
    report_name: str,
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    output_dir = tmp_path / "out" if use_output_dir else video_dir / "replace"
    output_args = ["--output-dir", str(output_dir)] if use_output_dir else []
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "analyze",
                str(video_dir),
                "--audio-dir",
                str(audio_dir),
                *output_args,
                "--report",
                str(output_dir / report_name),
            ]
        )

    assert exit_code == 1
    assert "analyze --report must not be the default process report path" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 폴더 쓰기 권한 제한을 받지 않는다")
def test_메인은_쓸_수_없는_폴더의_기존_리포트를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    folder = tmp_path / "locked"
    folder.mkdir()
    report_path = folder / "report.json"
    report_path.write_text("previous", encoding="utf-8")
    folder.chmod(0o555)
    pipeline = MagicMock()
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(report_path)])
    finally:
        folder.chmod(0o755)

    assert exit_code == 1
    assert "--report must be in a writable folder" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert report_path.read_text(encoding="utf-8") == "previous"


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 폴더 쓰기 권한 제한을 받지 않는다")
@pytest.mark.parametrize("target", ["new.json", "sub/new.json"])
def test_메인은_쓸_수_없는_폴더에_만들_리포트를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    target: str,
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    folder = tmp_path / "locked"
    folder.mkdir()
    folder.chmod(0o555)
    pipeline = MagicMock()
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                ["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(folder / target)]
            )
    finally:
        folder.chmod(0o755)

    assert exit_code == 1
    assert "--report must be in a writable folder" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


def _block_device() -> Path | None:
    for path in sorted(Path("/dev").iterdir()):
        try:
            if stat.S_ISBLK(path.stat().st_mode):
                return path
        except OSError:
            continue
    return None


@pytest.mark.skipif(os.geteuid() == 0, reason="거부 로직이 회귀하면 root에서 실제 장치에 쓸 수 있다")
def test_메인은_블록_장치_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    device = _block_device()
    if device is None:
        pytest.skip("블록 장치가 없는 환경이다")
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(device)])

    assert exit_code == 1
    assert "--report must be a writable FIFO, socket, terminal, or null device" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


def test_메인은_null_장치가_아닌_문자_장치_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", "/dev/zero"])

    assert exit_code == 1
    assert "--report must be a writable FIFO, socket, terminal, or null device" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 파일 쓰기 권한 제한을 받지 않는다")
def test_메인은_쓸_수_없는_FIFO_리포트를_교체하지_않고_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    fifo = tmp_path / "report.fifo"
    os.mkfifo(fifo, 0o444)
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(fifo)])

    assert exit_code == 1
    assert "--report must be a writable FIFO, socket, terminal, or null device" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert stat.S_ISFIFO(fifo.lstat().st_mode)


def _drain_terminal(master: int, chunks: list[bytes]) -> None:
    while True:
        try:
            data = os.read(master, 4096)
        except OSError:
            return
        if not data:
            return
        chunks.append(data)


def test_메인_처리는_터미널_리포트_경로에_결과를_직접_쓴다(tmp_path: Path) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    master, terminal = os.openpty()
    chunks: list[bytes] = []
    reader = threading.Thread(target=_drain_terminal, args=(master, chunks), daemon=True)
    reader.start()
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                [
                    "process",
                    str(video_dir),
                    "--audio-dir",
                    str(audio_dir),
                    "--dry-run",
                    "--report",
                    os.ttyname(terminal),
                ]
            )
    finally:
        os.close(terminal)
        reader.join(timeout=5)
        os.close(master)

    assert exit_code == 0
    assert json.loads(b"".join(chunks).decode("utf-8"))["summary"]["total"] == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 폴더 쓰기 권한 제한을 받지 않는다")
def test_메인_처리는_쓸_수_없는_출력_폴더의_기본_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    output_dir.chmod(0o555)
    pipeline = MagicMock()
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                ["process", str(video_dir), "--audio-dir", str(audio_dir), "--output-dir", str(output_dir)]
            )
    finally:
        output_dir.chmod(0o755)

    assert exit_code == 1
    assert "default process report path must be in a writable folder" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


def test_메인_처리는_파일_서술자_경로로_준_입력_분석_리포트를_리포트로_덮어쓰지_않는다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    analysis_path = tmp_path / "plan" / "analysis.json"
    analysis_path.parent.mkdir()
    analysis_path.write_text("{}", encoding="utf-8")
    descriptor = os.open(analysis_path, os.O_RDONLY)
    try:
        exit_code = main(
            [
                "process",
                str(tmp_path),
                "--analysis-report",
                f"/dev/fd/{descriptor}",
                "--dry-run",
                "--report",
                str(analysis_path),
            ]
        )
    finally:
        os.close(descriptor)

    assert exit_code == 1
    assert "--analysis-report and --report must use different paths" in capsys.readouterr().err
    assert analysis_path.read_text(encoding="utf-8") == "{}"


def test_메인_분석은_특수_파일_리포트이면_재사용_대신_재분석_명령을_추천한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), (AudioMatch(video, 5, MatchStatus.MATCHED),))

    with (
        patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline),
        patch("recordersync.cli.write_analysis_report"),
    ):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", os.devnull, "--json"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["recommended_command"] == [
        "recordersync",
        "process",
        str(video_dir),
        "--audio-dir",
        str(audio_dir),
    ]


def test_메인_처리는_경로_stat의_장치_번호가_다른_입력_분석_리포트_링크도_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # macOS의 `/dev/fd/N`처럼 경로 stat이 실제 파일과 다른 장치 번호를 돌려주는 경우를 재현한다.
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text("{}", encoding="utf-8")
    report_path = tmp_path / "reports" / "report.json"
    report_path.parent.mkdir()
    report_path.hardlink_to(analysis_path)
    real_stat = Path.stat

    def stat_with_other_device(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        result = real_stat(path, follow_symlinks=follow_symlinks)
        if path == report_path:
            fields = list(result)
            fields[stat.ST_DEV] += 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", stat_with_other_device)

    exit_code = main(["process", str(tmp_path), "--analysis-report", str(analysis_path), "--report", str(report_path)])

    assert exit_code == 1
    assert "--analysis-report and --report must use different paths" in capsys.readouterr().err
    assert analysis_path.read_text(encoding="utf-8") == "{}"


@pytest.mark.skipif(sys.platform != "darwin", reason="소켓을 /dev/fd 경로로 다시 열 수 있는 macOS 동작이다")
def test_메인_처리는_소켓으로_연결된_리포트_경로에_결과를_직접_쓴다(tmp_path: Path) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    receiver, sender = socket.socketpair()
    chunks: list[bytes] = []

    def receive() -> None:
        while chunk := receiver.recv(65536):
            chunks.append(chunk)

    # 리포트가 소켓 버퍼보다 커져도 쓰기가 멈추지 않도록 따로 읽는다.
    reader = threading.Thread(target=receive, daemon=True)
    reader.start()
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                [
                    "process",
                    str(video_dir),
                    "--audio-dir",
                    str(audio_dir),
                    "--dry-run",
                    "--report",
                    f"/dev/fd/{sender.fileno()}",
                ]
            )
    finally:
        sender.close()
        reader.join(timeout=5)
        receiver.close()

    assert exit_code == 0
    assert json.loads(b"".join(chunks).decode("utf-8"))["summary"]["total"] == 0


def test_메인_분석은_유니코드_정규화만_다른_기본_처리_리포트_경로를_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir = tmp_path / unicodedata.normalize("NFC", "영상")
    video_dir.mkdir()
    (video_dir / "clip.mov").write_bytes(b"source video")
    report_path = tmp_path / unicodedata.normalize("NFD", "영상") / "replace" / PROCESS_REPORT_NAME
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--report", str(report_path)])

    assert exit_code == 1
    assert "analyze --report must not be the default process report path" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()


@pytest.mark.skipif(os.geteuid() == 0, reason="root는 폴더 쓰기 권한 제한을 받지 않는다")
def test_메인은_파일_서술자_경로로_연_원본을_리포트로_쓰지_않는다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    descriptor = os.open(video, os.O_RDWR)
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())
    try:
        with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
            exit_code = main(
                [
                    "process",
                    str(video_dir),
                    "--audio-dir",
                    str(audio_dir),
                    "--dry-run",
                    "--report",
                    f"/dev/fd/{descriptor}",
                ]
            )
    finally:
        os.close(descriptor)

    # macOS의 /dev/fd는 devfs 폴더라 쓰기 가능 폴더 검사에서 먼저 거부된다.
    # Linux의 /dev/fd/N은 /proc/self/fd/N 매직 링크로 실제 원본 경로가 되어 원본 보호 검사에서 거부된다.
    expected_reason = (
        "--report must be in a writable folder"
        if sys.platform == "darwin"
        else "Report path must not replace source media"
    )
    assert exit_code == 1
    assert expected_reason in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert video.read_bytes() == b"source video"


def test_메인_처리는_특수_파일_리포트_경로에_결과를_쓰고_JSON을_출력한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            ["process", str(video_dir), "--audio-dir", str(audio_dir), "--dry-run", "--report", os.devnull]
        )

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["summary"]["total"] == 0


def test_메인_처리는_입력_분석_리포트와_같은_파일인_리포트_경로를_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text("{}", encoding="utf-8")
    report_path = tmp_path / "reports" / "report.json"
    report_path.parent.mkdir()
    report_path.hardlink_to(analysis_path)

    exit_code = main(["process", str(tmp_path), "--analysis-report", str(analysis_path), "--report", str(report_path)])

    assert exit_code == 1
    assert "--analysis-report and --report must use different paths" in capsys.readouterr().err
    assert analysis_path.read_text(encoding="utf-8") == "{}"


def test_메인_처리는_대소문자만_다른_입력_분석_리포트_경로를_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    analysis_path = tmp_path / "analysis.json"
    analysis_path.write_text("{}", encoding="utf-8")
    report_path = tmp_path / "ANALYSIS.json"
    if not report_path.exists():
        pytest.skip("대소문자를 구분하는 파일 시스템에서는 서로 다른 파일이다")

    exit_code = main(["process", str(tmp_path), "--analysis-report", str(analysis_path), "--report", str(report_path)])

    assert exit_code == 1
    assert "--analysis-report and --report must use different paths" in capsys.readouterr().err
    assert analysis_path.read_text(encoding="utf-8") == "{}"


def test_메인_처리는_같은_경로의_기존_리포트를_새_결과로_교체한다(tmp_path: Path) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    report_path = tmp_path / "reports" / "report.json"
    report_path.parent.mkdir()
    report_path.write_text('{"previous": true}\n', encoding="utf-8")
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            ["process", str(video_dir), "--audio-dir", str(audio_dir), "--dry-run", "--report", str(report_path)]
        )

    assert exit_code == 0
    assert "previous" not in json.loads(report_path.read_text(encoding="utf-8"))


def test_메인_분석은_같은_경로의_기존_리포트를_새_결과로_교체한다(tmp_path: Path) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    report_path = tmp_path / "reports" / "analysis.json"
    report_path.parent.mkdir()
    report_path.write_text('{"previous": true}\n', encoding="utf-8")
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", str(video_dir), "--audio-dir", str(audio_dir), "--report", str(report_path)])

    assert exit_code == 0
    assert "previous" not in json.loads(report_path.read_text(encoding="utf-8"))


def test_메인_처리는_원본_폴더에_있는_기존_JSON_리포트를_원본으로_보지_않는다(tmp_path: Path) -> None:
    video_dir, audio_dir, video, _ = _source_media(tmp_path)
    report_path = video_dir / "report.json"
    report_path.write_text('{"previous": true}\n', encoding="utf-8")
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), ())

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            ["process", str(video_dir), "--audio-dir", str(audio_dir), "--dry-run", "--report", str(report_path)]
        )

    assert exit_code == 0
    assert "previous" not in json.loads(report_path.read_text(encoding="utf-8"))
    assert video.read_bytes() == b"source video"


def test_메인은_오디오_디렉터리_생략_시_영상_디렉터리를_사용한다() -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media"])

    assert exit_code == 0
    assert pipeline.analyze.call_args.args[:2] == (Path("/media"), Path("/media"))


def test_메인은_선택된_파일과_진행률을_표준_오류에_출력한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        assert main(["analyze", "/media"]) == 0

    selection_callback = pipeline.analyze.call_args.kwargs["selection_callback"]
    progress_callback = pipeline.analyze.call_args.kwargs["progress_callback"]
    selection_callback("audio", (Path("REC_001.wav"), Path("REC_002.wav")))
    selection_callback("video", (Path("clip.mov"),))
    progress_callback("audio", 1, 2, "session-001")
    progress_callback("match", 2, 2, "clip.mov")

    stderr = capsys.readouterr().err
    assert "선택된 오디오 파일 (2개)" in stderr
    assert "REC_001.wav" in stderr
    assert "선택된 영상 파일 (1개)" in stderr
    assert "[오디오 분석] 1/2 (50%) session-001" in stderr
    assert "[영상 매칭] 2/2 (100%) clip.mov" in stderr


def test_메인은_영문_리포트_사유를_출력할_수_있다(capsys: pytest.CaptureFixture[str]) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(
            AudioMatch(
                Path("clip.mov"),
                5,
                MatchStatus.UNMATCHED,
                reason="Match confidence is below the configured threshold",
            ),
        ),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/media", "--report-language", "en"])

    assert exit_code == 2
    assert "Match confidence is below the configured threshold" in capsys.readouterr().out


def test_메인_모의_실행은_렌더링_없이_부분_종료를_반환한다() -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.AMBIGUOUS),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", "/video", "--audio-dir", "/audio", "--dry-run"])

    assert exit_code == 2
    pipeline.process.assert_not_called()


def test_메인_모의_실행은_출력_이름의_접두사와_접미사를_적용한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(
        sessions=(),
        videos=(_copyable_video(Path("clip.mov")),),
        matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                "/video",
                "--dry-run",
                "--output-prefix",
                "final_",
                "--output-suffix",
                "_synced",
            ]
        )

    assert exit_code == 0
    assert '"output": "/video/replace/final_clip_synced.mp4"' in capsys.readouterr().out
    pipeline.process.assert_not_called()


def test_메인_폴백_모의_실행은_부분_매칭을_성공으로_처리한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    match = AudioMatch(
        Path("clip.mov"),
        10,
        MatchStatus.PARTIAL,
        segments=(AudioMatchSegment("session-001", 2, 4, 5, confidence=0.9),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle(
        (),
        (_copyable_video(Path("clip.mov"), duration_seconds=10),),
        (match,),
    )

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", "/video", "--mode", "fallback", "--dry-run"])

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert '"status": "partial"' in stdout
    assert '"output": "/video/replace/clip.mp4"' in stdout
    assert pipeline.analyze.call_args.kwargs["match_options"].enable_partial
    pipeline.process.assert_not_called()


def test_메인_추천_전용_폴백은_보류된_부분_매칭을_처리하지_않는다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    match = AudioMatch(
        Path("clip.mov"),
        100,
        MatchStatus.PARTIAL,
        confidence=0.9,
        peak_margin=0.1,
        segments=(AudioMatchSegment("session-001", 2, 4, 5, confidence=0.9),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle((), (), (match,))

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(
            [
                "process",
                "/video",
                "--mode",
                "fallback",
                "--recommended-only",
                "--dry-run",
            ]
        )

    assert exit_code == 2
    assert '"output": null' in capsys.readouterr().out
    pipeline.process.assert_not_called()


def test_메인은_치명적인_검증_오류를_보고한다(capsys: pytest.CaptureFixture[str]) -> None:
    pipeline = MagicMock()
    pipeline.analyze.side_effect = ValueError("bad input")

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["analyze", "/video", "--audio-dir", "/audio"])

    assert exit_code == 1
    assert "bad input" in capsys.readouterr().err


def _copyable_video(path: Path, **overrides: object) -> VideoInfo:
    video = VideoInfo(
        path,
        5,
        3840,
        2160,
        True,
        color_transfer="bt709",
        audio_channels=2,
        container_format="mov,mp4,m4a,3gp,3g2,mj2",
        video_codec="hevc",
        video_codec_tag="hvc1",
        color_primaries="bt709",
        color_space="bt709",
    )
    return replace(video, **overrides)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [([], VideoMode.AUTO), (["--video-mode", "copy"], VideoMode.COPY), (["--video-mode", "encode"], VideoMode.ENCODE)],
)
def test_메인_처리는_영상_처리_방식을_기본_auto로_파이프라인에_전달한다(
    tmp_path: Path,
    arguments: list[str],
    expected: VideoMode,
) -> None:
    bundle = AnalysisBundle(sessions=(), videos=(), matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),))
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle
    pipeline.process.return_value = MatchReport(sessions=(), matches=bundle.matches)

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), *arguments])

    assert exit_code == 0
    assert pipeline.process.call_args.kwargs["video_mode"] is expected


def test_분석_CLI는_영상_처리_방식_옵션을_받지_않는다(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["analyze", "/video", "--video-mode", "copy"])

    assert exit_info.value.code == 2
    assert "--video-mode" in capsys.readouterr().err


def test_메인_처리는_영상별_처리_방식을_stderr에_요약한다(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    match = AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED, output_path=tmp_path / "clip.mp4")
    pipeline = MagicMock()
    pipeline.analyze.return_value = AnalysisBundle(sessions=(), videos=(), matches=(match,))
    pipeline.process.return_value = MatchReport(
        sessions=(),
        matches=(match,),
        video_processing=(
            VideoProcessingDecision(VideoMode.AUTO, VideoMethod.COPY, VideoDecisionReason.COMPATIBLE_STREAM),
        ),
    )

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        main(["process", str(tmp_path)])

    captured = capsys.readouterr()
    assert "[영상 처리] clip.mov | 방식: 원본 복사 | 사유: 원본 영상 스트림을 재인코딩 없이 복사합니다." in captured.err
    payload = json.loads(captured.out)
    assert payload["matches"][0]["video_processing"]["method"] == "copy"


def test_메인_모의_실행은_실제_처리와_같은_영상_처리_판정을_보고한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir = Path("/video")
    copyable = _copyable_video(video_dir / "copy.mov")
    rotated = _copyable_video(video_dir / "rotated.mov", has_display_transform=True)
    bundle = AnalysisBundle(
        sessions=(),
        videos=(copyable, rotated),
        matches=(
            AudioMatch(copyable.path, 5, MatchStatus.MATCHED),
            AudioMatch(rotated.path, 5, MatchStatus.MATCHED),
        ),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(video_dir), "--dry-run", "--video-mode", "copy"])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    copied, rejected = payload["matches"]
    assert exit_code == 2
    pipeline.process.assert_not_called()
    assert copied["output"] == "/video/replace/copy.mp4"
    assert copied["video_processing"]["method"] == "copy"
    assert rejected["status"] == "error"
    assert rejected["output"] is None
    assert rejected["video_processing"] == {
        "requested_mode": "copy",
        "method": None,
        "reason_code": "rotation_required",
        "reason": "원본 영상에 화면 회전 또는 반전 적용이 필요합니다.",
    }
    assert "[영상 처리] rotated.mov | 방식: 복사 불가" in captured.err


def test_메인_모의_실행은_자동_판정에서_복사할_수_없는_영상을_재인코딩으로_보고한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rotated = _copyable_video(Path("/video/rotated.mov"), has_display_transform=True)
    bundle = AnalysisBundle(
        sessions=(),
        videos=(rotated,),
        matches=(AudioMatch(rotated.path, 5, MatchStatus.MATCHED),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", "/video", "--dry-run"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["matches"][0]["output"] == "/video/replace/rotated.mp4"
    assert payload["matches"][0]["video_processing"]["method"] == "encode"
    assert payload["matches"][0]["video_processing"]["reason_code"] == "rotation_required"


def test_메인_모의_실행은_배치의_원본과_같은_파일이_되는_출력을_오류로_보고한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mov = tmp_path / "clip.mov"
    mp4 = tmp_path / "clip.mp4"
    mov.write_bytes(b"mov")
    mp4.write_bytes(b"mp4")
    videos = (_copyable_video(mov), _copyable_video(mp4))
    bundle = AnalysisBundle(
        sessions=(),
        videos=videos,
        matches=tuple(AudioMatch(video.path, 5, MatchStatus.MATCHED) for video in videos),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--dry-run", "--output-dir", str(tmp_path), "--overwrite"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert [match["status"] for match in payload["matches"]] == ["error", "error"]
    assert [match["output"] for match in payload["matches"]] == [None, None]
    assert {match["reason"] for match in payload["matches"]} == {"출력 경로는 원본 영상을 덮어쓸 수 없습니다."}


def test_메인_모의_실행은_출력_이름이_겹치는_영상을_모두_오류로_보고한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    videos = tuple(_copyable_video(Path("/video") / name) for name in ("clip.mov", "CLIP.MTS", "other.mov"))
    bundle = AnalysisBundle(
        sessions=(),
        videos=videos,
        matches=tuple(AudioMatch(video.path, 5, MatchStatus.MATCHED) for video in videos),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", "/video", "--dry-run"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert [match["status"] for match in payload["matches"]] == ["error", "error", "matched"]
    assert [match["output"] for match in payload["matches"]] == [None, None, "/video/replace/other.mp4"]
    assert {match["reason"] for match in payload["matches"][:2]} == {"같은 배치의 다른 영상과 출력 경로가 겹칩니다."}
    assert [match["video_processing"]["method"] for match in payload["matches"]] == ["copy"] * 3


def test_메인_모의_실행은_출력_경로의_폴더를_오류로_보고한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_dir = tmp_path / "output"
    (output_dir / "clip.mp4").mkdir(parents=True)
    video = _copyable_video(tmp_path / "clip.mov")
    bundle = AnalysisBundle(sessions=(), videos=(video,), matches=(AudioMatch(video.path, 5, MatchStatus.MATCHED),))
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--dry-run", "--output-dir", str(output_dir), "--overwrite"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["matches"][0]["status"] == "error"
    assert payload["matches"][0]["reason"] == "출력 경로에 같은 이름의 폴더가 있습니다."


def test_메인_처리는_파일인_출력_폴더의_기본_리포트_경로를_분석_전에_거부한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    video_dir, audio_dir, _, _ = _source_media(tmp_path)
    output_dir = tmp_path / "out"
    output_dir.write_bytes(b"file")
    pipeline = MagicMock()

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(video_dir), "--audio-dir", str(audio_dir), "--output-dir", str(output_dir)])

    assert exit_code == 1
    assert "default process report path must be a file path" in capsys.readouterr().err
    pipeline.analyze.assert_not_called()
    assert output_dir.read_bytes() == b"file"


def test_메인_모의_실행은_파일인_출력_폴더를_렌더_대상_영상의_오류로_보고한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_dir = tmp_path / "out"
    output_dir.write_bytes(b"file")
    video = _copyable_video(tmp_path / "clip.mov")
    bundle = AnalysisBundle(sessions=(), videos=(video,), matches=(AudioMatch(video.path, 5, MatchStatus.MATCHED),))
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--dry-run", "--output-dir", str(output_dir)])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["matches"][0]["status"] == "error"
    assert payload["matches"][0]["reason"] == "출력 폴더 경로에 폴더가 아닌 파일이 있습니다."


def test_메인_모의_실행은_레코더_오디오와_같은_파일이_되는_출력을_오류로_보고한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    recorded = output_dir / "clip.mp4"
    recorded.write_bytes(b"recorder audio")
    chunk = tmp_path / "audio" / "REC001.WAV"
    chunk.parent.mkdir()
    chunk.symlink_to(recorded)
    video = _copyable_video(tmp_path / "clip.mov")
    session = RecordingSession("session-001", (AudioChunk(chunk, 30, 48_000, 2, "pcm_s24le", None),))
    bundle = AnalysisBundle(
        sessions=(session,),
        videos=(video,),
        matches=(AudioMatch(video.path, 5, MatchStatus.MATCHED, session_id=session.id, external_start_seconds=3),),
    )
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--dry-run", "--output-dir", str(output_dir), "--overwrite"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["matches"][0]["status"] == "error"
    assert payload["matches"][0]["reason"] == "출력 경로는 원본 레코더 오디오를 덮어쓸 수 없습니다."
    assert recorded.read_bytes() == b"recorder audio"


def test_메인_모의_실행은_분석_뒤_원본_폴더에_추가된_영상을_덮어쓸_출력을_오류로_보고한다(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mov = tmp_path / "clip.mov"
    mov.write_bytes(b"mov")
    (tmp_path / "clip.mp4").write_bytes(b"added")
    video = _copyable_video(mov)
    bundle = AnalysisBundle(sessions=(), videos=(video,), matches=(AudioMatch(mov, 5, MatchStatus.MATCHED),))
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", str(tmp_path), "--dry-run", "--output-dir", str(tmp_path), "--overwrite"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["matches"][0]["status"] == "error"
    assert payload["matches"][0]["reason"] == "출력 경로는 원본 영상을 덮어쓸 수 없습니다."


def test_메인_모의_실행은_영상_메타데이터가_없는_매칭을_처리와_같은_오류로_보고한다(
    capsys: pytest.CaptureFixture[str],
) -> None:
    bundle = AnalysisBundle(sessions=(), videos=(), matches=(AudioMatch(Path("clip.mov"), 5, MatchStatus.MATCHED),))
    pipeline = MagicMock()
    pipeline.analyze.return_value = bundle

    with patch("recordersync.cli.RecorderSyncPipeline", return_value=pipeline):
        exit_code = main(["process", "/video", "--dry-run"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert payload["matches"][0]["status"] == "error"
    assert payload["matches"][0]["output"] is None
    assert payload["matches"][0]["reason"] == "매칭 결과에 렌더 메타데이터가 없습니다."

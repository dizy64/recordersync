# JSON 리포트 계약

## 버전 정책

현재 `version`은 `5`다. v2는 `partial` 상태와 다중 `segments`, `coverage_ratio`를 추가했고, v3는 auto mix의 `mix_recommendation`을, v4는 process 결과의 `video_processing`과 분석 재사용 입력의 영상 스트림 메타데이터를, v5는 분석 재사용 입력 영상의 `audio_start_seconds`를 추가한다. 스키마가 알 수 없는 필드를 거부하므로 새 필드를 추가할 때도 REPORT_VERSION을 올리고 스키마 파일을 새 버전으로 교체한다.

기계 판독 가능한 현재 Draft 2020-12 스키마는 [recordersync-report-v5.schema.json](../../schemas/recordersync-report-v5.schema.json)이다. wheel에는 `recordersync/schemas/recordersync-report-v5.schema.json` 경로로도 포함된다. 스키마는 필수 필드, 타입, enum, null 가능성, 수치 범위와 알 수 없는 필드를 검증한다. summary 합계, 구간 정렬·겹침, 세션 참조, 입력 파일 지문 같은 교차 필드·파일 시스템 불변식은 각각 도메인 모델과 `process --analysis-report` 런타임 검증의 책임이다.

`main`과 wheel에는 현재 버전의 스키마만 둔다. 이전 버전으로 만든 리포트는 그 리포트를 만든 릴리스 태그의 스키마로 검증한다. 이전 스키마의 `$id`가 가리키는 `main` 주소는 더 이상 열리지 않으므로 아래 태그 주소를 사용한다.

| 리포트 버전 | 만든 릴리스 | 스키마 |
|---|---|---|
| `4` | 0.5.0 | [v0.5.0의 v4 스키마](https://github.com/dizy64/recordersync/blob/v0.5.0/schemas/recordersync-report-v4.schema.json) |
| `3` | 없음. 0.5.0 이전의 `main`을 직접 설치한 경우만 해당 | [v0.5.0의 v3 스키마](https://github.com/dizy64/recordersync/blob/v0.5.0/schemas/recordersync-report-v3.schema.json) |
| `2` | 0.4.0–0.4.2 | [v0.4.2의 v2 스키마](https://github.com/dizy64/recordersync/blob/v0.4.2/schemas/recordersync-report-v2.schema.json) |

JSON 키와 `status` 값은 번역하지 않는다. `reason`, `recommendation_reason`, `video_processing.reason`만 `language`에 따라 한국어 또는 영어로 직렬화한다. CLI 기본값은 `ko`이며 `--report-language en`으로 바꿀 수 있다. 소비자는 표시 문구로 분기하지 말고 `status`, `recommended_mode`, `video_processing.method`·`reason_code`, 수치 필드를 사용한다.

`analyze`의 기본 stdout은 사람용 목록이다. 기존 JSON 계약이 필요한 소비자는 `analyze --json`을 사용한다. `--report`가 있으면 화면 형식과 무관하게 JSON 파일을 쓰며, `process`는 stdout에 JSON을 출력하고 별도 경로가 없으면 output dir의 `recordersync-report.json`에도 쓴다.

리포트 경로에는 영상·오디오 확장자를 쓸 수 없고, 원본 폴더의 영상·레코더 오디오와 같은 파일(하드 링크·심볼릭 링크 포함)을 가리킬 수 없다. 일반 파일 리포트 경로는 `.json` 확장자(대소문자 무시)만 쓸 수 있다. 분석·처리 리포트 모두 같은 폴더의 임시 파일을 완성한 뒤 원자 교체하므로, 쓰기 도중 예외가 나도 기존 리포트가 반쯤 쓰인 채 남지 않는다. 전원 손실까지 대비한 fsync는 하지 않는다. FIFO·소켓·터미널·`/dev/null`만 원자 교체할 수 없으므로 직접 쓴다. 리포트를 만들거나 교체할 폴더에 쓸 수 없거나 경로가 그 밖의 장치이면 분석 전에 종료 코드 1로 거부한다. 분석 리포트는 process의 기본 리포트 경로 `<output dir>/recordersync-report.json`에 저장할 수 없다.

사람용 목록은 안정적인 API 스키마가 아니다. 자동화는 표시 문구를 파싱하지 말고 반드시 `--json` 또는 `--report` 파일과 아래 버전 계약을 사용한다.

개발 환경에서 리포트를 검증하는 예시는 다음과 같다.

```bash
uv run python - <<'PY'
import json
from pathlib import Path

from jsonschema import Draft202012Validator

schema = json.loads(Path("schemas/recordersync-report-v5.schema.json").read_text(encoding="utf-8"))
report = json.loads(Path("recordersync-report.json").read_text(encoding="utf-8"))
Draft202012Validator(schema).validate(report)
PY
```

## 최상위 필드

| 필드 | 타입 | 의미 |
|---|---|---|
| `version` | integer | 스키마 버전 |
| `language` | string | `reason` 언어: `ko` 또는 `en` |
| `created_at` | ISO 8601 string | UTC 리포트 생성 시각 |
| `summary` | object | `total`, `matched`, `partial`, `unmatched`, `ambiguous`, `error` 개수 |
| `audio_sessions` | array | 자동 구성된 녹음 세션 |
| `matches` | array | 입력 영상 순서의 매칭·렌더 결과 |
| `recommended_command` | string[]/null | analyze에서 권장하는 배치 `process` argv. 처리 보류면 null |
| `analysis_inputs` | object/생략 | analyze `--report` 파일의 검증 가능한 재사용 입력. stdout과 process 리포트에서는 생략 |

`recommended_command`는 `analyze --json`과 analyze의 `--report`에만 포함한다. 안전한 부분 일치가 하나라도 있으면 `--mode fallback`, `--recommended-only`, 보수적인 `--min-partial-seconds`를 포함하고, 전체 일치만 있으면 기본 replace 명령을 제공한다. `--recommended-only`는 같은 배치의 추천 기준 미달 partial을 렌더 대상에서 제외한다. `process` 리포트에는 이미 실행한 명령을 다시 권장하지 않으므로 이 필드를 포함하지 않는다.

## analysis_inputs

`analyze --report PATH`로 파일에 저장할 때만 포함한다. `version`은 리포트 버전과 별개인 실행 계획 버전이며 현재 `4`다. 오디오 세션·영상의 절대 경로, size, mtime, probe 메타데이터, 영상 오디오 채널 수와 번역 전 매칭 결과를 포함한다. v3는 `--video-mode` 판정에 필요한 영상의 `container_format`, `video_codec`, `video_codec_tag`, `has_display_transform`, `color_primaries`, `color_space`를 필수로 추가했다. `has_display_transform`은 회전·반전 display matrix나 0도가 아니거나 해석할 수 없는 rotate 태그가 있는지를 나타낸다. v4는 카메라 오디오 첫 샘플이 입력 컨테이너 시작보다 늦은 초인 `audio_start_seconds`를 필수로 추가했다. 오디오가 없거나 시작 시각을 알 수 없는 원본은 0이며, 영상의 `duration_seconds`(컨테이너 길이) 이상인 값은 잘못된 메타데이터로 거부한다. `process --analysis-report PATH`는 모든 입력 지문과 요청한 `VIDEO_DIR`를 검증한 뒤 재분석 없이 렌더한다.

입력이 없거나 바뀌었거나 계획 버전이 다르면 재사용을 거부한다. 지문은 path·size·mtime만 확인하고 probe 메타데이터와 매칭 결과는 다시 계산하지 않으므로, 분석 리포트는 사용자가 직접 만든 신뢰 입력으로 다룬다. 계획 버전 3 이하로 저장한 이전 분석 리포트에는 영상 스트림 메타데이터나 카메라 오디오 시작 시각이 없으므로 `analyze --report`를 다시 실행해야 한다. 자동 재분석 폴백은 stale 결과를 사용자가 눈치채지 못하게 만들 수 있으므로 제공하지 않는다. 분석 리포트와 처리 결과 리포트를 같은 파일로 지정할 수도 없다. 대소문자만 다른 경로와 하드 링크도 같은 파일로 본다.

`process --analysis-report`는 배포 wheel에 포함된 v5 JSON Schema로 전체 문서와 `analysis_inputs`의 필드 집합·필수값·수치 범위·RFC 3339 `date-time` 형식을 먼저 검증한다. unknown 필드나 유한하지 않은 JSON 수치는 거부하며, 스키마 검증 후 실제 파일의 path·size·mtime 지문을 확인한다.

## audio_sessions

| 필드 | 타입 | 의미 |
|---|---|---|
| `id` | string | 실행 내 결정적 세션 ID, 예: `session-001` |
| `duration_seconds` | number | 조각 duration 합계 |
| `chunks` | string[] | 세션에 포함된 오디오 경로 순서 |

세션 ID는 실행 범위 안에서만 사용한다. 파일 추가·정렬 변경 후 영구 식별자로 저장하지 않는다.

## matches

| 필드 | 타입/null | 의미 |
|---|---|---|
| `video` | string | 입력 영상 경로 |
| `status` | string | `matched`, `partial`, `unmatched`, `ambiguous`, `error` |
| `session_id` | string/null | 전체 일치 또는 모든 부분 구간이 같은 녹음 세션. 다중 세션이면 null |
| `external_start_seconds` | number/null | 전체 일치 시작점. 부분 일치는 첫 승인 구간 시작점 |
| `duration_seconds` | number | 영상 duration |
| `tempo_ratio` | number | FFmpeg `atempo`에 전달할 drift 비율 |
| `correlation` | number | 최고 NCC peak |
| `peak_margin` | number | 최고와 차순위 peak 차이 |
| `confidence` | number | 상관도·유일성을 결합한 0~1 점수 |
| `coverage_ratio` | number | 영상 길이 중 승인된 외부 녹음 구간의 0~1 비율 |
| `segments` | array | 승인된 구간. 영상 시간순이며 서로 겹치지 않음 |
| `reason` | string/null | 선택한 언어의 승인 거부·오류 설명 |
| `output` | string/null | 성공한 결과 또는 dry-run 예상 경로 |
| `recommended_mode` | string/null | 권장 렌더 모드: `replace`, `fallback`, 또는 처리 보류 null |
| `recommendation_reason` | string | 선택한 언어의 추천 또는 처리 보류 사유 |
| `recommended_options` | object | 보수적인 권장 실행에 필요한 추가 CLI 옵션. 현재 `min_partial_seconds` 가능 |
| `audio_levels` | object/생략 | 음량 안전 모드의 정책, 입력 측정, static gain 판정, 최종 AAC 검증 |
| `mix_recommendation` | object/생략 | auto mix의 두 원본 측정값, 추천 component 정책, 추천·적용·오류 상태 |
| `video_processing` | object/생략 | process에서 렌더 대상인 영상의 요청 영상 모드, 실제 처리 방식, 사유 |

`external_start_seconds`와 `segments`의 영상 시각은 카메라 오디오 첫 샘플을 0초로 둔 매칭 시각이다. 카메라 오디오가 입력 컨테이너 시작보다 늦게 시작하면 렌더는 그 차이인 `audio_start_seconds`만큼 외부 녹음을 늦춰 배치한다. 이 차이는 분석 `--report`의 `analysis_inputs`에만 기록한다.

`matched`와 `partial` 분석 결과는 `output`이 null일 수 있다. 부분 일치의 실제 위치와 구간별 drift는 최상위 호환 필드가 아니라 항상 `segments`를 사용한다. `process --mode fallback --dry-run`은 렌더하지 않아도 부분 일치에 예상 output을 넣는다. `error`의 duration은 probe 단계 실패 시 0일 수 있다. v1 소비자는 새 상태를 알 수 없으므로 v2를 명시적으로 지원해야 한다.

### audio_levels

`process`에서 replace 음량 안전 옵션을 모두 지정했거나 기본/사용자 지정 mix 음량 안전을 수행한 영상에 포함하는 additive v2 필드다. 일반 분석과 안전 처리가 없는 replace/fallback 리포트에는 생략된다.

| 하위 필드 | 의미 |
|---|---|
| `policy` | `target_lufs`, `maximum_true_peak_dbtp`, `output_channel_layout`, `loudness_tolerance_lu`, 고정 `dynamics: "none"` |
| `input` | gain 전 float 렌더 구간의 channel/rate/LUFS/LRA/sample peak/true peak/duration/codec/decoder error |
| `decision` | 요청 gain, true peak가 허용하는 최대 gain, 적용 gain 또는 null, 예상 peak, 충돌량, limiter 없이 가능한 LUFS |
| `output` | 최종 AAC 재디코딩 측정값. 렌더 전 중단이면 null |
| `validation` | 전체 통과 여부와 실패 문자열 배열 |

mix의 `input.codec` 값 `float_mix`는 실제 codec 이름이 아니라 카메라와 외부 입력의 component 처리 후 합산한 32-bit float 신호를 측정했다는 내부 식별자다.

`decision.applied_gain_db`가 null이면 목표 LUFS와 true-peak ceiling이 충돌했거나 gain을 적용하지 못한 상태다. `validation.passed`가 false인 결과를 성공 파일로 취급하지 않는다. 자동화는 표시 문자열이 아니라 이 수치와 boolean을 사용한다. 입력이 EBU R128 요약을 만들기 전에 디코드 실패하면 측정값을 꾸며내지 않고 `input`과 `decision`을 null로 두며, `validation.failures`에 원문 진단을 남긴다. `passed: true`는 non-null `input`·`decision`·`output`과 빈 `failures`를, `passed: false`는 하나 이상의 실패 사유를 요구한다.

### mix_recommendation

`process --mode mix --mix-profile auto`를 사용한 영상에 포함하는 v3 필드다. `--dry-run`이면 `status`는 `recommended`, 실제 렌더와 최종 AAC 검증까지 성공하면 `applied`, 추천은 성공했지만 렌더나 최종 검증이 실패하면 `application_error`, 원본 분석이 실패하면 `error`다.

| 하위 필드 | 의미 |
|---|---|
| `status` | `recommended`, `applied`, `application_error`, `error` |
| `camera`, `external` | 원본별 `audio`, 160Hz 이하 에너지 비중, spectral centroid, stereo correlation, Side/Mid dB. 분석하지 못한 입력은 null |
| `policy` | 카메라/외부 volume, 외부 gain dB, 외부 HPF, 합산 후 `audio_level_policy`. 분석 실패면 null |
| `reasons` | 측정값에서 gain과 HPF를 선택한 이유 |
| `failures` | FFmpeg decode, EBU R128, PCM 스펙트럼, 정책 계산, 렌더 또는 최종 검증 실패. `recommended`와 `applied`면 빈 배열 |

원본별 `audio.codec` 값 `float_analysis`는 source codec 이름이 아니라 48kHz float 경로에서 EBU R128을 측정했다는 내부 식별자다. mono의 `audio.channels`는 원본 1채널을 표시하지만 integrated loudness와 peak는 최종 stereo mix와 같은 gain 없는 dual-mono 조건으로 측정한다. 스펙트럼·stereo 지표는 같은 디코딩 신호를 8kHz float PCM으로 내려 계산하며, 120초를 넘는 입력은 시간축에 균등 배치한 12개 10초 대표 구간을 사용한다. auto는 외부 음원을 boost하지 않으므로 `policy.external_gain_db`는 0 이하이고, 성공 상태는 non-null `camera`·`external`·`policy`, 하나 이상의 `reasons`, 빈 `failures`를 요구한다.

### video_processing

`process`와 `process --dry-run`에서 렌더 대상으로 판정한 영상에 포함하는 v4 필드다. 렌더 대상이 아닌 상태와 `analyze` 리포트에서는 생략한다.

| 하위 필드 | 타입/null | 의미 |
|---|---|---|
| `requested_mode` | string | 사용자가 요청한 `--video-mode`: `auto`, `copy`, `encode` |
| `method` | string/null | 실제 영상 처리 방식: `copy`, `encode`. 복사를 요청했지만 불가능하면 null |
| `reason_code` | string | 판정 사유 식별자 |
| `reason` | string | `language`에 따른 판정 사유 표시 문구 |

`reason_code`는 `compatible_stream`, `encode_requested`와 복사 차단 사유인 `unsupported_container`, `unsupported_codec`, `rotation_required`, `hdr_conversion_required`, `unsupported_color` 중 하나다. 스키마는 다음 조합만 허용한다.

| `requested_mode` | `method` | `reason_code` |
|---|---|---|
| `auto`, `copy` | `copy` | `compatible_stream` |
| `encode` | `encode` | `encode_requested` |
| `auto` | `encode` | 복사 차단 사유 |
| `copy` | null | 복사 차단 사유 |

`method`가 null이면 해당 영상의 `status`는 `error`이고 output을 만들지 않는다. 복사 실행 중 FFmpeg가 실패해도 `method`는 `copy`로 남고 `status`가 `error`가 되며, 재인코딩으로 다시 시도하지 않는다. 여러 차단 사유가 겹치면 컨테이너, 코덱, 회전, HDR, 색 기준 순서로 첫 사유 하나만 기록한다.

## segments

| 필드 | 타입 | 의미 |
|---|---|---|
| `session_id` | string | 해당 구간이 참조하는 녹음 세션 |
| `video_start_seconds` | number | 영상 시간축의 구간 시작점 |
| `external_start_seconds` | number | 논리 녹음 세션 시간축의 시작점 |
| `duration_seconds` | number | 영상 시간축에서 승인된 구간 길이 |
| `tempo_ratio` | number | 해당 구간의 FFmpeg `atempo` drift 비율 |
| `correlation` | number | 해당 구간 최고 NCC peak |
| `peak_margin` | number | 해당 구간 최고/차순위 peak 차이 |
| `confidence` | number | 해당 구간의 0~1 신뢰도 |

구간은 `video_start_seconds` 오름차순이며 겹치지 않는다. 인접 구간 사이와 영상 앞뒤의 빈 부분은 fallback 렌더에서 카메라음을 사용한다. `matched`는 전체 영상을 덮는 한 구간을 가질 수 있고, `unmatched`, `ambiguous`, `error`의 `segments`는 빈 배열이다.

## 공개 가능한 합성 예시

아래 경로와 이름은 예시이며 실제 사용자 정보를 포함하지 않는다.

```json
{
  "version": 5,
  "language": "ko",
  "created_at": "2026-07-17T00:00:00+00:00",
  "summary": {
    "total": 2,
    "matched": 0,
    "partial": 1,
    "unmatched": 0,
    "ambiguous": 1,
    "error": 0
  },
  "audio_sessions": [
    {
      "id": "session-001",
      "duration_seconds": 7200.0,
      "chunks": ["/example/audio/REC_001.wav", "/example/audio/REC_002.wav"]
    }
  ],
  "matches": [
    {
      "video": "/example/video/clip-001.mov",
      "status": "partial",
      "session_id": "session-001",
      "external_start_seconds": 123.45,
      "duration_seconds": 60.0,
      "tempo_ratio": 1.0001,
      "correlation": 0.905,
      "peak_margin": 0.20,
      "confidence": 0.93,
      "coverage_ratio": 0.5,
      "segments": [
        {
          "session_id": "session-001",
          "video_start_seconds": 5.0,
          "external_start_seconds": 123.45,
          "duration_seconds": 15.0,
          "tempo_ratio": 1.0001,
          "correlation": 0.91,
          "peak_margin": 0.22,
          "confidence": 0.94
        },
        {
          "session_id": "session-001",
          "video_start_seconds": 35.0,
          "external_start_seconds": 153.45,
          "duration_seconds": 15.0,
          "tempo_ratio": 1.0001,
          "correlation": 0.90,
          "peak_margin": 0.20,
          "confidence": 0.92
        }
      ],
      "reason": "카메라 오디오의 일부만 외부 녹음과 일치합니다.",
      "output": "/example/video/replace/clip-001.mp4",
      "recommended_mode": "fallback",
      "recommendation_reason": "충분히 길고 넓은 부분 매칭이 확인되었습니다.",
      "recommended_options": {"min_partial_seconds": 15.0}
    },
    {
      "video": "/example/video/clip-002.mov",
      "status": "ambiguous",
      "session_id": null,
      "external_start_seconds": null,
      "duration_seconds": 45.0,
      "tempo_ratio": 1.0,
      "correlation": 0.88,
      "peak_margin": 0.01,
      "confidence": 0.71,
      "coverage_ratio": 0.0,
      "segments": [],
      "reason": "최상위 후보와 차순위 후보의 차이가 충분하지 않습니다.",
      "output": null,
      "recommended_mode": null,
      "recommendation_reason": "후보가 불분명해 자동 처리를 권장하지 않습니다.",
      "recommended_options": {}
    }
  ],
  "recommended_command": [
    "recordersync",
    "process",
    "/example/video",
    "--audio-dir",
    "/example/audio",
    "--mode",
    "fallback",
    "--recommended-only",
    "--min-partial-seconds",
    "15"
  ]
}
```

정의된 공통 사유와 오류 접두사는 번역한다. 코덱이나 FFmpeg가 반환한 알 수 없는 진단은 정보 손실을 피하기 위해 원문으로 남을 수 있다.

## 개인정보 주의

실제 리포트의 절대 경로와 파일명은 사용자 이름, 장소, 행사명 등 개인정보를 드러낼 수 있다. 비밀키가 없더라도 공개 저장소·이슈·로그 수집 시스템에 원본 리포트를 올리지 않는다. 공유가 필요하면 경로와 파일명을 합성 값으로 치환한다.

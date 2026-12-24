# recordersync

길게 녹음된 보이스레코더 파일과 카메라 영상의 내장 오디오를 비교해, 영상별로 일치하는 외부 오디오 구간을 찾고 교체하는 macOS CLI 도구입니다.

보이스레코더가 2GB 단위로 나눈 파일은 녹음 시각과 자연 파일명 순서로 정렬해 여러 녹음 세션으로 자동 구성합니다. 조각들을 거대한 중간 파일로 합치지 않고 논리 타임라인으로 분석하므로 원본을 변경하지 않습니다.

## 요구 사항

- macOS
- Python 3.14 이상
- [uv](https://docs.astral.sh/uv/)
- FFmpeg 8 이상(`ffmpeg`, `ffprobe`, VideoToolbox 지원 빌드)

```bash
brew bundle
uv sync
```

## 사용 방법

아래 명령은 저장소 체크아웃에서 실행하는 형식입니다. 전역 설치한 경우 `uv run`을 빼고 `recordersync`부터 입력합니다.

### 1. 입력 파일 준비

영상과 외부 오디오를 한 디렉터리에 두는 구성이 가장 간단합니다. 이때 `--audio-dir`를 생략합니다.

```text
~/Capture/day1/
├── IMG_0001.MOV
├── DJI_0002.MP4
└── DJI_03_20260726_215027.WAV
```

서로 다른 디렉터리에 두었다면 모든 `analyze`와 `process` 명령에 `--audio-dir ~/Recordings/day1`을 지정합니다.

### 2. 먼저 분석하고 리포트 저장

`analyze`는 미디어 파일을 만들거나 원본을 수정하지 않습니다. 파일별 매칭 상태·매칭률·실패 사유와 권장 처리 명령을 출력하며, `--report`를 지정하면 긴 분석을 처리 단계에서 반복하지 않아도 됩니다.

```bash
uv run recordersync analyze ~/Capture/day1 \
  --report ~/Capture/day1-analysis.json
```

기본 분석은 전체 일치를 먼저 확인하고 실패한 영상만 부분 구간까지 분석합니다. 전체 일치만 빠르게 확인하려면 `--full-only`, 자동화용 전체 JSON을 stdout으로 받으려면 `--json`을 사용합니다.

```bash
uv run recordersync analyze ~/Capture/day1 --full-only
uv run recordersync analyze ~/Capture/day1 --json
```

영상과 외부 오디오가 분리되어 있다면 다음처럼 실행합니다.

```bash
uv run recordersync analyze ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --report ~/Videos/day1-analysis.json
```

### 3. 권장 처리 명령 실행

사람용 분석 결과 마지막에는 현재 입력과 안전 기준을 반영한 `recordersync process` 명령이 표시됩니다. 해당 명령을 검토한 뒤 저장소 체크아웃에서는 앞에 `uv run`을 붙여 실행합니다. 저장된 입력의 경로·크기·수정 시각이 바뀌지 않았다면 `--analysis-report`가 분석 결과를 검증해 재사용합니다.

```bash
# analyze가 전체 일치 replace를 추천한 경우의 예시
uv run recordersync process ~/Capture/day1 \
  --analysis-report ~/Capture/day1-analysis.json
```

처리 가능한 결과가 없으면 추천 명령을 표시하지 않습니다. `analyze --json`과 저장된 분석 리포트에서는 셸 문자열 대신 `recommended_command` argv 배열을 제공합니다. 부분 일치가 섞인 추천 명령에는 `--recommended-only`가 포함되어 기준에 미달한 부분 매칭을 자동으로 제외합니다.

### 4. 처리 방식 직접 선택

| 목적 | 옵션 | 동작 |
|---|---|---|
| 외부 오디오로 전체 교체 | `--mode replace` 또는 생략 | 전체 매칭이 승인된 영상만 교체 |
| 카메라 공간감과 외부 오디오 혼합 | `--mode mix` | 카메라 stereo를 유지하면서 외부 오디오를 보강 |
| 실제 음원을 측정해 혼합값 추천 | `--mode mix --mix-profile auto` | 장비명이 아닌 LUFS·peak·스펙트럼을 기준으로 영상별 정책 결정 |
| 일치하는 일부 구간만 교체 | `--mode fallback` | 불일치 구간에는 카메라 오디오 유지 |

#### 전체 교체

`replace`는 기본 모드입니다. 매칭이 확실한 영상만 `VIDEO_DIR/replace`에 만들며 원본은 수정하지 않습니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1
```

피크와 평균 음량까지 검증하려면 네 가지 음량 안전 옵션을 모두 명시합니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --target-lufs -16 \
  --max-true-peak-dbtp -1 \
  --output-channel-layout stereo \
  --loudness-tolerance-lu 0.5
```

RecorderSync는 실제로 사용할 외부 오디오 구간을 32-bit float 처리 경로에서 EBU R128로 측정하고, 목표 LUFS에 필요한 static gain과 true-peak 한계가 허용하는 gain을 비교합니다. 두 값이 충돌하면 limiter나 compressor를 자동 적용하지 않고 해당 영상의 렌더를 중단합니다. 충돌하지 않으면 static gain만 적용한 뒤 최종 AAC를 다시 디코딩해 LUFS, true peak, 채널 수, 48kHz, 길이, codec, decoder error를 검증하고 모두 통과한 파일만 최종 경로에 게시합니다.

`preserve`는 레코더 채널을 유지합니다. mono 입력을 `stereo`로 출력할 때는 추가 gain 없이 동일 신호를 좌우에 복사하며, stereo 입력을 `mono`로 합치는 작업은 사용자가 `--output-channel-layout mono`를 명시한 경우에만 수행합니다. `replace` 음량 안전은 `--external-audio-volume`의 비기본값과 함께 사용할 수 없고, mix 음량 안전은 stereo 출력만 지원합니다. 명시적 음량 안전 옵션은 `--dry-run`과 함께 사용할 수 없습니다. 측정값, gain 결정, 최종 검증은 JSON의 영상별 `audio_levels`와 stderr의 `[음량 검증]` 요약에 남습니다.

#### 카메라와 외부 오디오 혼합

보수적인 고정 프리셋은 카메라 `1.0`, 외부 오디오 `-12dB` 상당, 외부 HP80을 적용하고 합산 결과를 `-16 LUFS / -1 dBTP / stereo`로 검증합니다. 낮은 신뢰도의 매칭이 자동으로 mix로 전환되지는 않습니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --mode mix
```

실제 카메라와 외부 원본의 음량·peak·스펙트럼을 측정해 영상별 추천값을 먼저 확인하려면 auto dry-run을 사용합니다. 이 명령은 출력 영상을 만들지 않고 예상 `output` 경로와 `mix_recommendation`을 JSON으로 보고합니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --mode mix \
  --mix-profile auto \
  --dry-run
```

추천을 확인한 뒤 같은 정책으로 렌더하려면 `--dry-run`만 제거합니다. auto는 카메라를 1.0으로 유지하고 외부 integrated loudness를 카메라보다 12 LU 낮추되, 외부 true peak에 카메라 대비 3 dB 여유가 더 필요하면 더 큰 감쇠를 선택합니다. mono 입력의 loudness는 최종 stereo mix와 같은 gain 없는 dual-mono 조건으로 측정합니다. 외부 음원은 자동 증폭하지 않으며, 저역 비중이 카메라보다 0.08 이상 높고 spectral centroid가 150Hz 이상 낮을 때만 HP100을 제안하고 그 외에는 HP80을 유지합니다. 120초를 넘는 입력은 전체 LUFS·peak를 계속 측정하되 스펙트럼 지표만 시간축에 균등 배치한 12개 10초 대표 구간으로 계산해 메모리 사용량을 제한합니다. 장비명으로 분기하거나 limiter, compressor, noise suppression, AGC를 적용하지 않습니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --mode mix \
  --mix-profile auto
```

직접 비율을 정하려면 두 볼륨을 0.0~1.0 범위에서 지정합니다. 아래 예시는 카메라 오디오를 `-12dB` 상당으로 낮추고 외부 오디오를 주 음원으로 사용하며 외부 오디오의 high-pass filter를 해제합니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --mode mix \
  --camera-audio-volume 0.25 \
  --external-audio-volume 1.0 \
  --external-highpass-hz 0
```

#### 부분 구간 교체

레코더가 중간에 멈췄거나 영상과 녹음 길이가 다르면 `fallback`을 사용합니다. 일치하는 구간은 외부 오디오로 교체하고 영상 앞뒤와 중간의 불일치 구간은 카메라 오디오를 유지합니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --mode fallback \
  --recommended-only
```

fallback의 기본 카메라/외부 음량은 각각 1.0이며 경계를 기본 50ms crossfade로 연결합니다. `--camera-audio-volume`과 `--external-audio-volume`으로 비율을 바꿀 수 있습니다. 후보가 애매하거나 최소 길이보다 짧은 구간은 외부 오디오를 사용하지 않습니다.

#### 영상 처리 방식

오디오만 바꾸는 작업이므로 기본 `--video-mode auto`는 호환되는 원본 영상 스트림을 재인코딩 없이 복사합니다. 화질 손실과 인코딩 시간이 없고 영상 bitrate는 원본과 같습니다. 다음 조건을 모두 만족할 때만 복사하고, 하나라도 어긋나면 기존처럼 HEVC 10-bit로 재인코딩합니다.

- 원본 컨테이너가 MOV 또는 MP4
- 영상 코덱이 `hvc1` 태그의 HEVC 또는 `avc1` 태그의 H.264
- 화면 회전·반전 메타데이터(display matrix)가 없음
- HDR(HLG, PQ) 전달 특성이 아님
- 색 기준(primaries)과 matrix가 BT.709이거나 지정되지 않음

| 옵션 | 동작 |
|---|---|
| `--video-mode auto` 또는 생략 | 호환되면 원본 복사, 아니면 HEVC 10-bit 50Mbps 재인코딩 |
| `--video-mode copy` | 원본 복사만 허용. 복사할 수 없는 영상은 `error`로 기록하고 출력하지 않음 |
| `--video-mode encode` | 항상 HEVC 10-bit 50Mbps BT.709 SDR로 재인코딩 |

복사는 원본의 해상도, 프레임 타임스탬프, 색 범위(full/limited)를 그대로 유지합니다. 서로 다른 카메라 출력의 코덱, 10-bit 화소 형식, BT.709 limited range를 맞추려면 `--video-mode encode`를 지정합니다. 해상도와 프레임 레이트는 어느 모드에서도 바꾸지 않습니다. 복사 중 FFmpeg가 실패하면 재인코딩으로 다시 시도하지 않고 해당 영상을 `error`로 기록합니다. 영상별 판정은 stderr의 `[영상 처리]` 요약과 JSON의 `video_processing`에 남습니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --video-mode encode
```

### 5. 결과 확인

기본 출력 위치는 `VIDEO_DIR/replace`이고 기본 리포트는 그 안의 `recordersync-report.json`입니다. 기존 출력은 `--overwrite` 없이는 덮어쓰지 않으며, 출력 경로가 원본 영상·레코더 오디오와 같은 파일이거나 원본 폴더에 이미 있는 영상이면 항상 거부합니다.

```text
~/Capture/day1/replace/
├── IMG_0001.mp4
├── DJI_0002.mp4
└── recordersync-report.json
```

출력과 리포트 위치를 직접 정할 수도 있습니다.

```bash
uv run recordersync process ~/Videos/day1 \
  --audio-dir ~/Recordings/day1 \
  --output-dir ~/Videos/day1/final-audio \
  --report ~/Videos/day1/match-report.json
```

## 동작 방식

1. 오디오 파일을 `creation_time` → macOS 생성 시각 → 수정 시각 → 자연 파일명 순서로 정렬합니다.
2. 앞 조각의 예상 종료와 다음 조각 시작 사이에 기본 10초를 넘는 양수 공백이 있거나 스트림 규격이 바뀌면 새 녹음 세션으로 분리합니다.
3. FFmpeg로 8kHz mono PCM을 추출하고 6대역 log-energy 특징을 만듭니다.
4. FFT 기반 normalized cross-correlation으로 후보 구간을 찾고, 시작·끝 특징으로 offset과 recorder clock drift를 보정합니다.
5. confidence 0.75 이상이고 차순위 peak와 0.05 이상 차이 나는 결과만 승인합니다.
6. 전체 매칭이 실패한 영상은 기본적으로 5초 창을 검증하고 연속된 창을 구간으로 묶습니다. 중간 단절이나 다른 녹음 세션 재시작은 별도 구간으로 유지합니다.
7. 전체 일치는 `replace`, 안전 기준을 추가로 통과한 부분 일치는 `fallback`을 추천합니다. 추천은 안내일 뿐 처리 모드를 자동으로 선택하거나 영상을 생성하지 않습니다.
8. 승인된 영상은 AAC MP4로 출력합니다. 호환되는 원본 영상 스트림은 재인코딩 없이 복사하고, 그 외에는 원본 표시 해상도, 가로·세로 방향, 프레임 타임스탬프를 유지한 HEVC 10-bit로 인코딩합니다. 스마트폰 회전 메타데이터는 인코딩 시 화면 방향으로 적용하며 VFR도 보존합니다.

기본 출력 이름은 `replace/<원본명>.mp4`입니다. 접두사·접미사가 필요할 때만 `--output-prefix`와 `--output-suffix`를 지정합니다. 기존 출력은 `--overwrite` 없이는 덮어쓰지 않으며, 출력 경로가 원본 영상과 같은 파일이거나 원본 폴더에 이미 있는 영상이면 overwrite 여부와 관계없이 거부합니다. 같은 폴더의 `clip.mov` 출력이 원본 `clip.mp4`를 가리키는 경우, 대소문자만 다른 경로, 분석 리포트를 만든 뒤 원본 폴더에 추가된 영상, 이전 실행이 원본 폴더에 남긴 출력도 포함합니다. `clip.mov`와 `clip.m4v`처럼 같은 출력 이름이 되는 영상은 어느 것도 렌더하지 않고 모두 오류로 남깁니다. `--report`에는 영상·오디오 확장자를 쓸 수 없고, 원본 영상·레코더 오디오와 같은 파일을 가리키는 링크도 분석 전에 거부합니다.

### 매칭 상태

| 상태 | 의미 | 기본 추천 | process 출력 가능 여부 |
|---|---|---|---|
| `matched` | 신뢰도와 peak 유일성 기준 통과 | `replace` | 예 |
| `partial` | 영상 일부에 하나 이상의 신뢰 가능한 구간 | 안전 기준 통과 시 `fallback` | `--mode fallback`에서만 예 |
| `unmatched` | 상관도 또는 confidence 부족 | 처리 보류 | 아니요 |
| `ambiguous` | 비슷한 후보가 둘 이상 존재 | 처리 보류 | 아니요 |
| `error` | 오디오 스트림 없음, probe/렌더 실패 등 | 처리 보류 | 아니요 |

부분 일치의 자동 추천은 confidence 0.75, peak margin 0.05, 영상 커버리지 10% 이상이고, 영상 길이의 25% 또는 30초 중 짧은 값 이상인 연속 일치 구간이 있을 때만 `fallback`입니다. 짧고 분산된 반복음 오탐은 `partial`이어도 처리 보류로 표시합니다.

종료 코드는 전체 성공 `0`, 일부 미매칭·애매함·오류 `2`, 입력이나 세션 분석의 치명적 실패 `1`입니다. 잘못된 인자도 `2`로 끝나지만 이때는 분석을 시작하지 않고 JSON과 리포트를 쓰지 않습니다. 리포트 경로가 폴더이거나 쓸 수 없는 폴더·지원하지 않는 장치에 있거나 원본·입력 분석 리포트와 겹치거나, `.json`이 아닌 이름의 일반 파일이면 분석 전에 `1`로 끝납니다. fallback process에서 렌더된 `partial`은 성공에 포함되지만 analyze의 부분 진단은 종료 코드 2입니다. `process`는 기본적으로 출력 디렉터리에 `recordersync-report.json`을 저장합니다.

선택된 오디오·영상 파일과 오디오 분석/영상 매칭/렌더 진행률은 표준 오류에 표시합니다. `analyze`의 기본 stdout은 사람용 목록이며 `--json`을 지정하면 기존 전체 JSON으로 바뀝니다. `process` stdout과 `--report` 파일은 계속 JSON을 사용합니다.

## 주요 옵션

```text
--audio-dir DIR               레코더 오디오 디렉터리(기본: VIDEO_DIR)
--output-dir DIR              출력 디렉터리(기본: VIDEO_DIR/replace)
--output-prefix TEXT          출력 파일명 앞에 붙일 문자열(기본: 없음)
--output-suffix TEXT          출력 파일명 뒤에 붙일 문자열(기본: 없음)
--report PATH                 JSON 리포트 저장 경로(일반 파일은 .json 확장자만 허용, 원본 미디어를 가리키는 경로는 거부)
--report-language ko|en       리포트 사유 언어(기본: ko)
--json                        analyze 전체 JSON을 stdout에 출력
--partial                     기본 부분 구간 분석을 명시적으로 유지(호환 옵션)
--full-only                   analyze에서 부분 탐색을 생략
--min-confidence 0.75         최소 종합 신뢰도
--min-peak-margin 0.05        최고/차순위 상관 peak 최소 차이
--min-partial-seconds 5       승인할 최소 연속 부분 구간 길이
--session-gap-seconds 10      새 녹음 세션으로 나눌 시간 공백
--mode replace|mix|fallback   전체 교체, 혼합, 부분 구간 폴백
--mix-profile PROFILE         conservative 고정값 또는 auto 측정 기반 추천·적용
--video-mode auto|copy|encode 호환 원본 복사, 복사 강제, 재인코딩(기본: auto)
--recommended-only            fallback에서 추천 기준을 통과한 부분 매칭만 출력
--analysis-report PATH        저장한 분석 결과를 검증해 재분석 없이 처리
--camera-audio-volume NUMBER  카메라 음량(기본: mix/fallback 1.0)
--external-audio-volume NUM   외부 음량(기본: mix -12dB 상당, 그 외 1.0)
--external-highpass-hz NUM    mix 외부 HPF(기본: 80Hz, 0은 해제)
--target-lufs NUMBER          음량 안전 모드의 목표 integrated loudness
--max-true-peak-dbtp NUMBER   음량 안전 모드의 최대 true peak
--output-channel-layout MODE  preserve, mono, stereo 중 명시
--loudness-tolerance-lu NUM   최종 AAC integrated loudness 허용 오차
--dry-run                     일반 process 계획 또는 auto mix 추천만 출력
--overwrite                   기존 결과 덮어쓰기 허용
```

인자 없이 실행하면 대표 사용법을 표시합니다. 전체/하위 명령 도움말은 다음과 같습니다.

```bash
recordersync --help
recordersync analyze --help
recordersync process --help
```

JSON 키와 `matched` 같은 상태값은 자동화 호환성을 위해 영어로 고정되며, 사람이 읽는 `reason`과 `recommendation_reason`은 기본 한국어 또는 `--report-language en`의 영어로 출력됩니다. 상세 분석 JSON은 `analyze --json`을 사용하며, `process`의 stdout과 `--report` 파일도 JSON 형식입니다.

JSON 리포트 v5는 v4까지의 상태별 `partial` 개수, 영상별 `coverage_ratio`, 시간순 `segments`와 처리 추천 계약을 유지합니다. 각 구간에는 세션 ID, 영상/외부 시작점, 길이, `tempo_ratio`와 신뢰도 수치가 있습니다. 음량 안전 모드를 사용한 영상에는 선택적으로 `audio_levels`가 추가되어 정책, float 입력 측정값, static gain 판정, 최종 AAC 측정값과 검증 실패 목록을 제공합니다. auto mix 영상에는 `mix_recommendation`이 추가되어 두 원본의 float 음량·저역 비중·spectral centroid·stereo 지표, 추천 component gain/HPF, 추천 또는 적용 상태를 제공합니다. v4는 process 리포트의 렌더 대상 영상에 `video_processing`을 추가해 요청한 영상 모드, 실제 복사·재인코딩 여부와 사유를 제공합니다. v5는 분석 `--report`의 재사용 입력에 카메라 오디오 시작 시각을 추가합니다. `analyze --json`과 분석 `--report`에는 배치 전체에 대한 `recommended_command`도 포함되며, 안전한 부분 일치가 하나라도 있으면 `fallback`, 전체 일치만 있으면 기본 `replace` 명령을 제안합니다. fallback 추천에는 `--recommended-only`가 포함되어 기준 미달 부분 매칭은 출력하지 않습니다. 분석 `--report` 파일에는 `analysis_inputs`가 추가되어 추천된 `process --analysis-report`에서 재사용할 수 있습니다. 영상 처리 판정과 카메라 오디오 시작 보정에 필요한 정보가 추가되었으므로 이전 버전으로 저장한 분석 리포트는 `analyze --report`로 다시 만들어야 합니다. stdout의 `analyze --json`은 실행 계획을 저장하지 않습니다.

예를 들어 `clip.mov`를 `final_clip_synced.mp4`로 만들려면 다음처럼 실행합니다.

```bash
recordersync process ~/Capture/day1 --output-prefix final_ --output-suffix _synced
```

지원 오디오: AAC, AIF/AIFF, FLAC, M4A, MP3, WAV/WAVE

지원 영상: AVI, M2TS, M4V, MKV, MOV, MP4, MTS, WebM

macOS가 exFAT 메모리 카드 등에 만드는 AppleDouble 파일(`._clip.mov`처럼 `._`로 시작하는 이름)은 확장자가 같아도 탐색하지 않습니다.

## TubeArchive 연동 지점

v1은 독립 CLI만 제공하지만 Python API는 렌더와 분리되어 있습니다.

```python
from pathlib import Path

from recordersync.api import discover_sessions, match_videos

sessions = discover_sessions(Path("~/Recordings/day1").expanduser())
matches = match_videos(video_paths, sessions)
```

`match_videos()`는 영상 하나의 probe·특징 추출·매칭 실패를 해당 영상의 `error` 결과로 반환하고 나머지 영상을 계속 분석합니다. 세션 타임라인 생성처럼 배치 전체에 공통된 선행 단계가 실패하면 예외를 그대로 전달합니다.

가장 단순한 연동은 RecorderSync가 만든 개별 MP4 목록을 TubeArchive의 기존 병합·업로드 경로에 전달하는 것입니다. 기본 `auto`는 원본 영상 스트림을 그대로 두므로 카메라마다 코덱, bitrate, 색 범위가 다를 수 있습니다. 코덱과 10-bit BT.709 limited range를 맞춘 출력이 필요하면 `--video-mode encode`를 지정합니다. 매칭 결과를 Transcoder가 직접 소비하려면 전체 매칭의 `session_id`, `external_start_seconds`, `tempo_ratio`뿐 아니라 부분 매칭의 `segments`와 각 구간의 세션 ID도 처리해야 합니다. 각 세션은 여러 레코더 조각을 concat 입력으로 다뤄야 하며, 첫 오디오 조각만 전달하면 조각 경계를 넘는 영상이 깨집니다.

## 전역 설치와 업데이트

저장소 밖에서도 `recordersync`를 직접 호출하려면 uv의 격리된 tool 환경에 설치합니다.

```bash
uv tool install --python 3.14 /absolute/path/to/recordersync
uv tool update-shell
exec zsh
recordersync --version
```

버전이 같아도 현재 로컬 소스로 강제 갱신하려면 다음을 사용합니다.

```bash
uv tool install --python 3.14 --force --reinstall /absolute/path/to/recordersync
```

GitHub main 직접 설치, editable 개발 설치, 제거 방법은 [설치·실행·운영 가이드](docs/operations/guide.md)에 정리되어 있습니다.

## 개발 및 검증

```bash
bash scripts/format.sh    # Ruff 자동 수정·포맷
bash scripts/check.sh     # lint, format, 문서 링크·버전, mypy, 단위 테스트, 감사, 복잡도, build
bash scripts/test-e2e.sh  # 실제 FFmpeg 합성 E2E
uv run python scripts/benchmark_matcher.py
uv run python scripts/benchmark_matcher.py --partial
bash scripts/install-hooks.sh
```

비즈니스 로직 테스트는 FFmpeg와 파일 I/O를 목/스텁으로 격리한 단위 테스트입니다. 별도 E2E는 임시 디렉터리에 공개 가능한 합성 미디어만 만들며 실제 CLI와 FFmpeg로 분할 오디오 매칭, 세로 해상도/FPS, 렌더와 리포트를 검증합니다.

## 릴리스

기능이 바뀌지 않는 문서, 테스트, CI, 개발 환경 변경은 버전을 올리지 않고 `main`에 바로 반영합니다. 기능 변경은 버전을 유지한 채 `release/next`에 모읍니다. **Actions → Release → Run workflow**에서 `main`을 선택해 `preview`로 다음 버전을 확인하고, 한국어 릴리스 노트를 준비한 뒤 `prepare`로 버전을 한 번 올립니다. 릴리스 PR 병합과 `main` CI 통과 후 `publish`를 실행하면 태그와 함께 검토한 노트, wheel과 소스 배포 파일이 게시됩니다. 입력값과 실패 시 복구 방법은 [릴리스 절차](docs/operations/releasing.md)를 참고하세요.

## 문서

- [제품 컨셉](docs/product/concept.md)
- [아키텍처와 알고리즘](docs/design/architecture.md)
- [개발·기여 방법](CONTRIBUTING.md)
- [테스트 전략](docs/development/testing.md)
- [설치·실행·운영](docs/operations/guide.md)
- [JSON 리포트 계약](docs/reference/report-schema.md)
- [JSON Schema v5](schemas/recordersync-report-v5.schema.json)
- [이전 JSON Schema v4](schemas/recordersync-report-v4.schema.json)
- [이전 JSON Schema v3](schemas/recordersync-report-v3.schema.json)
- [이전 JSON Schema v2](schemas/recordersync-report-v2.schema.json)
- [변경 이력](docs/project/changelog.md)
- [릴리스 절차](docs/operations/releasing.md)
- [인수인계와 다음 작업](docs/project/handoff.md)
- [보안·개인정보](SECURITY.md)

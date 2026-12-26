# 아키텍처와 알고리즘

## 전체 데이터 흐름

```mermaid
flowchart LR
    A[Audio directory] --> B[Discover and ffprobe]
    B --> C[Recording sessions]
    C --> D[Session feature timelines]
    V[Video directory] --> E[Discover and ffprobe]
    E --> F[Video features]
    D --> G[FFT normalized correlation]
    F --> G
    G --> H{Confidence policy}
    H -->|matched| I[Replace or mix render plan]
    H -->|full match fails and partial enabled| P[Window match and segment grouping]
    P -->|partial| L[Fallback render plan]
    P -->|no safe segment| R[JSON report only]
    H -->|unmatched or ambiguous| R
    I --> M{Video mode decision}
    L --> M
    M -->|compatible stream| C2[FFmpeg video stream copy]
    M -->|encode| J[FFmpeg VideoToolbox]
    M -->|copy requested but blocked| R
    J -->|failure| K[libx265 fallback]
    J --> O[Atomic MP4 publish]
    K --> O
    C2 --> O
    O --> R
```

CLI와 다른 애플리케이션은 `pipeline.py` 또는 `api.py`를 호출한다. 순수한 세션·매칭 정책은 외부 프로세스를 모르며, `media.py`와 `render.py`가 FFmpeg·미디어 파일 경계를 담당하고 `analysis_plan.py`가 분석 리포트 파일 경계를 담당한다.

## 모듈 책임

| 모듈 | 책임 | 주요 공개 경계 |
|---|---|---|
| `models.py` | 불변 도메인 모델과 상태 | `AudioChunk`, `RecordingSession`, `AudioMatch` |
| `sessions.py` | 자연 정렬과 녹음 세션 분리 | `group_recording_sessions()` |
| `matching.py` | 특징 생성, FFT NCC, confidence, drift | `SessionMatcher`, `match_video_features()` |
| `recommendation.py` | 매칭 결과의 보수적인 처리 모드 추천 | `recommend_mode()` |
| `decoding.py` | 저장 장치에 따른 동시 디코딩 수, 작업 풀과 중단, FFmpeg 출력 나눠 읽기 | `decode_executor()`, `run_streaming()` |
| `media.py` | 파일 탐색, ffprobe, PCM/특징 추출 | `FFmpegTools`, `VideoInfo` |
| `video_processing.py` | 영상 스트림 복사 가능 여부와 `--video-mode` 판정 정책 | `VideoMode`, `decide_video_processing()` |
| `audio_levels.py` | 음량 측정값, static gain 판정, 최종 출력 검증 정책 | `AudioLevelPolicy`, `decide_static_gain()`, `validate_output_metrics()` |
| `mix_analysis.py` | 두 원본의 float 음량·스펙트럼·stereo 측정과 보수적인 mix 정책 추천 | `FFmpegMixAnalyzer`, `recommend_auto_mix()` |
| `render.py` | mix 정책, 매칭의 렌더 계획 변환, concat 매니페스트, FFmpeg 명령, 원자적 출력 | `MixPolicy`, `build_render_plan()`, `RenderPlan`, `FFmpegRenderer` |
| `report.py` | 버전 있는 JSON 계약 | `MatchReport` |
| `analysis_plan.py` | 분석 입력 지문 저장·검증과 번들 복원 | `write_analysis_report()`, `load_analysis_report()` |
| `pipeline.py` | 디렉터리 단위 분석·처리 orchestration, dry-run과 공유하는 영상 처리 판정 | `RecorderSyncPipeline`, `plan_video_processing()` |
| `api.py` | TubeArchive 등 외부 소비자를 위한 얇은 API | `discover_sessions()`, `match_videos()`, `build_render_plan()` |
| `cli.py` | argparse, 출력, 종료 코드 | `main()` |

의존 방향은 CLI/API → pipeline/domain → media/render다. 매칭 도메인이 CLI나 subprocess를 import하는 역방향 의존성을 만들지 않는다.

CLI pipeline과 공개 API는 `build_render_plan()`을 공유한다. 영상 처리 방식의 기본값은 CLI와 같은 `auto`다. 호출자가 `RenderPlan`을 직접 만들면 기존 동작을 유지하도록 재인코딩이 기본이며, 복사를 지정해도 복사 조건을 만족하지 않으면 생성 단계에서 거부한다. 이 경계에서 매칭의 영상 경로와 실제 `VideoInfo.path`가 같은지 확인해 다른 영상에 매칭 결과를 적용하지 않는다. pipeline은 배치의 세션 ID 인덱스를 한 번 만들고 영상별 계획 생성에서 재사용한다.

CLI pipeline과 공개 `match_videos()`는 영상별 probe·특징 추출·매칭의 `MediaError`/`ValueError`를 해당 영상의 `error` 결과로 격리한다. 반면 세션 타임라인 생성 실패는 모든 영상에 영향을 주는 배치 선행 조건이므로 호출자에게 예외를 전달한다.

## 세션 구성

지원 오디오만 입력 디렉터리 바로 아래에서 찾고 자연 파일명 순서를 적용한다. CLI의 `--audio-dir`를 생략하면 오디오 입력 디렉터리는 `VIDEO_DIR`와 같다. 오디오와 영상 탐색은 모두 macOS가 확장 속성을 저장하지 못하는 볼륨에 만드는 AppleDouble 파일(`._<원래 이름>`)을 원본과 확장자가 같아도 미디어가 아니므로 제외한다. 사용자가 일부러 숨긴 원본일 수 있는 그 밖의 `.` 파일은 제외하지 않는다. `ffprobe` 메타데이터와 파일 시스템 시각의 우선순위는 다음과 같다.

1. format 또는 audio stream의 `creation_time`
2. macOS `st_birthtime`
3. `st_mtime`
4. 같은 시각에서는 자연 파일명

인접 조각의 sample rate, channel 수, codec이 다르면 새 세션이다. 앞 조각의 예상 종료보다 다음 조각이 `--session-gap-seconds`를 초과해 늦게 시작하면 새 세션이다. 복사 과정에서 모든 파일 시각이 같아질 수 있으므로 음수 gap은 새 세션으로 보지 않고 자연 파일명 순서를 신뢰한다.

각 조각 특징의 프레임 수는 `duration / 0.05초`에 맞춰 trim 또는 마지막 프레임 padding을 한다. 이를 생략하면 조각 경계마다 약 50ms가 누적되어 뒤쪽 클립의 offset이 틀어질 수 있다.

## 오디오 특징

FFmpeg가 첫 오디오 스트림을 8kHz mono `f32le` PCM으로 디코딩한다. 100ms frame, 50ms hop을 사용해 다음 6개 대역의 log-energy를 계산한다.

```text
80-200, 200-400, 400-800, 800-1600, 1600-3200, 3200-4000 Hz
```

각 대역은 평균 0과 표준편차 1로 정규화한다. `MultibandFeatureBuilder`는 FFmpeg 출력을 4096 frame 블록씩 받아 특징으로 바꾸고 PCM을 버린다. 블록 안에서는 512 frame씩 FFT해 디코딩 하나가 쓰는 작업 메모리를 줄인다. PCM 전체를 모으면 2시간 조각 하나에 약 550MB가 필요해 여러 조각을 동시에 디코딩할 수 없기 때문이다. 대역 평균은 항상 블록 전체에서 계산하므로 PCM을 어떻게 나눠 받아도 결과는 끝자리까지 같다. 블록 크기를 바꾸면 NumPy가 더하는 순서가 달라져 마지막 자리가 바뀔 수 있다.

### 동시 디코딩

분석은 녹음 조각을 모두 디코딩한 뒤 영상을 디코딩한다. 두 단계 모두 여러 파일을 동시에 디코딩하며, 영상은 앞선 영상을 매칭하는 동안에도 계속 디코딩한다. 결과, 진행 표시, 오류는 디코딩이 끝난 순서가 아니라 원래 파일 순서를 따른다.

동시에 디코딩하는 수는 코어의 절반이며 최대 6개다. 하드디스크는 여러 파일을 번갈아 읽으면 탐색이 늘어 하나씩 읽을 때보다 느려진다. 그래서 그 단계의 모든 파일이 있는 장치를 macOS가 SSD로 보고할 때만(`diskutil info`의 `SolidState`) 동시에 읽는다. USB 하드디스크와 네트워크 볼륨처럼 SSD로 확인되지 않은 장치에서는 파일을 원래 순서대로 하나씩 읽고, 매칭만 다음 영상의 디코딩과 겹쳐 실행한다.

오류나 Ctrl-C로 분석을 멈추면 대기 중인 파일은 시작하지 않고 실행 중인 특징 추출 FFmpeg를 끝낸다. 특징 추출은 `-nostdin`으로 실행한다. 여러 FFmpeg가 같은 터미널의 입력 설정을 바꿨다 되돌리면 분석이 끝난 뒤에도 입력한 글자가 보이지 않을 수 있기 때문이다.

FFmpeg는 읽는 도중 볼륨이 분리돼도 거기까지를 입력의 끝으로 보고 종료 코드 0으로 끝난다. 잘린 특징을 정상으로 받지 않도록, 디코딩하기 전에 파일을 열어 두고 stderr에 입력을 끝까지 읽지 못했다는 문구(`Error during demuxing`)가 있을 때만 그 파일을 끝까지 읽어 본다. 분리된 볼륨에서 열어 둔 파일은 볼륨을 다시 연결해도 읽을 수 없으므로, 잠깐 끊겼다 돌아온 경우도 오류가 된다. 녹음은 분석 전체를, 영상은 그 영상만 오류로 끝낸다. 끝까지 읽히면 원래 손상된 파일이므로 디코딩한 만큼 쓴다. 볼륨이 분리되지 않은 채 읽기 오류가 잠깐 났다가 사라지면 구분하지 못한다.

## 매칭과 confidence

각 대역은 SciPy의 FFT correlation을 사용한다. numerator만 비교하지 않고 모든 슬라이딩 구간의 합과 제곱합으로 local variance를 구해 normalized cross-correlation(NCC)을 계산한다. 이는 긴 세션의 전체 음량 분산이 특정 구간 점수를 왜곡하는 문제를 막는다.

세션 전체의 FFT와 누적합은 영상이나 부분 매칭 창마다 반복하지 않는다. `SessionMatcher`가 1/4씩 겹치는 32,768프레임 블록의 spectrum과 누적합을 한 번만 계산해 보관하고, 검색할 때는 영상 특징의 spectrum만 곱한다(overlap-save). 보관하는 값은 녹음 길이에만 비례하며 세션 프레임마다 약 160바이트, 24시간에 약 276MB다. 블록의 1/4인 약 6분 50초보다 긴 영상의 전체 검색은 보관한 값을 쓰지 않고 세션 전체를 FFT한다. 그 영상의 부분 매칭 창은 보관한 값을 쓴다.

FFT 길이가 다르면 상관 값의 끝자리 반올림이 달라질 수 있다. 매칭 결과가 바뀌지 않도록 반올림 오차의 상한으로 위치마다 하한과 상한을 구하고, 두 곡선에서 고른 최고·차순위 peak의 위치와 값이 같을 때만 그대로 쓴다. 다르면 세션 전체를 FFT해 다시 구한다.

최고 peak 주변 기본 1초를 제외한 뒤 차순위 peak를 찾는다. 영상 전체 길이를 제외하면 서로 겹치지만 실제로 다른 반복 음악 구간을 놓칠 수 있으므로 제외 반경을 늘리지 않는다.

```text
correlation_score = clamp((best_correlation + 1) / 2, 0, 1)
margin_score      = clamp(peak_margin / 0.15, 0, 1)
confidence        = 0.7 * correlation_score + 0.3 * margin_score
```

기본 승인 기준은 confidence 0.75 이상, peak margin 0.05 이상이다.

- 상관도 자체가 약하면 `unmatched`
- 강한 후보가 있지만 차순위와 구분되지 않으면 `ambiguous`
- 두 기준을 모두 통과하면 `matched`

상태 판정 순서와 수식은 공개 JSON 소비자에게 영향을 주므로 변경 시 테스트, 문서, REPORT_VERSION 호환성을 함께 검토한다.

### 부분 및 다중 구간 매칭

`analyze`는 전체 일치가 실패한 영상의 부분 매칭을 기본 수행하며 `--full-only`에서만 생략한다. `process`는 `--mode fallback`에서만 부분 매칭을 활성화한다. 전체 일치가 성공하면 부분 창을 추가 탐색하지 않고 즉시 반환한다. 부분 탐색은 영상 특징을 기본 5초 창으로 나눈다. 전체 매칭 후보나 직전 승인 창의 기대 위치 주변을 먼저 검증하고, 추적이 끊긴 창만 전체 세션에서 다시 탐색한다. 전역 재탐색으로 새 세션을 찾으면 다음 창은 그 위치에서 로컬 추적을 재개한다.

승인된 창은 다음 조건을 모두 만족할 때만 한 구간으로 합친다.

- 같은 녹음 세션을 참조한다.
- 영상 시간과 외부 시간의 진행 차이가 기본 1초 이내다.
- 서로 인접하고 영상 시간축에서 겹치지 않는다.

세션이 바뀌거나 카메라 녹화 중 레코더가 중단·재시작되면 별도 구간이 된다. 합친 길이가 `--min-partial-seconds`보다 짧은 구간은 버린다. 남은 구간이 영상을 전부 덮지 않으면 `partial`, 아무 구간도 안전하게 승인하지 못하면 기존 `unmatched` 또는 `ambiguous`다. 각 구간은 시작점과 선형 drift를 다시 정밀화한다.

### 처리 모드 추천

추천 정책은 매칭 알고리즘과 렌더 실행에서 분리된 순수 함수다. `matched`는 `replace`를 추천한다. `partial`은 confidence 0.75, peak margin 0.05, coverage 0.10을 모두 통과하고, 영상 길이의 25% 또는 30초 중 더 짧은 값 이상의 단일 연속 구간이 있을 때만 `fallback`을 추천한다. 이 추가 조건은 반복 음악에서 짧게 흩어진 창을 자동 처리 대상으로 안내하지 않기 위한 것이다. `unmatched`, `ambiguous`, `error`와 기준 미달 `partial`은 추천 모드를 null로 보고한다.

추천은 분석 결과의 안내 메타데이터이며 match 상태, 종료 코드, 렌더 허용 정책을 바꾸지 않는다. 사용자가 `process --mode ...`를 명시해야만 렌더가 시작된다. CLI dry-run과 실제 pipeline process는 `is_renderable_match()`를 함께 사용해 `matched`, fallback `partial`, `--recommended-only`의 출력 대상이 서로 달라지지 않도록 한다.

CLI는 영상별 추천을 배치 단위 명령으로 집계한다. 안전한 partial 추천이 하나라도 있으면 전체 일치 영상도 전 구간 외부음으로 처리할 수 있는 `process --mode fallback`을 추천하고, 그렇지 않고 matched만 있으면 기본 replace 명령을 추천한다. 부분 매칭의 권장 최소 연속 길이는 배치에서 가장 보수적인 최댓값과 사용자가 분석에 지정한 값 중 큰 값을 사용한다. fallback 추천에는 `--recommended-only`를 넣어 같은 배치의 기준 미달 partial은 렌더하지 않는다. 사람용 출력은 `shlex.join`으로 quoting하고 JSON은 문자열을 실행하지 않도록 argv 배열을 제공한다.

## 정밀 시작점과 clock drift

30초 미만 클립은 coarse offset을 그대로 사용한다. 긴 클립은 앞뒤 특징 창을 coarse 위치 주변 기본 ±5초에서 다시 검색한다. 두 기준점은 correlation 0.5와 peak margin 0.02를 통과해야 하며, 신뢰할 수 있는 중간 기준점이 있으면 앞뒤 선형 모델과 150ms 이내로 일치해야 한다. 앞 창과 뒤 창의 외부 span을 영상 span으로 나눈 값이 `tempo_ratio`다.

```text
tempo_ratio = external_feature_span / video_feature_span
```

FFmpeg `atempo`에 그대로 전달하므로 1보다 크면 외부 음원을 빠르게 재생한다. 동시에 녹음한 기기의 clock drift로 인정하는 안전 범위는 0.99~1.01이다. 기준점 신뢰도·중간 일관성·안전 범위 중 하나라도 충족하지 못하면 반복 음악의 다른 구간을 drift로 오인하지 않도록 시작점과 속도 보정을 적용하지 않고 coarse offset과 `tempo_ratio=1.0`을 사용한다.

## 렌더링

세션 조각은 절대 경로를 사용한 임시 concat demuxer 매니페스트로 연결한다. 상대 경로를 사용하면 임시 매니페스트 디렉터리를 기준으로 해석되므로 금지한다.

매니페스트에는 조각마다 특징 타임라인과 같은 `duration`을 적는다. 하나라도 없으면 concat demuxer가 탐색을 거부하고, FFmpeg는 경고만 남긴 채 세션 처음부터 디코딩해 긴 녹음의 렌더가 녹음 길이에 비례해 느려진다. 녹음을 읽는 모든 명령(replace·mix·fallback 렌더, 음량 안전 분석, `--mix-profile auto` 분석)은 필요한 위치보다 3초 이상 앞선 정수 초로 탐색한 뒤 필터 맨 앞의 `atrim`으로 앞부분을 버린다. MP3·AAC는 탐색 직후 첫 프레임이 처음부터 디코딩한 소리와 다르고, HE-AAC는 고역과 stereo 정보가 다음 헤더부터 돌아오기 때문이다. 정수 초를 쓰는 이유는 FFmpeg 9.0 이하의 concat demuxer가 샘플 시각과 마이크로초 사이의 반올림 오차 때문에 일부 위치로 탐색하지 못하기 때문이다. 0초부터 읽을 때는 `-ss`를 넣지 않는다. concat 입력의 `-ss 0`은 MP3 첫 프레임을 버리고 오류 즉시 중단 모드의 분석을 실패시킨다.

탐색이 거부되면 FFmpeg가 세션 처음부터 디코딩하므로 느릴 뿐 소리는 같다. FFmpeg 9.0 이하에서 AAC·MP3 녹음은 인코더 지연만큼의 시작 시각 때문에 정수 초에도 오차가 생겨 대부분 여기에 해당한다. WAV·AIFF·FLAC 녹음도 앞 조각들의 길이가 마이크로초로 나누어떨어지지 않으면 둘째 조각부터 거부될 수 있다. 길이 정보가 없는 VBR MP3처럼 `duration`이 추정값이면 영상이 조각 경계를 걸치거나 경계 뒤 4초 안에서 시작할 때 앞 조각의 추정 길이 뒤 소리가 섞일 수 있다.

### 영상 처리 방식

`build_render_plan()`은 `decide_video_processing()`으로 영상마다 복사와 재인코딩 중 하나를 정한다. 기본 `auto`는 아래 조건을 모두 만족하면 원본 첫 영상 스트림을 `-c:v copy`로 복사하고, 하나라도 어긋나면 재인코딩한다. 여러 조건이 어긋나면 컨테이너, 코덱, 회전, HDR, 색 기준 순서의 첫 사유를 기록한다.

| 조건 | 이유 |
|---|---|
| ffprobe `format_name`에 `mov`와 `mp4`가 모두 있음 | ISO BMFF 계열만 MP4로 다시 담을 때 timestamp·edit list 의미가 유지된다. TS·Matroska는 timestamp 모델이 달라 제외한다 |
| `hevc`+`hvc1` 또는 `h264`+`avc1` | 파라미터 세트가 sample entry에 있는 태그만 Apple·브라우저 재생과 다른 도구의 concat에서 안전하다. `hev1`은 제외한다 |
| display matrix 없음 | 회전·반전을 픽셀에 적용하는 현재 출력 계약은 디코딩이 필요하다. FFmpeg MOV/MP4 demuxer는 단위 행렬이 아닌 matrix만 노출하므로 각도가 0인 상하 반전도 존재 여부로 막는다 |
| transfer가 HLG·PQ가 아님 | SDR 출력 계약에는 톤 변환이 필요하다 |
| primaries·matrix가 BT.709 또는 미지정 | 출력 계약이 BT.709 SDR이므로 다른 색 기준은 복사하지 않는다. 재인코딩 경로가 실제로 변환하는 범위는 FFmpeg 버전에 따라 다르며 [인수인계](../project/handoff.md)의 알려진 한계를 따른다 |

color range는 판정에 쓰지 않는다. 복사는 full/limited range 값과 태그를 그대로 보존하므로 화면 표시가 바뀌지 않는다. 다른 카메라 출력과 range를 맞춰야 하는 소비자는 `encode`를 명시한다. `copy`는 같은 판정에서 복사할 수 없는 영상을 렌더하지 않고 `error`로 남기며, `encode`는 판정 없이 항상 재인코딩한다.

복사 명령은 `-map 0:v:0`으로 첫 영상 스트림만 고르고 `-c:v copy -tag:v <원본 태그>`만 지정한다. FFmpeg는 스트림 복사에서 유효한 원본 태그를 보통 유지하지만, 판정 근거와 같은 태그를 명시해 버전별 muxer 기본값(HEVC는 `hev1`)에 의존하지 않는다. 영상 필터, `-b:v`, `-pix_fmt`, `-fps_mode`, 색 태그는 넣지 않는다. cover image와 제조사 data track은 매핑하지 않는다. 다만 MP4 muxer는 영상 스트림의 timecode 메타데이터로 tmcd 트랙을 다시 만들 수 있으며, 이는 재인코딩 경로와 같은 동작이다. 오디오 필터와 AAC 인코딩, 음량 검증은 인코딩 경로와 같다.

### 인코딩 프로파일

| 항목 | 값 |
|---|---|
| 컨테이너 | MP4 |
| 해상도 | 회전 메타데이터 적용 후 원본 표시 해상도 |
| frame rate | 원본 프레임 타임스탬프와 VFR 보존 |
| 영상 | `hevc_videotoolbox`, 50Mbps, `p010le`, `hvc1` |
| 색공간 | BT.709 SDR, TV range |
| 오디오 | AAC 48kHz 256kbps |
| 폴백 | `libx265`, `yuv420p10le`, preset medium |

FFmpeg 기본 autorotate가 스마트폰의 display matrix를 실제 픽셀 방향에 적용한다. 렌더 필터는 `scale`, `pad`, `crop`, 배경 `overlay`를 사용하지 않으므로 1080×1920 세로 입력은 1080×1920, 3840×2160 가로 입력은 3840×2160으로 출력된다. HLG/PQ 입력은 TubeArchive와 같은 `colorspace=all=bt709:iall=bt2020:dither=fsb` 필터를 사용한다. `zscale`은 기본 Homebrew FFmpeg 구성에 없을 수 있으므로 의존하지 않는다.

고정 `-r` 대신 `-fps_mode:v passthrough`를 사용한다. 따라서 24/25/30/60fps와 스마트폰 VFR의 프레임 타임스탬프를 임의 CFR로 변환하지 않는다. 오디오의 drift 보정과 출력 길이 제한은 기존 `atempo`, `atrim` 정책을 그대로 적용한다.

### 카메라 오디오 시작 시각

특징 추출은 카메라 오디오를 첫 디코딩 샘플부터 읽으므로 매칭의 영상 0초는 카메라 오디오 첫 샘플이다. FFmpeg는 입력 시각에서 컨테이너 시작(ffprobe `format.start_time`)을 빼므로 출력 0초는 가장 먼저 시작하는 스트림이다. 카메라 오디오가 영상보다 늦게 시작하면 두 기준이 오디오 스트림 `start_time`과 컨테이너 시작의 차이인 `audio_start_seconds`만큼 어긋난다. 오디오가 먼저 시작하거나 함께 시작하면 차이는 0이다.

렌더는 외부 녹음과 mix·fallback의 카메라음을 이 차이만큼 늦춰 배치한다. 카메라 오디오 첫 샘플부터 일치한 구간은 그 앞의 출력 구간도 외부 녹음으로 채우도록 녹음을 그만큼 앞선 위치부터 읽고, 앞당길 녹음이 없으면 모자란 시간만 무음으로 시작한다. fallback의 부분 구간과 카메라음 구간은 출력 시각으로 옮겨 자른다. `atempo` 뒤에서는 `adelay`가 앞에 내보내는 무음 프레임에 시각이 없어 뒤의 `apad`·`atrim`이 이를 버리고, 디코더 뒤에서는 무음이 첫 입력 시각부터 놓여 절대 시각 자르기가 어긋나므로, 지연 뒤에는 샘플 수로 시각을 다시 매긴다. replace·mix 음량 안전 분석과 `--mix-profile auto`의 외부 녹음 분석도 같은 위치부터 읽으며, 차이가 0이면 렌더 명령은 이전과 같다. 구간 길이는 영상 컨테이너 길이 기준이라 늦춰 놓은 구간 끝이 영상 끝을 넘을 수 있고 그 부분은 출력에서 잘린다. 그래서 렌더 계획은 앞당겨 읽는 범위와 마지막 배치에서 영상 끝 뒤로 밀려 읽지 않는 범위(최대 시작 차이)를 반영한 실제 읽기 범위가 녹음 안에 있는지 검증한다. 차이가 0이면 구간 그대로의 범위를 요구한다. 이 검증은 시작 차이를 알아야 하므로 `RenderSegment`가 아니라 `RenderPlan`에서 한다. MOV·MP4에서 ffprobe 오디오 `start_time`은 edit list를 반영한 첫 디코딩 샘플의 시각(priming을 건너뛰지 않는 원본은 priming 샘플 포함)이므로 매칭과 렌더가 같은 기준을 쓰고 priming 길이를 따로 보정하지 않는다. 시작 시각을 밝히지 않는 원본은 차이를 0으로 본다. 컨테이너 길이는 오디오 끝까지 포함하므로, 카메라 오디오가 영상 스트림의 시작 시각과 길이로 구한 마지막 프레임 뒤에서 시작하면 화면에 맞출 녹음이 없다고 보고 보정 없이 그 영상을 `error`로 남긴다. 영상 스트림의 시작 시각이나 길이를 밝히지 않는 원본은 차이가 컨테이너 길이 이상일 때만 거부한다. MKV·WebM은 ffprobe가 영상 스트림 길이를 주지 않으므로 이 경우에 해당한다.

MKV·WebM을 읽는 Matroska demuxer는 ffprobe 기본 탐색 범위(5초 또는 5MB 중 먼저 닿는 쪽) 안에 첫 오디오 패킷이 없으면 오디오 시작 시각을 컨테이너 시작으로 채우거나 비워 둘 수 있다. 이 때문에 기본 probe에서 시작 차이가 0으로 나온 Matroska 영상은 FFmpeg로 첫 오디오 트랙의 첫 디코딩 프레임 시각을 확인한다. `-copyts`로 입력 시각을 보존하고 `-frames:a 1`과 `-stats_enc_pre`로 첫 프레임의 PTS를 마이크로초 단위로 받는다. 렌더와 같은 기준으로 기본 probe의 컨테이너 시작 시각을 빼고, 그 값이 없으면 0을 기준으로 한다. 첫 프레임의 시각이 없으면 시작 차이를 0으로 둔다.

탐색 범위를 넓혀 모든 스트림의 `start_time`을 다시 읽으면 다른 트랙이 늦거나 비어 있어도 상한까지 탐색할 수 있다. 패킷 시각은 코덱 지연만큼 이른 경우가 있고, 패킷 수를 고정하면 Opus pre-skip 등으로 모두 건너뛸 수 있다. 첫 프레임까지 읽는 바이트 수에는 상한이 없다. 오디오가 늦거나 비어 있으면 파일 끝까지 읽거나 30초 제한에 닿아 해당 영상이 `error`가 될 수 있다.

Matroska 영상은 CLI와 공개 Python API 모두 매칭용 특징을 추출할 때 `-map 0:a:0`으로 첫 오디오 트랙을 지정한다. 첫 프레임으로 복구한 지연을 다른 트랙의 매칭에 적용하면 그만큼 출력이 어긋날 수 있기 때문이다. 컨테이너는 ffprobe의 `format_name`으로 판별한다.

MOV·MP4 등 다른 컨테이너는 기존 매칭 결과를 보존하기 위해 특징 추출 시 FFmpeg의 자동 트랙 선택을 유지한다. 예를 들어 두 번째 기본 트랙에만 외부 녹음과 같은 소리가 있으면 첫 트랙을 강제할 때 기존 `matched`가 `unmatched`로 바뀔 수 있다. 다만 시작 보정과 mix·fallback의 카메라음은 항상 첫 트랙을 쓴다. 매칭에 다른 트랙이 선택되면 트랙 간 시작 시각이나 녹음 내용의 차이로 출력이 어긋날 수 있다. 첫 트랙 지정을 다른 컨테이너로 확대할 때는 이 불일치와 기존 매칭 결과에 미치는 영향을 함께 검증한다. 레코더 녹음은 기존 자동 선택을 유지한다.

기본 probe가 이미 양수인 차이를 보고하면 그 값을 그대로 쓰므로 첫 디코딩 샘플과의 편차는 남을 수 있다. 48kHz stereo MKV에서 오디오를 2초 늦춘 합성 사례의 경우 FFmpeg 8.0.1에서 libopus는 약 7ms, 내장 Vorbis는 21ms 일렀다. 8.0.1의 libvorbis로 만든 원본은 8.0.1과 9.1에서 모두 약 3ms 일렀다. 각 버전에서 생성하고 읽은 결과로, 인코더와 원본에 따라 달라진다.

외부 오디오는 `--external-audio-volume`을 `volume` 필터에 먼저 적용한다. `mix`의 conservative 기본은 카메라 1.0, 외부 `10^(-12/20)`, 외부 HP80이다. mono 입력은 카메라와 외부 모두 추가 gain 없이 dual-mono로 만들고 stereo 입력은 그대로 유지한 뒤 `amix normalize=0`으로 합산한다. 3채널 이상인 카메라나 외부 입력은 승인 없는 downmix를 피하기 위해 렌더 전에 거부한다. 두 볼륨과 HPF는 사용자가 덮어쓸 수 있으며, `--external-highpass-hz 0`은 HPF를 해제한다. 이 네 구성값과 최종 음량 계약은 불변 `MixPolicy`로 묶는다.

`--mix-profile auto`는 매칭된 카메라와 외부 구간을 component gain과 HPF 적용 전 독립적으로 `fltp` 디코딩한다. 48kHz float 경로의 EBU R128에서 전체 구간의 integrated loudness, LRA, sample peak, true peak를 측정하고, 같은 디코딩 결과의 8kHz float PCM에서 160Hz 이하 에너지 비중, spectral centroid, stereo correlation, Side/Mid 에너지 비를 계산한다. 120초를 넘는 입력은 8kHz branch에서 시간축에 균등 배치한 12개 10초 대표 구간만 이어 분석해 raw stereo PCM을 약 7.7MB 이하로 제한한다. 최종 stereo mix에서 mono 입력은 gain 없이 dual-mono로 배치되므로 EBU R128 branch도 같은 dual-mono 조건으로 측정하고 스펙트럼·채널 표시는 원본 mono를 유지한다. 외부 integrated loudness를 카메라보다 12 LU 낮추는 gain과 외부 true peak에 카메라 대비 3 dB 여유를 두는 gain 중 더 큰 감쇠를 선택하며 0dB보다 큰 gain은 적용하지 않는다. 외부 저역 비중이 0.08 이상 높고 centroid가 150Hz 이상 낮을 때만 HP100을 선택하고 그 외에는 HP80을 유지한다. 추천 결과도 conservative와 같은 `MixPolicy`를 반환해 이후 합산·static gain·최종 AAC 검증 경로를 그대로 사용한다.

auto dry-run은 추천을 리포트하지만 렌더하지 않고, auto 일반 실행은 추천 정책을 명시적으로 선택한 사용자의 요청에 따라 적용한다. 장비명, 제조사, 파일명으로 정책을 분기하지 않고 limiter, compressor, noise suppression, AGC를 추가하지 않는다. 측정 지표는 보수적인 component balance를 위한 기준이지 주관적인 음질 점수가 아니다.

`replace`의 opt-in 음량 안전 경로는 목표 LUFS, 최대 dBTP, 출력 채널 정책, LU 허용 오차를 모두 받은 경우에만 활성화한다. `mix`는 `-16 LUFS`, 최대 `-1 dBTP`, stereo, `0.5 LU` 허용 오차를 기본 사용한다. 실제 렌더 구간에 drift, padding/trimming, 채널 정책을 적용하고, mix는 component gain과 HPF까지 적용한 합산 신호를 `fltp` 상태에서 `ebur128=peak=sample+true`로 측정한다. 이 분석은 카메라와 외부 오디오를 모두 오류 즉시 중단 모드로 디코드하므로 어느 입력에서든 decoder error가 발생하면 렌더하지 않는다.

```text
requested_gain_db = target_lufs - measured_lufs
maximum_safe_gain_db = maximum_true_peak_dbtp - measured_true_peak_dbtp
```

요청 gain이 안전 gain보다 크면 동적 처리 없이 달성할 수 없는 계약이므로 렌더하지 않는다. 그 외에는 dB static gain만 합산 뒤에 적용해 mix 비율을 보존한다. limiter, compressor, noise suppression, AGC는 자동 적용하지 않는다. mix HP80은 모드의 문서화된 기본값이며 명시적으로 해제할 수 있다. mono→stereo는 동일 신호 복사이고 stereo→mono는 replace에서 사용자가 `mono`를 명시한 경우에만 `0.5L + 0.5R`로 처리한다. 렌더된 임시 AAC를 오류 즉시 중단 모드로 다시 디코딩해 목표 LUFS 허용 오차, true peak ceiling, 채널 수, 48kHz, AAC codec, 영상 길이, decoder error를 검사하며 하나라도 실패하면 최종 경로로 이동하지 않는다.

`fallback`에서는 승인 구간별 녹음 세션 concat 입력을 만들고 영상 시간축 순서로 오디오 조각을 구성한다. 승인 구간은 외부 레코더음, 영상 앞뒤와 구간 사이는 카메라음이다. 경계 클릭을 줄이기 위해 양쪽을 기본 50ms 확장해 `acrossfade`하고, 마지막에 영상 길이로 `apad/atrim`한다. 카메라와 레코더의 mono/stereo 차이가 필터 연결을 깨뜨리지 않도록 각 조각을 48kHz stereo로 정규화한다. 카메라음 기본 볼륨은 1.0, 외부음은 1.0이며 사용자가 두 옵션으로 조정할 수 있다. 겹치는 구간, 영상 경계를 넘는 구간, 없는 세션 참조는 FFmpeg 실행 전에 거부한다.

렌더는 숨김 임시 파일에 먼저 쓰고 성공한 뒤 최종 경로로 원자적으로 이동한다. VideoToolbox가 실패하면 임시 파일을 제거하고 libx265로 재시도한다. 스트림 복사가 실패하면 임시 파일을 제거하고 재인코딩하지 않은 채 오류로 끝낸다. 사용자가 복사를 기대한 영상을 조용히 50Mbps 재인코딩 결과로 바꾸지 않기 위해서다. 최종 파일이 이미 있으면 `--overwrite` 없이는 시작하지 않는다.

FFmpeg의 종료 코드 0만으로는 렌더 성공을 판단하지 않는다. FFmpeg는 녹음을 읽다 실패해도 그 입력이 끝난 것으로 보고 0으로 끝나며, 남은 구간은 `apad`가 무음으로 채운다. 그래서 렌더 stderr에 녹음 입력의 오류가 있으면 필요한 녹음 구간과 그 뒤 10초를 다시 읽어 확인한다. 이때 렌더와 같은 위치로 탐색하고 앞부분을 같은 필터로 버려, 렌더가 지나지 않은 조각의 손상을 만나지 않게 한다. 다시 읽어도 필요한 길이를 채우지 못하거나, 다시 읽을 때는 오류가 나지 않으면(렌더 중에만 볼륨이 끊긴 경우) 결과를 공개하지 않고 그 영상을 `error`로 남긴다. fallback은 구간마다 입력이 따로 있으므로 오류가 난 입력 번호의 구간만 확인해, 한 구간에서 반복되는 오류가 다른 구간의 일시적인 끊김을 가리지 않게 한다. FFmpeg 8처럼 번호 없이 남은 오류는 모든 구간을 확인한다. 이 실패는 libx265로 다시 시도하지 않는다. 필요한 구간 뒤에서만 오류가 반복되면 이미 온전히 읽은 것이므로 성공이다. FFmpeg는 패킷을 미리 읽어 영상이 끝난 뒤의 오류도 만나기 때문이다. ADTS 녹음 끝에 프레임 머리(7바이트)보다 짧은 조각이 남아 나는 오류도 잃은 소리가 없으므로 성공으로 본다.

원본 영상을 읽다 실패해도 FFmpeg는 거기서 영상이 끝난 것으로 보고 0으로 끝나 중간에서 잘린 결과를 남긴다. 끝이 잘렸거나 색인이 깨진 영상처럼 원래 손상된 파일도 같은 오류를 남길 수 있는데, 이런 영상은 읽은 만큼 렌더해야 한다. 그래서 FFmpeg를 실행하기 직전에 원본 영상을 열어 두고, 렌더 stderr에 카메라 입력(`in#0`)의 오류가 있을 때만 두 가지를 확인한다. 먼저 열어 둔 파일을 끝까지 읽는다. 분리된 볼륨에서 열어 둔 파일은 볼륨을 다시 연결해도 읽을 수 없으므로, 새로 열면 놓치는 짧은 끊김도 드러나고 읽을 수 없는 구간이 있는 디스크도 걸러진다. 끝까지 읽히면 렌더와 같은 입력과 스트림을 디코딩하지 않고 다시 읽는다. 오류가 또 나면 원래 손상된 파일이므로 성공으로 두고, 나지 않으면 렌더 중에만 난 읽기 실패로 본다. 둘 중 하나라도 실패면 결과를 공개하지 않고 그 영상을 `error`로 남기며 libx265로 다시 시도하지 않는다. FFmpeg가 영상의 머리부터 읽지 못하면 카메라 입력의 오류 없이 스트림을 찾지 못했다고만 남기기도 하므로, 다른 오류가 남은 렌더에서는 열어 둔 파일의 첫 바이트를 읽어 볼륨이 연결돼 있는지만 확인한다. 카메라 입력의 오류가 없는 렌더에서는 원본 영상을 다시 읽지 않는다. 원래 손상된 영상이 이 오류를 남기면 파일을 두 번 더 읽는 만큼 렌더가 길어진다.

렌더 명령에 `-xerror`를 넣지 않는 이유는 소리를 잃지 않는 오류까지 실패로 만들기 때문이다. 녹음기가 헤더를 마무리하지 못했거나 끝이 프레임 중간에서 잘린 녹음, 끝에 태그가 붙은 FLAC, 일부 패킷이 깨진 카메라 영상도 렌더한다. 녹음 오류는 문구가 아니라 로그 앞의 입력 이름(`in#1/concat`)으로 구분한다. 문구는 원인과 FFmpeg 버전에 따라 다르다. 이 이름을 찾지 못해도 stderr가 비어 있지 않고 녹음 파일을 열 수 없으면 실패로 본다. 오류가 없는 렌더에서는 녹음을 다시 읽지 않는다.

기본 출력명은 `OUTPUT_DIR/<원본 stem>.mp4`다. `--output-prefix`와 `--output-suffix`는 사용자가 전달한 경우에만 stem 앞뒤에 적용한다. 두 값에 `/`, `\\`, NUL을 허용하지 않아 출력 디렉터리 탈출을 막는다. 영상 탐색은 VIDEO_DIR 바로 아래만 보므로 그 폴더에 이미 있는 지원 영상은 모두 원본이다. 탐색에서 빼는 AppleDouble 파일도 원본의 확장 속성을 담고 있어 교체하면 그 정보를 잃으므로 이 판정에서는 원본 폴더의 미디어로 본다. 계산된 출력이 원본과 같은 파일이거나 원본 폴더에 이미 있는 지원 영상이면 `--overwrite`가 있어도 렌더 전에 거부한다. 같은 폴더의 `clip.mov` 출력 `clip.mp4`가 다른 원본인 경우, 대소문자를 구분하지 않는 파일 시스템의 `CLIP.MP4`, 분석 리포트를 재사용하는 동안 추가된 원본, 이전 실행이 원본 폴더에 남긴 출력이 모두 이 기준에 걸린다. 경로 문자열 대신 파일·폴더 식별자(`st_dev`, `st_ino`)로 비교하고, 원본 식별자는 `SourceMediaIndex`로 배치당 한 번만 모아 출력마다 원본 전체를 다시 조회하지 않는다. 다른 폴더의 하드 링크는 임시 파일의 원자 교체가 원본 데이터를 바꾸지 않지만 같은 파일이므로 보수적으로 거부한다. 탐색에서 빠지는 AppleDouble 파일은 다른 폴더의 하드 링크·심볼릭 링크 비교에 들어가지 않지만, 원자 교체라 그 내용은 바뀌지 않는다. 레코더 오디오는 폴더가 아니라 녹음 조각 파일만 보호한다. 출력은 항상 `.mp4`라 오디오 탐색 대상이 아니지만, 녹음 조각이 출력 폴더의 실제 파일을 가리키는 링크이면 출력 교체로 녹음이 사라지기 때문이다. 출력 자리에 폴더가 있거나 출력 폴더·상위 경로가 파일 또는 끊어진 심볼릭 링크이면 원자 이동이나 폴더 생성의 `OSError`가 배치 전체를 멈추므로 렌더 전에 영상별 오류로 남긴다. 권한 부족이나 링크 순환은 판정하지 않으므로 폴더 생성 단계에서 생기면 배치를 멈춘다. 출력 자리의 심볼릭 링크는 링크 자리만 교체되므로 허용하되, `--overwrite`가 없으면 끊어진 링크도 기존 출력으로 보고 렌더 전에 거부한다. dry-run과 process는 `plan_output_path()`로 이 판정을 공유한다. 배치의 여러 렌더 대상이 같은 출력 경로가 되면 나중 렌더가 먼저 렌더한 결과를 덮어쓰거나 `--overwrite` 없이 실패하므로, `find_output_collisions()`가 렌더를 시작하기 전에 겹친 영상을 모두 찾아 오류로 남긴다. 어느 영상을 남길지는 자동으로 고르지 않는다. 기본 macOS 파일 시스템처럼 대소문자와 유니코드 정규화(NFC/NFD)만 다른 이름을 같은 파일로 다루는 볼륨을 위해 유니코드 표준의 정준 무대소문자 비교(NFD, casefold, 다시 NFD)로 두 차이를 무시하고 비교하며, 대소문자를 구분하는 볼륨이나 exFAT처럼 대소문자 접기 규칙이 다른 볼륨에서는 실제로 다른 파일도 겹침으로 보고한다. HFS+가 무시하는 서식 문자(ZWJ 등)만 다른 이름은 겹침으로 보지 않으므로, 출력 폴더가 HFS+ 볼륨이면 그런 이름의 원본을 `--overwrite`로 처리할 때 한 출력만 남을 수 있다. dry-run은 `plan_process_report()`로 process와 같은 계획을 만든다. 렌더러는 렌더 시작과 공개 직전에 자기 원본 영상 폴더와 녹음 조각, 출력 위치를 다시 확인해 렌더 중 추가된 원본이나 폴더도 교체하지 않는다. `--overwrite`가 없으면 `O_EXCL`로 출력 이름을 먼저 차지한 뒤 그 자리만 교체해 렌더 중 같은 이름으로 생긴 파일을 보존한다. 표준 라이브러리에 대상을 교체하지 않는 이름 변경이 없고, 하드 링크로 공개하는 방법은 exFAT 외장 디스크에서 쓸 수 없기 때문이다. 공개 직전 확인과 교체 사이, 이름을 차지한 뒤 교체하기 전의 짧은 경쟁 구간은 남고, 그 사이 프로세스가 중단되면 0바이트 출력 파일이 남을 수 있다. 공개에 실패하면 차지한 자리와 같은 파일일 때만 되돌려 그 사이 다른 프로세스가 원자 교체로 둔 파일은 지우지 않는다. 같은 자리에 직접 덮어쓴 내용은 성공한 공개와 마찬가지로 보호하지 못한다. 공개 단계의 다른 `OSError`(공간 부족, 확인 뒤 생긴 폴더 등)는 배치를 멈추지 않도록 `Failed to publish output`으로 해당 영상만 실패시킨다.

## 리포트 버전과 국제화

리포트 v5는 v2의 `partial` 상태, `coverage_ratio`, 시간순 `segments`, 처리 모드 추천, v3의 auto mix `mix_recommendation`, v4의 영상별 `video_processing`을 유지하고, 분석 재사용 입력에 카메라 오디오 시작 시각을 추가한다. JSON 키, 상태, 수치 필드는 언어와 무관한 자동화 계약이다. `language`은 사람이 읽는 `reason`, `recommendation_reason`, `video_processing.reason`의 언어를 나타내며 `ko/en`만 지원한다. 번역은 직렬화 경계에서만 수행하므로 내부 매칭·오류 사유는 안정적인 영어 원문을 유지한다. 알 수 없는 FFmpeg 진단은 정보 손실을 막기 위해 번역하지 않는다.

## 오류와 자동화 계약

- `0`: 모든 영상이 명령 정책상 성공하고 필요한 렌더가 완료됨. `process --mode fallback`은 `partial` 렌더도 성공으로 포함
- `1`: 입력 디렉터리, 세션 분석 등 배치 전체를 진행할 수 없는 치명적 실패
- `2`: 배치는 완료했지만 하나 이상 `unmatched`, `ambiguous`, `error`, 또는 렌더하지 않은 `partial`. `analyze`의 부분 진단은 성공 렌더로 간주하지 않음

개별 영상의 probe/특징/렌더 실패는 가능한 경우 다른 영상을 계속 처리하고 JSON의 `error`로 남긴다. 원본은 항상 읽기 전용이다.

파이프라인은 선택된 오디오·영상 경로와 각 단계의 `(current, total, item)`을 선택적 콜백으로 전달한다. CLI는 이를 stderr에 표시한다. `analyze`의 기본 stdout은 전체 성공률과 파일별 매칭 여부·confidence 백분율·실패 사유·권장 모드를 포함하며 파일명은 basename으로 제한한다. 마지막에는 배치 권장 명령 또는 처리 보류 사유를 표시한다. `analyze --json`, `process` stdout, `--report` 파일만 기존 상세 JSON 계약을 사용한다. 인자 없이 실행하면 파일을 탐색하지 않고 최상위 도움말만 출력한다.

분석 `--report` 파일에는 별도 버전의 `analysis_inputs`를 추가한다. 오디오 조각과 영상의 절대 경로, size, mtime, probe 메타데이터, 영상 오디오 채널 수, 영상 처리 판정에 필요한 컨테이너·코덱·태그·회전·색 기준, 번역 전 매칭 결과를 저장한다. `process --analysis-report`는 모든 지문과 `VIDEO_DIR` 소속을 검증한 뒤 `AnalysisBundle`을 복원한다. 하나라도 바뀌면 stale 결과를 렌더하거나 자동 재분석하지 않고 종료 코드 1로 실패한다.

분석·처리 리포트는 모두 `write_json_atomic()`으로 같은 폴더의 임시 파일을 완성한 뒤 원자 교체한다. 대상을 제자리에서 잘라 쓰지 않으므로 대상이 다른 파일의 하드 링크여도 그 내용은 바뀌지 않는다. 임시 이름은 리포트 이름과 무관한 고정 길이 접두사를 써서 이름 길이 한도에 가까운 리포트도 쓸 수 있다. FIFO·소켓·터미널·`/dev/null`만 교체할 수 없고 미디어의 하드 링크일 수도 없으므로 직접 쓴다. process substitution이나 `/dev/fd/N`으로 넘긴 서술자는 실행 환경에 따라 파이프·소켓·터미널일 수 있기 때문이다. stdout을 가리키는 경로도 허용한다. 리포트 뒤에 CLI 출력이 이어 붙어 stdout 계약과 맞지 않으므로 운영 가이드에서 권장하지 않는다. 소켓은 macOS에서 이미 연 서술자를 `/dev/fd/N`으로 가리킬 때만 열 수 있고, 파일 시스템에 만든 소켓 파일은 열 수 없어 거부된다. 이 판정은 경로의 stat이 아니라 생성·자르기 플래그 없이 실제로 연 서술자의 `fstat`으로 해서, 확인 뒤 경로가 원본을 가리키도록 바뀌어도 일반 파일을 제자리에서 쓰지 않는다. 블록 장치와 그 밖의 문자 장치(macOS의 `/dev/rdiskN`처럼 저장 장치에 직접 접근하는 장치 포함)에는 직접 쓰지 않으며, 열 수 없는 특수 파일도 일반 파일로 교체하지 않고 실패한다. 직렬화는 쓰기 전에 끝내 직접 쓰기 대상에 JSON 일부를 남기지 않는다. 일반 파일은 폴더에 쓸 수 없어도 제자리에서 쓰지 않는다. macOS의 `/dev/fd/N`은 stat이 실제 파일과 다른 장치 번호를 돌려줘 원본 확인을 통과하므로, 제자리 쓰기를 허용하면 그 경로로 원본을 덮어쓸 수 있기 때문이다.

CLI는 영상·오디오 확장자의 리포트 경로만 인자 검증 단계에서 종료 코드 2로 거부한다. 나머지 리포트 경로 검사는 파일 시스템 상태에 따라 달라지므로 분석 전에 실행 오류(종료 코드 1)로 끝낸다. 종료 코드 2는 부분 결과로 안내되므로, 자동화가 그 경로에 남은 이전 리포트나 입력 분석 리포트를 이번 결과로 읽지 않게 하기 위해서다. 이 단계는 기존 폴더이거나 이미 있는 가장 가까운 상위 경로가 파일 또는 끊어진 심볼릭 링크인 리포트 경로(기본 처리 리포트 경로 포함), 리포트를 만들거나 교체할 폴더에 쓰기 권한이 없는 경로, 직접 쓸 수 없는 특수 파일, 입력 분석 리포트와 같은 파일인 경로를 거부해 긴 작업 뒤 쓰기 실패와 입력 손실을 막는다. FIFO는 미리 열었다 닫으면 읽는 쪽이 EOF를 받으므로 쓰기 권한만 확인한다. `analyze --report`가 기본 처리 리포트 경로이면 추천 process 명령이 그 입력을 덮어쓰게 되어 거부되므로 analyze 단계에서 먼저 거부한다. 이 비교는 아직 없는 경로도 다루도록 대소문자와 유니코드 정규화(NFC/NFD)를 무시한다. 추천 명령의 `--analysis-report`는 리포트가 링크 자리에 쓰이므로 마지막 이름의 심볼릭 링크를 따라가지 않은 경로로 기록한다. 특수 파일에 쓴 분석 리포트는 다시 읽을 수 없으므로 재사용 대신 재분석 명령을 추천한다. 이미 있는 리포트 경로가 원본 폴더의 지원 미디어와 같은 파일이면 분석 전과 분석 번들을 얻은 직후 두 번 확인해 종료 코드 1로 거부한다. 두 번째 확인은 재사용 분석 리포트의 오디오가 VIDEO_DIR 밖에 있을 수 있어서 필요하다. 분석 리포트는 원본을 링크가 가리키는 실제 경로로 기록하므로 그 이름에 미디어 확장자가 없을 수 있다. 그래서 번들에 기록된 원본 파일은 폴더 스캔과 별도로 확장자와 무관하게 직접 비교한다. 이 판정은 `is_source_media_file()`이 파일 식별자(`st_dev`, `st_ino`)로 하며, 리포트 경로가 아직 없으면 원본 폴더를 조회하지 않는다. 리포트 경로와 입력 분석 리포트가 일반 파일이면 식별자를 경로를 열어 얻은 서술자의 `fstat`으로 구한다. macOS의 `/dev/fd/N`은 경로 stat의 장치 번호가 실제 파일과 다르기 때문이다. FIFO·장치는 검증 중에 열었다 닫으면 기다리던 쓰는 쪽이 파이프 오류로 끝나 실제 읽기가 멈추거나 장치 상태가 바뀔 수 있으므로 열지 않고 stat으로 비교한다. 폴더 스캔도 파일을 열지 않는다. 분석 전 원본 확인 뒤에는 FIFO·소켓·터미널·`/dev/null`이 아닌 일반 파일 리포트 경로가 `.json` 확장자(대소문자 무시)인지 확인한다. 지원 미디어 확장자가 아닌 `.LRV`·`.THM` 같은 카메라 부속 파일은 원본 보호 대상이 아니어서 리포트로 교체될 수 있기 때문이다. 특수 파일인지는 파일 시스템 상태로 정해지므로 인자 오류가 아니라 종료 코드 1로 끝내고, 원본 폴더의 미디어를 가리키는 경로가 더 구체적인 사유를 받도록 분석 전 원본 확인 뒤에 둔다. 재사용 분석 리포트에만 기록된 VIDEO_DIR 밖 원본은 번들을 얻은 뒤 확인하므로 `.json`이 아닌 이름이면 확장자 사유로 거부된다. 이 확인은 분석 전에 한 번만 하므로, 그 뒤 특수 파일이던 경로가 일반 파일로 바뀌면 쓰기 단계는 이름과 무관하게 원자 교체한다.

## 성능 기준

`scripts/benchmark_matcher.py`가 12시간 특징 타임라인과 60초 영상 200개를 생성한다. 2026-12-26 Apple M2 Max 측정값은 일반 모드 총 4.899초, 영상당 p95 0.025초, p99 0.026초, peak RSS 376.5MB였다. 전체 매칭이 실패하고 중간 단절 뒤 전역 재탐색하는 실제 `--partial` 입력은 총 24.465초, p95 0.125초, p99 0.129초, peak RSS 473.7MB였다. 세션 계산을 다시 쓰기 전에는 같은 기기에서 33.183초와 162.349초, peak RSS 289MB였다. 기준은 총 600초와 2GB다. 숫자를 갱신할 때 하드웨어와 날짜를 함께 기록한다.

# 인수인계와 다음 작업

## 현재 상태

- 저장소: `git@github.com:dizy64/recordersync.git`
- 기본 브랜치: `main`
- 패키지/CLI 버전 정본: `pyproject.toml`의 `project.version`
- 최초 기능 완료 커밋: `3873f62`
- Python: 3.14+
- 플랫폼: macOS
- 자동 검증: `bash scripts/check.sh`, `bash scripts/test-e2e.sh` (합성 FFmpeg E2E), GitHub Actions
- 성능 기준: 12시간·영상 200개, 일반 4.899초/실제 부분 24.465초, p95 0.025초/0.125초, p99 0.026초/0.129초, peak RSS 376.5MB/473.7MB (2026-12-26 Apple M2 Max)

현재 구현은 분할 녹음 세션 구성, 영상별 FFT NCC 전체/부분/다중 구간 매칭, 반복 후보 거부, 구간별 clock drift, replace/mix/fallback과 두 오디오 볼륨, 보수적인 기본 mix HP80·합산 음량 검증, 원본 측정 기반 auto mix 추천·적용, opt-in replace static gain 음량/true-peak 안전 검증, VFR 타임스탬프 보존, 호환 원본 영상 스트림 복사와 `--video-mode` 선택, VideoToolbox/libx265 렌더, 선택 파일/진행률, 기본 부분 분석, 사람용 분석 목록과 보수적인 처리 모드·배치 명령 추천, dry-run/process 공통 렌더 정책, 입력 지문을 검증하는 분석 리포트 재사용, Draft 2020-12 스키마가 있는 opt-in JSON v4 리포트, 영상별 오류를 격리하는 공개 Python API, 수동 실행하는 GitHub Actions의 릴리스 준비와 게시 자동화를 포함한다. TubeArchive 저장소는 아직 이 패키지를 호출하지 않는다.

`MixPolicy`는 검증된 conservative mix와 측정 기반 auto가 같은 렌더 경로를 사용하는 경계다. auto는 float LUFS/true peak와 8kHz 스펙트럼·stereo 지표를 보고 component gain과 HP80/HP100만 추천하며 주관적인 음질 점수를 만들지 않는다. 현재 12 LU 상대 음량, 3 dB peak 여유, 저역 비중 0.08·centroid 150Hz 기준은 제한된 사용자 실파일 청취를 바탕으로 한 초기값이므로 장비명 분기 없이 더 많은 실파일로 calibration해야 한다.

## 작업별 참고 문서

1. [제품 컨셉](../product/concept.md): 제품 범위와 안전 정책
2. [아키텍처](../design/architecture.md): 알고리즘, 모듈 경계, 불변식
3. [CONTRIBUTING.md](../../CONTRIBUTING.md): worktree, TDD, 검증
4. [테스트 전략](../development/testing.md): 테스트 케이스 작성법
5. [운영 가이드](../operations/guide.md): 전역 설치, 실행, 문제 해결
6. [리포트 스키마](../reference/report-schema.md): 외부 연동 JSON 계약
7. [변경 이력](changelog.md): 버전별 사용자 동작과 공개 계약 변경
8. [릴리스 절차](../operations/releasing.md): release 브랜치, 태그, GitHub Release
9. [SECURITY.md](../../SECURITY.md): 미디어·리포트 개인정보와 보안

## 변경하면 안 되는 핵심 불변식

- 원본 영상과 오디오를 수정·이동·삭제하지 않는다.
- `ambiguous`, `unmatched`, `error`에는 결과 영상을 만들지 않는다. `partial`은 명시적 fallback에서만 렌더한다.
- 사용자가 요청하지 않은 mix, fallback, overwrite를 자동 선택하지 않는다.
- 기본 출력명은 `<원본 stem>.mp4`이고, 명시된 prefix/suffix만 적용한다.
- 출력 경로가 원본과 같은 파일이거나 원본 폴더에 이미 있는 영상이면 overwrite가 있어도 거부한다. 레코더 오디오와 같은 파일인 출력과 배치 안에서 겹치는 출력도 거부한다.
- 서로 다른 영상이 같은 외부 구간에 매칭되는 것을 허용한다.
- 2GB 조각을 대용량 중간 오디오로 물리 결합하지 않는다.
- concat 매니페스트에는 절대 경로와 조각별 `duration`을 적고, 녹음 입력은 예열 구간을 앞에서 읽어 필터 맨 앞에서 버린다. 둘 중 하나가 빠지면 처음부터 디코딩하거나 AAC·MP3의 첫 소리가 달라진다.
- 조각 특징 길이를 duration에 맞춰 경계 offset 누적을 막는다.
- 렌더는 임시 파일 성공 후 최종 경로로 원자 이동한다. overwrite가 없으면 렌더 중 생긴 같은 이름의 파일도 교체하지 않는다.
- 분석은 SSD로 확인된 장치에서만 여러 파일을 동시에 읽고, 그 밖의 장치에서는 원래 순서대로 하나씩 읽는다.
- 렌더는 영상을 복사하고 입력과 출력이 모두 SSD에 있을 때만 동시에 실행한다. 다시 인코딩하는 영상은 혼자 렌더하고, 시작하는 순서는 항상 원래 순서다.
- FFmpeg 종료 코드 0만으로 렌더 성공을 판단하지 않는다. 녹음이나 원본 영상을 끝까지 읽지 못한 결과는 공개하지 않는다. 원래 손상된 파일은 읽은 만큼 렌더한다.
- subprocess는 인자 배열과 `shell=False`를 사용한다.
- 자동 테스트에 실제 사용자 미디어나 네트워크를 넣지 않는다.
- 선택 파일/진행률은 stderr로 분리한다. `analyze`는 기본 사람용 목록이며 `--json`에서만 상세 JSON을 stdout에 출력한다. `process` stdout과 `--report` 파일은 JSON을 유지한다.
- 분석 추천은 안내만 제공하며 process 모드, 종료 코드, 렌더 여부를 자동으로 바꾸지 않는다.
- auto mix는 사용자가 `--mode mix --mix-profile auto`를 명시한 경우에만 원본을 측정하며, `--dry-run`은 추천만 하고 일반 실행은 추천 `MixPolicy`를 같은 렌더 경로에 적용한다.
- fallback 추천 명령은 `--recommended-only`로 추천 기준 미달 partial을 렌더하지 않는다.
- 전체 일치 성공 시 부분 탐색을 건너뛰고, `--full-only`은 모든 부분 탐색을 생략한다.
- mix는 카메라 1.0, 외부 `-12dB` 상당, 외부 HP80과 합산 뒤 음량 검증을 기본 적용하고, replace는 네 음량 입력을 모두 명시할 때만 활성화한다. 동적 처리를 자동 적용하지 않으며 최종 AAC 재검증 실패 결과를 게시하지 않는다.
- auto mix는 외부 음원을 boost하지 않고 장비명으로 분기하지 않으며, 수동 volume/HPF/음량 정책과 동시에 사용하지 않는다.

이 불변식을 바꾸는 요구는 단순 리팩터가 아니라 제품 정책 변경이다. 별도 합의, RED 테스트, 문서와 REPORT_VERSION 영향을 먼저 정리한다.

## 알려진 한계

### 입력과 세션

- 디렉터리 바로 아래만 스캔하며 재귀 탐색하지 않는다.
- 이름이 `._`로 시작하는 파일은 AppleDouble로 보고 탐색하지 않으므로 그런 이름의 실제 미디어도 제외된다. 그 밖의 숨김 파일은 확장자가 맞으면 원본으로 탐색한다.
- CLI에서 `--audio-dir`를 생략하면 `VIDEO_DIR`를 오디오 입력으로도 사용한다.
- creation_time이 없고 여러 별도 녹음이 동일한 복사 시각과 연속 파일명을 가지면 자동 세션 경계를 알 수 없다.
- 동일 세션 안 codec/sample rate/channel이 바뀌면 별도 세션으로 분리한다.
- 사용자가 명시적으로 세션 파일 목록이나 순서를 제공하는 manifest 기능은 없다.

### 매칭

- 기본 임계값은 합성 fixture와 제한된 smoke를 기준으로 하며 다양한 실제 레코더/카메라 조합에 대한 대규모 calibration은 아직 없다.
- 매우 반복적인 음악, 장시간 일정한 소리, 거의 무음인 카메라음은 자동 매칭이 어렵다.
- 분석 `--report`를 사용하지 않은 독립 실행은 특징과 ffprobe 결과를 캐시하지 않아 모든 오디오를 다시 디코딩한다.
- 분석의 동시 디코딩은 내장 SSD에서만 실측했다. 하드디스크에서는 읽는 순서가 하나씩 읽던 때와 같다는 것만 확인했고 시간은 재지 않았다. USB 어댑터가 SSD인지 알리지 않는 외장 SSD도 하나씩 읽는다.
- drift는 클립 앞뒤 특징 위치의 선형 비율 하나로 보정하고 중간 기준점으로 일관성을 검증하며, 안전 범위 0.99~1.01 밖은 적용하지 않는다. 구간별 비선형 drift는 다루지 않는다.
- 부분 탐색은 기본 5초 창이므로 그보다 짧은 실제 일치 구간과 급격한 구간 내부 drift를 놓칠 수 있다. `--min-partial-seconds`를 낮추면 오탐 위험도 함께 커진다.
- 시작점은 50ms 특징 간격 단위로 찾으므로 실제 오프셋이 그 사이에 있으면 최대 약 25ms의 동기 오차가 남는다. 30fps 반 프레임(약 17ms)보다 클 수 있으며, 간격보다 세밀한 보간은 구현하지 않았다.
- fallback 추천의 75% confidence, 0.05 peak margin, 10% coverage, 상대/절대 연속 길이 기준은 제한된 실파일 calibration 결과이므로 레코더·공연 유형이 달라지면 재검증이 필요하다.

### 렌더와 운영

- 출력 해상도·방향·프레임 타임스탬프/VFR은 원본을 유지한다. 기본 `auto`는 호환 원본 영상 스트림을 복사하므로 출력의 코덱·bitrate·color range가 카메라마다 다를 수 있고, 재인코딩 경로의 BT.709 HEVC 10-bit 50Mbps 프로파일은 고정되어 있다.
- 재인코딩 출력의 primaries·transfer 태그는 FFmpeg 8.0.1과 9.1에서 `-color_primaries bt709`, `-color_trc bt709` 옵션과 달리 원본 값을 따르는 것을 확인했다. 태그가 없는 원본은 `unknown`, BT.601 원본은 `smpte170m`으로 남고, matrix와 range는 BT.709 limited로 변환된다. primaries 자체는 변환하지 않는다. 영상 스트림 복사 도입 전부터 있던 인코딩 경로의 동작이며 FFmpeg 8 미만은 확인 대상이 아니다.
- 카메라 오디오가 영상보다 늦게 시작하는 원본은 ffprobe가 보고한 오디오와 컨테이너 시작 시각의 차이만큼 외부 녹음을 늦춰 배치한다. 시작 시각을 밝히지 않는 원본은 차이를 0으로 본다. MKV·WebM은 기본 probe의 차이가 0이면 카메라 오디오(a:0)의 첫 디코딩 프레임 시각으로 다시 구한다. 여러 오디오 트랙이 있어도 매칭·시작 보정·렌더에 모두 첫 트랙을 쓴다. FFmpeg가 첫 디코딩 프레임을 찾기까지 읽는 양에는 상한이 없다. 아주 늦거나 패킷이 없는 오디오는 30초 타임아웃에 닿아 그 영상이 `error`가 될 수 있다. 이 시간 초과 사유는 기본 probe와 같은 `Timed out probing media`다. 기본 probe에서 차이가 양수이면 추가 디코딩을 하지 않으므로 [코덱별 편차](../design/architecture.md#카메라-오디오-시작-시각)가 남을 수 있다. MKV AAC는 FFmpeg 8.0.1이 priming을 디코딩하고 9.1은 건너뛰어 첫 디코딩 샘플이 버전마다 약 21ms 다르므로, 같은 원본도 매칭 50ms 격자 오차가 버전마다 다를 수 있다. MOV는 10초 지연까지 정확히 읽는 것을 확인했다. MKV·WebM은 영상 스트림 길이도 주지 않아 마지막 영상 프레임 뒤 시작 검사 대신 컨테이너 길이 검사만 적용된다. 리포트의 `segments`와 `external_start_seconds`는 카메라 오디오 첫 샘플 기준이며, 이 차이는 분석 `--report`의 `analysis_inputs`에만 남는다.
- 녹음 범위는 렌더 계획에서만 검증하며, 시작 차이를 반영하되 영상 컨테이너 길이를 기준으로 출력에 실제로 쓰는 녹음 범위를 요구한다. 전체 일치 매칭은 카메라 오디오 특징 길이만큼의 녹음만 확인하므로, 카메라 오디오가 영상보다 먼저 끝나는 원본에서 녹음이 그 차이 안에서 끝나면 `analyze`와 `process --dry-run`은 렌더 대상으로 표시하지만 `process`와 `--mix-profile auto` 추천은 `render segment exceeds recording session duration` 오류로 남긴다. 시작 차이와 무관하게 이전부터 있던 판정이며 잘못된 출력은 만들지 않는다.
- fallback의 마지막 부분 구간이 카메라 오디오 시작 차이만큼 늦춰져 영상 끝 crossfade 길이(기본 50ms) 안쪽이나 그 뒤에서 시작하면, 카메라 파트는 영상 끝에서 잘리지만 다음 파트는 crossfade 길이를 전제로 이어 붙어 그 구간의 녹음이 출력 마지막 crossfade 길이 안에 앞당겨 섞인다. CLI에서는 `--min-partial-seconds`를 시작 차이와 crossfade 길이의 합보다 작게 주고 마지막 부분 구간이 그보다 짧을 때만 생기며, 녹음 범위 검증 변경 전에도 같았다.
- FFmpeg가 10분 동안 진행하지 않으면 끝낸다. 디스크의 응답을 기다리는 FFmpeg는 강제로 끝내도 사라지지 않으므로 멈춤으로 보지 않고 계속 기다린다. 끝내 응답하지 않는 디스크에서는 배치도 끝나지 않는다. 기준 시간은 4시간 영상, 24GB 영상, 4K 재인코딩, 대역폭을 제한한 네트워크 디스크로 정했고 실제 하드디스크와 NAS에서는 재지 않았다.
- FFmpeg 7.1.1, 7.1.2와 8.0부터 8.0.3까지에서는 영상을 복사하는 mix와 fallback이 원본을 두 번 열어 읽는다. 24GB 원본의 mix가 8.0.1에서 약 34초에서 40초로 늘었다. 하드디스크와 네트워크 디스크에서는 재지 않았으므로 느리면 FFmpeg를 9.1 이상으로 올린다.
- 특징 추출과 auto mix 분석은 진행하고 있어도 1시간이 지나면 끝낸다. MKV·TS처럼 소리만 골라 읽을 수 없는 원본은 파일 전체를 읽으므로, 초당 30MB로 읽는 디스크에서는 약 100GB를 넘는 파일이 이 제한에 걸릴 수 있다.
- 렌더는 `-movflags +faststart`로 출력 전체를 한 번 더 다시 쓰므로 복사 경로에서도 출력 크기만큼 추가 읽기·쓰기가 생긴다. 외장 디스크의 대용량 배치에서 이 비용을 실측하지 않았다.
- MP4 muxer는 원본 영상 스트림의 timecode 메타데이터로 tmcd 트랙을 다시 만들 수 있다. 복사와 재인코딩 모두 같으며, 이 트랙이 다른 도구의 병합에 영향을 주는지는 검증하지 않았다.
- 음량 안전 처리는 전체 replace와 전체 mix를 지원한다. fallback 여러 구간의 loudness 계약과 true-peak limiter/compressor는 지원하지 않는다.
- auto mix의 스펙트럼 지표는 8kHz downsample을 사용하므로 4kHz 이상 고역의 음색이나 codec artifact를 직접 평가하지 않으며, 추천은 주관적인 음질 우열을 보증하지 않는다.
- auto mix 스펙트럼 분석은 120초를 넘는 입력에서 12개 10초 대표 구간을 사용하므로 짧고 국소적인 저역 과다나 음색 변화를 놓칠 수 있다. 전체 LUFS·LRA·sample peak·true peak는 대표 구간이 아니라 전체 렌더 구간에서 계속 측정한다.
- 진행률은 완료 개수/비율만 제공하며 ETA·취소 후 resume·디스크 사전 용량 검사는 없다.
- macOS 외 플랫폼은 지원 대상으로 검증하지 않았다.
- PyPI 배포 파이프라인은 없으며 Git 태그와 GitHub Release 산출물을 사용한다.

## 다음 우선순위

### P0: 대표 실파일 calibration

1. 사용자 로컬에서 레코더 모델별로 짧은 대표 작업을 `analyze`한다.
2. 정확 매칭, 반복 구간, 무관 구간을 구분해 correlation/margin/confidence 분포를 기록한다.
3. 원본 파일명·절대 경로·오디오를 저장소에 넣지 않고 익명화한 수치만 남긴다.
4. false positive가 있으면 임계값을 낮추지 말고 재현 가능한 합성 특징 테스트를 먼저 만든다.
5. 기본값 변경 시 정확/반복/무관 세 범주와 12시간 벤치를 모두 재실행한다.

성공 기준은 false positive 0을 우선하고, 놓친 파일은 리포트로 복구 가능한 상태다.

### P1: TubeArchive 연동

권장 첫 단계는 RecorderSync CLI/API가 만든 개별 MP4 목록을 TubeArchive의 기존 scan/merge/upload 경로에 입력하는 것이다. 이 방식은 양 프로젝트의 렌더 책임을 중복시키지 않는다. 여러 카메라 출력을 재인코딩 없이 concat하려면 `--video-mode encode`로 규격을 맞춘다. 기본 `auto` 복사 결과는 원본 color range를 유지하므로 TubeArchive의 재인코딩 생략 판정이 color range를 비교해야 한다(dizy64/tubearchive#84).

TubeArchive가 `match_videos()` 결과를 직접 받아 기존 Transcoder에서 렌더하도록 통합한다면 다음을 함께 구현해야 한다.

- `session_id`에서 `RecordingSession.chunks`로 해석하는 경계
- 다중 조각 concat 매니페스트를 외부 audio input으로 받는 FFmpeg executor
- 전체 일치의 `external_start_seconds`, 영상 duration, `tempo_ratio` 전달
- 부분 일치의 다중 `segments`와 구간별 session/영상 시작/외부 시작/drift 전달
- 조각 경계를 넘는 영상의 회귀 테스트
- `partial`을 fallback 결과로만 허용하고 `ambiguous/unmatched/error`를 제외하는 정책
- RecorderSync REPORT_VERSION과 TubeArchive 저장 모델 호환성

첫 오디오 조각만 `external_audio_path`로 넘기는 구현은 금지한다.

### P2: 독립 분석 반복 비용

- `analyze --report` → `process --analysis-report` 경로는 매칭 결과를 재사용한다.
- 리포트 없이 서로 독립된 analyze 실행까지 가속할 때만 특징 cache를 추가로 검토한다.
- 파일 path, size, mtime, feature parameter version을 cache 키로 사용한다.
- cache 원자 쓰기와 손상 시 재생성
- 개인정보가 포함될 수 있는 cache 위치와 삭제 명령 문서화
- 12시간 재분석 wall time과 디스크 사용량 전후 측정

### P3: 운영성

- 진행률과 영상별 ETA
- 렌더 전 출력 예상 크기 및 디스크 여유 검사
- 중단된 배치 resume

## 새 작업 시작 체크리스트

```bash
git status --short --branch
git pull --ff-only origin main
mkdir -p ../.worktrees/recordersync
git worktree add -b <type>/<short-name> \
  ../.worktrees/recordersync/<short-name> main
cd ../.worktrees/recordersync/<short-name>
uv sync
uv run pytest tests/unit -q
```

동작을 바꿀 때는 관련 테스트 파일에서 의도한 실패를 확인한 뒤 구현한다. 문서만 바꾸면 diff·링크·명령을 실제 코드와 대조한다. 완료 시 전체 검사, 벤치 필요 여부, 비밀정보·미디어 추적 여부, 문서 갱신 여부를 확인한 뒤 작업 브랜치 PR을 만든다. `main`에 직접 commit/push/merge하지 않으며 `Unit Tests`, `Synthetic FFmpeg E2E`, `Lint, Types, Security, Complexity, Build` 통과 후 GitHub PR에서 병합한다.

## 배포·전역 설치 인수인계

전역 명령 설치와 강제 갱신은 [운영 가이드](../operations/guide.md)를 따른다. main 변경 후 버전이 같아 uv가 생략할 수 있으므로 로컬 개발 배포는 다음 명령이 기준이다.

```bash
uv tool install --python 3.14 --force --reinstall \
  /absolute/path/to/recordersync
recordersync --version
```

원격 main에서 설치할 때는 `--refresh`와 Git SSH source를 사용한다. 안정적인 운영 배포에는 main이 아니라 tag 또는 commit SHA를 고정한다.

## 결과 기록

변경 이유와 실제 검증 결과, 남은 위험을 기록한다. 성능 경로가 바뀐 경우 같은 입력에서 총시간·p95/p99·peak RSS를 비교한다. 문서 개선은 구체적인 누락이나 충돌을 확인한 경우에 제안한다.

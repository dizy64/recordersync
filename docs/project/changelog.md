# 변경 이력

RecorderSync의 사용자 동작과 공개 연동 계약 변경을 버전별로 기록한다. GitHub Release의 자동 생성 노트는 커밋·PR 탐색용이며, 이 문서를 제품 변경의 요약 정본으로 사용한다.

## Unreleased

### 수정

- `analyze --report`와 `process --report`(dry-run 포함)가 원본 영상이나 레코더 오디오를 가리키면 원본이 JSON 리포트로 교체되던 문제 수정. 리포트 경로에 영상·오디오 확장자를 쓸 수 없고, 원본 폴더의 지원 미디어와 같은 파일인 하드 링크·심볼릭 링크도 분석·렌더 전에 거부한다. 재사용 분석 리포트에 기록된 오디오 폴더도 같은 기준으로 확인한다.
- `--report`가 원본 폴더의 `.LRV`·`.THM`·`.XML` 같은 카메라 부속 파일을 가리키면 그 파일이 JSON 리포트로 교체되던 문제 수정. 일반 파일 리포트 경로는 `.json` 확장자(대소문자 무시)만 허용하고, FIFO·소켓·터미널·`/dev/null`은 이름과 무관하게 지금처럼 직접 쓴다.
- `process` 리포트를 제자리에서 잘라 쓰던 방식을 임시 파일 원자 교체로 바꿔, 하드 링크로 연결된 다른 파일의 내용을 바꾸지 않는다.
- `--analysis-report`와 `--report`가 대소문자만 다른 경로나 하드 링크로 같은 파일을 가리켜도 거부한다. `--report`를 생략한 process의 기본 리포트 경로가 입력 분석 리포트인 경우도 거부한다.
- 기존 폴더이거나 이미 있는 가장 가까운 상위 경로가 파일 또는 끊어진 심볼릭 링크인 `--report`와 기본 처리 리포트 경로, 쓸 수 없는 폴더에 만들거나 교체할 리포트, 직접 쓸 수 없는 장치·FIFO를 분석·렌더가 끝난 뒤가 아니라 시작 전에 거부한다.
- 심볼릭 링크인 `analyze --report`의 추천 명령이 새 리포트가 아니라 링크가 가리키던 이전 분석 리포트를 재사용하게 하던 문제 수정.
- 리포트를 직접 쓰는 대상을 FIFO·소켓·터미널·`/dev/null`로 한정하고 경로가 아니라 실제로 연 대상으로 판정해, 확인 뒤 경로가 원본을 가리키도록 바뀌어도 원본을 제자리에서 쓰지 않는다. `/dev/rdiskN` 같은 저장 장치에는 쓰지 않고, 열 수 없는 FIFO를 일반 파일로 교체하지 않는다.
- `--analysis-report`를 `/dev/fd/N`으로 주면 같은 파일인 `--report`가 입력 분석 리포트를 덮어쓰던 문제 수정.
- `/dev/null` 같은 특수 파일에 쓴 `analyze --report`가 다시 읽을 수 없는 분석 리포트 재사용 명령을 추천하던 문제 수정.
- `analyze --report`를 process의 기본 리포트 경로에 저장하면 추천 process 명령이 그 분석 리포트를 덮어쓰게 되므로 analyze 단계에서 거부한다. 대소문자나 유니코드 정규화(NFC/NFD)만 다른 이름도 같은 경로로 본다.
- 같은 배치에서 확장자나 대소문자·유니코드 정규화만 다른 원본(`clip.mov`와 `clip.m4v` 등)이 같은 출력 파일이 되면 dry-run은 모두 렌더 대상으로 보고하고, process는 `--overwrite`일 때 먼저 렌더한 결과를 덮어쓰던 문제 수정. 겹친 영상은 렌더 전에 모두 `error`로 남긴다.
- 출력 자리에 폴더가 있거나 출력 폴더의 상위 경로가 파일이면 `IsADirectoryError`·`NotADirectoryError`로 배치 전체가 멈추던 문제 수정. 렌더 전에 `error`로 남기므로 출력 자리의 폴더는 해당 영상만 실패한다. 출력 폴더나 그 상위 경로가 파일이면 `--report`나 `--dry-run`을 쓰지 않는 한 기본 리포트 경로 검사가 분석 전에 종료한다. 렌더 결과를 출력 경로로 옮기는 단계의 다른 `OSError`도 `Failed to publish output`으로 해당 영상만 실패시킨다.
- `--overwrite` 없이 실행해도 렌더 중 같은 이름으로 생긴 출력 파일을 원자 교체로 대체하던 문제 수정.
- 녹음 조각이 출력 경로의 실제 파일을 가리키는 링크이면 렌더 결과가 녹음을 교체하던 문제 수정.
- 카메라 오디오가 영상보다 늦게 시작하는 원본에서 외부 녹음이 그 차이만큼 앞당겨지던 문제 수정. ffprobe의 오디오와 컨테이너 시작 시각 차이만큼 replace·mix·fallback의 외부 녹음과 mix·fallback의 카메라음을 늦춰 배치하고, 음량 안전 분석과 `--mix-profile auto` 분석도 같은 녹음 구간을 측정한다. 오디오가 먼저 또는 함께 시작하는 원본의 FFmpeg 명령은 바뀌지 않는다. 카메라 오디오가 마지막 영상 프레임 뒤에서 시작하면 보정하지 않고 그 영상을 `error`로 남긴다.
- macOS가 exFAT처럼 확장 속성을 저장하지 못하는 볼륨에 만드는 AppleDouble 파일(`._clip.mov`, `._REC_001.WAV`)을 원본 미디어로 탐색하던 문제 수정. 레코더 폴더(`--audio-dir`을 생략한 VIDEO_DIR 포함)에 있으면 probe 실패로 분석 전체가 종료 코드 1로 멈추고, 영상 폴더에 있으면 그 항목이 `error`로 남아 종료 코드 2로 끝났다. 이제 이름이 `._`로 시작하는 파일은 탐색과 선택 목록에서 빠진다. 그 밖의 `.`으로 시작하는 숨김 파일은 확장자가 맞으면 계속 탐색한다. 원본 폴더 안의 출력 자리와 리포트 경로 판정은 AppleDouble 파일이 원본의 확장 속성을 담고 있으므로 이전처럼 원본 폴더의 미디어로 본다.
- 카메라 오디오가 영상보다 늦게 시작하는 원본에서 녹음이 영상 끝보다 그 시작 차이 안에서 먼저 끝나면, `analyze`와 `process --dry-run`은 렌더 대상으로 표시하지만 `process`와 `--mix-profile auto` 추천은 렌더할 수 있는데도 `render segment exceeds recording session duration`으로 거부하던 문제 수정. 녹음 범위를 시작 차이를 반영한 실제 읽기 범위로 검증한다. 그보다 짧은 녹음은 이전과 같이 거부하고, 시작 차이가 0인 원본의 판정과 FFmpeg 명령, 리포트 필드는 바뀌지 않는다.

### 호환성

- 영상·오디오 확장자를 쓰던 리포트 경로는 `.json` 이름으로 바꿔야 한다. 리포트 경로가 심볼릭 링크이면 링크 대상 대신 링크 자리를 새 리포트로 교체한다. 처리 리포트도 분석 리포트처럼 임시 파일 권한(소유자 읽기·쓰기)으로 만들어진다.
- `.json`이 아닌 이름의 일반 파일 리포트 경로(`report.txt`, 확장자 없는 이름 등)는 분석 전에 종료 코드 1로 거부하므로 `.json` 이름으로 바꾼다. FIFO·process substitution·터미널·`/dev/null`은 영향이 없다.
- 처리 리포트를 원자 교체로 쓰므로 기존 리포트를 교체하려면 그 폴더에 쓰기 권한이 필요하다. 쓸 수 없는 폴더의 리포트, macOS에서 파일로 리디렉션한 `/dev/stdout`·`/dev/fd/N`은 분석 전에 거부하므로 process stdout 리디렉션을 사용한다. 폴더에 쓸 수 있으면 읽기 전용(0444) 기존 리포트도 교체된다.
- 폴더이거나 쓸 수 없는 위치의 리포트는 분석·렌더 뒤 traceback(종료 코드 1) 대신 분석 전에 종료 코드 1로 거부한다.
- `/dev/null`이 아닌 장치(예: `/dev/zero`)와 쓸 수 없는 FIFO에는 더 이상 쓰지 않고 분석 전에 종료 코드 1로 거부한다. 이전에는 process가 이런 장치에 쓰고 종료 코드 0으로 끝날 수 있었다.
- `--analysis-report and --report must use different paths`는 종료 코드 2(인자 오류) 대신 1로 끝난다. 종료 코드 2를 부분 결과로 읽는 자동화가 그 경로의 입력 분석 리포트를 이번 결과로 읽지 않게 하기 위해서다. 새로 추가한 영상·오디오 확장자 거부만 인자 오류(2)다.
- 출력 이름이 겹치는 영상은 `--overwrite` 여부와 무관하게 어느 것도 렌더하지 않는다. 이전에는 `--overwrite` 없이 첫 영상만 렌더하고 나머지를 `Output already exists`로 남겼다. 대소문자를 구분하는 볼륨에서는 실제로 다른 파일이 되는 `Clip.mov`와 `clip.mov`도 겹침으로 거부한다.
- 출력 폴더 자리에 파일이 있을 때의 사유가 `[Errno 17] File exists: ...`에서 `Output directory must be a folder`로 바뀐다.
- `--overwrite` 없이 실행하면 출력 자리의 끊어진 심볼릭 링크를 기존 출력으로 보고 렌더하지 않는다. 이전에는 렌더 결과로 링크 자리를 교체했다.
- 분석 재사용 입력에 영상별 `audio_start_seconds`가 필수로 추가되어 `analysis_inputs` v4가 된다. 알 수 없는 필드를 거부하는 v4 스키마와 호환되지 않으므로 REPORT_VERSION 5와 별도 스키마로 분리하고 v4·v3·v2 스키마를 보존한다.
- 이전 버전으로 저장한 분석 리포트는 재사용을 거부하므로 `analyze --report`를 다시 실행한다.
- 리포트의 `external_start_seconds`와 `segments` 시각은 이전과 같이 카메라 오디오 첫 샘플 기준이다.
- 영상 폴더에 AppleDouble 파일만 있으면 이전에는 그 항목이 `error`로 남아 종료 코드 2였지만, 이제 `No supported video files found`로 종료 코드 1이 된다.
- 다른 폴더의 출력 경로가 원본 폴더 AppleDouble 파일의 하드 링크나 심볼릭 링크이면 이전에는 원본 교체로 거부했지만 이제 렌더한다. 출력은 원자 교체라 AppleDouble 파일의 내용은 바뀌지 않는다.
- 이름이 `._`로 시작하는 실제 미디어도 더 이상 탐색하지 않으므로 처리하려면 이름을 바꾼다. 이 수정 전 미출시 main 빌드로 만든 분석 리포트는 영상 폴더의 AppleDouble 파일을 `error` 항목으로 기록하고 있을 수 있고, `process --analysis-report`는 폴더를 다시 탐색하지 않으므로 그 항목과 종료 코드 2가 남는다. `analyze --report`를 다시 실행하면 빠진다. 0.5.0 이하로 만든 리포트는 `analysis_inputs` 버전 검사에서 이미 거부된다.
- 공개 API `RenderSegment`는 생성할 때 녹음 길이를 검증하지 않는다. 같은 검증을 카메라 오디오 시작 차이를 아는 `RenderPlan` 생성 단계(`build_render_plan()` 포함)에서 같은 오류 메시지로 한다. 한 계획이 여러 검증에 걸리면 `RenderPlan`과 `build_render_plan()`의 다른 검증 오류(HPF·출력 이름 등)가 녹음 범위 오류보다 먼저 보고될 수 있다.

## 0.5.0 - 2026-12-19

### 추가

- `replace`에서 목표 LUFS, 최대 dBTP, 출력 채널 정책, LU 허용 오차를 모두 명시하는 opt-in 음량 안전 처리 추가
- gain 전 float EBU R128 분석, static gain/true-peak 충돌 차단, 최종 AAC 재디코딩 검증
- JSON v2 영상별 optional `audio_levels`와 stderr `[음량 검증]` 요약
- `mix`의 카메라 1.0, 외부 `-12dB` 상당, 외부 HP80 보수 기본값과 HPF override
- component 처리 후 합산 float 신호의 음량 측정, 합산 뒤 static gain, 최종 AAC 검증
- 카메라 오디오 채널 수를 보존하는 `analysis_inputs` v2와 mono dual-mono 처리, 다채널 자동 downmix 거부
- `--mix-profile auto`의 원본별 float LUFS/true peak와 스펙트럼·stereo 분석, 추천 전용 dry-run, 같은 `MixPolicy` 렌더 적용
- JSON v3 영상별 optional `mix_recommendation`과 stderr `[믹스 추천]` 요약
- 장시간 auto 입력의 전체 LUFS·peak 측정은 유지하면서 스펙트럼 PCM을 시간축의 12개 10초 대표 구간으로 제한
- `process --video-mode auto|copy|encode`. 기본 `auto`는 MOV/MP4의 `hvc1` HEVC·`avc1` H.264 중 회전·HDR 변환·비 BT.709 색 기준이 필요 없는 영상 스트림을 재인코딩 없이 복사
- JSON v4 영상별 optional `video_processing`(요청 모드, 실제 방식, `reason_code`, 번역된 사유)과 stderr `[영상 처리]` 요약
- 공개 API `VideoMode`와 `build_render_plan(video_mode=...)`

### 수정

- `--output-dir`을 원본 폴더로, `--overwrite`를 함께 지정했을 때 원본을 덮어쓰던 문제 수정. 원본 폴더에 이미 있는 영상은 교체하지 않는다. 대소문자를 구분하지 않는 파일 시스템의 `CLIP.MP4`와 `CLIP.mp4`, 같은 폴더의 `clip.mov` 출력이 다른 원본 `clip.mp4`를 가리키는 경우, 분석 리포트를 재사용하는 동안이나 렌더 중에 추가된 원본을 모두 거부하고 dry-run에도 같은 판정을 표시한다. 이전 실행이 원본 폴더에 남긴 출력도 교체하지 않는다. 다른 폴더의 하드 링크는 원본 데이터가 바뀌지 않지만 같은 파일이므로 보수적으로 거부한다.

### 호환성

- 사용자가 단독 사용하므로 기존 mix의 카메라 0.1/외부 1.0 기본값 호환성을 유지하지 않는다. 기존 비율이 필요하면 두 volume 옵션으로 명시한다.
- replace 음량 안전 옵션에는 기본값이나 자동 추론이 없다. mix는 모드를 명시한 경우에만 문서화된 기본 음량·HPF·출력 계약을 적용한다.
- limiter/compressor를 자동 적용하지 않고, gain 충돌 또는 최종 검증 실패 파일은 최종 경로에 게시하지 않는다.
- auto mix는 명시적 opt-in이며 수동 component/음량 정책과 함께 사용할 수 없다. 외부 음원을 boost하거나 장비명으로 분기하지 않는다.
- `mix_recommendation`은 알 수 없는 필드를 거부하는 v2 스키마와 호환되지 않으므로 REPORT_VERSION 3과 별도 스키마로 분리한다. v2 스키마 파일은 기존 계약 그대로 보존한다.
- 기본 process 출력이 항상 HEVC 10-bit 50Mbps였던 동작에서 호환 원본 스트림 복사로 바뀐다. 복사 결과는 원본의 코덱·bitrate·color range를 유지하므로 이전처럼 규격을 맞춘 출력이 필요하면 `--video-mode encode`를 명시한다. 공개 API `build_render_plan()`의 기본값도 CLI와 같은 `auto`다.
- `--video-mode auto`는 회전·반전 display matrix가 있는 영상을 복사하지 않고 화면 변환을 적용해 재인코딩한다.
- `--video-mode copy`는 복사할 수 없는 영상을 다른 방식으로 바꾸지 않고 `error`로 남긴다. 스트림 복사 실행 실패는 libx265로 재시도하지 않는다.
- `video_processing`은 알 수 없는 필드를 거부하는 v3 스키마와 호환되지 않으므로 REPORT_VERSION 4와 별도 스키마로 분리하고 v3·v2 스키마를 보존한다.
- 분석 재사용 입력은 영상 처리 판정에 필요한 스트림 정보를 담는 `analysis_inputs` v3로 바뀐다. 이전 분석 리포트는 재사용을 거부하므로 `analyze --report`를 다시 실행한다.
- 기본 출력 동작이 바뀌므로 minor 버전으로 올린다.

## 0.4.2 - 2026-07-26

### 수정

- 30초 이상 영상의 끝 특징이 반복 음악의 앞선 구간과 잘못 매칭되어 외부 음원에 과도한 `tempo_ratio`를 적용하던 문제 수정
- 앞·뒤 정렬 기준점의 신뢰도, 중간 기준점 일관성, 0.99~1.01 clock drift 안전 범위를 모두 통과한 경우에만 속도 보정 적용
- 실사례형 반복 끝 구간을 실제 FFmpeg 입력으로 재현하는 합성 E2E 회귀 추가

### 호환성

- CLI와 JSON v2 필드 계약은 변경되지 않는다.
- 안전하지 않은 drift 추정은 coarse offset과 `tempo_ratio=1.0`을 사용하므로 이전 버전에서 눈에 띄게 빠르거나 느려진 출력은 다시 분석·렌더해야 한다.

## 0.4.1 - 2026-07-18

### 수정

- 이름이 `.md`로 끝나는 디렉터리를 Markdown 문서로 오인하지 않도록 링크 검사기를 보완
- 재사용 분석 리포트를 배포 wheel의 v2 JSON Schema로 검증해 unknown 필드, 범위 밖 수치와 유한하지 않은 JSON 수치를 입력 지문 검사 전에 거부

### 호환성

- JSON 리포트 계약은 v2를 유지하며, 기존 계약을 벗어난 입력의 검증만 엄격해진다.

## 0.4.0 - 2026-07-18

0.4.0은 첫 태그 기반 공개 릴리스다. 이전 개발 버전의 상세 이력은 Git 기록에서 확인한다.

### 추가

- `analyze --report` 결과를 `process --analysis-report`에서 입력 지문 검증 후 재사용
- JSON 리포트 v2의 Draft 2020-12 Schema와 배포 wheel 내 스키마 리소스
- 저장소 내부 Markdown 링크 검사와 CI 품질 게이트
- 태그·패키지 버전 검증 후 wheel과 sdist를 게시하는 GitHub Release 자동화

### 변경

- 공개 Python API가 영상별 probe·특징 추출·매칭·I/O 오류를 격리해 나머지 영상을 계속 분석
- 분석 리포트나 원본 입력에 접근할 수 없으면 일관된 입력 오류로 보고
- dry-run과 실제 process가 같은 렌더 대상 판정 정책을 사용
- 테스트 현황 숫자는 문서에 고정하지 않고 로컬 검사와 CI 결과를 정본으로 사용

### 호환성

- Python 3.14 이상과 FFmpeg/ffprobe가 필요하다.
- JSON 리포트 계약은 v2를 유지한다.
- PyPI에는 게시하지 않으며 Git 태그 또는 GitHub Release 산출물로 배포한다.

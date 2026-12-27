# 설치·실행·운영 가이드

## 시스템 준비

```bash
brew install uv ffmpeg
python3 --version
uv --version
ffmpeg -version
ffmpeg -hide_banner -encoders | rg 'hevc_videotoolbox|libx265'
```

Python 3.14 이상과 FFmpeg 8 이상의 `ffmpeg`, `ffprobe`가 PATH에 있어야 한다. 재인코딩 경로의 색 범위·색 기준 변환은 FFmpeg 버전에 따라 달라지며 8.0.1과 9.1에서 검증했다. VideoToolbox가 없으면 하드웨어 렌더는 실패하고 libx265 폴백을 시도하지만 처리 시간이 크게 늘어난다. 기본 `--video-mode auto`에서 원본 영상 스트림을 복사할 수 있는 영상은 영상 인코더를 사용하지 않는다.

## 저장소 개발 환경

```bash
git clone git@github.com:dizy64/recordersync.git
cd recordersync
brew bundle
uv sync
uv run recordersync --version
```

이 방식은 저장소 안의 `.venv`를 사용한다. 명령 앞에 `uv run`이 필요하다.

## 전역 명령 설치

`uv tool install`은 RecorderSync 전용 격리 환경을 만들고 실행 파일을 uv tool bin 디렉터리에 둔다. 일반 셸에서 `uv run` 없이 호출하려면 다음을 실행한다.

```bash
uv tool install --python 3.14 /absolute/path/to/recordersync
uv tool dir --bin
uv tool update-shell
exec zsh
command -v recordersync
recordersync --version
```

기본 실행 디렉터리는 현재 macOS 환경에서 `~/.local/bin`이다. `command -v` 결과가 없으면 `uv tool update-shell` 후 새 셸을 열거나 다음을 확인한다.

```bash
uv tool dir --bin
type -a recordersync
```

### 로컬 저장소 변경 후 강제 업데이트

RecorderSync의 버전이 아직 같아도 최신 로컬 소스로 반드시 다시 설치하려면 `--force --reinstall`을 함께 사용한다.

```bash
cd /absolute/path/to/recordersync
git pull --ff-only origin main
uv tool install --python 3.14 --force --reinstall \
  /absolute/path/to/recordersync
recordersync --version
```

의존성 캐시까지 새로 확인해야 할 때만 `--refresh`를 추가한다.

```bash
uv tool install --python 3.14 --force --reinstall --refresh \
  /absolute/path/to/recordersync
```

### GitHub에서 직접 설치·강제 업데이트

로컬 clone 없이 SSH 접근 권한을 사용해 `main`을 설치할 수 있다.

```bash
uv tool install --python 3.14 \
  'recordersync @ git+ssh://git@github.com/dizy64/recordersync.git@main'
```

같은 버전 번호로 main이 갱신된 경우에도 다시 가져오려면 다음을 사용한다.

```bash
uv tool install --python 3.14 --force --reinstall --refresh \
  'recordersync @ git+ssh://git@github.com/dizy64/recordersync.git@main'
```

일반 업그레이드는 설치 시 기록된 source를 기준으로 실행할 수 있다.

```bash
uv tool upgrade --reinstall recordersync
```

재현 가능한 운영 설치가 필요하면 `@main` 대신 release tag 또는 commit SHA를 지정한다.

```bash
uv tool install --force --reinstall \
  'recordersync @ git+ssh://git@github.com/dizy64/recordersync.git@<tag-or-sha>'
```

### 개발용 editable 전역 설치

소스 수정이 전역 명령에 즉시 반영되어야 하는 로컬 개발에서만 사용한다.

```bash
uv tool install --python 3.14 --force --editable \
  /absolute/path/to/recordersync
```

의존성이나 entry point가 바뀌면 editable이어도 `--force --reinstall`이 필요하다. 운영 사용에서는 소스 이동·삭제에 취약한 editable 설치를 피한다.

### 상태 확인과 제거

```bash
uv tool list
command -v recordersync
recordersync --version
uv tool uninstall recordersync
```

전역 Python tool을 제거해도 Homebrew FFmpeg나 사용자 미디어는 삭제되지 않는다.

## 안전한 실행 순서

영상과 레코더 파일이 같은 디렉터리에 있으면 `--audio-dir`를 생략한다. 별도 디렉터리인 경우에만 `--audio-dir /path/to/recorder-files`를 추가한다.

영상과 레코더 오디오는 각 폴더 바로 아래의 지원 확장자 파일만 찾는다. macOS가 exFAT 메모리 카드나 외장 디스크처럼 확장 속성을 저장하지 못하는 볼륨에 만드는 AppleDouble 파일(`._clip.mov`, `._REC_001.WAV`처럼 `._`로 시작하는 이름)은 미디어가 아니므로 탐색하지 않고 선택 목록에도 표시하지 않는다. 그 밖의 `.`으로 시작하는 숨김 파일은 확장자가 맞으면 원본으로 탐색한다.

```bash
recordersync
recordersync --help
recordersync process --help
```

인자 없이 호출하면 대표 명령을 안내하고 종료 코드 0으로 끝난다.

### 1. 분석

```bash
recordersync analyze /path/to/media \
  --report /safe/private/path/analysis.json
```

터미널에는 다음처럼 파일별 핵심 결과만 표시된다.

```text
분석 결과: 1/2개 매칭 (50.0%)
- clip-001.mov | 매칭 여부: 성공 | 매칭률: 94.0% | 추천: replace
- clip-002.mov | 매칭 여부: 실패 | 매칭률: 71.0% | 사유: 최상위 후보와 차순위 후보의 차이가 충분하지 않습니다.

추천 실행:
  recordersync process /path/to/media
```

전체 세션·offset·상관도 등 기계 판독 필드는 `--json`을 명시한다.

```bash
recordersync analyze /path/to/media --json >analysis.json 2>progress.log
```

`--report PATH`는 기본 사람용 화면을 유지하면서 해당 파일에 전체 JSON을 저장한다. 리포트의 `reason`은 기본 한국어다. 영어가 필요한 연동이나 공유에서는 다음을 추가한다.

분석 리포트를 저장하면 출력되는 추천 명령은 `--analysis-report`를 포함한다. 파일이 바뀌지 않았다면 오디오 디코딩과 영상 매칭을 반복하지 않고 렌더 단계부터 실행한다.

```bash
recordersync analyze /path/to/videos \
  --audio-dir /path/to/recorder-files \
  --report /safe/private/path/analysis.json
recordersync process /path/to/videos \
  --analysis-report /safe/private/path/analysis.json \
  --output-dir /path/to/output
```

입력 파일의 size 또는 mtime이 바뀌거나 다른 영상 디렉터리에서 사용하면 실패한다. 이때 기존 결과를 강제로 사용하지 말고 `analyze --report`를 다시 실행한다. 영상 처리 판정 정보가 없는 이전 버전의 분석 리포트도 `Unsupported analysis input version`으로 거부하므로 같은 방법으로 다시 만든다. 입력 리포트와 처리 결과 `--report`에는 서로 다른 파일을 사용한다. 대소문자만 다른 경로나 하드 링크로 같은 파일을 가리켜도 거부한다. `--report`를 생략한 dry-run이 아닌 process가 쓰는 기본 경로 `<output dir>/recordersync-report.json`이 입력 분석 리포트이면 다른 `--report`를 지정해야 한다. 그래서 `analyze --report`도 이 기본 처리 리포트 경로에는 저장하지 않으며, 대소문자나 유니코드 정규화(NFC/NFD)만 다른 이름도 같은 경로로 본다.

`--report`에는 영상·오디오 확장자를 쓸 수 없고, 원본 폴더의 영상·레코더 오디오와 같은 파일을 가리키는 하드 링크·심볼릭 링크도 분석 전에 거부한다. 분석 리포트를 재사용하면 리포트에 기록된 오디오 폴더도 같은 기준으로 확인한다. 일반 파일 리포트 경로는 `.json` 확장자(대소문자 무시)만 쓸 수 있다. 원본 폴더의 `.LRV`·`.THM`·`.XML` 같은 카메라 부속 파일을 리포트로 교체하지 않기 위해서다. 뒤에 설명하는 FIFO·소켓·터미널·`/dev/null`은 이름과 무관하게 쓸 수 있다. 리포트는 임시 파일을 완성한 뒤 원자 교체하므로 기존 리포트를 같은 경로에 다시 쓸 수 있고, 대상이 다른 파일의 하드 링크여도 그 파일의 내용은 바뀌지 않는다. 대상이 심볼릭 링크이면 링크가 가리키는 파일이 아니라 링크 자리를 새 리포트로 교체한다. 리포트 경로가 기존 폴더이거나, 이미 있는 가장 가까운 상위 경로가 파일 또는 끊어진 심볼릭 링크이면 분석 전에 거부한다. 기본 처리 리포트 경로가 폴더인 경우도 같다. 리포트를 만들거나 교체할 폴더(아직 없으면 이미 있는 가장 가까운 상위 폴더)에 쓰기 권한이 없어도 분석 전에 거부한다. macOS에서 파일로 리디렉션한 `/dev/stdout`과 `/dev/fd/N`도 여기에 해당하므로 JSON이 필요하면 process stdout을 리디렉션한다. 폴더에 쓸 수 있으면 읽기 전용(0444) 기존 리포트도 교체된다. 새 리포트는 소유자만 읽고 쓸 수 있는 권한(0600)으로 만들어지며 기존 리포트의 권한·ACL·확장 속성은 이어받지 않는다. FIFO·소켓·터미널·`/dev/null`만 원자 교체 대신 직접 쓴다. 소켓은 macOS에서 이미 연 서술자를 가리키는 `/dev/fd/N`만 해당하고 소켓 파일은 거부한다. 리더가 없는 FIFO는 리더가 열 때까지 기다린다. 쓸 수 없는 FIFO와 블록 장치, `/dev/zero` 같은 그 밖의 장치는 분석 전에 거부한다. process의 기본 리포트를 남기지 않으려면 `--report /dev/null`을 사용할 수 있다. stdout에는 process JSON이나 analyze 출력이 따로 나오므로 `--report`로 `/dev/stdout`을 지정하지 않는다. 지정하면 리포트 뒤에 그 출력이 이어 붙어 stdout을 하나의 JSON으로 읽을 수 없다. JSON이 필요하면 process나 `analyze --json`의 stdout을 받고, 리포트를 다른 프로그램에 바로 넘기려면 FIFO나 process substitution(`--report >(jq .)`)을 사용한다. 영상·오디오 확장자 거부는 인자 오류(종료 코드 2)이고, `.json`이 아닌 일반 파일 이름과 위치·권한·원본·입력 분석 리포트와의 충돌로 인한 거부는 그 경로에 남은 이전 리포트를 이번 결과로 읽지 않도록 종료 코드 1로 끝난다.

```bash
recordersync analyze /path/to/media --report-language en
```

별도 디렉터리 예:

```bash
recordersync analyze /path/to/videos --audio-dir /path/to/recorder-files
```

기본 분석은 전체 일치가 실패한 영상의 앞뒤 길이 차이와 중간 단절까지 진단한다. 전체 일치만 빠르게 확인하려면 `--full-only`를 사용한다.

```bash
recordersync analyze /path/to/videos \
  --audio-dir /path/to/recorder-files \
  --min-partial-seconds 5
```

사람용 목록에는 `부분`, 레코더 사용률, 승인 구간 수가 표시된다. 자동화는 `analyze --json`의 `coverage_ratio`, `segments`, `recommended_command`를 사용한다. 추천된 fallback 명령은 `--recommended-only`를 포함해 추천 기준에 미달한 partial은 렌더하지 않는다.

사람용 목록에서 실패 파일과 사유를 먼저 확인한다. 상세 JSON의 `summary`, `audio_sessions`, 각 영상의 `confidence`, `peak_margin`, 시작점은 자동화나 심층 진단에만 사용한다. JSON과 `analysis_inputs`에는 절대 경로와 파일 지문이 들어가므로 저장소나 공개 이슈에 커밋하지 않는다.

### 2. dry run

```bash
recordersync process /path/to/media \
  --output-dir /path/to/output \
  --dry-run
```

렌더 없이 예상 출력 경로와 영상별 복사·재인코딩 판정을 확인한다. stderr의 `[영상 처리]`에 방식과 사유가 표시되고, `--video-mode copy`에서 복사할 수 없는 영상은 dry-run에서도 출력 경로 없이 `error`로 표시된다.

### 3. 렌더

```bash
recordersync process /path/to/media \
  --output-dir /path/to/output
```

기본 결과는 `/path/to/output/<원본 stem>.mp4`다. 이름을 구분해야 할 때만 접두사나 접미사를 추가한다.

```bash
recordersync process /path/to/media \
  --output-prefix final_ \
  --output-suffix _synced
```

접두사·접미사에는 경로 구분자를 사용할 수 없다. `--output-dir`를 원본 디렉터리로 지정하면 원본 폴더에 이미 있는 영상은 `--overwrite`여도 교체하지 않고 해당 영상을 오류로 남긴다. 같은 폴더의 `clip.mov`와 `clip.mp4`처럼 stem이 같은 원본, 대소문자만 다른 이름, 분석 리포트를 만든 뒤 추가된 영상이 모두 해당한다. 이전 실행이 원본 폴더에 남긴 출력도 원본 폴더의 영상이므로 분석 리포트를 재사용해 다시 실행해도 교체하지 않는다. 다시 분석하면 그 출력이 새 원본 영상으로도 잡힌다. 다시 만들려면 그 파일을 직접 지우거나 다른 출력 폴더를 지정한다.

같은 배치에서 `clip.mov`와 `clip.m4v`처럼 확장자만 다르거나 대소문자·유니코드 정규화만 다른 이름의 영상은 같은 출력 파일이 되므로, 어느 영상을 남길지 고르지 않고 모두 오류로 남긴다. 대소문자를 구분하는 볼륨에서도 같은 기준으로 거부한다. 원본 이름을 바꾸거나 폴더를 나눠 실행한다. 원본 경로가 바뀌면 분석 리포트를 재사용할 수 없으므로 `analyze`부터 다시 실행한다. 출력 자리에 같은 이름의 폴더가 있으면 해당 영상만 오류로 남기고 나머지 영상은 계속 처리한다. `--output-dir`이나 그 상위 경로가 파일이면 그 아래의 기본 리포트도 쓸 수 없으므로 분석 전에 종료 코드 1로 끝난다. `--report`를 따로 지정했거나 dry-run이면 렌더 대상 영상을 모두 `Output directory must be a folder` 오류로 남긴다. 녹음 조각이 출력 경로의 실제 파일을 가리키는 링크이면 그 출력도 렌더하지 않는다. `--overwrite` 없이 실행하면 렌더 중 같은 이름으로 생긴 파일과 출력 자리의 끊어진 링크도 교체하지 않고 `Output already exists`로 남긴다.

렌더에는 전체 제한 시간이 없다. FFmpeg가 10분 동안 읽지도 쓰지도 계산하지도 않을 때만 멈춘 것으로 보고 그 영상을 오류로 남긴 뒤 나머지 영상을 계속 처리한다. 자동으로 다시 렌더하지는 않는다. 배치가 끝나면 종료 코드 2로 끝나므로 리포트에서 해당 영상을 찾아 다시 실행한다.

카메라 stereo를 주 음원으로 유지하면서 외부 녹음을 보강하려면 명시적으로 mix를 사용한다. 기본값은 카메라 1.0, 외부 `-12dB` 상당, 외부 HP80이다. 합산 결과를 `-16 LUFS`, 최대 `-1 dBTP`, stereo, `0.5 LU` 허용 오차로 검증한다. 카메라와 외부 입력이 mono이면 추가 gain 없이 dual-mono로 복사하고 stereo이면 그대로 유지한다. 3채널 이상 입력은 자동 downmix하지 않고 오류로 보고한다.

```bash
recordersync process /path/to/media \
  --mode mix
```

실제 매칭 구간의 카메라와 외부 원본을 독립적으로 측정한 추천과 예상 출력 경로만 확인하려면 auto dry-run을 사용한다.

```bash
recordersync process /path/to/media \
  --mode mix \
  --mix-profile auto \
  --dry-run
```

`mix_recommendation.status`가 `recommended`이고 `failures`가 비어 있으면 `--dry-run`을 제거해 같은 `MixPolicy`로 렌더할 수 있다. auto는 카메라를 1.0으로 고정하고 외부 음원을 자동 증폭하지 않는다. 외부 integrated loudness를 카메라보다 12 LU 낮추는 gain과 외부 true peak를 카메라보다 3 dB 낮추는 gain 중 더 큰 감쇠를 선택하며, mono loudness는 최종 stereo mix와 같은 gain 없는 dual-mono 조건으로 측정한다. 저역 에너지 비중이 카메라보다 0.08 이상 높고 spectral centroid가 150Hz 이상 낮으면 HP100, 그 외에는 HP80을 사용한다. 120초를 넘는 입력도 전체 LUFS·peak는 측정하지만 스펙트럼 지표는 시간축 전체에 균등 배치한 최대 12개 10초 대표 구간에서 계산한다.

```bash
recordersync process /path/to/media \
  --mode mix \
  --mix-profile auto
```

auto는 `--camera-audio-volume`, `--external-audio-volume`, `--external-highpass-hz` 또는 네 음량 안전 override와 함께 사용할 수 없다. 해당 값을 직접 결정하려면 `--mix-profile conservative`를 유지하고 수동 옵션을 명시한다. auto 분석은 장비명이나 파일명으로 분기하지 않으며, 주관적인 음질 우열을 성공 조건으로 사용하지 않는다.

카메라 원본 음질이 좋지 않지만 공간감은 일부 남기려면 비율을 바꾼다.

```bash
recordersync process /path/to/media \
  --mode mix \
  --camera-audio-volume 0.25 \
  --external-audio-volume 1.0
```

외부 녹음에 HP80이 적합하지 않으면 주파수를 바꾸거나 명시적으로 해제한다.

```bash
recordersync process /path/to/media \
  --mode mix \
  --external-highpass-hz 0
```

레코더와 일치하는 부분만 교체하고 나머지를 카메라음으로 유지하려면 fallback을 명시한다.

```bash
recordersync process /path/to/media \
  --mode fallback \
  --min-partial-seconds 5
```

fallback은 영상 앞뒤와 승인 구간 사이에 카메라음을 쓰고, 승인된 각 구간에는 해당 녹음 세션의 레코더음을 쓴다. 경계는 기본 50ms crossfade로 연결한다. 전체 일치 영상도 같은 명령에서 정상 렌더되며, 부분 일치만 fallback 출력 대상으로 추가된다. `analyze`의 보수적인 추천 대상만 자동 처리하려면 `--recommended-only`를 함께 사용한다. 이때 기준 미달 partial은 출력하지 않으며 배치 종료 코드는 2로 남는다.

두 값은 0.0~1.0 범위의 독립적인 FFmpeg 볼륨 배수다. 외부 음량은 모든 모드에 적용되고, 카메라 음량은 mix와 fallback에 적용된다. fallback은 양쪽 1.0이다. mix는 두 component를 `normalize=0`으로 합산한 뒤 float 신호를 측정해 최종 static gain을 적용하므로 비율을 보존한다. 합산 목표와 true-peak ceiling이 충돌하면 출력하지 않는다.

### 영상 처리 방식 선택

기본 `--video-mode auto`는 MOV·MP4 원본의 `hvc1` HEVC 또는 `avc1` H.264 스트림을 재인코딩 없이 복사한다. 회전·반전 display matrix, HLG·PQ HDR, BT.709가 아닌 primaries·matrix가 있으면 기존 HEVC 10-bit 50Mbps 경로로 재인코딩한다. 복사한 결과는 원본의 영상 bitrate, 색 범위, 프레임 타임스탬프를 그대로 가진다.

여러 카메라 출력을 TubeArchive 등에서 재인코딩 없이 병합하려면 코덱, 10-bit 화소 형식, BT.709 limited range를 맞추도록 재인코딩을 명시한다. 해상도와 프레임 레이트는 이 옵션으로 바뀌지 않는다.

```bash
recordersync process /path/to/media \
  --video-mode encode
```

원본 화질 보존을 반드시 보장해야 하면 `copy`를 명시한다. 복사할 수 없는 영상은 재인코딩하지 않고 `error`로 남으며 배치 종료 코드는 2다. 실제 복사 중 FFmpeg가 실패해도 재인코딩으로 다시 시도하지 않는다.

```bash
recordersync process /path/to/media \
  --video-mode copy \
  --dry-run
```

출력 디스크 공간은 모드마다 다르게 계산한다. 복사는 원본 영상 bitrate를 그대로 쓰므로 원본보다 크게 줄지 않고, 재인코딩은 원본 bitrate와 무관하게 50Mbps 기준이다. 원본이 50Mbps보다 낮은 영상은 재인코딩하면 오히려 커질 수 있다.

### LUFS와 true peak를 검증하는 교체

외부 레코더음을 임의 배수가 아니라 목표 음량과 peak ceiling으로 처리하려면 다음 네 옵션을 빠짐없이 지정한다.

```bash
recordersync process /path/to/media \
  --audio-dir /path/to/recorder-files \
  --target-lufs -16 \
  --max-true-peak-dbtp -1 \
  --output-channel-layout preserve \
  --loudness-tolerance-lu 0.5
```

replace에서 이 계약은 `--external-audio-volume`의 비기본값, `--dry-run`과 조합할 수 없다. 네 옵션 중 하나라도 없으면 실행하지 않는다. mix는 기본 계약을 자동 사용하며, 네 옵션을 모두 지정하면 목표와 허용 오차를 바꿀 수 있다. mix 출력 채널은 stereo로 고정한다.

- `preserve`: 레코더 mono/stereo 유지
- `stereo`: mono는 gain 없이 dual-mono로 복사, stereo는 유지
- `mono`: mono는 유지, stereo는 명시적 downmix

입력 분석 후 목표 LUFS gain이 true peak ceiling을 넘으면 해당 영상은 `error`가 되고 출력되지 않는다. JSON의 `audio_levels.decision`에서 `requested_gain_db`, `maximum_safe_gain_db`, `conflict_db`, `limiter_free_lufs`를 확인한다. limiter와 compressor는 자동 적용하지 않는다.

성공한 결과도 최종 AAC 재디코딩 측정값이 계약을 만족한 경우에만 게시된다. stderr의 `[음량 검증]`은 빠른 확인용이고 자동화는 JSON의 `audio_levels.validation.passed`와 `failures`를 사용한다. 기존에 encode 전에 clipping된 파일을 감쇠해도 이미 손실된 파형은 복원되지 않으므로 가능한 한 clipping 이전 32-bit float 원본에서 다시 처리한다.

실행 중 선택된 파일 목록과 `[오디오 분석]`, `[영상 매칭]`, `[영상 렌더]` 진행률은 stderr로 출력된다. auto dry-run은 렌더 대신 `[믹스 분석]` 진행률을 표시하고, auto mix는 영상별 `[믹스 추천]` 요약도 stderr에 출력한다. stdout JSON만 저장하려면 다음처럼 분리한다.

```bash
recordersync process /path/to/media >result.json 2>progress.log
```

`--overwrite`는 기존 결과를 교체해도 되는 경우에만 사용한다. 재인코딩한 50Mbps 영상은 이론상 시간당 약 22.5GB이고, 복사한 영상은 원본 영상 bitrate만큼 차지하므로 출력 디스크 여유 공간을 먼저 확인한다.

## 임계값 조정

기본값은 confidence 0.75, peak margin 0.05다.

- 정확한 음원인데 `unmatched`: `--min-confidence`를 조금 낮추기 전에 카메라음 유무, 세션 구성, 조각 순서, 반복 패턴을 먼저 확인한다.
- 동일한 후렴이나 박수가 반복되어 `ambiguous`: 임계값을 낮추지 말고 입력 세션을 촬영 단위로 좁히거나 `--session-gap-seconds`를 조정한다.
- 여러 녹음이 한 세션으로 합쳐짐: gap을 줄인다.
- 2GB 조각이 여러 세션으로 잘못 분리됨: gap을 늘리고 ffprobe의 creation_time을 확인한다.
- 부분 구간이 너무 짧게 끊김: 실제 녹음 단절 여부를 먼저 확인하고 `--min-partial-seconds`를 낮추더라도 짧은 후보의 오탐을 직접 청취한다.

임계값 변경은 오탐 위험을 늘릴 수 있다. 일부 샘플이 아니라 초반·중간·후반을 직접 검증하고 값을 기록한다.

## 종료 코드 처리

```bash
recordersync process ...
status=$?
case "$status" in
  0) echo "all matched" ;;
  1) echo "fatal input or pipeline error" ;;
  2) echo "partial result: inspect JSON report" ;;
esac
```

인자 검증 오류도 argparse 관례에 따라 종료 코드 2로 끝난다. 이때는 분석을 시작하지 않으며 stdout JSON과 리포트를 쓰지 않고, 표준 오류에 `usage:`와 `error:`를 출력한다. 자동화는 종료 코드 2에서 리포트를 읽기 전에 이번 실행에서 리포트가 갱신됐는지 확인한다. 리포트 경로의 위치·쓰기 권한·원본 보호·입력 분석 리포트 충돌은 파일 시스템 상태에 따라 달라지므로 인자 오류가 아니라 종료 코드 1로 분석 전에 끝난다.

자동화에서는 종료 코드 2를 성공으로 덮어쓰지 않는다. 일부 파일만 생성된 정상적인 배치 결과이므로 리포트를 읽어 후속 정책을 결정한다. `process --mode fallback`에서 성공적으로 렌더된 `partial`은 종료 코드 0 조건에 포함되지만 `analyze`의 부분 진단은 렌더 성공이 아니므로 partial이 있으면 2를 반환한다.

## 자주 발생하는 문제

| 증상 | 확인 |
|---|---|
| `No supported audio files` | 확장자와 선택된 오디오 디렉터리 바로 아래 파일인지 확인. `._`로 시작하는 AppleDouble 파일은 세지 않음. 생략 시 VIDEO_DIR 사용 |
| `Camera audio is required` | 카메라 원본에 첫 오디오 스트림이 있는지 ffprobe 확인 |
| 분석이 오래 걸림 | 녹음과 영상을 SSD에 두면 여러 파일을 동시에 읽어 빨라짐. `diskutil info /Volumes/이름`의 `Solid State`가 `Yes`가 아닌 외장 디스크와 네트워크 볼륨에서는 하나씩 읽음 |
| 렌더가 오래 걸림 | 영상을 복사하는 렌더는 원본 영상, 녹음, 출력 폴더가 모두 SSD에 있을 때 여러 개를 동시에 실행함. 다시 인코딩하는 영상과 남은 공간이 부족한 디스크에서는 하나씩 렌더함 |
| 출력 폴더에 `.이름.….tmp.mp4`가 남음 | 렌더 도중 프로그램이 강제로 종료됨. 실행 중인 `recordersync`와 `ffmpeg`가 없으면 지워도 됨 |
| `the file could not be read to the end` | 분석 도중 그 파일을 끝까지 읽지 못함. 볼륨 연결을 확인하고 다시 분석. 연결에 문제가 없으면 파일을 다른 디스크로 복사할 수 있는지 확인 |
| 결과가 모두 ambiguous | 반복 음원, 너무 넓은 세션, peak margin 확인 |
| auto mix가 error | `mix_recommendation.failures`에서 camera/external decode, EBU R128 또는 스펙트럼 분석 실패를 확인. 실패한 영상은 렌더하지 않음 |
| 부분 구간이 검출되지 않음 | `--full-only` 사용 여부, 최소 부분 길이, 카메라음 확인 |
| 결과가 이미 존재 | 다른 output dir 또는 의도적인 `--overwrite` 사용 |
| VideoToolbox 실패 | `ffmpeg -encoders`, macOS 권한, 디스크 공간 확인 |
| libx265도 실패 | JSON error와 FFmpeg stderr, 지원 filter/codec 확인 |
| `Video stream copy is not possible` | `--video-mode copy`에서 복사 조건을 만족하지 않는 영상. `video_processing.reason_code`를 확인하고 `auto` 또는 `encode`로 다시 실행 |
| `FFmpeg video stream copy failed` | 원본 스트림을 MP4로 다시 담는 중 실패. FFmpeg stderr를 확인하고 필요하면 `--video-mode encode`를 명시 |
| `Recorder audio could not be read to the end` | 렌더 중 녹음을 끝까지 읽지 못함. 녹음 볼륨의 연결과 녹음 파일이 재생되는지 확인하고 해당 영상을 다시 실행. 결과는 만들지 않으며 기존 결과는 그대로 있음 |
| `Source video could not be read to the end` | 렌더 중 원본 영상을 끝까지 읽지 못함. 영상 볼륨의 연결을 확인하고 해당 영상을 다시 실행. 연결에 문제가 없으면 파일을 다른 디스크로 복사할 수 있는지 확인. 결과는 만들지 않으며 기존 결과는 그대로 있음 |
| `FFmpeg가 10분 동안 진행하지 않아 중단했습니다`(`FFmpeg was stopped after making no progress for 10 minutes`) | FFmpeg가 10분 동안 읽지도 쓰지도 계산하지도 않아 끝냄. 결과는 만들지 않으며 기존 결과와 다른 영상의 결과는 그대로 있음. 해당 영상을 다시 실행. 되풀이되면 `ffmpeg -version`을 확인해 FFmpeg를 9.1 이상으로 올리고(`brew upgrade ffmpeg`), 그래도 같으면 원본, 녹음, 출력 폴더가 있는 디스크의 연결을 확인 |
| 렌더가 몇 시간째 끝나지 않고 위 오류도 나지 않음 | FFmpeg가 느리게라도 진행하고 있거나 디스크의 응답을 기다리고 있음. 네트워크 디스크는 저장이 끝나기를 오래 기다릴 수 있음. 디스크가 응답하는지 Finder에서 확인하고, 응답하지 않으면 연결을 끊었다 다시 연결 |
| `Output path is shared with another video in this batch` | 확장자나 대소문자·유니코드 정규화만 다른 원본이 같은 `<stem>.mp4`가 됨. 원본 이름을 바꾸거나 폴더를 나눠 실행 |
| `Output path is an existing directory` | 출력 자리에 같은 이름의 폴더가 있음. 폴더를 옮기거나 다른 `--output-dir`을 지정 |
| `Output directory must be a folder` | `--output-dir`이나 그 상위 경로가 파일 또는 끊어진 링크. 폴더 경로를 지정 |
| `Output path must not overwrite source recorder audio` | 녹음 조각이 출력 경로의 실제 파일을 가리키는 링크. 녹음 파일을 옮기거나 다른 `--output-dir`을 지정 |
| `Failed to publish output` | 렌더한 임시 파일을 출력 경로로 옮기지 못함. 출력 디스크 공간과 폴더 권한, 출력 자리에 새로 생긴 폴더를 확인하고 다시 실행 |
| `Unsupported analysis input version` | 영상 처리 판정 정보가 없는 이전 분석 리포트. `analyze --report`를 다시 실행 |
| `--report must not use a video or audio file extension` | 리포트 경로를 `.json` 이름으로 다시 지정 |
| `--report must use the .json extension` | 일반 파일 리포트 경로가 `.json`으로 끝나지 않음(대소문자 무시). `.json` 이름으로 다시 지정. FIFO·소켓·터미널·`/dev/null`은 해당하지 않음 |
| `Report path must not replace source media` | 리포트 경로가 원본 영상·레코더 오디오와 같은 파일인 링크. 원본과 연결되지 않은 새 경로를 지정 |
| `--report must be a file path` | 리포트 경로가 기존 폴더이거나 이미 있는 가장 가까운 상위 경로가 파일·끊어진 링크. 파일 이름까지 포함한 경로를 지정 |
| `--report must be a writable FIFO, socket, terminal, or null device` | 리포트 경로가 쓸 수 없는 FIFO이거나 블록 장치·`/dev/zero` 같은 그 밖의 장치. `.json` 일반 파일 경로나 `/dev/null`을 지정 |
| `default process report path must be a file path` | 출력 폴더의 `recordersync-report.json`이 폴더이거나, `--output-dir`이나 이미 있는 가장 가까운 상위 경로가 파일·끊어진 링크. `--output-dir`을 확인하거나 다른 `--report`를 지정 |
| `--report must be in a writable folder` | 리포트를 만들거나 교체할 폴더에 쓸 수 없음. macOS에서 파일로 리디렉션한 `/dev/stdout`·`/dev/fd/N`도 해당. 쓸 수 있는 폴더를 지정하거나 process stdout을 리디렉션 |
| `default process report path must be in a writable folder` | 출력 폴더나 그 상위 폴더에 기본 `recordersync-report.json`을 쓸 권한이 없음. 다른 `--output-dir`이나 `--report`를 지정 |
| `--analysis-report and --report must use different paths` | 처리 리포트가 입력 분석 리포트와 같은 파일(대소문자만 다른 경로, 하드 링크, `/dev/fd/N` 포함). 다른 `--report`를 지정 |
| `--analysis-report must not be the default process report path` | 입력 분석 리포트가 출력 폴더의 `recordersync-report.json`. 다른 `--report`를 지정 |
| `analyze --report must not be the default process report path` | 분석 리포트를 출력 폴더의 `recordersync-report.json`에 저장하려 함. 다른 이름이나 위치를 지정 |
| 뒤쪽 싱크가 밀림 | `tempo_ratio`, 입력 클립 길이, 조각 경계 frame padding 회귀 확인 |
| 외부 음악이 눈에 띄게 빠르거나 느림 | 리포트의 `tempo_ratio` 확인. 0.99~1.01 밖인 이전 출력은 사용하지 말고 최신 버전으로 다시 분석·렌더 |
| 음량 안전 처리가 error | `audio_levels`에서 합산 입력 decoder error, gain 충돌량, 최종 AAC 검증 실패를 확인. mix는 합산 입력 분석이나 최종 검증이 실패하면 출력하지 않음 |
| 전역 명령이 없음 | `uv tool dir --bin`, `uv tool update-shell`, `type -a` 확인 |

## 공개 합성 smoke

자동 회귀 검증은 저장소 루트에서 다음 한 줄로 실행한다.

```bash
bash scripts/test-e2e.sh
```

아래 절차는 임시 디렉터리에서만 공개 가능한 pink noise를 만든다. 실제 사용자 미디어를 복사하거나 커밋하지 않는다.

```bash
smoke_dir=$(mktemp -d /tmp/recordersync-smoke.XXXXXX)
mkdir -p "$smoke_dir/audio" "$smoke_dir/video"

ffmpeg -hide_banner -loglevel error \
  -f lavfi -i 'anoisesrc=color=pink:seed=42:duration=12:sample_rate=48000' \
  -c:a pcm_s16le "$smoke_dir/recorder.wav"

ffmpeg -hide_banner -loglevel error \
  -i "$smoke_dir/recorder.wav" \
  -f segment -segment_time 4 -reset_timestamps 1 -c:a pcm_s16le \
  "$smoke_dir/audio/REC_%03d.wav"

ffmpeg -hide_banner -loglevel error \
  -ss 3 -t 4 -i "$smoke_dir/recorder.wav" \
  -f lavfi -i 'color=c=black:s=320x240:r=30000/1001:d=4' \
  -map 1:v:0 -map 0:a:0 -c:v libx264 -pix_fmt yuv420p -c:a aac -shortest \
  "$smoke_dir/video/clip.mp4"

recordersync analyze "$smoke_dir/video" --audio-dir "$smoke_dir/audio"
recordersync process "$smoke_dir/video" --audio-dir "$smoke_dir/audio" \
  --output-dir "$smoke_dir/output"

ffprobe -v error -show_entries \
  stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,sample_rate,bit_rate \
  -of json "$smoke_dir/output/clip.mp4"
```

기대 시작점은 약 3.00초이며 출력 해상도는 원본과 같은 320×240이고 `r_frame_rate`와 `avg_frame_rate`는 입력과 같은 `30000/1001`이다. 이 수동 smoke는 CFR 입력만 검증하므로 VFR 보존 근거로 사용하지 않는다. `bash scripts/test-e2e.sh`는 전반 30fps·후반 15fps의 합성 VFR 입력을 별도로 렌더해 전체 프레임 타임스탬프를 비교한다. 스마트폰 회전 메타데이터는 해당 특성을 가진 별도 입력으로 표시 방향이 유지되는지 확인한다. 확인 후 임시 디렉터리는 삭제해도 된다.

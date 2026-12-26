# 테스트 전략과 케이스 지도

## 원칙

RecorderSync의 비즈니스 정책은 단위 테스트로 검증한다. FFmpeg·ffprobe·파일 시스템·네트워크는 도메인 정책과 분리하고 목/스텁으로 대체한다. 별도의 E2E는 공개 가능한 합성 미디어를 임시 디렉터리에 만들고 실제 CLI와 FFmpeg 경계만 확인한다.

현재 테스트 개수와 커버리지는 `bash scripts/check.sh` 및 GitHub Actions 결과를 정본으로 사용한다. 단위 테스트 커버리지가 `pyproject.toml`의 하한 85%보다 낮으면 두 검사 모두 실패한다. 새 변경은 변경된 비즈니스 분기의 정상·경계·오류를 직접 검증해야 한다.

## 현재 테스트 지도

| 파일 | 책임 |
|---|---|
| `test_models.py` | 부분 구간 정렬·겹침·영상 경계 불변식 |
| `test_sessions.py` | 자연 정렬, 연속 조각, gap, 스트림 불일치, 복사 시각 |
| `test_matching.py` | 전체 조기 반환, 부분/다중 구간, 전역 재탐색 상한, 입력 검증, drift, 다중 카메라, 세션 계산 재사용의 결과 동일성 |
| `test_media.py` | 탐색(AppleDouble 제외), ffprobe 파싱, Matroska 오디오 시작 재확인, PCM, 실패, 조각 frame padding |
| `test_decoding.py` | 저장 장치별 동시 디코딩 수, 동시에 디코딩한 결과와 진행 표시의 순서, 실패와 중단, FFmpeg 출력 나눠 읽기 |
| `e2e/test_disconnected_volume.py` | 디코딩 도중 볼륨이 분리됐다 다시 연결될 때의 오류 처리. 디스크 이미지를 만들므로 macOS에서만 실행하고 CI에서는 건너뜀 |
| `test_audio_levels.py` | EBU R128 파싱, static gain/true-peak 충돌 판정, 최종 AAC 계약 검증 |
| `test_mix_analysis.py` | 원본별 float 분석 명령, 스펙트럼·stereo 지표, auto component gain/HPF 추천 |
| `test_render.py` | 출력명·경로 안전, 다중 구간 폴백, 음량 분석/채널 정책, 최종 AAC 검증, 원자 출력 |
| `test_pipeline.py` | 배치 분석, 공통 렌더 정책, auto 추천·적용, 음량 결과 연결, 추천 전용 필터, 영상별 오류·지역화 |
| `test_cli.py` | 도움말, 기본 부분 분석, 분석 재사용, auto/manual 배타성, 음량 필수 입력, 배치 명령 추천, 리포트, 종료 코드 |
| `test_analysis_plan.py` | 분석 입력 round-trip, 지문·디렉터리·버전 검증, 언어 독립성 |
| `test_api.py` | 외부 소비자용 세션·매칭·영상별 오류 격리·영상/세션 인덱스 식별 검증·다중 세션 렌더 계획 API |
| `test_report.py` | JSON v3, 음량과 auto mix 정책/측정/검증, 부분 구간/사용률, 추천 명령, 한국어·영어 목록 |
| `test_recommendation.py` | 영상별/배치 replace·fallback 추천과 보수적인 보류 경계 |
| `test_check_markdown_links.py` | 로컬 링크, 외부 URL, 코드 블록, 저장소 이탈, CLI 오류 목록 |
| `test_check_release_version.py` | 프로젝트·패키지·잠금 파일·태그 일치, 다음 버전 계산과 중복 반영 방지 |
| `test_report_json_schema.py` | Draft 2020-12 적합성, 실제 payload, 문서 예시, 잘못된 상태·미지 필드 거부 |
| `e2e/test_unreadable_video.py` | 렌더 방식별 원본 영상 읽기 실패의 오류 처리와 기존 결과 보존, 원래 손상된 영상의 성공 유지. 실제 볼륨 분리는 디스크 이미지를 만들므로 macOS에서만 실행하고 CI에서는 건너뜀 |
| `e2e/test_unreadable_recording.py` | 형식·렌더 방식별 녹음 읽기 실패의 오류 처리와 기존 결과 보존, 손상·무음 녹음의 성공 유지 |
| `e2e/test_cli_pipeline.py` | 분할 WAV, 세로 해상도/FPS, VFR 프레임 타임스탬프, conservative/auto 안전 mix·다중 구간 fallback 렌더, 반복 끝 구간 drift 차단 |
| `e2e/test_recording_seek.py` | 형식별 녹음 탐색 결과와 처음부터 디코딩한 소리의 일치, 뒤쪽 구간의 읽기량, 추정 길이 조각 |

새 테스트 파일을 추가하거나 책임이 바뀌면 이 지도만 갱신한다.

## Markdown 링크 검사

`uv run python scripts/check_markdown_links.py`는 생성물·도구 캐시를 제외한 `*.md`의 로컬 파일 경로를 검사한다. 상대 경로와 `/`로 시작하는 저장소 루트 경로를 지원하며, 없는 대상과 저장소 밖으로 나가는 경로는 파일·줄번호와 함께 실패한다. 외부 URL은 네트워크 안정성과 재현성을 위해 요청하지 않고, 문서 내부 anchor의 GitHub slug도 검사하지 않는다. `scripts/check.sh`와 CI quality job이 같은 명령을 실행한다.

## RED 테스트 설계 예시

### 세션 정책

- `REC_2.wav`가 `REC_10.wav`보다 먼저 정렬되는가
- 2GB 조각의 시작 시각이 앞 조각 종료와 허용 범위 내인가
- 큰 양수 gap이 새 세션을 만드는가
- 복사 때문에 모든 birthtime이 같아도 자연 파일명 순서로 합쳐지는가
- sample rate/channel/codec 변경이 세션을 나누는가
- 조각마다 마지막 50ms가 누적 손실되지 않는가

### 매칭 정책

- 세션 임의 위치에 삽입한 특징을 50ms 이내에서 찾는가
- 동일 패턴이 두 곳에 있으면 `ambiguous`인가
- 영상 길이 안에서 겹치는 반복 패턴도 차순위로 검출하는가
- 무관한 랜덤 특징이 `unmatched`인가
- 세션이 영상보다 짧으면 안전하게 거부하는가
- 두 영상이 같은 외부 위치를 독립적으로 선택할 수 있는가
- 앞/뒤 특징 위치 차이로 기대 `tempo_ratio`를 구하는가
- 0.99~1.01을 벗어나는 clock drift를 속도 보정으로 적용하지 않는가
- 반복 음악의 잘못된 끝 후보가 중간 기준점과 어긋나면 `tempo_ratio=1.0`을 유지하는가
- 외부 녹음이 영상 중간에만 있으면 해당 연속 구간만 `partial`로 승인하는가
- 영상 중간의 단절과 다른 세션 재시작이 서로 겹치지 않는 여러 구간으로 나뉘는가
- 최소 부분 길이보다 짧거나 후보가 애매한 창은 승인하지 않는가
- flat band가 NaN이나 무한대를 만들지 않는가
- 영상이 여러 개여도 세션 전체의 FFT와 누적합을 한 번만 계산하는가
- PCM을 나눠 받아 만든 특징이 전체를 한 번에 바꾼 특징과 끝자리까지 같은가
- 보관한 세션 계산을 다시 쓴 결과가 세션 전체를 매번 FFT한 결과와 완전히 같은가. 무음, 거의 무음, 값이 일정한 대역, 반복, 녹음과 거의 같은 길이의 영상을 포함한다

특징 테스트는 고정 seed를 사용하고, 테스트가 통과하기 쉬운 임계값으로 결과를 조작하지 않는다. 기본 임계값을 변경한다면 반복/무관/정확 매칭 세 종류를 함께 재검증한다.

### 동시 디코딩

- SSD에서는 녹음 조각과 영상을 동시에 디코딩하고, 조각이 하나뿐인 세션이 여러 개여도 함께 디코딩하는가
- 하드디스크, 네트워크 볼륨, 종류를 확인하지 못한 장치에서는 파일을 원래 순서대로 하나씩만 읽는가
- 매칭하는 동안 다음 영상을 디코딩하는가
- 디코딩이 끝나는 순서가 달라져도 매칭 결과, 진행 표시, 보고하는 오류가 하나씩 읽을 때와 같은가
- 오류나 Ctrl-C로 멈추면 실행 중인 FFmpeg를 끝내고 대기 중인 파일을 시작하지 않는가
- 읽는 도중 볼륨이 분리됐다 다시 연결돼도 잘린 녹음과 영상으로 매칭하지 않고 어느 파일인지 알리는가. 원래 손상된 파일은 읽은 만큼 쓰는가

### 렌더와 데이터 안전

- concat 경로에 공백과 작은따옴표가 있어도 escaping되는가
- 매니페스트 경로가 임시 디렉터리가 아닌 절대 원본 경로인가
- replace에 `amix`가 없고 mix에는 보수 기본값 또는 요청한 카메라/외부 볼륨, HPF, `amix normalize=0`이 있는가
- fallback이 일치 구간마다 올바른 세션 concat 입력을 쓰고 나머지는 카메라음인가
- 녹음을 읽는 모든 렌더·분석 명령이 3초 이상 앞선 정수 초로 탐색해 읽고 그만큼 버리며, 0초부터 읽을 때는 `-ss`를 넣지 않는가
- 다중 구간 경계를 기본 50ms crossfade로 연결하고 출력 길이를 영상에 맞추는가
- fallback에 카메라 오디오가 없거나 구간이 겹치면 렌더 전에 거부하는가
- VideoToolbox 실패 후 libx265 명령을 만드는가
- 소프트웨어 폴백도 실패하면 최종 파일이 남지 않는가
- 종료 코드가 0이어도 녹음 입력의 읽기 오류로 소리가 빠졌으면 결과를 공개하지 않고 libx265로 다시 시도하지 않는가. 다시 읽을 때 재현되지 않는 오류도 실패로 남기고, 필요한 구간 뒤의 오류·디코딩 오류는 성공으로 두는가
- 종료 코드가 0이어도 원본 영상을 끝까지 읽지 못했으면 결과를 공개하지 않고 libx265로 다시 시도하지 않는가. 볼륨이 바로 다시 연결된 경우도 실패로 남기고, 다시 읽어도 같은 오류가 나는 손상된 영상은 읽은 만큼 렌더하는가
- 기존 출력이 `--overwrite` 없이 보존되는가
- 기본 출력명에 자동 suffix가 없고 명시한 prefix/suffix만 적용되는가
- affix의 경로 구분자를 거부하고 원본과 같은 출력 경로는 overwrite도 거부하는가
- 출력이 원본과 같은 파일이거나 원본 폴더에 이미 있는 영상이면 `--overwrite`여도 렌더 전에 오류로 남기는가. 배치의 다른 원본과 분석 뒤 추가된 원본은 dry-run과 process 모두, 다른 폴더의 하드 링크와 probe에 실패한 원본의 보호 대상 포함은 process, 대소문자 차이와 렌더 중 추가된 원본은 렌더러에서 확인한다
- 확장자나 대소문자·유니코드 정규화(NFC/NFD)만 달라 출력 이름이 겹치는 영상을 dry-run과 process 모두 렌더 전에 오류로 남기고, 겹치지 않는 영상은 계속 렌더하는가
- 출력 자리의 폴더를 dry-run, process, 렌더러 모두 영상별 오류로 남기는가. 파일이거나 끊어진 링크인 출력 폴더·상위 경로와 렌더 중 출력 자리에 생긴 폴더는 렌더러 테스트에서 렌더나 공개 전에 거부하는가
- `--overwrite` 없이 렌더 중 같은 이름으로 생긴 출력과 출력 자리의 끊어진 링크를 교체하지 않는가. 공개 실패는 차지한 출력 이름을 되돌리되 그 사이 다른 프로세스가 원자 교체로 둔 파일은 지우지 않고, 영상별 렌더 오류로 남기는가
- 녹음 조각이 출력 경로의 실제 파일을 가리키면 dry-run, process, 렌더러 모두 렌더하지 않는가
- 가로·세로 입력 모두 고정 scale/pad/crop/overlay 없이 원본 표시 해상도를 유지하는가
- 고정 `-r` 없이 `-fps_mode:v passthrough`로 원본 프레임 타임스탬프를 유지하는가
- `--video-mode auto`가 MOV/MP4, `hvc1`·`avc1`, display matrix 없음, SDR, BT.709 또는 미지정 색 기준인 영상만 복사하고 차단 사유를 정해진 순서로 고르는가
- 복사 명령이 `-map 0:v:0 -c:v copy -tag:v <원본 태그>`만 쓰고 영상 필터·bitrate·pix_fmt·색 태그를 넣지 않는가
- `copy`에서 복사할 수 없는 영상은 렌더와 mix 분석 전에 `error`가 되고, 복사 실행 실패는 libx265로 재시도하지 않는가
- dry-run과 process가 `plan_video_processing()`으로 같은 영상 처리 판정을 쓰는가
- HLG/PQ 입력이 설치된 FFmpeg에 없는 `zscale`을 요구하지 않는가
- 음량 안전 분석이 replace의 실제 렌더 구간 또는 component 처리까지 끝낸 mix 합산 신호를 float 상태에서 측정하는가
- 목표 LUFS gain이 true-peak 한계를 넘으면 렌더 전에 중단하는가
- 입력 decoder error와 최종 AAC의 LUFS/true peak/channel/rate/duration/codec 오류가 최종 파일 게시를 막는가
- mono→stereo 복사에 추가 gain이 없고 stereo→mono는 명시한 경우에만 수행되는가

### CLI와 리포트

- `--audio-dir` 생략 시 `VIDEO_DIR`가 분석에 전달되는가
- 영상·레코더 폴더와 `--audio-dir`을 생략한 VIDEO_DIR의 AppleDouble(`._*`) 파일을 선택 목록과 probe에서 빼고, 그 밖의 숨김 파일은 계속 찾는가
- `analyze`가 미디어를 쓰지 않는가
- `process --dry-run`이 렌더러를 호출하지 않는가
- 기본 `analyze`와 `process --mode fallback`이 부분 매칭을 활성화하고 `--full-only`이 분석의 부분 탐색을 생략하는가
- 전체 일치 성공 시 부분 구간 탐색을 추가로 실행하지 않는가
- partial은 fallback process에서만 성공 출력으로 취급되는가
- 부분 성공이 종료 코드 2인가
- 치명적 입력 오류가 종료 코드 1인가
- JSON 필드와 null 가능성이 REPORT_VERSION 계약과 일치하는가
- 기본 한국어와 명시적 영어 사유가 출력되고 미지원 언어는 거부되는가
- 알 수 없는 코덱·FFmpeg 진단이 번역 과정에서 손실되지 않는가
- 사용자 입력 오류에 비밀값이나 전체 subprocess 환경을 출력하지 않는가
- 인자 없는 실행과 `--help`가 대표 명령과 두 오디오 볼륨을 안내하는가
- 기본 `analyze`는 핵심 사람용 목록이고 `--json`에서만 상세 JSON인가
- `--report` 파일과 `process` stdout은 기존 JSON 계약을 유지하는가
- 분석 `--report`가 입력 지문과 번역 전 결과를 저장하고 `process --analysis-report`가 재분석 없이 번들을 복원하는가
- 파일 변경·다른 영상 디렉터리·계획 버전 불일치를 조용히 무시하지 않고 거부하는가
- `analyze`·`process` 리포트 경로가 영상·오디오 확장자이거나 원본 미디어와 같은 파일(대소문자만 다른 경로, 하드 링크, 심볼릭 링크, 재사용 분석 리포트의 오디오, 매칭하지 않은 원본 폴더 미디어)이면 분석·렌더 전에 거부하고 원본을 바꾸지 않는가
- 처리 리포트가 원자 교체로 쓰여 하드 링크로 연결된 다른 파일의 내용을 바꾸지 않고, 같은 경로의 기존 리포트는 새 결과로 교체하는가
- 재사용 분석 리포트가 VIDEO_DIR 밖의 확장자 없는 실제 오디오 경로를 기록했을 때 그 파일의 `.json` 하드 링크를 직접 또는 링크 폴더를 거쳐 리포트로 지정하면 원본 보호 사유로 거부하는가
- 기본 처리 리포트 경로도 원본 보호, 입력 분석 리포트 충돌, 폴더 경로 검사를 받고, analyze가 그 경로에 분석 리포트를 저장하지 않는가
- 상위 경로가 파일이거나 끊어진 심볼릭 링크인 리포트 경로, 블록 장치·`/dev/zero`·쓸 수 없는 FIFO, 쓸 수 없는 폴더에 만들거나 교체할 리포트(기본 처리 리포트 포함), 원본을 연 파일 서술자 경로(`/dev/fd/N`)는 분석 전에 종료 코드 1로 거부하고, 영상·오디오 확장자 거부만 인자 오류(2)로 끝나는가
- 원본 폴더의 `.LRV`·`.THM`·`.XML`과 `.json`이 아닌 일반 파일 리포트 경로는 분석 전에 종료 코드 1로 거부하고 기존 파일을 보존하며, `.JSON` 같은 대문자 확장자와 이름과 무관한 FIFO 리포트는 허용하는가
- 입력 분석 리포트를 `/dev/fd/N`으로 줘도 같은 파일인 처리 리포트를 거부하는가. 이 macOS 동작은 경로 stat의 장치 번호를 바꾼 테스트로 다른 플랫폼에서도 검증하는가
- 경로 검증이 FIFO 입력을 열었다 닫아 기다리던 쓰는 쪽을 끝내지 않는가
- `/dev/null`·FIFO·소켓·터미널과 이름 길이 한도에 가까운 리포트에는 정상적으로 쓰고, 직접 쓰기 판정을 연 대상으로 해 확인 뒤 일반 파일로 바뀐 경로를 제자리에서 쓰지 않으며, 직렬화 실패 시 기존 리포트와 직접 쓰기 대상을 그대로 두는가
- 쓸 수 없는 폴더의 일반 파일은 제자리에서 바꾸지 않고, 심볼릭 링크 리포트는 링크 대상을 바꾸지 않으며, 분석 추천 명령은 링크 대상이 아니라 링크 경로를 재사용하고, 특수 파일에 쓴 분석 리포트 대신 재분석 명령을 추천하는가
- 대소문자나 유니코드 정규화만 다른 기본 처리 리포트 경로에 분석 리포트를 저장하지 않는가
- 전체 일치는 replace, 안전 기준을 통과한 부분 일치는 fallback을 추천하는가
- 짧고 분산되거나 커버리지가 낮은 부분 일치는 처리 보류로 안내하는가
- 추천이 상태, 종료 코드, process 모드를 자동으로 바꾸지 않는가
- 사람용 추천 명령은 안전하게 quoting되고 JSON은 argv 배열이며 분석 옵션을 보존하는가
- fallback 추천 명령은 기준 미달 partial을 제외하고 출력되지 않은 partial 때문에 종료 코드 2를 유지하는가
- 선택 파일·진행률은 stderr에 유지되는가

## 목과 fixture 작성 규칙

```python
rng = np.random.default_rng(20260717)
features = rng.normal(size=(6, 100)).astype(np.float32)
```

- NumPy 배열은 `float32`, shape은 `band x frame`을 사용한다.
- `FFmpegTools`와 `FFmpegRenderer`는 `MagicMock(spec=...)`으로 잘못된 메서드 호출을 조기에 잡는다.
- subprocess 결과는 `CompletedProcess`로 성공·실패·stderr를 명시한다. 출력을 나눠 읽거나 도중에 끝내는 동작은 `tmp_path`에 만든 대역 실행 파일로 확인한다.
- 단위 테스트는 실행하는 컴퓨터의 저장 장치를 조회하지 않는다. `conftest.py`가 기본값을 SSD가 아닌 장치로 정하므로, 동시 디코딩을 확인할 때만 SSD로 바꾼다.
- 파일은 `tmp_path`에 만들고 사용자 홈의 실제 미디어를 참조하지 않는다.
- 날짜는 timezone-aware UTC를 사용한다.
- 예외 타입뿐 아니라 운영자가 이해할 수 있는 핵심 메시지도 확인한다.

## 실행 순서

```bash
# RED를 빠르게 확인
uv run pytest tests/unit/test_matching.py::test_specific_case -q

# 관련 모듈 GREEN
uv run pytest tests/unit/test_matching.py -q

# 전체 회귀
uv run pytest tests/unit -q

# 실제 CLI/FFmpeg 합성 회귀(병렬 실행)
bash scripts/test-e2e.sh

# 커버리지 상세
uv run pytest tests/unit --cov --cov-report=term-missing
```

## 성능 테스트

```bash
uv run python scripts/benchmark_matcher.py
uv run python scripts/benchmark_matcher.py --partial
```

기본 입력은 50ms hop의 12시간 특징과 60초 영상 200개다. 결과에는 총시간, 영상당 p95, peak RSS가 나온다. `--partial`은 서로 멀리 떨어진 24초 구간 두 개 사이에 12초 무관 구간을 넣어 전체 매칭을 실패시키고, 부분 전역 재탐색과 연속 창 로컬 추적을 실제로 수행한다. 알고리즘 변경 검토 시 두 모드를 측정하고 p99도 기록한다.

2026-12-26 Apple M2 Max 측정 기준:

```text
mode              total      p95      p99      peak RSS
default           4.899 s   0.025 s  0.026 s   376.5 MB
--partial        24.465 s   0.125 s  0.129 s   473.7 MB
```

CI 환경 차이 때문에 엄격한 wall-clock 단위 테스트로 만들지 않는다. 대신 알고리즘 변경 PR에 동일 하드웨어 전후 수치를 기록한다.

## 합성 FFmpeg E2E

실제 파일을 저장소에 넣지 않는다. `mktemp -d` 아래에서 고정 seed의 합성 noise를 만들고 분할 레코더·카메라 영상을 구성한다. 부분 폴백 fixture는 22초 영상 안에 서로 떨어진 6초 레코더 구간 두 개와 무관한 카메라음 구간을 배치한다.

VideoToolbox가 없는 CI에서는 재인코딩이 libx265로 실행된다. 재생 시각만 확인하는 `test_camera_audio_offset.py`는 `FAST_CLI`로 libx265 preset만 `ultrafast`로 바꾸고, 나머지 E2E는 배포 명령을 그대로 실행한다. `ultrafast`는 화소값에 오차를 만들므로 색·밝기를 재는 검증에는 쓰지 않는다.

`bash scripts/test-e2e.sh`가 다음을 자동 검증한다.

- WAV·AIFF·FLAC·M4A·MP3 녹음의 시작 직후, 조각 경계 앞뒤, 경계를 걸치는 구간, 세션 끝, 단일 조각에서 탐색해 읽은 PCM이 처음부터 디코딩한 PCM과 같은가. 뒤쪽 구간을 렌더할 때 앞 조각의 패킷을 읽지 않는가. FFmpeg가 해당 탐색을 거부하는 버전이면 M4A·MP3의 읽기량 검증만 건너뛴다
- 앞 조각의 `duration`이 추정값인 MP3 녹음에서도 매칭한 조각의 소리를 읽는가
- 두 조각이 한 세션이 되는가
- 시작점이 약 3.00초인가
- 기본 임계값에서 `matched`인가
- `--video-mode encode` process 결과가 180×320 세로, 24fps, HEVC 10-bit, AAC 48kHz를 유지하는가
- VFR 원본의 프레임 타임스탬프가 재인코딩과 기본 복사 모두에서 유지되는가
- 기본 `auto`가 호환 H.264·`hvc1` HEVC 원본의 영상 패킷 hash와 pts/dts, 색 범위·색 태그를 그대로 복사하고 cover image를 제외하는가
- B-frame 지연 편집 목록과 영상 시작 오프셋 편집 목록이 있는 원본을 복사해도 첫 영상·오디오 시작 시각 차이가 원본과 같고, 흰 프레임과 외부 녹음 클릭의 시각 차이가 반 프레임 미만인가
- 카메라 오디오가 0.5초 늦게 시작하는 PCM 원본을 replace, mix, fallback과 복사·재인코딩 모두로 렌더해도 외부 녹음 클릭이 흰 프레임과 반 프레임 안에 맞고, mix와 fallback의 카메라음 표식도 원본 시각에 남는가. 녹음이 카메라 오디오보다 늦게 시작해 출력 앞을 무음으로 채우는 경우에도 클릭이 맞는가. 녹음이 영상 끝보다 시작 차이 안에서 먼저 끝나도 replace, mix, fallback이 렌더하고 클릭이 맞으며, replace·fallback은 출력 끝을 무음으로 채우지 않는가. 영상이 늦게 시작하는 원본의 기존 배치도 유지되는가
- 카메라 오디오가 ffprobe 기본 탐색 범위 밖(6초)에서 시작하는 MKV(PCM)·WebM(Opus) 원본을 replace, mix, fallback으로 렌더해도 외부 녹음 클릭이 흰 프레임과 반 프레임 안에 맞는가. mix·fallback의 카메라음 표식이 원본 시각에 남고, MKV(AAC)도 mix의 카메라음 표식이 원본 시각에 남는가. 단일 오디오 트랙인 각 원본에서 기본 ffprobe가 오디오 시작을 0으로 보고한다는 재현 전제를 먼저 확인한다
- 첫 트랙이 6초 늦고 두 번째 트랙이 기본값인 MKV에서 CLI와 공개 Python API가 모두 첫 트랙으로 매칭하고, replace 출력의 외부 녹음 클릭이 흰 프레임과 반 프레임 안에 맞는가 두 번째가 무음 기본 트랙인 경우 mix와 fallback에서 첫 트랙의 카메라음 표식이 남는가
- Opus pre-skip이 처음 네 패킷을 모두 건너뛰는 WebM에서 외부 녹음 클릭과 흰 프레임이 반 프레임 안에 맞는가
- 회전·상하 반전 display matrix, HLG, BT.601 원본은 `auto`에서 재인코딩되고, `copy`에서는 출력 없이 `error`가 되는가
- WAV·AIFF·FLAC·M4A·MP3·ADTS 녹음의 다음 조각이 사라지면 replace, mix, fallback, 음량 안전, 재인코딩 모두 `--overwrite` 대상이던 기존 결과를 보존하고 오류를 내는가. 렌더가 끝나기 전에 조각이 돌아와도 오류인가. 영상이 끝난 뒤의 조각이 사라졌거나, 헤더를 마무리하지 못한 WAV, 잘린 녹음, 손상된 카메라, 무음 녹음은 성공하는가
- `encode`가 회전·HLG 원본에 기존 변환을 적용하고, full range 8-bit 원본의 Y 값을 10-bit limited range로 실제 변환하는가
- 원본/외부 볼륨 override와 HP80 mix가 합산 뒤 static gain·AAC 재검증을 통과하는가
- auto dry-run이 두 원본을 float로 측정하고 렌더 없이 `mix_recommendation`만 보고하는가
- auto 일반 실행이 추천 `MixPolicy`를 렌더에 적용하고 최종 AAC 음량 검증까지 통과하는가
- 두 부분 구간만 레코더음으로 교체되고 사이·앞뒤는 카메라음으로 남는가
- stereo 카메라음과 mono 레코더음의 채널 레이아웃 차이에도 렌더되는가
- 구간별 RMS가 설정한 레코더/카메라 볼륨 차이를 반영하는가
- 부분 리포트가 `segments`와 `coverage_ratio`를 제공하는가
- 사람용과 JSON 분석 출력 모두에서 전체 매칭은 `replace`, 기준을 통과한 부분 매칭은 `fallback` 추천을 영상별로 제공하는가
- 별도 플래그 없이 부분 매칭을 찾고 실행 가능한 배치 `fallback` 명령을 추천하는가
- 반복되는 끝 구간을 과도한 clock drift로 오인해 외부 음원 속도를 바꾸지 않는가
- 저장한 분석 리포트를 process에서 재사용할 때 오디오 분석·영상 매칭 없이 렌더하는가
- 분석 리포트를 재사용할 때 분석 뒤 원본 폴더에 추가된 같은 이름의 영상을 dry-run과 process 모두 덮어쓰지 않고 `error`로 남기는가
- 선택 파일과 세 단계 진행률, 한국어 JSON 리포트가 분리 출력되는가
- static gain만 적용한 최종 AAC가 목표 LUFS, 최대 dBTP, stereo, 48kHz 검증을 통과하는가
- 임시 디렉터리 삭제 후 저장소에 미디어가 남지 않는가

수동으로 매체를 살펴볼 때만 [운영 가이드](../operations/guide.md)의 smoke 절을 사용한다.

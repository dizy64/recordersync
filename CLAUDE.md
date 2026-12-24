# recordersync 개발 지침

분할된 레코더 녹음을 논리 세션으로 구성해 영상과 매칭하는 macOS CLI다. Python 3.14+, uv, FFmpeg/ffprobe를 사용한다. 새 환경에서 CI와 맞추려면 `export UV_PYTHON=3.14`로 인터프리터를 지정한다. `AGENTS.md`는 이 파일을 가리킨다. 문서는 `docs/{관심사}/{file-name}.md`에 소문자 kebab-case로 작성한다.

## 변경 범위에 맞는 근거

- 작업은 [전용 worktree](CONTRIBUTING.md)에서 진행한다. 기존 작업용 worktree가 있으면 재사용한다. 기능이 바뀌는 변경은 최신 `main`에서 만든 공유 브랜치 `release/next`에서 분기한다.
- **기능이 바뀌지 않는 변경은 프로젝트 버전을 올리지 않고 `main`에 바로 반영한다.** 문서, 테스트, CI, 개발 도구와 환경, 저장소 지침처럼 설치한 프로그램의 동작과 배포 의존성에 영향이 없는 작업이 해당한다. 최신 `main`에서 분기해 PR 없이 직접 push하거나, `main` 대상 PR을 만들어 CI와 리뷰를 확인하고 병합한다. 보호 규칙이 직접 push를 거부하면 PR로 반영한다. 기능 변경이 섞였거나 영향이 분명하지 않으면 `release/next`를 거친다.
- 제품 범위·원본 보호는 [제품 정책](docs/product/concept.md), 매칭·렌더·성능은 [아키텍처](docs/design/architecture.md), 회귀 검증과 대역은 [테스트 전략](docs/development/testing.md)에서 관련 부분을 확인한다.
- 기존 작업을 이을 때는 [인수인계](docs/project/handoff.md), 설치·운영은 [운영 가이드](docs/operations/guide.md), JSON 변경은 [리포트 계약](docs/reference/report-schema.md), 개인정보·취약점은 [보안 정책](SECURITY.md)을 확인한다.

## 핵심 계약

- `--audio-dir` 생략 시 `VIDEO_DIR`에서 레코더 오디오도 찾는다.
- 원본 미디어를 수정·이동·삭제하지 않는다.
- `ambiguous`, `unmatched`, `error` 결과는 렌더하지 않는다. `partial`은 사용자가 `fallback`을 명시한 경우에만 렌더한다.
- dry-run과 실제 process의 렌더 대상 판정은 `is_renderable_match()` 정책을 공유한다.
- 사용자가 명시하지 않은 mix, fallback, overwrite를 자동 선택하지 않는다.
- 레코더 조각은 중간 대용량 파일로 합치지 않고 논리 세션과 concat 입력으로 다룬다.
- 여러 영상이 같은 외부 오디오 구간에 매칭되는 것을 허용한다.
- 렌더는 임시 출력 성공 후 최종 경로로 원자 이동한다. `--overwrite`가 없으면 렌더 중 같은 이름으로 생긴 파일도 교체하지 않는다.
- 사용자 미디어·리포트·절대 경로·비밀정보를 저장소나 테스트 fixture에 넣지 않는다.
- subprocess는 인자 배열과 `shell=False`를 유지한다.
- 선택 파일과 진행률은 stderr에 출력한다. `analyze` stdout은 기본 사람용 목록이고 `--json`에서만 전체 JSON이며, `process` stdout과 `--report` 파일은 JSON을 유지한다.
- `analyze`의 처리 모드 추천은 안내만 제공한다. 추천이 process 모드, 종료 코드, 렌더 허용 여부를 자동으로 바꾸면 안 된다.
- 분석 `--report`의 재사용 입력은 경로·size·mtime을 검증하며, 불일치 시 조용히 재분석하지 않고 실패한다.
- `REPORT_VERSION`이나 JSON 필드 계약을 변경하면 버전별 JSON Schema와 실제 payload 검증 테스트를 함께 갱신한다.
- 기능이 바뀌는 개별 작업 PR의 대상은 `release/next`다. 프로젝트 버전과 태그를 유지하고 사용자 변경은 [변경 이력](docs/project/changelog.md)의 Unreleased에 기록한다.
- [릴리스 절차](docs/operations/releasing.md)에 따라 `main`에서 Release를 수동 실행한다. `preview`로 변경 범위를 확인하고 한국어 노트 `docs/releases/vX.Y.Z.md`를 준비한 뒤 `prepare`로 `pyproject.toml`, `recordersync.__version__`, `uv.lock`의 프로젝트 버전을 한 번만 함께 올린다.
- `release/next` → `main` 릴리스 PR 병합 후 해당 `main` 커밋의 CI 성공과 게시 승인을 확인하고 `publish`로 그 커밋에만 `vX.Y.Z` 태그와 GitHub Release를 만든다. 게시 확인까지 브랜치를 보존하고 기존 태그는 옮기지 않는다.
- 원본/외부 오디오 볼륨은 각각 0.0–1.0이다. mix 기본값은 카메라 1.0, 외부 `10^(-12/20)`, 외부 HP80이며 사용자가 두 볼륨과 HPF를 덮어쓸 수 있다. fallback은 양쪽 1.0이고 replace에서는 카메라 볼륨을 적용하지 않는다.
- mix는 합산 뒤 `-16 LUFS`, `-1 dBTP`, stereo, `0.5 LU` 허용 오차의 음량 안전 정책을 기본 적용한다. replace는 네 값을 모두 명시할 때만 활성화한다. 동적 처리를 자동 적용하지 않고 최종 AAC 재검증 실패 파일을 게시하지 않는다.

## 목표 프로파일

- 출력: MP4, 회전 적용 후 원본 표시 해상도와 프레임 타임스탬프/VFR 유지
- 영상 처리: `--video-mode auto` 기본값은 호환 원본 스트림을 복사하고, `encode`는 항상 재인코딩하며, `copy`는 복사할 수 없는 영상을 렌더하지 않고 `error`로 남긴다.
- 복사 조건: MOV/MP4, `hvc1` HEVC 또는 `avc1` H.264, 회전·반전 display matrix 없음, HDR 아님, primaries·matrix가 BT.709 또는 미지정. 복사는 color range를 바꾸지 않는다.
- 인코딩: HEVC 10-bit, VideoToolbox 50Mbps, BT.709 SDR limited range, `hvc1`
- 오디오: AAC 48kHz 256kbps
- VideoToolbox 실패 시 libx265 10-bit 폴백. 스트림 복사 실패는 재인코딩으로 재시도하지 않는다.

렌더 필터에 고정 `scale`, `pad`, `crop`, 배경 `overlay`를 추가하지 않는다. 세로 영상은 세로 픽셀 배열로 출력하고, 가로·세로 모두 원본 표시 해상도를 보존한다. 고정 `-r`을 추가하지 않고 인코딩에서는 `-fps_mode:v passthrough`를 유지한다. 복사 명령에는 인코딩·색 태그 옵션을 넣지 않고 첫 영상 스트림만 매핑한다. JSON 필드와 상태값은 번역하지 않고 `reason`만 `ko/en`으로 직렬화하며 CLI 기본값은 `ko`다.

`analyze`는 전체 일치가 실패한 영상의 부분 구간까지 기본 진단하고 `--full-only`에서만 부분 탐색을 생략한다. 전체 일치가 성공하면 부분 탐색을 추가 실행하지 않는다. `process --mode fallback`은 일치 구간에 레코더음을 쓰고 나머지 구간에 카메라음을 쓴다. 승인 구간은 영상 타임라인에서 정렬되고 겹치지 않아야 하며, 기본 50ms crossfade로 경계 클릭을 완화한다. 부분 매칭은 `partial`, `coverage_ratio`, `segments`를 보존한다. 출력 버전과 필드별 호환성은 [리포트 구현](recordersync/report.py)과 버전별 스키마를 대조한다.

사람용 `analyze` 마지막에는 배치 전체의 권장 `process` 명령을 셸 형식으로 표시하고, `analyze --json`과 분석 `--report`에는 같은 명령을 `recommended_command` argv 배열로 제공한다. fallback 추천 명령은 `--recommended-only`로 안전 기준을 통과한 부분 매칭만 렌더한다. 이 추천은 렌더를 자동 실행하거나 사용자가 명시한 process 모드를 바꾸지 않는다. 분석 `--report`를 지정하면 추천 명령에 `--analysis-report`를 포함해 디코딩과 매칭을 반복하지 않는다. stdout JSON은 재사용 계획으로 간주하지 않는다.

기본 출력 파일명은 `<원본 stem>.mp4`이며 자동 접두사·접미사를 붙이지 않는다. 사용자가 명시한 `--output-prefix/--output-suffix`만 적용하고 경로 구분자를 거부한다. 어떤 경우에도 출력 경로가 원본 영상과 같은 파일이거나 원본 폴더에 이미 있는 영상이면 `--overwrite` 여부와 무관하게 렌더하지 않는다. 레코더 오디오와 같은 파일인 출력도 같다. 배치의 여러 영상이 같은 출력 경로가 되면 어느 것을 남길지 고르지 않고 모두 렌더하지 않는다.

## 검증과 병합

- 정책 변경은 I/O와 분리해 관련 단위 테스트에서 의도한 실패를 먼저 확인하고 최소 구현 후 다시 검증한다. 문서 변경은 diff와 링크, 언급한 명령·계약의 실제 동작을 대조한다. 변동하는 테스트 수나 커버리지는 지침에 고정하지 않는다.
- `bash scripts/check.sh`로 Ruff(복잡도 포함), strict mypy, 문서 링크·버전, 단위 테스트와 커버리지 하한, 의존성 감사와 패키지 빌드를 동시에 확인한다. 통과한 검사는 한 줄, 실패한 검사는 전체 출력을 표시한다. 알고리즘 변경은 전체 테스트와 `uv run python scripts/benchmark_matcher.py`도 실행한다.
- 실제 CLI·코덱 경계는 `bash scripts/test-e2e.sh`로 검증한다. 임시 디렉터리의 고정 seed 합성 미디어만 사용하고 사용자 파일과 네트워크에 접근하지 않는다.
- PR에는 변경 이유와 검증 근거, 관련 성능·데이터 안전 영향과 남은 위험을 기록한다. 최신 대상 브랜치 기준 `Unit Tests`, `Synthetic FFmpeg E2E`, `Lint, Types, Security, Complexity, Build` 통과와 리뷰 대화 해소를 확인하고 GitHub PR에서 병합한다. 병합 후 개별 작업 브랜치를 정리한다.
- 긴급 상황에도 보호 규칙을 우회하지 않는다. 보호 설정 변경이 필요하면 이유와 복구 시점을 먼저 기록하고 별도 승인을 받는다.

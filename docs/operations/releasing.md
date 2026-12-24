# 릴리스 절차

한 주기의 기능 변경을 `release/next`에 모아 프로젝트 버전을 한 번 올린다. 문서, 테스트, CI, 개발 환경처럼 기능이 바뀌지 않는 변경은 이 절차 없이 `main`에 바로 반영한다. 릴리스 PR을 병합한 뒤 `publish`가 끝날 때까지는 반영하지 않는다. [Release 워크플로](../../.github/workflows/release.yml)는 **Actions → Release → Run workflow**에서 실행 브랜치로 항상 `main`을 선택한다. 태그 push로는 실행되지 않는다. 배포 대상은 GitHub Release이며 PyPI에는 게시하지 않는다.

| operation | part | version | 결과 |
| --- | --- | --- | --- |
| `preview` (기본) | `patch`, `minor`, `major` | 비움 | 변경 목록과 다음 버전 확인 |
| `prepare` | 미리보기와 같은 값 | 확인한 숫자 세 부분 | `release/next`에 버전 커밋 하나 추가 |
| `publish` | 사용하지 않음 | 준비한 버전 | 검증된 병합 커밋에 태그와 릴리스 게시 |

이 워크플로를 처음 도입하는 PR은 기존 절차로 `main`에 반영한 후 다음 주기부터 사용한다. 자동 리뷰 워크플로 자체가 달라지는 PR에서는 리뷰가 생략될 수 있다. 성공 표시만으로 완료 처리하지 말고 최종 커밋의 리뷰 총평을 확인한다.

## 1. 작업 모으기

진행 중인 원격 `release/next`를 재사용한다. 새 주기를 시작할 때만 승인된 범위에서 다음 명령으로 최신 `main`에서 만든다.

```bash
git fetch origin main --tags
git push origin refs/remotes/origin/main:refs/heads/release/next
```

[개발 가이드](../../CONTRIBUTING.md)에 따라 기능이 바뀌는 작업은 `release/next`에서 분기하고 이 브랜치로 PR을 보낸다. `main` 보호 규칙은 `release/next`에 자동 적용되지 않으므로 각 PR의 최종 CI·자동 리뷰와 미해결 의견을 직접 확인한 뒤 병합한다. 프로젝트 버전과 태그는 유지한다. 사용자에게 보이는 변경은 [변경 이력](../project/changelog.md)의 Unreleased에 모은다.

## 2. preview와 릴리스 노트

최신 `main`이 후보 브랜치에 포함됐는지 확인한다. `main`에 바로 반영한 변경이 있으면 `release/next`에 먼저 합친다. 호환성을 깨는 변경은 major, 호환되는 기능 추가는 minor, 수정은 patch로 정하고 가장 큰 변경에 맞춰 `preview`를 실행한다. 실행 요약의 다음 버전과 작업 로그의 직전 태그 이후 커밋을 병합된 PR과 대조한다. 다음 버전의 태그가 이미 있으면 미리보기와 준비를 중단한다. 후보 브랜치가 없으면 미리보기만 `main` 기준으로 가능하다.

변경 이력의 해당 항목을 이번 버전으로 정리하고 `docs/releases/vX.Y.Z.md`를 작성해 PR로 `release/next`에 포함한다.

- 첫 문단에 사용자가 체감할 핵심 변화와 필요한 조치를 한국어로 요약한다. 추가·변경·수정 중 해당하는 항목만 쓰고 발생 조건, 달라진 결과, 관련 PR 또는 이슈 번호를 적는다.
- 기본값, 호환성, 미디어 처리나 리포트 재사용에 영향이 있으면 **업데이트 시 참고 사항**에 대상과 조치 순서, 제한을 명시한다. 필요한 경우 검증한 CLI 예시를 넣는다.
- 중복·취소된 변경과 미완료 작업, 내부 기록, 개인 경로, 사용자 미디어 정보와 비밀정보를 제외한다. 파일 전체가 그대로 공개된다.

## 3. prepare와 릴리스 PR

같은 증가 단위와 `v`를 뺀 버전(예를 들어 `0.5.1`)으로 `prepare`를 실행한다. 노트가 비어 있거나 버전이 이미 바뀌었으면 실패한다. 봇이 만든 커밋은 `pyproject.toml`, `recordersync/__init__.py`, `uv.lock`의 프로젝트 버전만 바꿔야 한다. 의존성 버전은 유지한다.

갱신한 `release/next`에서 다음을 검증한다. 예시 버전을 이번 버전으로 바꾼다.

```bash
release_version=0.5.1
uv lock --check
uv run --locked python scripts/check_release_version.py "v${release_version}"
bash scripts/check.sh
bash scripts/test-e2e.sh
```

버전 커밋이 올라간 뒤 `release/next` → `main` 릴리스 PR 하나를 열고 포함된 PR·종료할 이슈·검증 결과·노트를 연결한다. 수정이 필요하면 같은 버전에서 수정하고 재검증한다. 최신 `main` 기준 `Unit Tests`, `Synthetic FFmpeg E2E`, `Lint, Types, Security, Complexity, Build` 통과와 자동 리뷰 완료, 미해결 대화가 없음을 확인하고 GitHub에서 병합한다. 게시가 끝날 때까지 `main`과 `release/next`를 유지한다.

## 4. publish와 복구

병합 커밋의 `main` push CI가 성공하고 게시 승인을 받은 뒤 같은 버전으로 `publish`를 실행한다. 읽기 전용 작업에서 버전과 노트를 검사하고 전체 품질 검사와 빌드를 수행한다. 게시 작업은 같은 저장소의 릴리스 PR 병합 커밋, CI 성공, 최신 `main` 여부를 확인한다. 해당 커밋을 직접 가리키는 경량 태그 `vX.Y.Z`를 만들고 검토한 노트, wheel과 소스 배포 파일을 함께 게시한다.

```bash
gh release view "v${release_version}" --json tagName,name,body,assets
git fetch origin main --tags
git rev-parse "v${release_version}^{commit}" origin/main
```

두 커밋이 일치하는지, 릴리스 제목·본문·산출물 두 개와 설치 후 버전이 맞는지 확인한다. 확인 후 공유 브랜치를 정리하고 다음 주기는 최신 `main`에서 시작한다.

- 태그만 만들어졌으면 같은 커밋과 버전으로 `publish`를 다시 실행한다. 초안이 남았다면 대상과 첨부 파일을 먼저 점검한다.
- 준비 후 다른 커밋에 같은 태그가 만들어졌다면 기존 태그를 옮기지 않는다. 충돌 경위를 확인하고 승인된 미사용 버전으로 세 파일과 노트를 수정하는 PR을 거쳐 다시 검증한다. 이미 병합했다면 최신 `main`을 반영한 `release/next`에서 복구용 릴리스 PR을 새로 연다.
- 게시 전에 `main`이 바뀌었다면 릴리스 PR의 병합 커밋과 새 변경을 대조하고 승인된 대상과 노트, 해당 커밋의 검증된 산출물로 수동 복구한다.
- 이미 게시한 버전의 수정은 새 patch 릴리스로 진행한다.

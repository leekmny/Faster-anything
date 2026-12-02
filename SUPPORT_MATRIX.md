# 지원 범위

기준 호스트는 Windows x64 및 Python 3.12다. 새 셸에서 `uv sync --locked --extra dev` 후 `uv run --locked --extra dev fasteranything doctor`를 실행하면 현재 PATH와 Python 환경에서 확인한 도구 상태가 표시된다.

| 경로 | 필요 조건 | 3단계 지원 범위 |
| --- | --- | --- |
| Core / UI | Python 3.12, uv 또는 pip. UI는 별도 ui extra의 PySide6 필요 | SQLite 작업 서비스와 프로파일링·최적화·조회·내보내기 CLI. GUI는 팀원 담당 |
| AI | 공식 Codex CLI, 전용 프로필에 로그인한 ChatGPT 계정 | App Server v2의 계정·모델 조회, 브라우저 로그인, 스레드·턴, 스트리밍과 취소. 빈 프로필에서 생성은 BLOCKED |
| Rust | rustc, cargo, maturin 1.10.2, 타깃에 맞는 링커 | PyO3 0.27.2와 Cargo.lock으로 release 빌드. Windows x64에서는 MSVC 개발자 셸 또는 MinGW GNU 타깃을 사용 |
| Go | Go 1.21 이상, 호환 GCC 또는 MinGW-w64 | c-shared, ctypes C ABI와 Free. DLL은 격리 워커에서 로드하며, 적용한 프로젝트의 Python에도 fasteranything이 필요하다 |
| C++ | cpp extra의 nanobind·CMake·Ninja, 호환 C++ 컴파일러 | Release 확장 모듈. MSVC는 개발자 셸에서 실행한다 |
| Zig / Nim / Mojo / Julia | 후속 backend 등록 대상 | UNSUPPORTED |
| WHOLE_PROJECT | 프로젝트 단위 포팅 | UNSUPPORTED |

doctor의 READY는 현재 셸에서 확인한 도구 상태다. 각 후보의 빌드 결과와 실제 호출 수는 별도로 확인한다. 도구가 없는 언어는 BLOCKED와 사유를 남긴다. 팀원 모듈이 없는 상태에서는 `--fixture`로 코어 경로를 시험할 수 있다. 실제 평가에는 static, dynamic, benchmarks 모듈이 모두 필요하다.

## 3단계 실행

아래 PowerShell 예시는 합성 모델이 제공한 Go·C++ 본문을 실제 컴파일러로 빌드한다. 대표 진입점의 결과와 native 호출은 실측한다. 팀 모듈이 반환하는 동작 판정·벤치마크 표본·신뢰구간은 합성 데이터다. `--state-dir`에는 원본 프로젝트 밖의 디렉터리를 지정한다.

```powershell
uv sync --locked --extra dev --extra rust --extra cpp
$result = uv run --no-sync fasteranything optimize examples/golden/01_floor_div_trap --target sum_half_floor --language Go --language 'C++' --fixture --state-dir tmp/jobs | ConvertFrom-Json
uv run --no-sync fasteranything inspect $result.data.job_id --state-dir tmp/jobs
uv run --no-sync fasteranything export $result.data.job_id --format public --state-dir tmp/jobs
uv run --no-sync fasteranything export $result.data.job_id --format internal --state-dir tmp/jobs
uv run --no-sync pytest -q -rs
```

`--spec workload.json`은 프로파일링 입력과 함께 `languages`, `confirmation_argv`, `policy`를 받는다. 별도의 독립 실행 명령을 등록하거나 팀 모듈이 생성한 독립 계획을 쓸 수 있다. 기본 예산은 언어당 최초 후보 2개, 후보당 수정 3회, 작업당 모델 호출 24회, 벽시계 1,800초다. Codex 공급자로 필수 `token_limit`을 강제할 수 없으면 호출 전에 차단한다. [Go 빌드 모드](https://pkg.go.dev/cmd/go#hdr-Build_modes) · [cgo 포인터 규칙](https://pkg.go.dev/cmd/cgo#hdr-Passing_pointers) · [nanobind CMake 설정](https://nanobind.readthedocs.io/en/latest/building.html)

## 프로젝트 프로파일링

저장소 루트에서 다음 명령을 실행한다. `--` 뒤에는 원래 프로그램을 실행할 argv를 넣는다. 실행 명령을 생략하면 등록한 인터프리터로 프로젝트의 `main.py`를 실행한다.

```powershell
uv run --locked fasteranything profile examples/golden/02_compute_kernel --target checksum --input input.json
uv run --locked fasteranything profile examples/golden/01_floor_div_trap --target sum_half_floor -- python main.py input.json
```

다른 작업 폴더, 인터프리터, 표준 입력, 환경변수 또는 언어 override가 필요하면 `fasteranything profile --spec workload.json`으로 넘긴다. 예를 들어 다음 명세는 대표 입력의 해시를 기록하고 같은 입력으로 원래 모듈을 실행한다.

```json
{
  "project_path": "examples/golden/02_compute_kernel",
  "entrypoint": "main.py",
  "argv": ["python", "main.py", "input.json"],
  "cwd": ".",
  "representative_inputs": ["input.json"],
  "targets": ["main.py:checksum"],
  "language_overrides": {"checksum": "rust"}
}
```

## Rust 스모크와 Codex 연결

Rust 컴파일러, Cargo 및 링커가 있는 셸에서 실행한다. Windows GNU 타깃은 MinGW의 `x86_64-w64-mingw32-gcc`와 `dlltool`을 PATH에서 찾을 수 있어야 한다. `--workspace`는 새 디렉터리를 지정한다. 각 예제의 `smoke.json`과 그 파일이 참조하는 바이너리·래퍼·빌드 기록이 여기에 생긴다.

```powershell
uv run --locked --extra rust python scripts/stage2_smoke.py --provider fixture --workspace tmp/stage2-run
uv run --locked --extra dev --extra rust pytest -q
```

`--provider fixture`는 골든 함수의 Rust 본문을 공급한다. 컴파일과 워커 호출에는 로컬 도구체인과 실제 확장 모듈을 쓴다. floor 예제는 음수 내림 나눗셈, 절삭 오답, 전체 폴백을 비교한다. checksum 예제는 원래 입력을 읽고 만든 프로그램 출력까지 대조한다.

실제 모델을 사용할 때는 앱 전용 홈으로 `CodexProvider(codex_home=...)`를 열어 `begin_login()`을 호출한다. 기존 계정이 있으면 그 계정을 재사용한다. 로그인 시도가 반환되면 `open_browser()`로 공식 로그인 화면을 열고 `wait_login(attempt)`로 완료를 기다린다. 로그인한 전용 홈을 스모크에 `--provider codex --codex-home <앱 전용 경로>`로 전달한다. 이 모드는 사용량이 발생할 수 있다. 앱은 토큰 저장을 공식 CLI에 맡긴다. 홈 인자를 생략하면 새 임시 홈을 쓴다. 프로파일링과 fixture 스모크는 Codex 인증 없이 실행할 수 있다. [Codex App Server](https://developers.openai.com/codex/app-server/) · [Codex 인증](https://developers.openai.com/codex/auth/)

1단계 작성 환경은 Windows x64, Python 3.12.10, uv 0.13.8, Git 2.56.0.windows.4, GitHub CLI 2.104.0, Codex CLI 0.172.0이다. Python 패키지별 설치 버전과 배포물 해시는 `uv.lock`에서 확인할 수 있다. Git 연동과 로그인 상태 조회에는 각 도구의 공식 인터페이스를 사용한다. [GitHub CLI 인증과 Git](https://cli.github.com/manual/gh_auth_setup-git) · [Codex 인증](https://developers.openai.com/codex/auth/)

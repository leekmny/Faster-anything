# 지원 범위

기준 호스트는 Windows x64 및 Python 3.12다. 새 셸에서 `uv sync --locked --extra dev` 후 `uv run --locked --extra dev fasteranything doctor`를 실행하면 현재 PATH와 Python 환경에서 확인한 도구 상태가 표시된다.

| 경로 | 필요 조건 | 2단계 지원 범위 |
| --- | --- | --- |
| Core / UI | Python 3.12, uv 또는 pip. UI는 별도 ui extra의 PySide6 필요 | 계약, 로컬 실행기, fixture 서비스. 실제 GUI는 팀원 담당 |
| AI | 공식 Codex CLI, 전용 프로필에 로그인한 ChatGPT 계정 | App Server v2의 계정·모델 조회, 브라우저 로그인, 스레드·턴, 스트리밍과 취소. 빈 프로필에서 생성은 BLOCKED |
| Rust | rustc, cargo, maturin 1.10.2, 타깃에 맞는 링커 | PyO3 0.27.2와 Cargo.lock으로 release 빌드. Windows x64에서는 MSVC 개발자 셸 또는 MinGW GNU 타깃을 사용 |
| Go | Go, CGO 활성화, 호환 gcc/MinGW-w64 | c-shared + C ABI 도구 조사. DLL은 후보별 워커 프로세스에서만 사용 |
| C++ | nanobind, CMake, Ninja와 컴파일러 또는 MSVC cl.exe | 빌드 도구 조사. MSVC는 개발자 셸에서 실행 |
| Zig / Nim / Mojo / Julia | 후속 backend 등록 대상 | UNSUPPORTED |
| WHOLE_PROJECT | 프로젝트 단위 포팅 | UNSUPPORTED |

doctor의 READY는 현재 셸에서 확인한 도구 상태다. 각 후보의 빌드 결과와 실제 호출 수는 별도로 확인한다. 필수 도구가 없으면 BLOCKED 사유를 남긴다. `optimize`, `inspect`, `export`, `gui`는 NOT_CONFIGURED와 종료 코드 2를 반환한다.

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

# `fasteranything.dynamic` 동적 검증 엔진 안내서

**담당**: 신능일 (`feat/dynamic`) · **모듈 버전**: `0.1.0` · **프로토콜**: `0.1.0`

`fasteranything.dynamic`은 원본 Python 기준 구현과 네이티브 포팅 후보를 격리 실행 환경(`ExecutionService`)에서 대조해 반환값·예외·부작용·파일 I/O·실제 네이티브 호출 경로를 검증하고, 불일치 시 별도 자식 계획(`child plan`)에서 최소 반례를 축소하는 동적 검증 모듈입니다.

## 1. 아키텍처 및 책임 분리

| 구성 요소 | 파일 | 책임 |
| --- | --- | --- |
| `TestGenerator` | `src/fasteranything/dynamic/generator.py` | `SemanticContract`·`source_manifest`·`obligation_id` 기반 결정적 사례 생성(Hypothesis + 경계/가드 사례) 및 `test_plan_sha256` 동결 |
| `ObservationAdapter` | `src/fasteranything/dynamic/observation.py` | `ExecutionService.run_worker_batch` / `run_process` 호출, 격리 작업 복사본 스테이징, 입력 변경·별칭·로드된 바이너리 SHA-256·심볼 진입·파일 diff 관찰 |
| `Comparator` | `src/fasteranything/dynamic/comparator.py` | 버전 관리된(`COMPARATOR_VERSION="0.1.0"`) 의미 계약 비교기(`bool`/`int`, `bytes`/`str`, 실수 오차·특수 실수, 예외, mutation/alias, CLI 출력·파일, 네이티브 경로 판정) |
| `CounterexampleShrinker` | `src/fasteranything/dynamic/shrinker.py` | 실패 시 본 계획 분모를 보존한 채 별도 `child plan`에서 최소 반례 축소 및 간헐적(flaky) 실패 재확인 |
| `DynamicEngine` & CLI | `src/fasteranything/dynamic/engine.py`, `cli.py` | `prepare` / `run` 오케스트레이션, 공개/제한 채널 분리, 원자적 응답 기록 및 종료 코드(`0/1/2/3/4`) 준수 |

## 2. Python API 및 CLI 사용법

### Python API

```python
from pathlib import Path
from fasteranything.dynamic import evaluate_dynamic, prepare_dynamic, run_dynamic

# prepare (test_plan_sha256 == None)
prepare_reply = prepare_dynamic(Path("."), prepare_request_dict)

# run (고정된 test_plan 및 test_plan_sha256 포함)
run_reply = evaluate_dynamic(Path("."), run_request_dict)
comparison_result = run_dynamic(Path("."), run_request_dict)
```

### CLI

```powershell
python -m fasteranything.dynamic --request request.json --response response.json
```

`CLIAdapter("dynamic", workspace, execution)`과 직접 연동되며, 종료 코드는 `CONTRACTS.md` 정본을 따릅니다:
- `0`: 유효한 `ResponseEnvelope`를 `--response`에 원자적으로 기록함 (`PASS`, `FAIL`, `INDETERMINATE`, `UNSUPPORTED`)
- `1`: 내부 미처리 오류 또는 응답 쓰기 실패
- `2`: CLI 인자, 중복 JSON 키, 비유한 수, 스키마 또는 프로토콜 버전 오류
- `3`: 요청·원본·후보·빌드·계획 해시 불일치 또는 작업공간 경로 탈출(`IntegrityError`)
- `4`: 전체 시간 초과(`--timeout-ms`) 또는 실행 취소로 응답을 완성할 수 없음

## 3. `prepare` / `run` 2단계 프로토콜 예제

1. **Prepare 요청 (`operation="prepare"`, `test_plan_sha256=null`)**
   - `TestGenerator.prepare_plan`이 결정적 시드 기반으로 함수 차등·의무 경계·통합 CLI 시나리오를 구체화하고 `.fasteranything/dynamic/plans/<test_plan_sha256>.json`에 동결합니다.
   - 응답 상태는 `INDETERMINATE`이며 `payload`는 `{"operation": "prepare", "test_plan": ..., "test_plan_sha256": ...}`만 반환합니다(사례 관찰 및 동작 판정 금지).
2. **코어 검증 (`validate_dynamic_prepare_to_run`)**
   - 코어는 `prepare` 응답의 `test_plan`과 `test_plan_sha256`을 다음 `run` 요청에 고정합니다.
3. **Run 요청 (`operation="run"`, `test_plan_sha256=<hash>`)**
   - `DynamicEngine`이 동결된 계획을 복원(또는 caller-supplied `ScenarioManifest`로부터 결정적 구체화)한 뒤 `run_worker_batch`(함수 차등)와 `run_process`(전체 workload 회귀)를 모두 실행해 `DynamicComparisonResult`를 반환합니다.

## 4. 비교 정책 및 어댑터 확장 방법

- **`tagged_codec` 경계 보존**: `bool`/`int`, `2**53-1` 초과 정수(`bigint`), `bytes`, `-0.0`/`NaN`/`±Infinity`, `tuple`, `NumericArray`, `__fa_type__` 충돌 딕셔너리, 한글/유니코드 키를 손실 없이 왕복합니다.
- **`SemanticContract` 판정**:
  - `bool_int_policy` / `bytes_str_policy`: 계약이 동등을 명시하지 않는 한 `True` 대 `1`, `b"a"` 대 `"a"`를 `MISMATCH`로 판정합니다.
  - `float_abs_tol`, `float_rel_tol`, `nonfinite_policy`: 허용 오차 및 `-0.0`/NaN 정책을 계약 문자열에 따라 엄격 적용합니다.
  - `mutation_policy` / `alias_policy`: 호출 전후 입력 객체의 깊은 복사 대조 및 `id()` 기반 별칭 추적으로 미선언 변경·별칭 훼손을 검출합니다.
  - **네이티브 호출 경로 확인**: 지원 범위(`expected_path="native"`) 사례는 로드된 바이너리 SHA-256 일치와 실제 심볼 진입(`ctypes.CDLL` / `.pyd` 확장 심볼 / 래퍼 카운터)을 함께 확인합니다. Python fallback 위반은 `NATIVE_PATH_VIOLATION`(`FAIL`), 관찰 불가는 `UNCONFIRMED_PATH`(`INDETERMINATE`)로 처리합니다.
- **확장 방법**:
  - 새 `input_domain` 타입 지원: `generator.py`의 `_build_function_cases`에 Hypothesis strategy 분기를 추가합니다.
  - 새 비교 정책 키워드: `comparator.py`의 정책 헬퍼 및 `_values_match`를 확장하고 `COMPARATOR_VERSION`을 올립니다.

## 5. 공개 반례와 독립 최종 확인 분리

- **`public_repair`**: 반례 축소기(`CounterexampleShrinker`)가 별도 `child plan`에서 최소 재현 입력과 `repro_command`를 생성해 공개 `counterexamples`와 `.fasteranything/dynamic/evidence/`에 기록합니다.
- **`final_confirmation`**: `public_repair`와 다른 시드·변형 입력을 생성하며, 상세 입력·기대 출력·개별 실패는 제한 채널(`.fasteranything/dynamic/restricted/`)에만 저장하고 공개 `counterexamples`에는 집계·사유·제한 경로 참조만 남깁니다.

## 6. 검증 구분 (Fixture · 실제 바인딩 · 차단 항목)

| 구분 | 대상 및 상태 | 확인 내용 |
| --- | --- | --- |
| **Fixture 시험** | `fixtures/contracts/dynamic.*.json` | 계약 smoke 테스트 (`47 passed`), `prepare`↔`run` 전이 검증, `CLIAdapter` 규약 검증 |
| **실제 바인딩 시험** | `gcc 16.2.0`으로 컴파일한 실제 Windows x64 C 공유 라이브러리(`.dll`, `ctypes` wrapper) | `01_floor_div_trap`(정상 floor `PASS` / 절삭 `x/2` `FAIL` + 축소 / `AllFallback` `FAIL` / mutation `FAIL` / 출력 파일 누락 `FAIL`), `02_compute_kernel`(`PASS` 및 제한 확인 채널), `03_io_or_builtin_control`(`PASS` 및 crash/timeout/cancel 복구) |
| **미설치/차단 항목** | Rust (`rustc`, `cargo`, `maturin`, `MSVC linker`), Go (`go`, `CGO_ENABLED`), C++ (`cmake`, `ninja`, `nanobind`, `cl`), `WHOLE_PROJECT` | 호스트 셸에 Rust/Go/CMake 도구체인이 미설치 상태(`doctor` 기준 `BLOCKED`)이므로 Rust/Go 네이티브 빌드는 본 환경에서 실행 불가. `WHOLE_PROJECT`는 프로토콜상 `UNSUPPORTED`로 반환 |

## 7. 팀원 인계 사항

- **이경민 (`feat/lkm`)**: `DynamicComparisonResult`, 공개 최소 재현 자료(`public_repair`), 제한 확인 근거(`.fasteranything/dynamic/restricted/`)를 `evaluate_dynamic` / `CLIAdapter("dynamic", ...)`로 연동할 수 있습니다. `WHOLE_PROJECT`는 현재 `UNSUPPORTED`를 반환합니다.
- **임채령 (`feat/static`)**: 정적 단계에서 발급한 `obligation_ids` 각각에 대해 `ObligationResult(obligation_id, executed, passed)`와 내부 `ObligationEvidence`(배정 사례 ID, 시험 범위, 실패/미확인 사유)를 반환합니다.
- **최정우 (`feat/bench-ui`)**: `DynamicComparisonResult.passed_scenario_ids`, `obligations`, `function_cases_passed`, `integration_cases_passed`와 `ResponseEnvelope.fixture=False` / `status="PASS"` 여부로 비교 자격 및 불확실성(`INDETERMINATE` 사유)을 해석할 수 있습니다.

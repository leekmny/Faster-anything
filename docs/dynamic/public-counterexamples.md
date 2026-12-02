# 공개 반례 최소 재현 자료 (`public_repair`)

`01_floor_div_trap` 기준 예제에서 `fasteranything.dynamic`이 검출하고 `child plan`으로 축소하는 대표 실패 유형입니다.

## 1. 음수 내림 나눗셈 절삭 오답 (`01_floor_div_trap`)

- **위임 의무**: `obligation_id = "negative-floor"`
- **원본 기대값**: `sum_half_floor([-3, 2]) == -1` (`-3 // 2 == -2`, `2 // 2 == 1`)
- **결함 후보**: C/Rust/Go 0 방향 절삭 나눗셈 (`-3 / 2 == -1`, 합계 `0`)
- **동적 검증 결과**:
  - 본 계획(`test_plan_sha256`)의 분모를 변경하지 않고 실패 보존 (`status = "FAIL"`)
  - 별도 `child plan`(`child_plan_id = "shrink-<case_id>"`)에서 델타 축소를 수행해 `[-3]` 또는 `[-1]` 단일 원소 최소 반례 도출
  - `obligations`: `[{"obligation_id": "negative-floor", "executed": true, "passed": false}]`

## 2. `AllFallback` 네이티브 경로 위반

- **결함 형태**: 지원 범위 입력 `[-3, 2]`에 대해 Python 기준 함수를 그대로 호출해 정답 `-1`을 반환하지만 `native_calls == 0`, `fallback_calls == 1`.
- **동적 검증 결과**:
  - `expected_path == "native"` 사례에서 `NATIVE_PATH_VIOLATION` 검출 (`status = "FAIL"`).
  - 로드된 바이너리 SHA-256과 심볼 진입이 모두 확인되지 않고 관찰 자체가 불가능한 불투명 wrapper는 `UNCONFIRMED_PATH`로 `INDETERMINATE`를 반환해 오인 `PASS`를 차단합니다.

## 3. 미선언 입력 변경 (`mutation_policy` 위반)

- **결함 형태**: `sum_half_floor(xs)`가 합계를 계산하기 전에 `xs.sort()`로 호출자 리스트를 변경함.
- **동적 검증 결과**:
  - 격리 워커(`_fa_probe.py`)가 호출 전후 인자의 엄격한 구조·타입 동등성을 비교해 `mutated=True` 및 `post_args` 불일치를 검출 (`status = "FAIL"`).

## 4. CLI 출력 파일 누락 (전체 workload 회귀)

- **결함 형태**: 함수 단위 반환값은 일치하지만 전체 프로그램 실행 시 기대 출력 파일(`result.json`)을 생성하지 않음.
- **동적 검증 결과**:
  - `ExecutionService.run_process(..., capture_manifest=True)`의 `before_manifest` / `after_manifest` diff를 대조해 `filesystem side-effect mismatch`를 검출 (`status = "FAIL"`).

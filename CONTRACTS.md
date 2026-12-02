# 계약 0.1.0

정본 Python 모델은 `src/fasteranything/contracts/`, JSON Schema는 `schemas/`에 있다. `uv run --locked --extra dev python scripts/generate_schemas.py`로 다시 생성한다. 양쪽 PC에서 동일한 `uv.lock`을 사용하고 `uv run --locked --extra dev python -m pytest -q tests/contracts`로 예제를 검증한다.

## 팀원 프롬프트 v1.0.0에서 옮길 항목

| 기존 참조 | 1.2.0 연결 규약 |
| --- | --- |
| BehaviorContract | `SemanticContract`로 통일한다. |
| 입력 범위와 반환값 위주 의미 규약 | 중간 정수 연산의 overflow, 실수 오차·비유한 값, bool/int, bytes/str, 예외, 입력 변경과 객체 별칭 정책을 명시한다. |
| 모듈이 즉석에서 만드는 동적 검사 계획 | dynamic의 prepare에서는 요청의 `test_plan_sha256`을 null로 두고 응답 payload에서 계획과 해시를 받는다. run 요청에는 고정된 계획, 그 해시와 정적 검사가 위임한 `obligation_id`를 담는다. `phase`는 `public_repair` 또는 `final_confirmation`이다. |
| 단일 성능 평가 요청 | benchmarks에서 prepare와 run을 분리한다. prepare 응답 payload에 계획과 계획 해시를 기록하고 run 요청에 고정한다. |
| 현재 후보 ID | static·dynamic은 후보 하나를 묶는다. benchmarks는 baseline과 정확성 통과 후보를 정렬한 comparison_targets 및 target_set_sha256에 묶는다. |
| 정적 분석의 동적 검사 메모 | `obligation_id`를 발급하고 dynamic이 ID별 실행·통과 여부를 돌려준다. |
| 기본 ApplicationService 12종 | analyze_project, confirm_job_plan, apply_candidate, rollback_candidate, resume_job, clone_job을 추가한다. |
| 프로세스 단위 실행 | run_process와 run_worker_batch를 구분한다. 성능 측정은 전용 슬롯을 잡고 워커 안의 perf_counter_ns로 잰다. |
| 결과와 CLI 종료 코드 혼용 | 종료 코드 0은 규격에 맞는 응답을 기록했다는 뜻이다. 모듈 판정은 응답 status 필드로 읽는다. |
| 변경 가능한 브랜치에서 시작 | 인계된 BOOTSTRAP_SHA로 브랜치를 만들고 그 커밋에서 smoke를 실행한다. |

## 요청과 응답

모듈 CLI는 `python -m fasteranything.<module> --request request.json --response response.json`을 따른다. module은 static, dynamic, benchmarks 중 하나다. 현재 팀원 패키지는 진입점 예약 상태다. 작업공간 내 상대 경로와 argv 배열을 사용한다. 응답은 임시 파일에 쓴 뒤 원자적으로 교체하며 표준 출력과 표준 오류는 로그로 사용한다.

`load_strict_json`은 중복 키와 비표준 수를 거부한다. `compute_request_sha256`은 최상위 request_sha256을 빼고 키 정렬, 공백 없는 UTF-8 JSON의 SHA-256을 계산한다. 응답에는 검증된 요청의 ID·모드·범위·대상·계획 해시를 되돌려 준다. 어댑터는 완료한 호출의 응답이 그 요청에 속하는지 검증한다. 캐시를 재사용했다면 원 실행 근거와 시각을 남긴다.

| 종료 코드 | 호출자가 읽을 의미 |
| --- | --- |
| 0 | 유효한 프로토콜 응답 기록 완료. FAIL과 INCONCLUSIVE도 해당한다. |
| 1 | 내부 크래시 또는 응답 쓰기 실패 |
| 2 | CLI 인자, JSON, 모델 또는 프로토콜 버전 오류 |
| 3 | 요청·스냅샷·산출물 해시 또는 작업공간 경로 무결성 위반 |
| 4 | 취소 또는 전체 시간 초과로 응답을 완성할 수 없음 |

정적·동적 상태는 PASS, FAIL, INDETERMINATE, UNSUPPORTED, ERROR다. 성능 모듈은 COMPLETED, INCONCLUSIVE, UNSUPPORTED, ERROR, CANCELLED를 쓴다. 범위는 FULL, PARTIAL, UNSUPPORTED로 기록한다. 모듈 준비 상태는 READY, FIXTURE_ONLY, NOT_CONFIGURED, BLOCKED다. 최종 outcome은 코어에서만 생성한다.

## 단계 사이의 요청 검증

다음 호출에 앞서 직전 단계에서 보관한 요청과 응답을 함께 전달한다. 각 함수는 검증한 다음 요청을 `RequestEnvelope`로 반환한다. 두 단계의 작업 ID, 모드, 요청 범위, 원본과 의미 계약의 해시가 일치해야 한다.

```python
from fasteranything.contracts.transitions import validate_prepare_to_run, validate_static_to_dynamic

dynamic_request = validate_static_to_dynamic(static_request, static_response, dynamic_request)
run_request = validate_prepare_to_run(prepare_request, prepare_response, run_request)
```

- 정적 검사에서 필수 검사를 완료하고 차단 진단이 없어야 동적 검사로 넘긴다. `INDETERMINATE` 상태에서는 동적 검사에 위임한 의무가 있어야 한다. 동적 요청의 후보 산출물과 의무 ID 집합을 정적 요청·응답에 대조한다. 동적 `PASS` 응답은 `passed_scenario_ids`에 계획의 필수 시나리오 ID를 한 번씩 담고, 함수 차등 및 통합 회귀의 통과 건수와 의무별 실행 결과를 함께 제공한다.
- dynamic이 자체 계획을 만들었다면 같은 `transitions` 모듈의 `validate_dynamic_prepare_to_run(prepare_request, prepare_response, run_request)`을 호출한다. 준비 응답은 `INDETERMINATE`로 계획과 해시를 제공한다. 실행 요청의 `phase`, 후보 산출물과 위임 목록은 준비 요청과 같아야 한다.
- 벤치마크 `run`은 `COMPLETED`인 `prepare` 응답이 지정한 계획과 대상 집합을 사용한다. `prepare` 응답에는 표본이나 순위를 담을 수 없다. `run`이 일부 표본만 반환해도 각 표본의 대상·계획 해시, workload, 블록, 단위는 일치해야 한다. `COMPLETED`는 계획된 전체 조합을 한 번씩 측정해야 한다.
- 실패 원인은 envelope의 `diagnostics`에 기록한다. 벤치마크가 완료되지 않았다면 빈 payload나 수집을 중단한 이유를 전달할 수 있다. 합성 fixture로 단계 연결을 시험할 때는 `allow_fixture=True`를 명시한다.

## 직렬화와 예제

`tagged_codec.encode`와 `decode`를 JSON 경계에서 사용한다. bool은 그대로 보존한다. 안전 범위 밖의 정수, 특수 실수, bytes, tuple, 숫자 배열에는 `__fa_type__` 태그를 붙인다. 이미 같은 키를 가진 딕셔너리는 entries로 감싼다. 숫자 배열에는 dtype, shape와 little-endian base64 데이터를 기록한다. [공통 테스트 벡터](fixtures/contracts/tagged_vectors.json)를 사용하면 네 모듈이 같은 데이터를 주고받는지 확인할 수 있다.

[합성 요청과 응답](fixtures/contracts/)에서 static·dynamic·prepare·run 쌍을 확인할 수 있다. dynamic의 실패 응답은 반례를 담고 있다. negative 디렉터리는 교체된 산출물, 해시 불일치, 경로 탈출, 중복 키 등의 거부 입력이다. fixture 플래그가 있는 응답은 실제 정확성·성능 근거로 채택할 수 없다.

## Stage 2에서 이어받을 데이터

- `ProjectManifest`에 원래 명령·작업 폴더, 환경변수 이름, 대표 입력과 자원 해시, 선택 함수와 유지할 Python 범위를 담는다. `LanguageRecommendationReport`는 대상별 추천 순서, 제외 사유, 미확인 조건, 정책 버전과 override를 제공한다.
- 새 Rust 산출물에는 `CandidateArtifact.provenance`와 `BuildResult.provenance`가 있다. 두 값의 원본·생성 소스 식별자, 모델·프롬프트·도구체인, 잠금 파일과 템플릿 해시를 함께 확인한다. 빌드 완료 상태는 `BUILT`다. 후보별 래퍼와 바이너리는 각각 SHA-256으로 식별한다. 기존 요청에서 생략했던 필드는 해시를 검증할 때도 생략한다.
- `run_rust_candidate`의 `COMPLETED`는 워커·진입점 스모크의 완료 상태다. `precheck`에 실제 바이너리 해시와 호출 수가 있고, `worker`에는 차등 입력별 결과가 있다. 코어의 최종 성능 판정은 비어 있으며 팀원 모듈 준비 상태는 `team_modules`에 기록한다.

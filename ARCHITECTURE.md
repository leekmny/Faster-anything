# Faster-anything의 실행 구조

GitHub 프로젝트 이름은 `Faster-anything`이다. Python에서는 `import fasteranything`으로 패키지를 불러오고 `fasteranything` 명령으로 CLI를 실행한다. 팀원의 첫 설정과 브랜치 생성 절차는 [인계 문서](TEAM_HANDOFF.md)에 있다.

CLI와 UI는 `core.service.ApplicationService`를 통해 작업을 요청한다. `core.local.LocalApplicationService`는 프로젝트 분석과 Codex 연결 상태·로그인을 제공한다. 모델 없이도 분석할 수 있다. UI 개발용 `FixtureApplicationService`는 모든 응답에 `fixture=True`를 표시한다.

## 2단계 실행 경로

1. `profiling.analyze_project`는 프로젝트 복사본에서 등록한 Python 명령을 실행한다. cProfile 함수별 시간·호출 관계와 선택한 함수의 실행 구간 합집합을 기록한다. 순차 실행을 확인할 수 없는 경우 암달 상한을 비워 두고 사유를 남긴다. `verify_analysis`는 원본 소스·입력 파일과 분석 당시 해시를 대조한다.
2. `ai.CodexProvider`는 공식 App Server를 stdio로 연결한다. 생성 요청에는 추출한 소스, 의미 계약, Rust 함수 선언을 담는다. 모델은 읽기 전용 임시 스레드에서 함수 본문을 구조화된 JSON으로 반환한다. `ai.FixtureModelProvider`는 골든 예제용 합성 본문 두 개를 제공한다.
3. `porting.pipeline.run_rust_candidate`는 명시적으로 선택한 함수 하나와 워커 입력 배치를 받는다. `BackendRegistry`에서 Rust를 꺼내 PyO3 확장 모듈을 빌드한다. 후보마다 모듈명과 산출물 디렉터리가 다르다. `BuildResult`와 `CandidateArtifact`에 원본, 계약, 생성 본문, 도구 버전, 템플릿, 잠금 파일, 래퍼와 바이너리의 근거가 연결된다.
4. 원본과 후보를 각각 새 프로젝트 복사본에서 실행한다. 사전 검사는 실제 확장 모듈의 SHA-256, 호출·폴백 횟수, 프로그램 출력과 파일 변경을 대조한다. 별도 워커에서 반환값·예외도 비교한다. 이 검사를 통과하면 계측을 끄고 입력 검사·변환·FFI·폴백을 포함한 원래 진입점을 다시 실행한다. 스모크의 `*_process_ms`에는 프로세스 기동과 import가 포함된다. 성능 판정은 benchmarks가 반복 측정을 제공한 뒤에 내린다.

정적 분석이 발급한 `obligation_id`를 동적 검사에 전달한다. 코어 어댑터는 모듈 CLI의 JSON 요청·응답과 대상 해시를 검증한다. benchmarks는 정확성을 확인한 후보와 baseline을 대상으로 prepare에서 계획을 고정한 뒤 run에서 표본을 반환한다. 팀원 모듈에는 현재 패키지 자리만 예약되어 있다.

로컬 실행기는 프로세스 한 번 실행하기와 격리된 Python 워커에서 함수 배치 실행하기를 제공한다. 함수 측정 시간은 워커 내부에서 잰다. 빌드·AI 작업과 측정이 겹치지 않도록 공통 슬롯을 사용한다. 이 실행기는 신뢰할 수 있는 코드의 실행 수명과 작업 경로를 관리한다. 호스트 파일시스템 및 네트워크 접근의 보안 격리는 제공하지 않는다.

## 후속 코어 판정 기준

HYBRID_FUNCTION은 함수 차등 검증, 실제 native 호출, 변환·FFI를 포함한 전체 workload 측정을 요구한다. WHOLE_PROJECT는 별도 확장 범위이며 현재 UNSUPPORTED다. 비교 대상, workload 가중치·정규화·동률 규칙은 측정 전에 고정한다. 대표 workload의 원본 중앙값을 후보 중앙값으로 나눈 speedup과 대응 블록의 95% 신뢰구간을 사용한다. 기본 임계값 T는 1.10이다.

정상 반복 실행시간, 최초 import·런타임 초기화 시간, 빌드 비용과 모델 호출 비용을 각각 기록한다. 정상 반복 실행시간에 초기화나 빌드·모델 비용을 더하지 않는다.

| 조건 | 코어 결과 |
| --- | --- |
| 정확성·범위·native 진입 확인 후 구간 하한 ≥ T | IMPROVED |
| 같은 전제에서 구간 상한 < T | BASELINE_RETAINED |
| 구간이 T를 걸치거나 표본 부족·과도한 변동 | INCONCLUSIVE |
| 빌드·정적·동적 검증에서 모든 후보 탈락 | NO_VALID_CANDIDATE |
| 필수 모듈·인증·도구 부족으로 평가 불가 | BLOCKED. 실행 가능한 다른 언어는 계속 진행 |

fixture, skip, 미설치 결과는 측정 근거에서 제외한다. 함수 단독 개선은 별도 기록한다. 저장·적용·원복과 Windows 패키징은 후속 단계 범위다.

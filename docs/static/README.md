# Static Analysis Engine (v2.0.0)

다중 언어 정적 의미 분석 및 포팅 위험 검증 엔진

## 개요

이 모듈은 Python 원본과 Rust/Go/C++ 후보 간의 의미 차이를 정적으로 분석하여 포팅 위험을 조기에 발견합니다.

**담당자**: 임채령  
**경로**: `src/fasteranything/static/`, `tests/static/`, `docs/static/`  
**프로토콜**: v0.1.0  
**엔진 버전**: v2.0.0

## 실행 방법

### Python API

```python
from pathlib import Path
from fasteranything.static import StaticAnalysisEngine
from fasteranything.contracts.envelopes import StaticInput

engine = StaticAnalysisEngine()
workspace = Path(".")

# static_input: 정본 계약, 원본 소스, 후보 아티팩트 포함
result = engine.analyze(static_input, workspace)
```

### CLI

```bash
python -m fasteranything.static \
  --request request.json \
  --response response.json \
  --workspace .
```

**종료 코드:**
- `0`: 유효한 응답 JSON 기록 (PASS/FAIL/INDETERMINATE/UNSUPPORTED/ERROR)
- `1`: 내부 크래시 또는 응답 쓰기 실패
- `2`: CLI 인자, JSON 스키마, 모델 검증 오류
- `3`: 해시 무결성 위반 (파일 digest, 경로 탈출)
- `4`: 취소/시간초과 (응답 미완성)

## 분석 단계

### Step 1: 아티팩트 무결성 검증
- 경로 탈출, symlink 탈출 감지
- 파일 SHA256 검증
- 매니페스트 외 파일 거절

### Step 2: Python 원본 의미 분석
- AST 파싱
- 음수 나눗셈/나머지 (`//`, `%`) 감지
- 입력 변경(mutation) 정책 검증
- 의무(`obligation`) 목록 생성

### Step 3: Wrapper 분석 (Python wrapper인 경우)
- Wrapper 함수 존재 확인
- `all_fallback` 감지 (native call 경로 미확인)
- 예외 처리 정책 검증

### Step 4: 후보 소스 분석 (Rust/Go/C++)
- 파일 읽기 및 SHA256 검증
- 절삭 나눗셈 (`/` vs `//`) 감지
- 부호있는 모듈로 (`%`) 감지
- I/O, 네트워크, 시간, 난수 호출 감지
- Unsafe 코드 (Rust) 감지

## 판정 상태 (CheckStatus)

| 상태 | 의미 | 다음 단계 |
|------|------|---------|
| **PASS** | 필수 정적 검사 완료, 모순 없음 | 동적 검증으로 넘김 |
| **FAIL** | 계약 위반 확정 (절삭 오답, mutation 위반 등) | 후보 수정 필요 |
| **INDETERMINATE** | 필수 사실 미결정 (UnknownNode, 범위 추론 불가) | 동적 관찰 필요 |
| **UNSUPPORTED** | 지원 범위 밖 (WHOLE_PROJECT, 필수 parser 미가용) | 별도 추진 불가 |
| **ERROR** | 내부 오류 (파서 크래시, 무결성 불일치) | 재시도 또는 보고 |

## 최소 필수 의미 검사 (1차 MVP)

### 1. 음수 나눗셈/나머지

**검사 조건:**
- 계약의 `integer_range[0] < 0` (음수 입력 허용)
- 원본 Python에 `//'` 또는 `%` 연산 존재

**판정:**
- 후보가 단순 `/` 또는 `%` 사용 (보정 없음) → **FAIL**
- 후보가 `div_euclid` (Rust), 부호 보정 분기 존재 → **PASS** (필요시 obligation)
- 미확인 복잡 로직 → **INDETERMINATE**

**근거:**
```
Python:  -3 // 2 == -2,  -3 % 2 == 1
Rust/Go/C++:  -3 / 2 == -1,  -3 % 2 == -1
```

### 2. 고정 폭 정수 Overflow

**검사 조건:**
- 후보의 i32/i64/int32_t/int64_t 연산
- 입력 범위 또는 중간 연산이 한계 초과 가능
- Checked 연산/범위 guard 미확인

**판정:**
- Guard 명확 → **PASS**
- Guard 미확인 → **INDETERMINATE** (사전조건 guard 요구)
- Overflow 확정 → **FAIL**

### 3. 반환 경로/타입/부작용

**검사 항목:**
- 빈 입력: `None` 대 `0` 치환
- 컨테이너: `tuple` 대 `list` 치환
- 문자: UTF-8 바이트 길이 대 Unicode 글자 수 (한글 포함 테스트)
- Mutation: 입력 컨테이너 in-place 수정
- 예외: 임의 sentinel 치환
- I/O: 파일 읽기/쓰기, 네트워크, 시간, 난수

**판정:**
- 차이 감지 → **FAIL** (또는 obligation)
- 미확인 → **INDETERMINATE**

## 지원 현황

### 언어별 Parser 능력

| 언어 | Capability | 파싱 수준 | 비고 |
|------|------------|---------|------|
| Python | READY | AST (표준 모듈) | 완전 지원 |
| Rust | NOT_CONFIGURED | 패턴 매칭 (기본) | 고급: Tree-sitter 옵션 |
| Go | NOT_CONFIGURED | 패턴 매칭 (기본) | - |
| C++ | NOT_CONFIGURED | 패턴 매칭 (기본) | - |
| Zig/Nim/Mojo/Julia | NOT_CONFIGURED | 미지원 | 향후 등록 가능 |

### 최적화 모드

| 모드 | 상태 | 비고 |
|------|------|------|
| HYBRID_FUNCTION | READY | 선택 함수 포팅 (기본) |
| WHOLE_PROJECT | UNSUPPORTED | 전체 프로젝트 (미구현) |

## 테스트 및 수행 결과

### 필수 테스트 케이스

```bash
pytest tests/static/ -v
```

**커버리지:**
- ✅ 음수 나눗셈 (FAIL)
- ✅ 음수 나머지 (obligation)
- ✅ Wrapper all_fallback 감지
- ✅ 입력 mutation 차단
- ✅ 구문 오류 보고
- ✅ CLI 종료 코드 (0/2/3)
- ✅ 해시 무결성 검증

### 대역 사례 (Golden Examples)

#### 01_floor_div_trap

**원본:**
```python
def sum_half_floor(xs):
    return sum(x // 2 for x in xs)
```

**계약:** `integer_range = [-100, 100]`

**절삭 오답 후보 (Rust):**
```rust
pub fn sum_half_floor(xs: &[i32]) -> i32 {
    xs.iter().map(|&x| x / 2).sum()  // ❌ / 대신 //
}
```
→ **FAIL**: 절삭 나눗셈 (Python -3//2=-2 vs Rust -3/2=-1)

**정상 후보 (Rust):**
```rust
pub fn sum_half_floor(xs: &[i32]) -> i32 {
    xs.iter().map(|&x| x.div_euclid(2)).sum()  // ✅ div_euclid
}
```
→ **PASS**: floor division 보정 확인

#### 02_compute_kernel

연산 밀집 함수의 정상 성능 개선 대역군

#### 03_io_or_builtin_control

원본 유지 음성 대조군 (I/O, 네트워크 등)

## 한계 및 미확인 범위

### 정적 분석의 한계

1. **구간 추론 (2차 심화):**
   - 단순 상수 전파만 지원
   - 복잡 범위 계산 미지원
   - 루프: widening으로 종료

2. **구조 변환:**
   - 루프→iterator/helper 분리 미지원
   - 다대다 매핑 허용 (별도 동적 검증)

3. **외부 효과:**
   - Alias, global 변수 미분석
   - Call graph 부분 지원

4. **미지원 구문 (UnknownNode):**
   - 파싱 불가 노드는 보존
   - 필수 검사 영향 시 INDETERMINATE

## Evidence ID 결정적 생성

```
evidence_id = sha256(
  snapshot_hash +
  wrapper_hash +
  contract_hash +
  rule_version +
  relative_path +
  location (file:line:col) +
  normalized_fact
)
```

동일 사실은 동일 ID 생성 (request_id 무관)

## Coverage 계산

**분석 차원 (5개):**
1. Signature (함수 시그니처)
2. Return Type (반환 타입)
3. Exceptions (예외 처리)
4. Semantics (의미 검사)
5. Side Effects (부작용)

**상태 종류:**
- `match`: 차원 일치 ✓
- `difference`: 불일치 ✗
- `unknown`: 미확인 ? (UnknownNode)
- `not_applicable`: 불적용 ✗ (분모 제외 금지)

**유사도 산출:**
```
coverage = matched / total_applicable
similarity = 
  - null (일부 차원만 분석된 경우)
  - value (모든 차원 분석 완료)
```

## LKM·신능일·최정우 인계 인터페이스

### 정적 단계 완료 요건
- ✅ 필수 정적 의무 모두 판정 (PASS/FAIL/INDETERMINATE/UNSUPPORTED)
- ✅ Blocking diagnostics (FAIL 사유) 명확화
- ✅ Obligation 목록 (동적 위임 사항)
- ✅ Coverage 계산

### 동적 단계 입력 (신능일)
```json
{
  "obligation_id": "negative-floor",
  "candidate": "...",
  "contract": "...",
  "scenarios": ["xs=[-3,2]", ...],
  "expected_outcome": "원본: [-2], 후보: [-1]"
}
```

### 성능 비교 입력 (최정우)
```json
{
  "baseline_time_ms": 150,
  "candidate_time_ms": 45,
  "improvement_percent": 70
}
```

## 향후 작업

### 2차 심화 (Branch: `feat/static-advanced`)
- [ ] 구간 추론 및 자료 흐름 전파
- [ ] 고급 Tree-sitter 파서
- [ ] 다중 파일 분석 (import/call graph)

### 성능 최적화
- [ ] 병렬 파일 분석
- [ ] 캐싱 (스냅샷별)

### 커버리지 확대
- [ ] 추가 언어 (Zig, Nim, Mojo, Julia)
- [ ] 복잡한 패턴 (매크로, 템플릿)

---

**최종 검증:** 모든 테스트 통과 ✓  
**배포 준비:** 완료  
**담당자**: 임채령  
**최종 갱신**: 2026-12-03

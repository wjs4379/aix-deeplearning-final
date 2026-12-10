# PR 머지 예측 API: 입력·출력 형식

백엔드 담당(전성민)과 모델 담당(정하랑)이 맞춰 쓰는 약속이다. 바꾸고 싶은 부분이 있으면 이 문서를 고친 뒤 서로 확인한다.

## 서버 구성 및 역할 분담

```text
클라이언트
    ⇅ PR 정보 JSON / 예측 결과
Java + Spring Boot 서버 (외부 API)
    · 입력 검증, repo_prior_prs 처리, H2 저장, Redis 캐시, 오류 처리
    ⇅ 내부 HTTP: /internal/prepare → 캐시 조회 → 필요 시 /internal/infer
Python + FastAPI 서버 (내부 모델 API)
    · 제공된 피처 계산 함수와 R1 모델로 예측
```

로컬 개발에서는 Spring Boot(8080), FastAPI(8001), Redis(6380)를 별도 프로세스로 실행한다. 클라이언트는 Spring Boot의 `POST /predict`를 호출한다. 기존 PR 입력과 외부 응답 3개 필드는 유지한다. 피처 계산은 Java로 옮기지 않고 Python의 `pr_features.build_features()`를 그대로 사용한다. 전체 실행은 저장소 루트에서 `./run_stack.sh`, 종료는 `./stop_stack.sh`다.

| 부분 | 담당 | 범위 |
| --- | --- | --- |
| Java/Spring Boot 백엔드 | 전성민 | 외부 API, 요청 검증, 모델 서버 HTTP 호출, 결과 DB 저장, `repo_prior_prs` 처리, 오류 처리 |
| FastAPI 모델 서버 실행·연결 | 전성민 | `model_server.py`에 내부 HTTP 계약과 검증·오류 처리를 구성. 모델은 프로세스 시작 시 한 번 로드 |
| 피처 계산 함수·R1 모델 | 정하랑 | 피처 계산 규칙과 모델·메타데이터 제공 및 버전 관리. 계산 정합성이나 모델 자체의 문제가 발견되면 함께 확인 |
| 공동 API 명세 | 전성민·정하랑 | 입력·출력·오류·모델 버전 등 공동 계약의 변경을 문서에 반영하고 서로 확인 |

DB는 로컬 파일 H2를 사용한다. Redis에는 확률만 TTL 60초로 저장하며, 연결 실패 시 캐시를 우회해 예측한다. Redis 사용은 선택 가능하고 `./run_stack.sh --no-cache`로 끌 수 있다. 이번 캐시는 학습·동작 확인을 위한 확장이며 성능 개선이 입증되었다는 뜻은 아니다.

Java 프로젝트는 [`code/backend`](../backend/README.md)에 있고, 전체 연결 구조는 [아키텍처 그림](../backend/docs/architecture.png)을 참고한다.

동시 요청 제한·응답 유실 재시도·종료와 감시는 [트래픽·종료 대응 안내](../backend/docs/TRAFFIC_RESILIENCE.md)에 정리했다. 이번 확장의 최종 전체 검증 원자료는 통합 보고 갱신 후 확인한다.

## 한눈에 보기

- 모델: **R1** (겉정보 + 바뀐 코드 통계, 피처 17개, XGBoost). 실험에서 비용 대비 성능이 가장 좋았다.
- 모델 담당의 기존 실험 성능: 과거 PR로 학습하고 미래 PR로 평가했을 때 AUC 약 0.727 (5번 평균). 백엔드 테스트가 재평가한 수치는 아니다.
- 실제로 쓸 모델은 정답이 있는 닫힌 PR 331,008개 전부(2024-12-24 ~ 2026-03-31)로 다시 학습했다. 모델 버전 `r1-xgb-20260331`
- 기존 모델 실험의 처리 시간: 약 3~7ms (피처 계산 포함, 4코어 가상 환경). 현재 Mac의 Java HTTP 시간과 구분한다. Java 연동 실측은 [백엔드 보고 자료](../backend/docs/BACKEND_REPORT.md)를 참고한다.

## 폴더 구성

| 파일 | 내용 |
| --- | --- |
| `pr_features.py` | 입력 JSON → 피처 17개. 학습 코드(DuckDB SQL)와 같은 규칙. **피처는 반드시 이 함수로만 계산한다** |
| `predict.py` | `MergePredictor` 클래스. 모델을 불러오고 `predict(pr_json)`으로 결과를 돌려준다 |
| `model_r1.json`, `model_meta.json` | 모델 파일과 설명(피처 순서, 범주 목록, 학습 기간). 둘은 항상 같이 다닌다 |
| `example_request.json` | 요청 예시 |
| `server_example.py` | 참고용 최소 FastAPI 서버 (`/health`, `/predict`) |
| `model_server.py` | Java가 연결하는 실제 내부 서버. `/health`, `/predict`, `/internal/prepare`, `/internal/infer` |
| `test_pr_features.py` | 학습 피처 파일과 값이 같은지 확인하는 테스트 (원본 데이터 필요) |
| `train_api_model.py` | 모델 파일을 다시 만드는 코드 |

빠른 확인은 저장소 루트에서 프로젝트 가상환경과 requirements를 사용한다. `XGBClassifier` 실행에 필요한 `scikit-learn`도 함께 설치된다.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r code/api/requirements.txt
./run_python.sh code/api/predict.py code/api/example_request.json
```

Python 3.11 이상이 필요하며, macOS OpenMP 등 운영체제별 준비와 전체 서버 실행은 [백엔드 실행 안내](../backend/README.md)를 참고한다.

## 요청 (POST /predict)

```json
{
  "agent": "Claude_Code",
  "title": "fix: handle empty config file",
  "body": "빈 설정 파일을 읽을 때 생기는 오류를 고쳤습니다. 테스트를 추가했습니다.",
  "repo": {"full_name": "example-org/example-repo", "stars": 350, "forks": 40, "language": "Python"},
  "repo_prior_prs": 5,
  "commits": [
    {"sha": "a1b2c3d", "files": [
      {"filename": "src/config.py", "additions": 12, "deletions": 3},
      {"filename": "tests/test_config.py", "additions": 25, "deletions": 0}
    ]}
  ]
}
```

| 필드 | 필수 | 설명 |
| --- | --- | --- |
| `agent` | 예 | `Claude_Code`, `Copilot`, `OpenAI_Codex`, `Cursor`, `Devin`, `Google_Jules` 중 하나 (학습한 6종만 가능) |
| `title`, `body` | 아니오 | PR 제목과 본문. 없으면 빈 글자로 본다. 제목 첫 단어로 작업 종류(fix, feat 등)를 정한다 |
| `repo.stars`, `repo.forks` | 아니오 | 저장소 별·포크 수. 없으면 0 |
| `repo.language` | 아니오 | 저장소 주 언어. 없으면 `unknown` |
| `repo.full_name` | 아니오 | 모델은 안 쓴다. 저장·로그용. 앞뒤 공백 제거와 소문자 변환 후 1024자 이하이며 초과 시 400 |
| `repo_prior_prs` | 아니오 | 같은 저장소에서 먼저 올라온 AI PR 수. 명시값(0 포함)을 우선한다. 없으면 아래 규칙으로 관측 이력에서 계산하며 모르면 0 |
| `pr_number` | 아니오 | 양의 정수. `repo.full_name`과 함께 같은 PR의 반복 요청을 구별한다 |
| `created_at` | 아니오 | 시간대가 있는 ISO 8601 PR 생성 시각. 예: `2026-01-02T10:00:00+09:00` |
| `commits` | `commits`나 `files` 중 하나는 필수 | 커밋마다 바뀐 파일 목록. 파일마다 `filename`, `additions`(추가 줄 수), `deletions`(삭제 줄 수) |
| `files` | 위와 같음 | 커밋 구분 없이 파일 목록만 줄 때. 커밋 1개짜리 PR로 보고 계산한다 |

### 선택 헤더: Idempotency-Key

응답을 받기 전에 연결이 끊기거나 서버를 재시작해 결과가 불확실하면, 처음 요청부터 `Idempotency-Key`를 지정하고 **같은 키와 같은 JSON**으로 재시도한다.

```sh
curl -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: prediction-example-001' \
  --data-binary @code/api/example_request.json
```

- 키는 `[A-Za-z0-9._:-]`로 이루어진 1~128자다. 빈 값·공백·다른 문자는 400이다. 헤더를 생략하면 기존처럼 요청마다 새 예측 기록을 만든다.
- 객체 키를 모든 깊이에서 정렬한 요청 JSON의 SHA-256으로 비교한다. 객체 필드 순서는 무시하지만 배열 순서, 값, 필드 누락과 `null`은 구별한다.
- 같은 키·같은 JSON의 성공 결과는 같은 `X-Request-ID`·확률·모델 버전·`elapsed_ms`로 재전송한다. 모델을 다시 호출하거나 로그·관측 PR을 추가하지 않으며 H2 재시작 뒤에도 같은 DB 파일의 결과를 사용한다.
- 같은 키·다른 JSON은 409 `idempotency_conflict`다. 새 논리 요청이나 새 모델로 다시 평가할 요청에는 새 키를 사용한다.
- 키 행 잠금 → 저장소 행 잠금 → 예측 로그·관측·키 결과 저장을 한 트랜잭션으로 처리한다. 커밋되지 않은 실패는 성공 키를 남기지 않아 다시 시도할 수 있다.
- 결과 키는 H2에 보존하며 **자동 TTL·청소가 없다**. Redis의 60초 확률 캐시와 별개다. DB 삭제·교체 후의 복원이나 여러 서버 간 HA를 제공하는 기능은 아니다.

### 변경 전에 확인할 동작

| 상황 | 통과 조건 |
| --- | --- |
| 같은 입력으로 Python 원본 서버와 Spring API 각각 호출 | 예측 확률과 모델 버전이 같고, Spring이 저장한 17개 피처가 Python 계산값과 일치한다. 독립 실행의 소요 시간은 각각 측정한다. |
| 저장 후 응답 유실, Spring 재시작, 모델 서버 오류 | 같은 키와 본문으로 재요청하면 최초 응답의 세 필드와 `X-Request-ID`, `X-Cache`가 일치한다. 재요청의 모델 호출은 0회, 성공 이력은 1건이다. |
| 같은 키를 다른 본문으로 재사용 | 409를 반환한다. 모델 호출과 이력 변동이 없고, 최초 본문으로 다시 요청하면 원래 결과를 돌려준다. |
| 같은 키와 본문으로 동시에 재요청 | 결과 ID 하나, 모델 추론 한 번, 성공 이력 한 건이다. |

[검증 에이전트와 커밋 훅 실행 방법](../backend/docs/API_CONTRACT_WORKFLOW.md)

## 응답

성공 (200):

```json
{"merge_probability": 0.9165, "model_version": "r1-xgb-20260331", "elapsed_ms": 4.2}
```

- `merge_probability`: 머지될 확률 (0~1, 소수 넷째 자리). 낮을수록 먼저 검토할 후보다
- `model_version`: 어떤 모델이 계산했는지. 결과를 저장할 때 꼭 같이 남긴다
- `elapsed_ms`: 새 예측의 피처 계산 + 실제 모델 추론 시간(밀리초). Redis HIT이면 추론을 생략해 현재 피처 시간만 포함한다. Idempotency-Key 재전송은 최초 성공 응답의 이 값을 그대로 사용한다. HTTP, Redis, DB 대기·저장은 제외한다.

추가 헤더는 `X-Request-ID`(저장 이력 ID), `X-Cache`(`HIT`/`MISS`/`BYPASS`), `X-Processing-Time-Ms`(현재 Java 서비스 진입부터 DB 커밋 완료까지)다. Idempotency-Key 재전송에서는 ID와 캐시 상태를 최초 성공 결과에서 가져오고, 처리 헤더 시간은 현재 재조회 요청에 대해 측정한다. 클라이언트에서 측정한 HTTP 왕복 시간은 이들보다 범위가 넓다.

오류 (공통 형식 `{"error": {"code": "...", "message": "..."}}`):

| 상태 코드 | `code` | 언제 |
| --- | --- | --- |
| 400 | `bad_request` | JSON·필드 형식 오류 또는 필수값 누락 |
| 409 | `idempotency_conflict` | 성공한 키를 다른 JSON에 재사용함 |
| 413 | `payload_too_large` | 요청 본문이 기본 1MiB 상한을 초과함 |
| 422 | `invalid_pr` | 학습하지 않은 에이전트, 파일 변경 정보가 하나도 없는 PR (학습에서도 뺐다) |
| 429 | `too_many_requests` | Java의 동시 처리 상한을 초과함 |
| 500 | `model_error` | 모델 서버 연결·응답 시간 초과, 모델 응답·추론 오류 또는 DB 등 백엔드 처리 실패 |
| 503 | `dependency_unavailable`, `model_busy`, `storage_unavailable`, `shutting_down` | 모델 처리 슬롯 포화, 모델 회로가 열림, DB 잠금·연결의 일시 장애, 애플리케이션 종료 중 |
| 504 | `request_timeout` | 요청 처리 예산이 만료됨 |

429·503에는 `Retry-After: 1`을 반환한다. 413·504에는 이 헤더를 보장하지 않는다. 일시 장애나 연결 유실은 같은 Idempotency-Key와 JSON으로 횟수를 제한해 재시도한다. 400·409·413·422는 입력·키를 확인하고 수정한다. 불완전한 본문의 읽기 timeout 등 컨테이너 경계에서는 컨테이너 오류나 연결 종료가 발생해 애플리케이션 오류 JSON을 보장하지 않는다. 프로세스 강제 종료·기동 전에도 연결 실패가 발생할 수 있다.

### 처리 상한과 상태 확인

기본 Java 설정은 `/predict`·`/predictions`의 동시 처리 8개, POST 본문 1MiB, 요청 예산 8,000ms다. 애플리케이션 대기열을 늘리지 않고 상한을 넘는 요청은 429로 거부한다. 모델 HTTP 호출은 회당 최대 3,000ms이며 남은 요청 예산이 더 짧으면 그 값으로 줄인다. DB 행 잠금도 남은 예산을 적용하고 커밋 직전에 만료를 검사한다. 이 값은 운영 부하 성능이나 모든 네트워크 단계의 8초 응답 SLA를 뜻하지 않는다.

Spring에서 사용하는 모델 클라이언트는 prepare·infer별로 회로를 분리한다. 기본 연속 장애 3회 뒤 2초 동안 새 호출을 503으로 거부하고, 이후 한 호출로 복구를 확인한다. 정상 입력 오류 400/422, 모델 버전 변경 409, 유효한 `model_busy` 503은 장애 횟수에 포함하지 않는다. Redis 장애 시 우회와도 별개다.

| Java 경로 | 의미 |
| --- | --- |
| `GET /health` | Java HTTP가 응답하는지 확인. `UP`은 모델·DB·Redis 준비 완료를 뜻하지 않음 |
| `GET /ready` | 종료 상태·모델 회로·짧은 모델 health/DB 연결 점검. 200 `READY` 또는 503 `NOT_READY`와 `Retry-After: 1` |

`/ready`는 실제 추론을 실행하지 않고 Redis나 빈 처리 슬롯을 검사하지 않는다. 상태 점검의 본문은 위 오류 envelope와 달리 `{"status":"READY"}` 또는 `{"status":"NOT_READY"}`다. 기본값·감시 실행·안전한 재시도는 [운영 안내](../backend/docs/TRAFFIC_RESILIENCE.md)를 따른다.

## 이력 집계와 결과 저장

`repo_prior_prs`는 다음 순서로 정한다.

1. 요청에 숫자가 있으면 그 값을 쓴다. `null`은 미지정과 같다.
2. `repo.full_name` 또는 `pr_number`가 없으면 모르는 값으로 보고 0을 쓴다.
3. 둘 다 있으면 같은 저장소의 **서로 다른 PR**을 센다. 현재 PR은 제외하며 반복 호출은 새 PR로 세지 않는다. 저장소 이름은 공백 제거·소문자로 정규화한다.
4. 현재 PR에 `created_at`이 있으면 생성 시각이 **엄격히 이전인** 이력만 센다. 시각이 없는 과거 이력과 같은 시각·미래 PR은 제외한다. 없으면 지금까지 관측한 다른 PR 수를 쓴다.

새 예측이 성공한 요청만 기록하며, 같은 Idempotency-Key의 재전송은 기존 기록을 재사용한다. 집계→모델 호출→저장을 한 트랜잭션으로 묶고 저장소 단위 행 잠금으로 동시에 들어온 요청의 집계를 순서대로 처리한다. 이 프로젝트의 H2 기본 잠금 대기는 1초이며 남은 요청 예산이 더 짧으면 줄인다. 모델 HTTP 호출별 최대 3초와 한 번의 버전 변경 재시도도 전체 요청 예산 안에서 수행한다. 잠금·연결의 일시 장애는 503, 예산 만료는 504가 될 수 있다. 이 수는 GitHub 전체 이력이 아닌 **이 서버가 관측한 PR의 근사치**다.

요청 하나마다 아래를 저장해 두면, 나중에 PR이 실제로 머지됐는지 붙여서 **실제 서비스에서의 정확도**를 잴 수 있다.

| 칸 | 예 |
| --- | --- |
| 요청 시각, 저장소, PR 번호(있으면) | 2026-12-01T10:00:00+09:00, example-org/example-repo, 123 |
| 요청 원본 JSON | (그대로) |
| 계산된 피처 17개 | `pr_features.build_features()` 결과 |
| 머지 확률, 모델 버전, 처리 시간 | 0.9165, r1-xgb-20260331, 4.2 |
| 실제 결과 (나중에 채움) | merged / closed / open |

H2 파일은 `code/backend/data/prmerge.mv.db`에 생성된다. `actual_result` 칸은 마련했지만 정답 수집·갱신 API와 서비스 정확도 집계는 아직 제공하지 않는다. 저장 여부 확인은 `GET /predictions/{requestId}` 또는 `GET /predictions?limit=20`(1~100)으로 한다. 이력 API의 `request`/`features`는 JSON 객체이며 `processing_before_save_ms`는 저장 직전까지의 시간이다. 파일 DB와 Redis는 Git에 포함하지 않는다.

## Java ↔ Python 내부 계약

내부 API는 로컬 모델 서버(8001)에만 호출하며 외부 `/predict` 계약과 분리한다. 원본 `predict.py`, `pr_features.py`, 모델·메타데이터는 그대로 사용한다.

| 경로 | 입력 | 출력 |
| --- | --- | --- |
| `GET /health` | 없음 | `status`, `model_version` |
| `GET /ready` | 없음 | 모델 서버 준비 상태 `READY`/`NOT_READY`, `model_version` |
| `POST /internal/prepare` | 기존 PR JSON. Java에서 결정한 `repo_prior_prs` 포함 | `model_version`, `feature_hash`, `features`(17개), `feature_elapsed_ms` |
| `POST /internal/infer` | `model_version`, `features` | `merge_probability`, `model_version`, `inference_elapsed_ms` |
| `POST /predict` | 기존 PR JSON | 기존 3개 필드. Python 단독 점검용 |

Python 직접 요청에도 동시 처리 기본 8개·본문 1MiB를 적용한다. 본문 전체 읽기 제한은 `MODEL_BODY_READ_TIMEOUT_MS` 기본 2,000ms이며 초과 시 408 `request_body_timeout`과 `Connection: close`를 반환한다. Java의 전체 요청 예산 504와는 별도이며, 내부 서버의 상태 코드를 모두 Java 외부 API에 그대로 전달하는 계약은 아니다.

Python은 실행 중인 작업이 `MODEL_TASK_STALL_MS` 기본 30,000ms를 넘으면 `/health`를 503 `STALLED`로 표시해 감시기가 복구를 판단하게 한다. 정상적인 슬롯 포화 자체는 `/health` 200을 유지한다. 오래 걸리는 native 작업의 즉시 취소나 HA를 제공하는 기능은 아니다.

`feature_hash`는 피처 JSON을 키 정렬·공백 없이·UTF-8(`ensure_ascii=False`)로 직렬화한 SHA-256이다. `null`을 유지하고 NaN/Infinity는 허용하지 않는다. 캐시 키는 `prmerge:v1:{model_version}:{feature_hash}`다. 요청마다 prepare를 먼저 호출하므로 이력 변화와 모델 버전이 반영된다. 캐시 MISS/BYPASS일 때만 infer를 호출한다. 버전이 바뀌면 내부 infer는 409 `model_version_mismatch`를 반환하며 Java는 prepare부터 한 번 다시 시도한다. 계속 불일치하면 외부에는 500 `model_error`를 반환한다.

Redis에는 확률 숫자만 `SET ... EX 60`으로 저장한다. 실패 시 2초간 조회를 우회하고 모델로 처리하며, Redis 자체에는 64MB 메모리 한도와 `allkeys-lru` 정책을 사용한다. 키 버전에 의해 모델별 결과가 분리되고 TTL로 오래된 값이 사라진다. HIT도 피처 계산·모델 버전 확인을 위한 Python 호출은 필요하므로 **모델 서버 장애를 Redis로 대신 처리할 수 없다.** MISS는 내부 HTTP 두 번이 필요하다. R1 추론이 원래 짧으므로 캐시가 더 빠르다고 가정하지 않는다.

## 꼭 지킬 것

1. **피처는 `pr_features.build_features()`로만 계산한다.** 학습할 때와 계산이 조금만 달라도 모델이 엉뚱한 확률을 낸다. 이 함수는 학습 피처 파일과 무작위 PR 2,989개에서 17개 값이 모두 같은 것을 확인했다.
2. **커밋별 파일 목록(`commits`)을 주는 게 정확하다.** 학습 데이터는 "커밋마다 바뀐 파일"을 모두 더한 값이다. GitHub의 PR 파일 목록(최종 변경만 보여 줌)을 `files`로 주면, 커밋이 여러 개인 PR에서는 줄 수가 학습 때와 달라질 수 있다.
3. **모델은 서버 시작할 때 한 번만 불러온다.** 요청마다 불러오면 느리다.

## 알려진 한계

- `repo_prior_prs`: 학습 때는 데이터셋 안에서 같은 저장소의 이전 AI PR 수를 셌다. 서버에서는 저장해 둔 과거 요청으로 세거나, 모르면 0을 넣는다. 0을 넣으면 실제보다 "처음 보는 저장소"처럼 계산된다.
- 별·포크 수: 학습 데이터는 데이터를 모은 시점(2026년 3월)의 값이다. 서버는 요청 시점 값을 받으므로 조금 차이가 날 수 있다.
- 에이전트 6종 말고는 예측하지 않는다.

## 나중에 (시간 나면)

- GitHub PR 주소만 받으면 정보를 자동으로 모으기: GitHub REST API로 PR 정보(`GET /repos/{owner}/{repo}/pulls/{number}`), 커밋 목록(`.../pulls/{number}/commits`), 커밋별 파일(`GET /repos/{owner}/{repo}/commits/{sha}`)을 받아 위 요청 형식으로 바꾸면 된다.

## 기존 Python 백엔드 초안 (2026-11-23)

Java/Spring Boot 연동 방향을 정하기 전에 Codex가 작성한 FastAPI+SQLite 초안이 `backend_app.py`에 있다. [실행 안내](README_BACKEND.md)에는 입력 검증, 선택 필드 `pr_number`/`created_at`을 이용한 중복 없는 이력 집계와 시간 측정 범위를 설명했다. [블로그용 자료](BACKEND_REPORT.md)에는 해당 Python 초안을 Mac에서 실제 실행한 예제 응답, HTTP 시간과 화면 2장이 있다. 이 자료는 Java/Spring Boot 서버의 구현·실측 결과가 아니며, 위의 4코어 가상 환경 측정값과도 구분한다.

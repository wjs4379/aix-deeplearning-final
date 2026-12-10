# PR Merge Backend — Java / Spring Boot

Spring Boot가 PR 요청을 검증하고, Python 모델 API로 피처를 준비한 뒤 Redis에서 같은 모델·피처의 예측값을 조회한다. 캐시가 없으면 R1 추론을 실행한다. 모든 성공 요청의 원문·17개 피처·결과·버전·시간은 Spring이 H2 DB에 저장한다.

최종 결과는 [검증 요약](docs/verification-summary.json), 팀 전달과 짧은 데모는 [HANDOFF](docs/HANDOFF.md)에 있다. 트래픽 제한·재시도·종료와 복구는 [장애 대응 가이드](docs/TRAFFIC_RESILIENCE.md)를 참고한다. 초당 50~1,200건을 보낸 로컬 k6 시험의 성공률과 과부하 후 회복 결과는 [부하 시험 보고서](docs/K6_LOAD_TESTS.md)에 있다.

## 먼저 실행하기

저장소 루트에서:

```sh
./run_stack.sh
```

이 명령은 Java를 빌드하고 로컬 Redis → Python 모델 서버 → Java API를 실행한다. JDK 21, 프로젝트의 `.venv`와 Redis 실행 파일이 필요하다. 처음 준비하는 컴퓨터라면 아래의 **환경 준비**를 먼저 읽는다.

| 대상 | 주소 |
| --- | --- |
| Java API / Swagger | `http://127.0.0.1:8080/docs` |
| Java 생존 확인 / 요청 준비 확인 | `http://127.0.0.1:8080/health` / `http://127.0.0.1:8080/ready` |
| Python 내부 모델 API | `http://127.0.0.1:8001/docs` |
| Redis | `127.0.0.1:6380` |

예제 요청:

```sh
curl -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json
```

제공 예제의 확인 기준 확률은 `0.9165`, 모델 버전은 `r1-xgb-20260331`이다. 실제 시간과 캐시 상태는 매번 실행 결과로 확인한다. Swagger의 **Try it out**에도 같은 요청 예제가 들어 있다.

종료와 상태 확인:

```sh
./stop_stack.sh
./run_python.sh scripts/local_stack.py status
```

`stop_stack.sh`는 실행 스크립트가 기록한 프로세스만 종료한다. 다른 프로그램이 포트를 사용 중이면 시작 과정이 중단되며 그 프로세스를 임의 종료하지 않는다.

## 환경 준비

기준 구성은 Java 21 / Spring Boot 4.0.3 / Gradle 9.3.1이다. Gradle Wrapper가 포함돼 있어 Gradle을 별도로 설치할 필요는 없다.

실행 스크립트와 네이티브 Redis 설치는 macOS/Linux 기준이다. Windows에서는 WSL2의 Linux 안에서 저장소·Python 가상환경·JDK를 준비하고 실행한다. Windows용 Python과 WSL의 가상환경을 섞어 사용하지 않는다. 최초 Gradle·Python 의존성 설치와 Redis 소스 다운로드에는 인터넷 연결이 필요하다.

Python 3.11 이상(이번 검증은 3.12.14)으로 가상환경을 새로 준비할 때는 저장소 루트에서:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r code/api/requirements.txt
```

모델 실행에는 XGBoost의 scikit-learn 인터페이스가 사용되므로 `scikit-learn`도 requirements에 포함돼 있다. Python 가상환경·네이티브 라이브러리는 저장소에 포함되지 않는다.

macOS에서 `libomp.dylib` 오류가 나면 Homebrew가 설치된 환경에서 [OpenMP 런타임](https://formulae.brew.sh/formula/libomp)을 준비한다.

```sh
brew install libomp
```

현재 컴퓨터의 `run_python.sh`는 `.venv/lib/libomp.dylib`가 있을 때 그 프로세스에서 해당 라이브러리를 사용한다. 이 파일은 다른 컴퓨터에 자동 전달되지 않는다. Linux에서 `libgomp.so.1`이 없다는 오류가 나면 배포판의 OpenMP 런타임 패키지가 필요하다. Debian/Ubuntu에서는 `sudo apt-get install libgomp1`로 준비한다.

프로젝트 전용 Redis 준비:

```sh
./run_python.sh scripts/install_redis.py
```

설치 스크립트가 준비하는 실행 파일은 `.runtime/redis/bin/redis-server`, `.runtime/redis/bin/redis-cli`다. 시스템 Redis나 다른 프로젝트의 DB를 사용하지 않는다. 네이티브 빌드에는 C 컴파일러와 `make`가 필요하다.

macOS에서 컴파일러가 없다면 `xcode-select --install`, Debian/Ubuntu에서는 `sudo apt-get install build-essential`로 준비한다. 빌드 실패 원인은 `.runtime/redis-install.log`에서 확인한다.

Redis 설치를 나중에 하고 모델 연결부터 확인하려면:

```sh
./run_stack.sh --no-cache
```

## 실행 옵션과 IntelliJ

| 명령 | 동작 |
| --- | --- |
| `./run_stack.sh --skip-build` | 기존 JAR로 스택 재시작 |
| `./run_stack.sh --ttl 5` | 실습용 캐시 유효기간을 5초로 설정 |
| `./run_stack.sh --no-cache` | Redis 없이 예측하고 `X-Cache: BYPASS` 반환 |
| `./run_stack.sh --external-redis` | 지정 포트의 이미 실행 중인 Redis 사용. 해당 Redis는 종료 스크립트가 종료하지 않음 |
| `./run_stack.sh --port 18080 --model-port 18001 --redis-port 16380` | 로컬 포트 변경 |

스크립트는 실행 시 자신이 이전에 띄운 스택을 먼저 종료한다. `--skip-build`는 Java 소스를 바꾼 뒤에는 사용하지 않는다.

IntelliJ에서는 같은 Git 저장소의 `code/backend`를 Gradle 프로젝트로 열고 Gradle JVM을 JDK 21로 선택한다. Java의 `PrMergeBackendApplication`을 직접 실행할 경우 Python 모델 서버를 먼저 실행해야 한다. Java 직접 실행의 기본값은 `CACHE_ENABLED=false`이며, `run_stack.sh`는 기본적으로 캐시를 켠다.

IntelliJ에서 Java만 직접 실행하려면 먼저 스크립트로 띄운 스택을 종료한다. Java를 두 번 실행해 `8080`을 함께 사용하지 않도록 한다. 저장소 루트의 별도 터미널에서 내부 모델 서버만 실행한다.

```sh
./stop_stack.sh
./run_python.sh -m uvicorn --app-dir code/api model_server:app --host 127.0.0.1 --port 8001
```

그 터미널을 유지하고 IntelliJ의 `PrMergeBackendApplication` 실행 설정을 아래처럼 맞춘다. Python 종료는 해당 터미널에서 `Ctrl+C`로 한다. 이 독립 실행 프로세스는 `stop_stack.sh`가 관리하지 않는다.

| IntelliJ 실행 설정 | 값 |
| --- | --- |
| JRE | JDK 21 |
| Working directory | 저장소의 `code/backend` 절대 경로 |
| 환경 변수 `MODEL_BASE_URL` | `http://127.0.0.1:8001` |
| 환경 변수 `SERVER_PORT` | `8080` |
| 환경 변수 `CACHE_ENABLED` | 처음에는 `false` |

작업 디렉터리를 맞춰야 기본 H2 파일이 `code/backend/data/prmerge.mv.db`에 만들어진다. 캐시 연결을 볼 때는 Java를 중단하고 스택 스크립트로 돌아가거나, 별도로 준비한 Redis에 맞춰 `CACHE_ENABLED=true`, `REDIS_HOST`, `REDIS_PORT`를 설정한다.

설정은 `src/main/resources/application.yaml`과 환경 변수로 관리한다.

| 환경 변수 | 기본값 / 의미 |
| --- | --- |
| `SERVER_PORT` | Java `8080` |
| `SERVER_ADDRESS` | `127.0.0.1` |
| `MODEL_BASE_URL` | `http://127.0.0.1:8001` |
| `MODEL_TIMEOUT_MS` | 모델 HTTP 호출별 제한 `3000`ms |
| `DB_URL` | `jdbc:h2:file:./data/prmerge;DB_CLOSE_ON_EXIT=FALSE;LOCK_TIMEOUT=1000;WRITE_DELAY=0` |
| `CACHE_ENABLED` | Java 직접 실행은 `false`, 스택 스크립트는 `true` |
| `REDIS_HOST`, `REDIS_PORT` | `127.0.0.1`, `6380` |
| `CACHE_TTL_SECONDS` | `60` |
| `MAX_IN_FLIGHT`, `MAX_REQUEST_BYTES` | 동시 처리 `8`, 요청 본문 `1048576`바이트 |
| `REQUEST_BUDGET_MS` | 본문 읽기부터 처리 전체 예산 `8000`ms. 단계 사이·commit 전 검사 |
| `MODEL_MAX_IN_FLIGHT`, `MODEL_MAX_REQUEST_BYTES` | Python 동시 계산 `8`, 본문 `1048576`바이트 |
| `MODEL_BODY_READ_TIMEOUT_MS`, `MODEL_TASK_STALL_MS` | Python 전체 본문 수신 `2000`ms, 실행 중 계산 정체 판정 `30000`ms |

## API와 저장 결과

입력 필드와 모델 규칙의 기준은 [API_SPEC.md](../api/API_SPEC.md)다.

`POST /predict` 성공 응답의 JSON 필드는 기존 명세의 세 개를 유지한다.

| 필드 / 헤더 | 의미 |
| --- | --- |
| `merge_probability` | R1의 머지 확률 추정값 |
| `model_version` | 이번 결과에 사용한 모델 버전 |
| `elapsed_ms` | 이번 Python 피처 준비 시간 + 실제 모델 추론 시간. 캐시 HIT에서는 추론 시간이 0 |
| `X-Request-ID` | DB에 저장한 이번 요청의 ID |
| `X-Cache` | `HIT`, `MISS`, `BYPASS` |
| `X-Processing-Time-Ms` | Spring 서비스 처리 시작부터 DB commit 이후까지의 시간 |

`Idempotency-Key`는 선택 헤더다. 같은 키·같은 JSON을 재전송하면 이전 응답 본문과 `X-Request-ID`를 재사용하며 이력을 추가하지 않는다. 다른 JSON이면 409다. 키를 생략하면 매 요청마다 새 이력을 만든다. 키는 DB에 보존되고 자동 만료되지 않는다.

`elapsed_ms`에는 HTTP·Redis 대기·Java DB 저장 시간을 포함하지 않는다. 클라이언트가 관측하는 전체 HTTP 시간도 별도로 측정해야 한다. Redis 캐시에는 과거 `elapsed_ms`를 저장하지 않는다. 요청 키로 완료 결과를 재전송할 때는 원래 `elapsed_ms`도 함께 반환한다.

예측 기록 확인(`요청ID`를 응답 헤더의 실제 `X-Request-ID` 값으로 바꾼다):

```sh
curl http://127.0.0.1:8080/predictions/요청ID
curl 'http://127.0.0.1:8080/predictions?limit=20'
```

목록 조회의 `limit`은 1~100이다. 개별 기록의 `request`, `features`는 JSON 객체로 반환된다. `processing_before_save_ms`는 **저장 직전까지**의 측정값으로, DB commit 뒤에 계산되는 응답 헤더와 측정 범위가 다르다.

| 상태 | 오류 코드 | 예 |
| --- | --- | --- |
| 400 | `bad_request` | 잘못된 JSON, 필수값 누락, 문자열 줄 수, 음수·정수 범위 초과 |
| 409 | `idempotency_conflict` | 같은 요청 키를 다른 JSON에 재사용 |
| 413 | `payload_too_large` | 본문이 1MiB 초과 |
| 429 | `too_many_requests` | Java 동시 처리 한도 초과 |
| 503 | `storage_unavailable`, `dependency_unavailable`, `model_busy`, `shutting_down` | DB 일시 장애, 모델 회로 열림, 종료 중 |
| 504 | `request_timeout` | 전체 처리 예산 초과 |
| 422 | `invalid_pr` | 미지원 에이전트, 파일 변경 행이 없음 |
| 500 | `model_error` | 모델 연결 실패·시간 초과, 모델 응답·추론 오류 또는 DB 저장 등 백엔드 실패 |
| 404 | `not_found` | 저장된 요청 ID나 경로가 없음 |

공통 오류 형식은 `{"error":{"code":"...","message":"..."}}`이다. 모델·저장 실패는 성공 요청처럼 기록하지 않는다. `/health`의 `UP`은 Java의 HTTP 응답을 확인하는 값이며 모델·DB·Redis 전체 준비 상태를 의미하지 않는다.

## 처리 흐름과 캐시 규칙

1. Java가 원문 JSON을 검증하고 `repo_prior_prs`를 확정한다.
2. Python `/internal/prepare`가 **기존 `pr_features.build_features()`**로 17개 피처를 계산한다. 모델 버전, 피처, 피처 해시와 현재 준비 시간을 반환한다.
3. Java는 `prmerge:v1:모델버전:피처해시`로 Redis를 조회한다.
4. HIT이면 저장된 확률을 사용한다. MISS/BYPASS이면 Python `/internal/infer`로 추론한다. MISS일 때만 Redis를 채운다.
5. HIT을 포함한 모든 성공 요청을 H2에 저장하고 응답한다.

Python 모델은 서버 시작 시 한 번 로드한다. `predict.py`, `pr_features.py`, `model_r1.json`, `model_meta.json`을 Java로 이식하거나 재학습하지 않는다.

같은 원본 JSON도 `repo_prior_prs`가 달라지면 실제 피처와 캐시 키가 달라질 수 있다. 모델 버전도 키에 포함한다. 모델 교체가 피처 준비와 추론 사이에 발생하면 다시 준비하는 재시도를 한 번만 수행하고, 계속 바뀌면 오류로 반환한다.

Redis에는 **확률만** 저장한다. TTL은 기본 60초이고, 전용 로컬 Redis의 메모리 상한은 64MB, 제거 정책은 `allkeys-lru`다. TTL 이전에도 메모리 정책에 따라 값이 제거될 수 있다.

Redis 연결·명령 timeout은 각각 100ms다. 장애를 감지하면 모델 추론으로 돌아가고 2초 동안 캐시 접근을 우회한 뒤 다시 시도한다. 캐시 사용을 껐거나 Redis 장애로 우회하면 `BYPASS`다.

**캐시 HIT도 피처 준비를 위해 Python을 호출한다.** 이 설계는 피처 계산 규칙과 모델 버전을 Python에서 일관되게 확인하는 대신, Redis가 Python 서버 전체 장애를 대신하지는 못한다. 캐시의 효과는 원래 추론 비용·적중률·추가 통신 비용에 따라 달라지므로 속도 개선을 보장하지 않는다.

## repo_prior_prs와 H2

명시된 `repo_prior_prs`는 0도 우선 사용한다. 값이 없으면 `repo.full_name`과 `pr_number`로 저장된 서로 다른 PR을 센다. 같은 PR 재예측은 현재 PR을 제외하고 관측 이력도 중복 생성하지 않는다. `created_at`이 있으면 그보다 엄격히 이전인 시각만 세고, 시각을 모르는 이력은 제외한다. 식별 정보가 없으면 0이다.

이 수는 전체 GitHub·학습 데이터셋의 실제 과거 PR 수가 아닌 **서버가 관측한 이력의 근사치**다. DB에 `prior_source`와 `prior_basis`를 기록한다.

H2 파일은 `code/backend/data/prmerge.mv.db`에 생성돼 스택 재시작 후에도 유지된다. Python 내부 모델 서버는 DB를 갖지 않는다. 기존 Python+SQLite 초안의 DB와도 별개다. 동일 저장소 요청의 이력 계산과 저장은 DB transaction/행 잠금으로 묶는다. H2 기본 잠금 대기는 1초이며 요청 잔여 예산이 더 짧으면 그 값으로 제한한다. `WRITE_DELAY=0`으로 로그 쓰기 지연을 없앤다. 모델·캐시 대기 중에도 잠금이 유지된다. 같은 저장소에 대기열이 길어지면 시간 초과가 가능하므로 고부하 서비스의 최종 구조로 일반화하지 않는다.

## 직접 확인할 실습

단계별 명령과 면접에서 설명할 범위는 [Redis 실습 가이드](docs/REDIS_LAB.md)에 정리했다.

1. 같은 예제를 반복 요청해 `X-Cache`를 비교한다. 이미 캐시가 있으면 첫 요청도 HIT일 수 있다.
2. `--ttl 5`로 실행하고 같은 입력을 만료 전·후에 호출한다.
3. 입력의 줄 수나 `repo_prior_prs`를 바꿔 캐시 키가 달라지는지 본다. 확률이 반드시 달라지는 것은 아니다.
4. 이 스택이 띄운 전용 Redis에서만 `.runtime/redis/bin/redis-cli -p 6380 SHUTDOWN NOSAVE`로 Redis를 내려 보고 예측이 BYPASS로 계속되는지 확인한다. 외부 공유 Redis에는 실행하지 않는다.
5. `./run_stack.sh --skip-build`로 전용 Redis를 포함한 스택을 다시 띄운다.
6. `/predictions`에서 HIT 요청도 새 기록으로 저장됐는지, 원문·피처·모델 버전이 남는지 확인한다.

전용 Redis의 키와 만료 시간을 읽으려면:

```sh
.runtime/redis/bin/redis-cli -p 6380 SCAN 0 MATCH 'prmerge:*' COUNT 100
.runtime/redis/bin/redis-cli -p 6380 TTL '조회한_캐시_키'
```

## 테스트와 실측

```sh
# 저장소 루트에서 Python 모델 서버 테스트
./run_python.sh -m pip install -r code/api/requirements-dev.txt
./run_python.sh -m pytest tests/test_model_server.py -q

# Java 프로젝트에서
cd code/backend
./gradlew test bootJar
```

자동 테스트는 Java 요청 검증·MVC·서비스·저장소·캐시 경계를, Python 테스트는 공식 피처 함수와 실제 모델 호출을 확인한다. 원본 데이터가 필요한 2,989개 전체 피처 대조와 모델 재학습은 이번 테스트가 아니다.

실제 HTTP 측정과 캡처는 [백엔드 보고 자료](docs/BACKEND_REPORT.md)에 정리했다. 원자료는 `code/backend/artifacts/`에 저장한다. 예전 Python 서버의 숫자나 예상 개선 폭을 현재 Java+Redis 실측으로 쓰지 않는다.

전체를 한 번에 검증하려면 개발 의존성까지 설치한 뒤 저장소 루트에서 실행한다.

```sh
./run_python.sh -m pip install -r code/api/requirements-dev.txt
./verify_project.sh
```

현재 전체 검증은 프로젝트의 네이티브 Redis와 기본 포트 `8080`·`8001`·`6380`을 사용한다. Java/Python 테스트, 실제 모델 통신, TTL·장애·복구, 캐시 비활성화, H2 재시작 보존 및 별도 프로세스·임시 DB에서의 장애 주입을 확인하고 `code/backend/artifacts/project_verification.json`에 결과를 저장한다. 기본 스택의 합성 검증 요청은 H2에 남으며 마지막에는 TTL 60초의 기본 스택을 실행해 둔다. `./verify_project.sh --skip-tests`는 기존 JAR·테스트 결과를 사용하므로 소스 변경 뒤 최종 검증에는 전체 명령을 사용한다. `DB_URL`에 별도 H2 경로를 지정하면 합성 요청을 기존 DB와 분리할 수 있으며, 검증 후에는 해당 환경 변수를 해제하고 원래 스택을 다시 시작한다.

장애 주입만 실행하려면 JAR 빌드 후 `./run_python.sh scripts/verify_failures.py`를 사용한다. 이 단계는 기본 스택과 별개인 루프백 포트·자식 프로세스·임시 H2만 사용한다. 추가로 `./run_python.sh scripts/verify_traffic.py`는 폭주·응답 유실·SIGTERM/SIGKILL을, `./run_python.sh scripts/verify_supervisor.py`는 감시기의 실제 재시작을 고립 검증한다. [장애 시나리오와 복구 기준](docs/FAILURE_TESTS.md)에 캐시 손상·쓰기 거부·무응답, 모델 계약 위반·timeout, DB 저장 실패·잠금·복구를 정리했다.

통합 부분만 재실행하려면 저장소 루트에서 다음을 실행한다. 장애 검증은 스크립트가 띄운 전용 Redis·모델 프로세스만 잠시 중지하고 복구한다. 성공 요청은 로컬 H2에 남는다. 이 검증기는 외부 Redis를 지원하지 않으며, 시작·종료·다른 검증 명령과 동시에 실행할 수 없다.

```sh
./run_stack.sh --skip-build --ttl 2
./run_python.sh scripts/verify_stack.py --ttl-test --failure-checks
# 원래 설정으로 복구
./run_stack.sh --skip-build
```

검증 기록은 `code/backend/artifacts/stack_verification.json`에 저장된다. 이번 실행의 결과와 측정 범위는 [블로그용 보고 자료](docs/BACKEND_REPORT.md)를 참고한다.

## 코드 리뷰

[요청 하나를 따라 읽는 코드 리뷰](docs/CODE_REVIEW.md)에서 Controller → Validator → Service → Model Client → Cache → Store 순서로 읽는다. 커밋·원격 push·공용 배포는 별도 작업이다.

![API architecture](docs/architecture.png)

편집 가능한 구조도는 `docs/architecture.mmd`에 있다.

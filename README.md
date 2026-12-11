# AI 코딩 에이전트가 만든 PR의 병합 확률 예측

한양대학교 AI+X 딥러닝 · 2026년 가을 학기 · 3인 팀 프로젝트 (Option A)

코드 충돌이 없는 PR도 리뷰를 거치면서 반려될 수 있다. **AI가 올린 PR 중 병합 가능성이 낮은 변경을 미리 찾아, 리뷰어가 먼저 살펴볼 후보로 제시할 수 있을까?** 팀은 과거 PR의 실제 병합 여부를 기준으로 네 가지 코드 표현을 비교하고, 그중 성능과 처리 비용의 균형이 좋았던 R1 모델을 로컬 예측 API로 연결했다. 검증은 팀의 로컬 환경에서 진행했다.

- [팀 실험 보고서 · 데이터, 모델 비교, 오분류 사례](index.md)
- [팀 발표 영상](https://youtu.be/RdlDws-dOW4) (9분 28초)
- **데이터** [AIDev-7.6M](https://huggingface.co/datasets/hao-li/AIDev-7.6M) 중 별 100개 넘는 저장소의 PR 361,296개(AIDev-pop, CC BY 4.0)

## 어떤 정보를 모델에 넣을까?

학습 기간과 평가 기간에서 PR을 각각 3만 건씩 뽑아 같은 표본으로 비교했다. 표의 AUC는 모델이 실제로 병합된 PR에 더 높은 점수를 주는 정도이고, 시간은 PR을 모델 입력으로 바꾸는 데 걸린 값이다.

| 표현 | 코드를 읽는 방법 | AUC (같은 표본) | PR 1,000개당 표현 만드는 시간 |
| --- | --- | --- | --- |
| R0 | 작성 에이전트, 저장소, 제목 길이 등 기본 정보만 사용 | 0.680 | 0.025초 |
| R1 | 기본 정보에 변경 파일 수, 추가·삭제 줄 수 등 통계를 더함 | 0.719 | 0.055초 |
| R2 | 코드에 나온 단어 세기(TF-IDF) | 0.717 | 3.27초 |
| R3 | CodeBERT로 코드 변경 내용을 벡터로 변환 | 0.716 (Colab 실행에서 함께 돌린 R1은 0.720) | 12.8초 (T4 GPU) |

파일 변경 통계를 더하자 AUC가 0.680에서 0.719로 올랐다. 같은 표본에서 코드 단어와 CodeBERT를 사용해도 점수가 더 오르지 않아 API에는 R1을 썼다. 병합 확률은 팀원이 R1 입력으로 학습한 XGBoost 분류기가 계산한다.

## 예측 한 건이 처리되는 과정

1. 클라이언트가 `POST /predict`로 저장소 정보와 PR 제목·본문, 작성 에이전트, 커밋별 파일 변경 내역을 보낸다. Spring Boot가 요청을 검증하고 Python 모델 서버가 학습 때와 같은 함수로 입력값 17개를 계산한다.
2. Spring은 예측 당시의 입력과 결과를 H2에 저장하고 병합 확률, 모델 버전, 처리 시간을 반환한다. 예제 PR에서 모델이 낸 병합 확률은 `0.9165`였다.
3. 최초 응답 헤더의 `X-Request-ID`로 `GET /predictions/{requestId}`를 호출해 당시 입력과 결과를 다시 볼 수 있다. Spring이 H2에서 직접 읽기 때문에 이력 조회에는 Python 모델 서버가 필요하지 않다.

**왜 입력까지 저장했나?** 예측할 때 쓴 값 중 하나가 같은 저장소에 먼저 올라온 AI PR 수다. 과거 PR이 뒤늦게 등록되면 이 수가 달라질 수 있다. 그래서 예측 시점에 계산한 17개 값을 보관해, 이후에도 그때 모델이 어떤 입력을 받았는지 확인할 수 있게 했다.

저장할 입력을 정한 과정과 재현 방법은 [저장 방식별 입력 복원 결과](code/backend/docs/HISTORY_STORAGE_EXPERIMENT.md)와 [조회 빈도에 따른 비용 비교](code/backend/docs/HISTORY_ACCESS_EXPERIMENT.md)에 정리했다.

로컬 검증에서는 작성 에이전트 6종과 파일 입력 4종을 Python 모델과 Spring API에 각각 보냈다. 10종 모두 병합 확률과 모델 버전이 일치했다. 응답이 유실된 경우에는 처리 완료된 요청을 같은 `Idempotency-Key`와 본문으로 다시 보내 최초 결과를 받는지도 확인했다. [예측 API 구현과 검증 결과](code/backend/docs/BACKEND_REPORT.md) · [과부하와 응답 유실 시험](code/backend/docs/TRAFFIC_RESILIENCE.md)

## 폴더 구성

| 폴더 | 내용 |
| --- | --- |
| `index.md`, `assets/`, `_config.yml` | 블로그 글과 그래프, 사이트 설정(GitHub Pages, Minimal Mistakes) |
| [`code/scripts/`](code/scripts/) | 데이터 탐색, R0~R2 피처, 학습·평가, 그래프를 만드는 실험 코드와 실행 순서 |
| `code/results/` | 블로그 숫자의 출처인 결과 파일, R3 결과, 틀린 사례 분석 표 |
| `code/r3/` | R3(CodeBERT) 실험 노트북(Colab용)과 실행 가이드 |
| `code/api/` | API 명세, 학습과 같은 피처 함수, R1 모델, Java가 부르는 Python 모델 서버 |
| `code/backend/` | Java/Spring Boot 예측 API. H2에 예측 이력을 저장한다. 선택 기능인 Redis는 모델 버전과 입력값이 같을 때 계산한 확률을 기본 60초간 재사용한다. |
| `scripts/`, `tests/`, `*.sh` | 예측 API 실행·검증 스크립트와 테스트 |

## 실행

- **모델 실험**은 [실험 재현 안내](code/README.md)의 순서대로 실행한다.
- **예측 API**는 [로컬 환경 준비](code/backend/README.md)를 마치고 저장소 루트에서 아래 순서로 호출한다. `curl -i`로 응답 본문과 이력 조회용 `X-Request-ID`를 함께 볼 수 있다.

```sh
./run_stack.sh
```

다른 터미널에서 같은 저장소 루트를 열고 예제 PR을 보낸다.

```sh
curl -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  --data-binary @code/api/example_request.json
```

예제를 마치면 `./stop_stack.sh`로 종료한다. [요청·응답 명세](code/api/API_SPEC.md)

## 팀

| 이름 | 학과 | 역할 |
| --- | --- | --- |
| 강현빈 | 컴퓨터소프트웨어학부 | R3(CodeBERT 임베딩) 실험, 틀린 사례 분석, 발표 영상(녹음·발표) |
| 전성민 | 컴퓨터소프트웨어학부 | Spring Boot 예측 API와 Python 모델 연동, 예측 이력 저장·조회, 재요청·장애 복구 검증 |
| 정하랑 | 컴퓨터소프트웨어학부 | 데이터 수집·전처리, 데이터 탐색, R0~R2 실험, 피처 계산 함수, 블로그 작성 |

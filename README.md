# AI 코딩 에이전트 PR 머지 예측: 코드 표현에 따른 성능과 처리 비용 비교

한양대학교 AI+X 딥러닝 2026 가을 최종 프로젝트(Option A)다. AI 코딩 에이전트가 올린 PR이 머지될지 예측하면서, 코드를 얼마나 깊이 읽느냐(R0~R3)에 따라 성능과 처리 시간이 어떻게 달라지는지 비교했다.

- **블로그:** [aix-dl-team.github.io/aix-deeplearning-final](https://aix-dl-team.github.io/aix-deeplearning-final/) (이 저장소의 `index.md`)
- **발표 영상:** [https://youtu.be/RdlDws-dOW4](https://youtu.be/RdlDws-dOW4) (9분 28초)
- **데이터:** [AIDev-7.6M](https://huggingface.co/datasets/hao-li/AIDev-7.6M) 중 별 100개 넘는 저장소의 PR 361,296개(AIDev-pop, CC BY 4.0)

## 결과 한눈에 보기

| 표현 | 코드를 읽는 방법 | AUC (같은 표본) | PR 1,000개당 표현 만드는 시간 |
| --- | --- | --- | --- |
| R0 | 코드는 안 보고 겉정보만 | 0.680 | 0.025초 |
| R1 | 바뀐 코드를 숫자로 요약 | 0.719 | 0.055초 |
| R2 | 코드에 나온 단어 세기(TF-IDF) | 0.717 | 3.27초 |
| R3 | 딥러닝(CodeBERT)으로 코드 뜻 읽기 | 0.716 (Colab 실행에서 함께 돌린 R1은 0.720) | 12.8초 (T4 GPU) |

R1까지는 들인 만큼 좋아졌지만, R2와 R3는 시간을 훨씬 더 쓰고도 R1보다 나아지지 않았다. 자세한 내용과 한계는 블로그에 있다.

R1 모델로 만든 예측 API는 캐시·모델 서버·데이터베이스를 일부러 고장 낸 36가지 상황 시험을 모두 통과했다([장애 테스트 기록](code/backend/docs/FAILURE_TESTS.md)).

## 폴더 구성

| 폴더 | 내용 |
| --- | --- |
| `index.md`, `assets/`, `_config.yml` | 블로그 글과 그래프, 사이트 설정(GitHub Pages, Minimal Mistakes) |
| [`code/scripts/`](code/README.md) | 데이터 탐색, R0~R2 피처, 학습·평가, 그래프를 만드는 실험 코드와 실행 순서 |
| `code/results/` | 블로그 숫자의 출처인 결과 파일, R3 결과, 틀린 사례 분석 표 |
| `code/r3/` | R3(CodeBERT) 실험 노트북(Colab용)과 실행 가이드 |
| `code/api/` | API 명세, 학습과 같은 피처 함수, R1 모델, Java가 부르는 Python 모델 서버 |
| `code/backend/` | Java/Spring Boot 예측 API(입력 검사, H2 기록, Redis 캐시) |
| `scripts/`, `tests/`, `*.sh` | 예측 API 실행·검증 스크립트와 테스트 |

## 실행

- **실험 다시 하기:** [code/README.md](code/README.md)의 순서대로 실행한다.
- **예측 API:** 저장소 루트에서 `./run_stack.sh`로 실행한다. 환경 준비·API 명세·운영 및 검증은 [백엔드 안내](code/backend/README.md)를 참고한다.

## 팀

| 이름 | 학과 | 역할 |
| --- | --- | --- |
| 강현빈 | 컴퓨터소프트웨어학부 | R3(CodeBERT 임베딩) 실험, 틀린 사례 분석, 발표 영상(녹음·발표) |
| 전성민 | 컴퓨터소프트웨어학부 | 예측 API 구현(Java/Spring Boot, Python 모델 서버 연결, H2·Redis, 테스트와 고장 시험) |
| 정하랑 | 컴퓨터소프트웨어학부 | 데이터 수집·전처리, 데이터 탐색, R0~R2 실험, 피처 계산 함수, 블로그 작성 |

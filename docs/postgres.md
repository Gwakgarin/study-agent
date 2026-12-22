# Postgres(pgvector) 전환

## 이유

벡터와 데이터를 한 DB에서 일관되게 관리하려고 옮겼습니다. 검색 품질을 올리려는 작업이 아닙니다.

이전에는 계정과 기록은 SQLite, 노트 원본은 파일, 벡터는 FAISS 파일에 있었습니다. 지금은 Postgres 하나에 있고, 노트나 과목을 지우면 조각과 벡터가 같은 트랜잭션에서 지워집니다(`ON DELETE CASCADE`, `tests/test_ingest.py`가 롤백과 커밋 양쪽을 확인). BM25는 Python에 그대로 있습니다. 화면과 API에 노트 삭제 기능은 아직 없고, 저장 함수(`src/notes.py`의 `delete`)만 있습니다.

## 검색 방식 비교

`python -m scripts.bench_vector`로 검색 단계만 잰 결과입니다. SQLD 노트 조각 43개, 답할 수 있는 82문항, 저장해 둔 임베딩을 써서 비용은 0입니다. pgvector 0.8.7, 2026-12-14, **노트북의 로컬 Docker**에서 잰 값입니다. 비교한 것은 임베딩 순위 단계뿐이고, 임베딩 API 호출과 BM25 시간은 빠져 있습니다.

README의 검색 표는 임베딩만 Hit@5를 86.6%로 적고 있는데, 전환 전 `main`(FAISS)에서 지금 같은 평가를 돌려도 87.8%입니다. 전환 전후의 검색 평가 결과(임베딩, BM25, 하이브리드의 Hit@1·Hit@5·MRR, 놓친 문항)는 같았습니다.

표에 다른 과목이 섞였을 때를 보려고, 조각 8,643개(이 과목 43개 + 다른 과목 200개)인 경우를 세 가지로 만들었습니다. 같은 사본은 게스트마다 만들어지는 샘플 과목, 비슷한 사본은 비슷한 노트를 올린 사용자를 흉내 낸 것입니다.

| 표의 내용 | 방식 | 임베딩만 Hit@5 | 하이브리드 Hit@5 | 돌려준 행(20개 요청) | 웜 p50 / p95 (ms) | 콜드 p50 (ms) |
|---|---|---:|---:|---:|---:|---:|
| 모든 경우 | FAISS 정확(기존) | 87.8% | 97.6% | 20 | 0.01 / 0.01 | 0.04 |
| 이 과목만 | pgvector 정확 | 87.8% | 97.6% | 20 | 0.61 / 0.87 | 15.2 |
| 이 과목만 | pgvector HNSW | 87.8% | 97.6% | 20 | 0.75 / 1.15 | 16.5 |
| 같은 사본 200개 추가 | pgvector 정확 | 87.8% | 97.6% | 20 | 0.64 / 1.03 | 15.1 |
| 같은 사본 200개 추가 | pgvector HNSW | 46.3% | 97.6% | 2.0 | 0.72 / 1.37 | 16.6 |
| 비슷한 사본 200개 추가 | pgvector 정확 | 87.8% | 97.6% | 20 | 0.67 / 1.26 | 14.4 |
| 비슷한 사본 200개 추가 | pgvector HNSW | 46.3% | 96.3% | 1.0 | 0.93 / 1.41 | 18.9 |
| 무관한 과목 200개 추가(난수 벡터) | pgvector 정확 | 87.8% | 97.6% | 20 | 0.61 / 1.00 | 15.1 |
| 무관한 과목 200개 추가(난수 벡터) | pgvector HNSW | 87.8% | 97.6% | 20 | 2.15 / 3.75 | 19.8 |

- 콜드는 FAISS는 인덱스 파일을 새로 읽고, pgvector는 새 연결을 맺고 첫 질의를 보낸 시간입니다(30회). DB 서버와 OS 캐시는 비우지 않았습니다. p95는 30회로는 한두 번의 튄 값에 좌우돼 적지 않았습니다.
- 인덱스 크기(8,643행): 과목 번호 B-tree 80kB, HNSW 68MB(같은 사본은 11MB), 표 자체 69MB. 43개 과목의 FAISS 파일은 258kB입니다.
- 비슷한 조각이 다른 과목에 많은 두 경우, HNSW에 `project_id` 조건을 걸면 이 과목의 행이 1~2개만 나왔습니다. `iterative_scan`을 켜고 `ef_search=1000`, `max_scan_tuples=100000`, `scan_mem_multiplier=16`까지 올려도 2~3행이었습니다(원인은 따로 확인하지 않았습니다). 하이브리드 수치가 덜 떨어진 것은 BM25가 메운 결과입니다.

### 결론

- **품질:** pgvector 정확 검색은 FAISS와 같습니다. 82문항 모두 top-5가 순서까지 같았고 Hit@5도 같습니다. 오른 것은 없습니다.
- **지연:** pgvector가 FAISS보다 느립니다(프로세스 안 계산이 DB 왕복으로 바뀜). 로컬에서 1ms 안팎이고, 원격 DB에서는 네트워크 왕복이 더해집니다.
- **HNSW:** 쓰지 않습니다. 과목 하나가 작아 정확 검색이 충분히 빠르고, 과목으로 거르는 이 구조에서는 행이 빠지는 경우가 있었습니다. `chunks`에는 `project_id` B-tree만 둡니다.

## Neon에서의 지연

2026-12-14, 한국의 노트북에서 싱가포르(`ap-southeast-1`) Neon(Postgres 18, pgvector 0.8.7)까지. 왕복 p50은 75ms였습니다. **Fly(도쿄)에서 잰 값이 아닙니다.**

검색 질의만 재면(`python -m scripts.bench_vector --use-env-database --subject-only`) 정확 검색 웜 p50 80ms / p95 106ms, 새 연결까지 포함한 콜드 p50 1.6초입니다. 품질은 로컬과 같았고, HNSW도 80~86ms로 차이가 없었습니다.

API를 처음부터 끝까지 잰 값입니다(임시 데이터베이스, 가짜 OpenAI 서버를 지연 0으로 두어 **모델 시간은 빠짐**, 중앙값).

| 요청 | 로컬 DB | Neon, 고치기 전 | Neon, 고친 뒤 | DB 왕복 묶음 |
|---|---:|---:|---:|---:|
| `GET /api/auth/me` | 1ms | 333ms | 84ms | 1 |
| `GET /api/projects` | 4ms | 1,355ms | 409ms | 4 |
| `GET /api/notes` | 4ms | 937ms | 236ms | 3 |
| `POST /api/session` | 5ms | 1,249ms | 337ms | 4 |
| `POST /api/chat/stream` 첫 글자 | 27ms | 3,020ms | 851ms | 11 |
| 샘플 과목 만들기 | 0.5초 | 6.8초 | 2.5초 | |

- 고치기 전에는 질의마다 연결 확인, BEGIN, 질의, COMMIT으로 4번 오갔습니다. 지금은 자동 커밋이고 60초 넘게 쉰 연결만 확인합니다(`src/db.py`). 여러 문장이 함께 성공해야 하는 곳은 `db.transaction()`을 씁니다. 노트 조각은 한 번에 보냅니다.
- 그래도 채팅은 모델 시간에 **약 0.85초**가 더 붙습니다. 왕복 시간 × 횟수라서, 앱과 DB를 같은 지역에 두면 줄어듭니다(Fly `sin`). 그래서 배포하면서 앱을 싱가포르로 옮겼습니다(아래 순서). 옮긴 뒤 싱가포르 서버에서 Neon으로 `select 1`은 약 5ms였습니다(노트북에서는 75ms).
- Neon이 잠든 상태(5분 무사용)에서 깨어나는 시간은 재지 않았습니다.

## 기존 데이터 옮기기

`scripts/migrate_to_postgres.py`는 원본을 읽기만 합니다. 대상 DB가 비어 있어야 하고, 복사와 대조를 한 트랜잭션에서 합니다. 하나라도 다르면 전부 취소됩니다. 벡터는 FAISS 인덱스에서 그대로 꺼내므로 다시 임베딩하지 않습니다.

```bash
pip install -r requirements-dev.txt
cp -Rp data /tmp/recap-data-copy
python -m scripts.migrate_to_postgres --data-dir /tmp/recap-data-copy --dry-run
python -m scripts.migrate_to_postgres --data-dir /tmp/recap-data-copy
```

2026-12-14에 로컬 데이터 복사본으로 로컬 Postgres에 옮긴 결과: 계정 2, 로그인 2, 과목 3, 대화 71, 답 기록 3, 복습 일정 2, 노트 8, 조각 52. 요청 로그와 퀴즈 답 표는 원본에 없었습니다. 과목이 DB에 없는 폴더 2개는 건너뛰었습니다. 옮긴 두 과목에서 캐시에 벡터가 있는 82문항의 top-5가 기존 검색과 모두 같았고, 원본 파일의 해시는 그대로였습니다.

## 배포 순서 (2026-12-15에 실행함)

두 단계를 모두 마쳤습니다. 서버는 싱가포르 한 대(새 볼륨 연결)이고, 도쿄 서버는 지웠으며 도쿄 볼륨은 롤백용으로 남겨 뒀습니다. 이후 배포는 `fly deploy`만 하면 됩니다(2026-12-22 v26). 아래는 그때 따른 순서입니다. 전환 전 운영 버전은 2026-11-22의 `253ae93`였고, 그래서 이 배포는 Postgres 전환만이 아니라 요청 로그, 비용 상한, 모델 `gpt-6-luna`, TypeScript 화면까지 **처음으로 함께** 운영에 올라갔습니다.

한 번에 하나만 바꾸도록 두 단계로 나눕니다. 각 단계 뒤에 `fly machine list`와 `fly volumes list`를 확인합니다. 각 단계의 결과를 보고 다음으로 넘어갔습니다.

### 배포 전

1. 로컬 서버에 실제 OpenAI 키를 넣고 질문 한 번을 합니다. 답이 오고 `request_log`에 `gpt-6-luna` 행이 남는지 확인합니다.
2. `fly auth login` 후 `fly releases`, `fly machine list`, `fly volumes list` 결과를 적어 둡니다.

### 1단계: Postgres 전환 (서버는 도쿄 그대로)

1. 운영 데이터를 내려받습니다: `fly ssh console -C "tar czf /tmp/data.tgz -C /app data"` 후 `fly ssh sftp get /tmp/data.tgz`.
2. 새 폴더에 풀고, `DATABASE_URL`을 Neon으로 둔 로컬에서 위 스크립트를 `--dry-run`, 그다음 실제로 실행합니다.
3. `fly secrets set DATABASE_URL=...` 후 `fly deploy`. 이미 있는 도쿄 서버가 새 버전으로 바뀝니다(`primary_region`은 새로 만드는 서버에만 쓰입니다).
4. 로그인, 기존 대화, 노트 목록, 질문 한 번을 확인합니다. DB가 싱가포르라 느린 상태가 정상입니다.

1번과 3번 사이에 운영에서 생긴 기록은 옮겨지지 않습니다.

### 2단계: 서버를 싱가포르로 (속도)

1. `fly scale count 1 --region sin`. `fly.toml`에 볼륨 설정이 남아 있어 싱가포르에 빈 볼륨이 생길 것으로 보입니다. 새 코드는 거기에 쓰지 않습니다.
2. 새 서버가 새 버전인지(`fly releases`, `fly machine list`의 이미지) 확인합니다.
3. 도쿄 서버의 id로 `fly machine destroy <id> --force`. **`fly volumes destroy`는 실행하지 않습니다.** 서버를 지워도 볼륨은 남습니다([Fly 문서](https://docs.fly.io/launch/scale-count)). 옮긴 뒤에는 볼륨이 두 개입니다.
4. 같은 항목을 다시 확인하고 첫 글자까지의 시간을 잽니다.

## 되돌리기

원본은 지우거나 바꾸지 않습니다.

| 데이터 | 위치 |
|---|---|
| 운영 SQLite, 노트, FAISS | Fly 도쿄 볼륨 `recap_data` (`/app/data/tracker.db`, `/app/data/projects/`) |
| 로컬 SQLite, 노트, FAISS | `~/study-agent/data/` |

되돌릴 버전은 전환 전에 운영에 있던 커밋(`253ae93`, `fly.toml`이 도쿄)입니다.

- **1단계에서 문제가 생기면:** `git checkout 253ae93 && fly deploy`. 볼륨이 연결된 그대로라 예전 파일을 바로 읽습니다.
- **2단계 뒤라면:** `git checkout 253ae93`, `fly scale count 1 --region nrt`를 실행하고 `fly volumes list`에서 **남겨 둔 도쿄 볼륨**이 연결됐는지 봅니다. 새 빈 볼륨이 생겼다면 배포하지 말고 멈춥니다. 연결됐으면 싱가포르 서버를 지우고 `fly deploy`합니다. 예전 볼륨이 다시 연결된다는 것은 Fly 문서 설명이며 직접 해 보지 않았습니다.

**전환 후 Postgres에 쌓인 계정, 대화, 노트는 되돌아간 앱에 없습니다.** 되돌릴 필요가 없다고 확인하기 전까지 도쿄 볼륨을 지우지 않습니다.

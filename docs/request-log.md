# 요청 기록 조회

채팅 요청마다 `request_log` 테이블에 한 줄이 남습니다(`src/reqlog.py`). 실패한 요청도 남습니다.

| 열 | 내용 |
|---|---|
| `created_at` | ISO UTC 시각 |
| `user_hash` | 계정 id의 SHA-256 앞 16자. id 자체는 남기지 않음 |
| `question` | 사용자가 보낸 질문 원문 |
| `searches` | 검색마다 검색어와 상위 조각 `노트파일#조각번호`, 코사인 점수 (JSON) |
| `gate` | 판단마다 단계(`first`, `user_wording`, `expanded`), 개념 이름, 통과 여부, 오류 (JSON) |
| `llm_calls` | 모델 호출마다 종류, 모델, 입력/출력 토큰, 비용 (JSON) |
| `input_tokens`, `cached_input_tokens`, `output_tokens`, `cost_usd` | 요청 합계. `cached_input_tokens`는 입력 중 OpenAI 캐시로 처리된 몫 |
| `latency_ms`, `first_token_ms` | 전체 시간, 첫 글자까지 시간(스트리밍만) |
| `status`, `error` | `ok` 또는 `error`와 사유 |

비용은 `settings.model_prices_per_million`의 단가로 계산합니다. 캐시된 입력 토큰은 캐시 단가로 계산합니다. 단가표에 없는 모델은 표에서 가장 비싼 단가로 계산하고 `priced=false`로 남겨서, 모델 이름을 틀려도 일일 비용 상한이 뚫리지 않습니다. 캐시 쓰기는 별도 과금이 없고 응답에 토큰 수도 없어서 계산에 넣지 않습니다. 노트 업로드 때 쓰는 임베딩 비용은 채팅 요청이 아니라서 여기에 들어가지 않습니다.

## 상한

- 계정별 24시간 요청 수: `CHAT_LIMIT_PER_DAY`(기본 50), 게스트 `GUEST_CHAT_LIMIT_PER_DAY`(기본 10). 넘으면 429
- 전체 24시간 비용: `DAILY_COST_LIMIT_USD`(기본 $1). 넘으면 모든 사용자의 채팅이 503으로 멈춤
- 보관 기간: `REQUEST_LOG_RETENTION_DAYS`(기본 90일). 서버가 시작할 때와 새 요청을 저장할 때마다 지난 기록을 지움

## 요청 한 건씩 보기

```sql
SELECT created_at, question, status, latency_ms, first_token_ms,
       input_tokens, output_tokens, round(cost_usd, 6) AS cost, searches, gate, llm_calls
FROM request_log
ORDER BY id DESC
LIMIT 20;
```

## 주간 요약

날짜는 UTC 기준입니다.

```sql
SELECT date(created_at) AS day,
       COUNT(*) AS requests,
       COUNT(DISTINCT user_hash) AS users,
       SUM(status = 'error') AS errors,
       round(SUM(cost_usd), 4) AS cost_usd,
       CAST(AVG(latency_ms) AS INT) AS avg_ms
FROM request_log
WHERE created_at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-7 days')
GROUP BY day
ORDER BY day;
```

## 끝내 거절된 질문

gate가 모든 단계에서 거절한 요청입니다. 인터뷰 때 짚어 볼 후보입니다.

```sql
SELECT created_at, question, gate
FROM request_log
WHERE gate != '[]'
  AND NOT EXISTS (
    SELECT 1 FROM json_each(request_log.gate) WHERE json_extract(value, '$.answerable') = 1
  )
ORDER BY id DESC;
```

## 삭제 요청 처리

`user_hash`는 계정 id의 해시라서 SQL만으로는 아이디에서 찾을 수 없습니다. 아이디로 지울 때는 아래 명령을 씁니다(게스트도 아이디가 있습니다).

```bash
python -m src.reqlog delete <아이디>
```

Fly 서버에서는 `fly ssh console -C "python -m src.reqlog delete <아이디>"`로 실행합니다.

해시를 이미 알고 있다면 SQL로 바로 지울 수 있습니다.

```sql
DELETE FROM request_log WHERE user_hash = '<user_hash>';
```

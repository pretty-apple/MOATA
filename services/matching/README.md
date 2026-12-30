# 매칭

`rules.py`와 `service.py`는 처음 만든 시험용(Redis 대기 풀)이다. 아래는 `/api/v1`의 중형 외부 동승 매칭이고 둘은 서로 쓰지 않는다.

| 파일 | 하는 일 |
|---|---|
| `engine.py` | 후보 계산. B(배차)와 주고받는 계약 0.1(`Job`, `JobResult`)과 DB에서 읽은 입력(`MatchInput`)은 형식이 따로고, 경로·짝 조건·순위 계산은 같이 쓴다 |
| `repository.py` | SQL, 분→초 변환, 잠금 |
| `proposals.py` | 제안 만들기, 대표 응답, 만료, 조회, 조건 변경, B와 잇는 자리(`Dispatch`) |
| `router.py` | 주소 5개 |
| `../tools/match_medium.py` | 후보만 계산하는 명령. DB에 쓰지 않는다 |

## 실행

저장소 루트에서 실행한다.

```bash
docker compose run --rm --build api pytest -q tests/test_medium_matching.py tests/test_matching_api.py
docker compose run --rm -T --no-deps api python -m tools.match_medium - < input.json
docker compose run --rm -e NAV_GRAPH_FILE=/map/roads.osm api python -m tools.match_medium --db --seconds 5
```

`test_matching_api.py`는 `DATABASE_URL`과 `REDIS_URL`이 없으면 건너뛴다. 입력 예시는 `test_medium_matching.py`의 `normal()`에 있다.

| 끝난 값 | 뜻 |
|---|---|
| 0 | 계산했다. 일부만 계산했어도 0이다 |
| 2 | 입력이나 인자가 틀렸거나 지도가 없다 |
| 3 | 요청의 `deadline`이 지났거나, 세 번 다시 봐도 적기 전에 후보가 만료됐다(`--db`도 같다). 표준 출력에 아무것도 적지 않는다 |

- `--now 2026-12-24T13:04:01Z`: 시험용 지금 시각. 없으면 실제 UTC다. 준 시각부터도 시간은 흐른다.
- `--first CALL_ID`: 지난번에 차례가 오지 않은 호출을 먼저 계산한다. 여러 번 쓸 수 있고 순위는 바뀌지 않는다. 다음에 줄 호출은 계약 0.1에서는 `unevaluated`, `--db`에서는 `unevaluated_call_ids`에서 고른다.
- `--limit`, `--seconds`: `--db`에서만 쓴다. 파일과 표준 입력은 요청의 `max_candidates_per_bucket`과 `deadline`을 따른다.
- 적기 전에 그 사이 흐른 시간을 넣어 후보를 다시 본다. `computed_at`은 다시 본 시각이다.
- 만료된 후보가 있으면 상한에 밀렸던 짝이 들어올 수 있게 같은 비용과 남은 계산 시간으로 다시 계산한다. 넘친 후보를 따로 저장해 두지는 않는다. 시간이 모자라면 남은 후보는 그대로 주고, 다시 보지 못한 것은 미평가(`unevaluated`, `--db`는 `PARTIAL`과 `unevaluated_call_ids`)로 적는다.
- JSON으로 바꾼 뒤 적기 직전에도 실제 시각으로 `deadline`과 후보의 승차 시각을 확인한다. `--db`는 지금 걷기 시작해도 닿는지까지 본다. 그사이 만료됐으면 처음까지 합해 세 번까지 다시 본다.

## 후보 규칙

- 중형, 같은 성별만(`SAME`), 모두 자격 있음, 모두 동승 동의, 모두 같은 그룹, 1+1 또는 2+1. 준비 시각이 아직 오지 않은 일행은 뺀다.
- 같은 일행이거나 같은 사람이 겹치는 짝, 제외한 짝은 뺀다.
- 도보, 대기, 우회, 최대 인원은 두 일행의 한도를 모두 지켜야 한다. 우회는 사람마다 `max(0, 함께 갈 때 - 곧장 갈 때)`다.
- 모든 하차 순서 가운데 최대 우회가 가장 짧은 것을 고르고, 같으면 총시간이 짧은 것을 고른다. 같은 하차지는 한 번만 선다.
- 승차 지점과 합계 인원마다 최대 우회 → 합산 대기(`승차 시각 - 접수 시각`의 합) → 두 접수 시각 → 정렬한 호출 ID 순으로 상한까지만 남긴다. 넘친 것은 개수만 로그에 적는다.
- 이동 시간을 모르는 구간은 어림하지 않고 버린다.
- ID는 내용으로 정한다. 같은 입력이면 다시 계산해도 같다.

### 계약 0.1 (파일, 표준 입력)

- `boarding_window`에는 걷는 시간이 이미 들어 있다. 더하지 않고 늦은 쪽의 `from`이 `pickup_at`, 이른 쪽의 `until`이 끝(포함하지 않음)이다. `pickup_at`이 지금이거나 지났으면 `WINDOW_CLOSED`다.
- `party_snapshots`에 일행이 없는 호출은 짝을 만들기 전에 뺀다. 결과 어디에도 나오지 않는다.
- 준비 시각은 `as_of`와, 대기 한도는 지금 시각과 비교한다. `rep_id`는 `participants` 안에 있어야 한다.
- 후보 상한은 `pickup_point_id`와 `seat_count`로만 센다. 구역이 달라도 지점이 같으면 함께 세고, 같은 짝의 순위까지 같으면 `zone_id` 순이다.
- 짝마다 `candidates`, `rejected`, `unevaluated` 가운데 하나다. 한 지점이라도 가능했는데 상한에 밀린 짝은 어디에도 없다. 다만 빈자리를 채우다 시간이 다 되면 다시 보지 못한 짝은 `unevaluated`에 적는다.
- `deadline`보다 남은 시간의 20%(길어야 1초) 먼저 멈춘다. 그때까지 보지 못한 짝은 `unevaluated`에 `DEADLINE_EXCEEDED`로 적는다. 한 짝의 공통 지점을 찾는 도중에도 멈춘다.
- 계산하는 사이 `pickup_at`이 된 후보는 빼고 받은 `route_costs`로 다시 계산해 빈자리를 채운다. 더는 안 되는 짝은 `rejected`(`WINDOW_CLOSED`, `WAIT_EXPIRED` 등)에 적는다.
- 모르는 칸이 있거나 시각이 `Z`로 끝나는 초 단위가 아니면 받지 않는다.

`rejected`의 이유는 `ROUTE_VERSION_MISMATCH` `NOT_POOL` `NOT_MEDIUM` `GENDER_RULE` `HEADCOUNT` `DUPLICATE_PARTICIPANT` `REP_MISSING` `NOT_ELIGIBLE`
`NO_POOL_CONSENT` `MIXED_PARTY` `MAX_SIZE` `NOT_READY` `WAIT_EXPIRED` `EXCLUDED` `SAME_PARTY` `GROUP_MISMATCH` `NO_COMMON_POINT` `WALK_LIMIT`
`WINDOW_CLOSED` `WAIT_LIMIT` `ROUTE_COST_MISSING` `DETOUR_LIMIT`다. 지점마다 이유가 다르면 가장 많은 조건을 통과한 지점의 것을 적는다.

### DB (`--db`)

- 승차 구간은 `[출력 시각 + 여유 1초 + 더 오래 걷는 쪽의 도보, 먼저 끝나는 대기 한도)`이고 초 단위로 올린다. 여유가 있어 0초를 걷는 일행의 승차 시각도 출력할 때 아직 오지 않은 시각이다. 빠진 호출은 `ineligible`에 이유를 적는다.
- 지도를 읽는 시간은 `--seconds`에 넣지 않지만 지금 시각에는 넣는다. 그 사이 대기가 끝난 호출은 `WAIT_EXPIRED`다.
- 하차 순서마다 전체를 경유지로 넣어 길찾기에 한 번 묻고, 구간별 시간과 거리를 받아 쓴다. 구간을 따로 물으면 하차 지점에서 아무 방향으로나 다시 출발해 회전 제약이 사라진다. 혼자 갈 때는 곧장 가는 길을 묻는다. 같은 지점과 순서는 한 번만 묻는다. 계약 0.1은 받은 `route_costs`를 그대로 쓴다.
- `--seconds`의 80%를 길찾기에 쓴다. 다 구하지 못했거나 시간이 다 되면 `status: PARTIAL`이다.
- 다 구하지 못했을 때 가능한 하차 순서가 없고 비용을 모르는 순서가 남아 있으면, 다른 순서가 우회 한도를 넘었어도 판정하지 않은 것으로 본다.
- 짝은 한 지점이라도 가능했거나 모든 지점을 판정했을 때만 다 본 것이다. 다 본 짝이 하나도 없는 호출이 `unevaluated_call_ids`에 남는다.
- 빈자리를 채울 때 길찾기에 다시 묻지 않고 처음에 받은 비용을 쓴다. 처음에 준비되지 않아 빠진 호출은 길을 묻지 않았으므로 넣지 않는다.

## API

모두 승객 토큰이 필요하다. `PATCH`와 `POST`는 `Idempotency-Key`도 필요하다.

| 주소 (`/api/v1/customer`) | 누가 | 주요 오류 |
|---|---|---|
| `GET /calls/{call_id}/matching` | 일행 | 403 `NOT_CALL_MEMBER`, 404 `CALL_NOT_FOUND`, 409 `NOT_POOL_CALL` |
| `PATCH /calls/{call_id}/preferences` | 대표 | 403 `NOT_REPRESENTATIVE`, 409 `VERSION_CONFLICT` `PROPOSAL_IN_PROGRESS` `WAIT_LIMIT_ELAPSED` `MIXED_CONSENT_REQUIRED` `GENDER_RULE_NOT_SUPPORTED` `CALL_NOT_SEARCHING` |
| `GET /dispatch-proposals/{proposal_id}` | 두 일행 | 404 `PROPOSAL_NOT_FOUND` (남의 제안도 같다) |
| `POST /dispatch-proposals/{proposal_id}/responses` | 대표 | 403 `NOT_REPRESENTATIVE`, 409 `PROPOSAL_EXPIRED` `PROPOSAL_CLOSED` `PROPOSAL_ALREADY_RESPONDED` `VERSION_CONFLICT` |
| `GET /calls/{call_id}/dispatch` | 일행 | 403 `NOT_CALL_MEMBER`, 404 `CALL_NOT_FOUND` |

- `PATCH`의 `version`은 `state_version`이고, 응답의 `version`은 제안의 `version`이다.
- 요청한 사람의 권한을 확인한 뒤에만 끝난 제안을 정리하고, 잠근 뒤에 한 번 더 확인한다. 조회는 일행, `PATCH`와 `POST`는 대표여야 한다. 권한이 없는 요청은 제안, 점유, 이벤트를 바꾸지 않고, B가 연결되지 않았어도 503이 아니라 403이나 404를 받는다.
- 중형은 `SAME_GENDER`만 된다. `ANY`는 모두 혼성에 동의했어도 `GENDER_RULE_NOT_SUPPORTED`(동의하지 않은 사람이 있으면 `MIXED_CONSENT_REQUIRED`)로 거절한다. 전에 `ANY`로 저장된 호출은 후보에서 뺀다.
- 조건을 바꿔도 접수 시각은 그대로다. 새 대기 한도는 이미 기다린 시간보다 길어야 하고, 대기가 이미 끝난 호출은 무엇도 바꿀 수 없다.
- 칸을 잡은 때부터 대표 응답은 45초, 기사 응답까지 90초다. 대기 한도, 점유, 정차가 먼저 끝나면 그 시각이 마감이다.
- 제안을 받은 사람(`rep_id`)이 지금도 대표여야 응답할 수 있다. 응답은 그때의 제안 version에만 효력이 있다.
- 제안을 받은 뒤 두 일행에 모두 속하게 된 사람은 지금 대표인 일행으로만 보고 응답한다. 권한 확인, 저장, 재응답, 반환이 모두 그 일행의 것이다. 양쪽 모두의 대표면 어느 쪽 응답인지 알 수 없어 `NOT_REPRESENTATIVE`로 거절한다.
- 새 키로 같은 결정을 다시 보내면 기존 응답과 제안의 지금 상태를 준다. 다른 결정이면 `PROPOSAL_ALREADY_RESPONDED`다.
- 조회 한 번은 한 시점의 내용만 읽는다.
- 진행 중인 제안 없이 대기 한도가 지나면 `matching_status`는 `WAIT_EXPIRED`, `dispatch_status`는 `ENDED`다.

제안을 닫은 이유. API와 이벤트에는 `close_reason`만 나간다.

| `proposals.close_reason` | 상세 사유 (`dispatch_events.reason`) | 언제 | 짝을 제외하나 |
|---|---|---|---|
| `REP_REJECTED` | `REP_REJECTED` | 대표가 거절 | 네 |
| `REP_TIMEOUT` | `REP_TIMEOUT` | 대표가 45초 안에 답하지 않음 | 네 |
| `CALL_CANCELED` | `CALL_CANCELED` | 호출이 취소됨 | 아니요 |
| `RECHECK_FAILED` | `DEADLINE_PASSED` | 대기, 점유, 정차가 45초보다 먼저 끝났거나 기사에게 넘기기 전에 전체 마감이 지남 | 아니요 |
| `RECHECK_FAILED` | `OFFER_INVALID` | 대표가 바뀌는 등 취소 말고 다른 까닭으로 제안이 맞지 않음 | 아니요 |
| `NO_DRIVER` | `NO_DRIVER` | 넘기려는데 요청할 수 있는 기사가 없음 | 아니요 |
| `RECHECK_FAILED` | `HOLD_LOST` | 칸 점유가 사라지거나 확보할 때와 달라짐, 지금 걷기 시작해도 승차 시각에 닿지 못함 | 아니요 |

- `close_reason`은 DB 제약(0005)이 받는 다섯 값만 쓴다.
- 상세 사유는 `HOLD_RELEASE_REQUESTED` 줄에 있다. 상세 사유가 `REP_TIMEOUT`이나 `DEADLINE_PASSED`면 응답은 `PROPOSAL_EXPIRED`, 나머지는 `PROPOSAL_CLOSED`다.
- 닫을 때 이미 마감이 지났으면 호출이 취소됐어도 마감 사유를 적는다.

## B(배차)와 나누는 일

구현은 `dispatch/matching_port.py`의 `DispatchPort`다. 기사가 수락하면 `dispatch.service.reply_driver`가 운행까지 만든다. 승객의 취소는 `dispatch/cancel.py`가 받아 넘기기 전이면 `cancel_pending`으로, 넘긴 뒤면 배차가 직접 닫는다. 기사 응답 API와 인계·만료를 되풀이하는 일꾼은 **아직 없다**. 그래서 앱과 일꾼에서 `connect_dispatch(DispatchPort())`를 부르지 않는다.
연결하지 않으면 제안을 만들거나 응답하거나 닫을 때 503 `DISPATCH_UNAVAILABLE`이 난다. 네 함수는 받은 연결로만 저장하고 커밋하지 않는다.

| 함수 | 매칭이 부르는 때 (같은 트랜잭션) |
|---|---|
| `hold` | 제안과 두 일행의 줄을 넣은 직후. `selected`는 `create`에 준 값 그대로다 |
| `is_held` | 응답, 만료, 기사 요청 직전. 점유 줄을 잠그고 답한다 |
| `release` | 거절, 만료, 취소로 제안을 닫을 때. `reason`은 상세 사유다. 승객이 취소했으면 `canceled`로 그 호출만 취소로 끝낸다 |
| `request_driver` | 전원이 동의한 제안을 넘길 때. 첫 기사 요청 회차를 저장한다. 도착 시각을 몰라 정할 수 없으면 `HandoffDeferred`(할 일을 남기고 다음 건으로), 요청할 수 없다고 확인되면 `HandoffClosed`(매칭이 제안을 닫음)를 낸다 |

B가 확보한 동승 제안은 이렇게 다르다. 구분은 `dispatch_context.rep_by`가 있는지로 한다. API와 이벤트의 이름은 같다.

- 두 호출은 `PROVISIONAL`이고 `active_proposal_id`가 이 제안이어야 한다. 하나라도 다르면 `OFFER_INVALID`다.
- 전체 마감은 `reservations.expires_at`, 대표 마감은 `dispatch_context.rep_by`다. `proposals.expires_at`에는 대표를 기다리는 동안 대표 마감이, 그 뒤에는 전체 마감이 들어 있다. `route_plan.total_expires_at`은 화면용 사본이다. 둘이 같은 시각이면 대표의 탓으로 보지 않는다.
- 처음 응답할 때 영수증(`offer_parties.reply_receipt`)을 남긴다. 이 제안·version·대표의 것이 아니면 동의로 세지 않고 제안을 닫는다.
- 보여 준 경로나 요금이 확보할 때 남긴 것과 다르면 응답을 받지 않고 닫는다.

연결을 끊거나 이 연결이 없던 판으로 되돌리면 남은 제안을 닫을 주체가 없다. 배차의 만료 처리는 아직 넘기지 않은 동승 제안을 건너뛴다. 그래서 먼저 이렇게 비운다.

1. 새 제안(`matching_port.propose`)과 `consume_next`를 멈추고, 이미 돌고 있던 것도 끝났는지 확인한다. 연결은 그대로 둔다.
2. 아래 조회가 0이 될 때까지 `close_expired`를 되풀이한다. 끝나지 않은 제안과 그 제안이 쥔 칸·회원·호출을 센다. 아직 유효한 제안은 한 번 불러서 닫히지 않는다. 대표를 기다리거나 아직 넘기지 않은 제안은 길어야 90초 안에 마감이 지난다. 이미 기사에게 넘긴 제안은 `dispatch.expiry.settle`이 닫으므로 함께 되풀이한다.
3. **0이 아니면 연결을 끊거나 되돌리지 않는다.**

```sql
select count(*) from dispatch_context x join proposals p using (proposal_id)
where x.rep_by is not null and (p.status in ('REP_PENDING', 'DRIVER_PENDING')
  or exists (select 1 from reservations r where r.proposal_id = p.proposal_id and r.status = 'HELD')
  or exists (select 1 from dispatch_member_holds h where h.proposal_id = p.proposal_id)
  or exists (select 1 from calls c where c.active_proposal_id = p.proposal_id and c.status = 'PROVISIONAL'));
```

B의 일꾼은 다음 순서로 부른다. 요금 견적은 부르는 쪽이 준다.

1. `proposals.close_expired(conn)`. 부르지 않으면 앱이 조회하거나 응답할 때만 만료를 처리한다.
2. 고른 후보로 `proposals.create(...)`. 승차 지점, 호출 version, 견적(유효 시간, 같은 경로, 절감)을 다시 확인한다. 칸을 잡은 뒤에는 그때의 DB 시각에 두 일행이 걷기 시작해도 승차 시각에 닿는지 본다. 맞지 않으면 `StaleCandidate`를 내고 제안과 점유를 모두 되돌린다. 그러면 다시 계산한다. `pickup_at`은 제안을 저장하는 데 걸리는 시간만큼 여유를 두고 정한다.
3. `proposals.consume_next(conn, supply=...)`. `supply`는 `dispatch.supply.load`로 미리 조회한 도착 시각이다. 넘긴 제안의 ID를 주고, 없으면 `None`이다. 두 대표의 동의, 취소, 마감, 점유를 다시 확인한 뒤 `request_driver`를 부른다. 한 건에서 오류가 나면 로그에 적고 그 건만 되돌린 뒤 다음 일로 넘어간다. 남은 건은 다음에 부를 때 다시 시도한다. 하나도 넘기지 못했으면 처음 난 오류를 낸다. `proposal_id`를 주면 오류를 바로 낸다.

- 마지막 수락과 `DRIVER_SEARCH_REQUESTED`는 같은 트랜잭션에 한 번 저장된다. `notified_at`이 비어 있으면 아직 넘기지 않은 일이다. 도중에 죽으면 다음 소비자가 다시 받는다.
- `HOLD_RELEASE_REQUESTED`는 이미 푼 점유의 기록이다. 처리할 일이 아니다.
- 거절·무응답·신청 취소로 닫으면 풀려나 다시 찾을 호출마다 `CALL_RELEASED`를 같은 트랜잭션에 남긴다. `reason`은 푼 직후의 `dispatch_generation`이고 배차 워커가 다시 등록할 때 쓴다.
- 잠금은 배차 공통 잠금 → 두 호출(`call_id` 순) → 일행 → 구성원(`participant_id` 순) → 회원 → 조건 → 제안과 응답 → 점유 → 할 일 순서로 잡는다. 대표와 참여 상태는 구성원을 잠근 뒤에 읽는다. `consume_next`는 기다리지 않고, 다른 배차 쓰기가 진행 중이면 다음에 처리한다.
- 전원이 동의했지만 넘기지 못한 채 마감이 지난 제안은 `consume_next`나 `close_expired`(조회 때도 부른다) 가운데 먼저 잠근 쪽이 닫고, 남은 일도 함께 끝낸다.
- 기사에게 넘긴 뒤의 마감과 취소는 B가 처리한다. 매칭은 `calls.status`, `trips`, `driver_requests`를 바꾸지 않는다.

테스트에서 실제인 것과 대신한 것

| 실제 | 대신한 것 |
|---|---|
| Postgres, HTTP, 인증, 멱등 키, 매칭 SQL과 잠금 | 칸 점유와 기사 요청(`FakeDispatch`), 요금 견적, 길찾기 시간 |

## 확정되지 않아 가정한 것

- **계약 0.1.** 전달받은 칸 이름으로 만들었다. Architect가 PR #53(`736a9e6`)의 실제 `normal`(후보 1개)과 `two_points`(후보 2개)를 돌려 각각 V1 한 건 통과를 확인했다. `rejected`의 이유 이름과 끝난 값 3은 우리가 정했다.
- 계약 0.1에서 `route_costs`의 출발 이름은 `pickup_point_id`, `stop_id`는 `dropoff_id`와 같다고 본다. 경로 version은 숫자와 문자열을 모두 받는다. `policy_id`는 비교하지 않는다.
- DB의 참여 자격은 성별이 있고 다른 진행 중 호출(`PROVISIONAL`, `CONFIRMED`, `BOARDED`)에 들어 있지 않은 것으로 본다. 정지나 탈퇴한 회원은 가리지 않는다.
- API의 칸 이름, 오류 코드, 입력 범위, 이벤트 이름(`proposal.created`, `proposal.updated`, `matching.updated`).
- 정차 시간은 0으로 본다.
- `--db`의 후보 수 상한은 20이다.
- 걷는 시간은 승차 안내와 같이 직선거리 ÷ 1.2m/s다. `call_conditions.zone_id`가 있으면 그 구역만 본다.
- `offer_parties`의 `detour`와 `wait`는 초로 저장한다.
- 대표가 거절했거나 답하지 않은 짝은 조건을 바꿔도 다시 제안하지 않는다.

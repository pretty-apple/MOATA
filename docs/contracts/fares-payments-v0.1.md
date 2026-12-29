# 금액 계산과 결제의 경계 v0.1

> 상태: 제안(2026-12-28). 금액 담당과 결제 담당이 합의하면 확정한다. 여기 적은 코드는 `feature/134-fares-payments` 브랜치에 있고 아직 `dev`에 없다.

**금액 담당은 "얼마인지"를 정하고, 결제 담당은 그 금액으로 결제하고 환불한다.** 금액 계산은 `services/fares/` 한 곳에 둔다.

## 담당

| 일 | 담당 | 지금 상태 |
|---|---|---|
| 일행·승객별 분담, 요금 상한 | 금액 | **있음.** `fares/rules.py` |
| 운행이 끝난 뒤 최종 금액 저장(정산) | 금액 | **있음.** `fares/service.py`의 `settle_trip` |
| 운행 종료 응답에 넣을 일행별 요금 | 금액 | **있음.** `calculate_party_fares`. `trips/service.py`의 종료 응답 `fare_krw`에 들어간다. 기록이 맞지 않으면 `null`이다 |
| 먼저 내린 승객의 요금 | 금액 | 있지만 꺼 둠(`EARLY_EXIT_FARE`). FEE-03과 달라 팀 결정이 필요하다. 견적의 1인 예상액에 동승 호출료가 들어 있어, 켜기 전에 호출료를 두 번 받지 않게 고쳐야 한다 |
| 예상 요금, 배차 견적 | 금액 | 있음. `dev`에 합쳐진 #116의 `fares/estimates.py`, `fares/quotes.py`. `fare_rule` 형식도 `0015_seoul_fare`에 있다 |
| 동승 예상(`GET /customer/pool-estimates`) | 금액 | 있음. `fares/quotes.py`의 `estimate_pool` |
| 운행 중 목적지 변경 예상액, 승객 본인의 예상 요금 | 금액 | 있음. `fares/trip_estimates.py`. 쓰는 법은 [payments.md](../payments.md)의 "운행 중 예상 요금" |
| 취소·미탑승 수수료 | 금액 | 취소 수수료 계산은 PR #116의 `cancel_fee`. 예약 취소는 `fares/reservation_fees.py`가 저장한다. 즉시 호출의 취소와 미탑승 수수료는 저장하는 코드가 없음 |
| 환불할 금액 | 금액 | **있음.** `fares/refunds.py`의 `calculate_refund`. 운영자 결제 조회의 `suggested_refund`로 보여 준다 |
| 쿠폰·포인트를 언제 돌려줄지 | 금액 | 규칙이 결제 코드 안에 있음(아래 3번) |
| 쿠폰·포인트 예약·사용·반환 기록 | 결제 | 있음. `payments/benefits.py` |
| 카드, 결제 승인, 환불 실행, 재확인, 영수증 | 결제 | 있음. `payments/` |
| 저장된 금액을 보여 주는 조회 API(분담금, 요금 근거, 주문) | 결제 | 있음. 계산하지 않고 읽기만 한다 |

`services/fares/`는 새로 만들지 말고 이어받는다. 결제 브랜치가 `dev`에 합쳐지기 전에는 `rules.py`와 `service.py`를 고치지 않고, 새 기능은 새 파일로 시작하면 겹치지 않는다.

## 1. 최종 금액: 금액 → 결제

`orders`와 `order_shares`에 저장한다. 결제는 이 값을 읽는다.

| 칸 | 뜻 |
|---|---|
| `order_shares.amount` | 할인 전 분담금 |
| `order_shares.effective_amount` | 쿠폰·포인트를 뺀, 실제로 낼 금액 |
| `order_shares.status` | 운영자가 청구를 취소하면 `VOIDED`이고 `effective_amount`는 0이다 |
| `order_shares.settlement_status` | `ESTIMATED`면 결제할 수 없다. 청구하면 `BILLED` |
| `order_shares.billing_hold` | `true`면 결제를 막는다 |
| `order_shares.hold_case_id` | 미탑승 신고 때문에 보류했을 때 그 신고. 처리되지 않은 신고(`REPORT`, `NO_SHOW`)가 정산 전에 있으면 정산이 신고한 승객만 보류하고 저장한다. 0원은 보류하지 않는다 |

- 금액은 원 단위 정수다. 운행마다 한 번만 정산하고, 청구한 뒤에는 `amount`를 바꾸지 않는다.
- `effective_amount`는 정산할 때 정하고, 승객이 결제하면서 혜택을 다시 고르면 결제가 바꾼다.
- 호출할 때 예약한 혜택은 정산할 때 결제 담당의 함수가 분담금에서 뺀다. `fares/service.py`는 그 함수를 부르기만 하니, 최종 금액 계산을 바꿀 때 이 호출은 남겨 둔다.

### 외부 동승의 최종 금액 (금액 담당이 맞춘다)

견적(PR #116)은 일행의 단독 요금에 비례해 나누고 동승 호출료를 더한다. 지금 정산은 미터 금액을 구간별 인원으로 나누고, 견적에 적힌 호출료를 일행의 단독 요금에 비례해 더한다. 두 방식의 합계는 같지만 일행별 금액은 다르다. **둘을 맞추기 전에는 승객이 본 예상액과 청구액이 다르므로 외부 동승은 실제로 청구하지 않는다.** 진짜 결제사를 쓰면(`FAKE_PG`가 1이 아니면) 정산이 외부 동승의 분담금을 모두 청구 보류로 저장한다. 맞춘 뒤 `fares/service.py`의 `settle_trip`에서 이 조건을 지운다.

예: 혼자 가면 10,600원과 14,100원인 두 일행, 미터 합계 14,600원, 대기가 적을 때

| | 일행 A | 일행 B | 합계 |
|---|---|---|---|
| 견적 | 7,566원 | 10,064원 | 17,630원(호출료 3,030원 포함) |
| 지금 정산 | 6,601원 | 11,029원 | 17,630원(호출료 3,030원 포함) |

호출료를 저장하는 방법(합의)

- 새 칸을 만들지 않고 `order_shares.booking_fee`를 쓴다. 이미 있고, 조회 API가 `booking_fee_krw`로 보여 준다. 원래 예약료 칸이라 `mode`가 `EXTERNAL_POOL`이면 화면과 영수증에 "동승 호출료"로 보여 준다.
- `order_shares.amount`와 `effective_amount`는 호출료를 **포함한** 금액이다. 결제는 `effective_amount`만 청구한다.
- `orders.base_fare`도 호출료를 포함한 상한 적용 전 금액이다. 조회 API가 `base_fare - final_fare`를 서비스 부담액으로 보여 주므로, 빼면 음수가 된다.
- `order_shares.basis`의 `before_cap`도 호출료를 포함한 상한 적용 전 분담금이다. 조회 API는 `before_cap - amount`를 상한 조정으로 보여 준다.
- 구간 몫(`segment_shares`)에는 호출료를 넣지 않는다. 그래야 `구간 몫의 합 + 호출료 - 상한 조정 = 분담금`이 맞는다.

## 2. 환불할 금액: 금액 → 결제

```python
async def calculate_refund(conn, payment_id: str) -> dict
# {"amount_krw": 12000, "returns_benefits": True}
```

- 저장, 커밋, 결제사 호출을 하지 않고 계산만 한다.
- `amount_krw`는 이미 환불했거나 처리 중인 금액을 뺀, 이번에 더 돌려줄 금액이다. 돌려줄 것이 없으면 0이고, 결제는 0이면 환불을 만들지 않는다.
- 결제는 이 금액이 남은 금액(승인액 - 완료·처리 중 환불)을 넘지 않는지 다시 확인하고 실행한다.
- 계산: 그 분담금에 받아 둔 돈(승인액에서 완료·처리 중 환불을 뺀 값)에서 `effective_amount`를 뺀다. 이 결제의 남은 금액을 넘지 않는다.
- `returns_benefits`는 받아 둔 돈을 모두 돌려줄 때 `true`다. 청구를 취소한 분담금은 취소할 때 이미 혜택을 돌려줘서 `false`다.
- 요금을 정정하면 `effective_amount`를 고친다. 그러면 차액이 환불할 금액이 된다. 끝난 운행의 구간이나 승하차 기록을 정정하는 기능은 아직 없다.
- 미탑승이 확인되거나 운행이 중단된 책임이 사업자에게 있으면 운영자가 청구를 취소한다(`hold-decisions`의 `VOID`). 이미 결제했어도 0원으로 바꾸고 남은 금액을 모두 환불한다.
- 이중 결제 정정은 결제 번호만으로 알 수 없어 이 함수를 쓰지 않는다. 결제 담당의 코드(`payments/corrections.py`)가 처리한다.
- 운영자가 금액을 직접 적는 환불 API는 유지한다. 계산한 금액보다 많이 적으면 화면에서 경고한다.

## 3. 쿠폰·포인트 반환

금액 담당이 규칙을 정하고, 결제 담당의 함수가 기록한다. 지금 들어 있는 규칙은 다음과 같다.

| 상황 | 지금 |
|---|---|
| 카드가 거절됨 | 잡아 둔 채로 둔다 |
| 혜택을 다시 고름 | 먼저 잡은 것을 돌려준다 |
| 전액 환불 | 돌려준다. 기한이 지난 쿠폰은 돌려받아도 쓸 수 없다 |
| 부분 환불 | 돌려주지 않는다 |
| 현장에서도 내서 앱 결제를 환불(이중 결제) | 전액 환불이어도 돌려주지 않는다. 운영자가 환불할 때 그 신고의 문의 번호(`case_id`)를 적어야 이중 결제로 본다 |
| 호출 취소, 매칭 없이 종료 | `payments/calls.py`의 `release_benefits(conn, participant_id)`가 돌려준다. 배차의 `end_call`이 부르고, 전원이 타지 않아 출발 전에 끝난 운행은 `_end_trip`이, 시간 예약을 취소하면 `reservations/cancellation.py`가 부른다 |

## 4. 배차 견적

매칭과 배차가 이미 이 형식을 검사한다(`dispatch/rules.py`의 `check_quote`). 다르면 `REQUOTE`가 된다.

- 견적: `quote_id`, `candidate_id`, `route_plan_id`, `route_plan_version`, `valid_until`, `leg_fares_krw`(구간 수와 같은 길이), `estimated_income_krw`, `parties`
- `parties`마다: `call_id`, `policy_id`, `solo_estimate_krw`, `pooled_estimate_krw`, `offered_cap_krw`, `saving_krw`, `shares`
- `shares`마다: `participant_id`, `estimate_krw`
- `saving_krw = 단독 - 동승`, `동승 ≤ 상한 ≤ 이미 동의한 상한`, `shares의 합 = 동승`이어야 한다. 두 일행이면 양쪽 모두 단독보다 싸야 한다.

## 정한 것 (2026-12-28)

- `fare_rule` 형식은 PR #116을 따른다. 지금 정산은 미터 금액과 상한만 쓰고 `fare_rule`을 읽지 않는다.
- 배차 전에 취소한 호출의 수수료는 0원이라 저장하지 않는다.
- 쿠폰·포인트는 3번의 지금 규칙대로 한다.
- 외부 동승의 호출료는 정산이 저장한다. 견적의 일행 가운데 한 일행이라도 타지 않았으면 0원이다. 일행별 분담 방식과 상한 초과분 부담은 팀이 정한 뒤 맞춘다. 저장 방법은 1번을 따른다.
- 환불 함수의 이름과 반환값은 2번을 따른다.
- 동승 예상(`pool-estimates`)은 금액 담당이 만든다.

## 정할 것

1. **배차 뒤 취소 수수료를 저장할 곳.** 금액 담당이 보기로 했다. 예약이나 모범택시를 배차 뒤 승객이 취소하면 2,000원이다. 정산은 끝난 운행(`COMPLETED`, `INTERRUPTED`)만 처리한다. 예약 취소는 `order_shares`의 `amount`, `effective_amount`, `cancel_fee`에 같은 금액을 넣는 방법으로 먼저 만들었다. 이 방법으로 정할지 금액 담당이 확인한다.
2. **중단된 운행의 책임 기준과 보류를 푸는 사람.** 지금은 끝까지 타고 있던 승객을 모두 보류한다.

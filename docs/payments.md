# 결제·정산 (E 담당)

위에서 아래로 읽는 문서다. 각 단계 끝의 질문에 답할 수 있으면 다음으로 내려간다.

## 1단계. 큰 그림

```text
운행 종료(trips = COMPLETED·INTERRUPTED, 구간 기록)
   │  worker_payments.py가 2초마다 찾는다
   ▼
정산   fares/service.py      누가 얼마를 낼지 정해 저장
   ▼
결제   payments/service.py   각자 자기 몫만 결제 ─▶ payments/pg.py (결제사)
   │        응답 없음 → CHECKING → 재확인
   ▼
환불·카드 변경                작업으로 저장 → 워커가 결제사에 취소 요청
```

먼저 눈으로 본다.

```powershell
docker compose up -d --build
docker compose stop worker-payments
docker compose exec api python tools/payments_demo.py
docker compose start worker-payments
```

- 정산과 결제를 왜 나눴나?
- 결제가 실패해도 운행은 왜 끝난 상태로 남나?

## 2단계. 표의 관계

```text
trips 1 ─ N trip_segments ─ N segment_shares (구간 × 사람)
  └ N trip_parties(일행) 1 ─ 1 orders 1 ─ N order_shares(사람이 낼 돈)
                                              └ 1 ─ N payments(결제 시도)
                                                        ├ N transactions  결제사와 실제로 오간 돈
                                                        ├ N payment_tasks 나중에 할 일
                                                        └ N refunds       환불
```

- "낼 돈"과 "내려는 시도"를 왜 다른 표에 두나?
- `payments`에 상태가 있는데 `transactions`는 왜 따로 있나?

## 3단계. 결제 상태

```text
PENDING ─승인─▶ APPROVED
   ├──거절────▶ FAILED ──▶ 새 시도(RETRY)
   └─응답 없음─▶ CHECKING ─기록 있음─▶ APPROVED
                    └─1분이 지나도 기록 없음─▶ FAILED
```

`create_payment()`의 순서: 저장(PENDING)하고 커밋 → 결제사 호출 → 결과 저장. 세 번에 나눈 이유는, 결제사가 30초 걸리면 그동안 DB 연결과 잠금을 쥐고 있게 되기 때문이다.

- 응답이 없을 때 FAILED로 두면 어떤 일이 생기나?
- 저장하고 결제사를 부르기 직전에 서버가 죽으면? (`run_tasks()`의 `stuck`)

## 4단계. 사고를 막는 장치

| 사고 | 막는 것 | 테스트 |
|---|---|---|
| 두 번 눌러 두 번 결제 | `Idempotency-Key` + `core/idempotency.py` | `test_same_request_charges_once` |
| 다른 요청이 동시에 결제 | 분담금 줄 잠금 + 유니크 인덱스 `payments_one_charge` | `test_different_requests_at_once_charge_once` |
| 응답 유실 뒤 재결제 | CHECKING이면 먼저 조회 | `test_no_answer_is_not_a_failure` |
| 늦은 승인을 실패로 단정 | 1분(`GRACE_SECONDS`) 기다림 | `test_lost_request_fails_only_after_waiting` |
| 결제사가 두 번 승인 | 남는 승인을 `DUPLICATE_CORRECTION`으로 취소 | `test_double_approval_is_returned` |
| 원금보다 많은 환불 | 결제 줄 잠금(`for update`) 뒤 잔액 계산 | `test_refunds_never_exceed_the_payment` |
| 같은 포인트를 두 번 사용 | 회원 줄 잠금 + 불변 원장 | `test_points_are_not_spent_twice_at_once` |
| 호출할 때 잡은 혜택을 정산과 결제에서 두 번 뺌 | 정산이 예약을 풀고 분담금에 다시 잡음 | `test_reserved_benefits_are_taken_off_once` |
| 1원이 사라짐 | `divmod`, 합계 확인 | `test_no_won_is_lost` |
| 카드 교체 중 결제가 사라짐 | 새 승인 뒤 옛 승인 취소 | `test_card_change_cancels_the_old_one_after_the_new` |
| 옛 카드 취소가 거절돼 두 카드 모두 청구 | 새 승인을 취소하고 옛 결제를 남김. 그 결제는 카드를 다시 바꿀 수 없음 | `test_card_change_is_undone_when_the_old_one_stays` |
| 한 운행의 오류가 다른 정산과 환불을 막음 | 운행마다 따로 저장하고 다음 운행으로 넘어감 | `test_one_bad_trip_does_not_stop_the_rest` |

잠그는 순서는 항상 `order_shares` → `payments`다. 순서가 다르면 두 요청이 서로를 기다리다 멈춘다(교착).

- 유니크 인덱스가 있는데 왜 잠금도 쓰나?
- 환불은 왜 DB 제약만으로 막지 못하나?

## 5단계. 코드 읽는 순서

1. `fares/rules.py`: 계산만 있다. `split_fare`를 지우고 직접 다시 짜서 `pytest tests/test_fares.py`를 통과시킨다
2. `payments/pg.py`: 고장 나는 카드 7종
3. `payments/service.py`: `create_payment` → `_request_approval` → `_finish_payment` 순서로
4. `payments/service.py`: `create_refund` → `run_tasks` → `_cancel_approval`. 카드 변경은 `create_card_change` → `run_tasks` → `_replace_card`
5. `payments/benefits.py`: 줄을 더하기만 하는 원장. 호출할 때 잡은 것은 `apply_call_benefits`가 분담금으로 옮긴다
6. `payments/corrections.py`: 이중 결제 신고. 사람이 확인하기 전에는 돈이 움직이지 않는다

조회는 `views.py`(승객·기사)와 `admin_views.py`(운영자)에 있다.

이해했는지 보는 방법: `payments/locks.py`의 `lock_payment()`에서 `for update of p`와 그 위의 분담금 잠금을 지우고 환불 테스트를 돌려 본다. 왜 실패하는지 설명해 본다.

## API

| 화면 | 주소 |
|---|---|
| 카드 (P19-2) | `GET·POST /customer/payment-methods`, `PATCH·DELETE .../{method_id}`, `GET /customer/me/payment-settings`(명세에 없음. 카드 등록 창을 열 값) |
| P13, P19-4 혜택 | `GET /customer/me/benefits`, `.../benefits/history`, `POST /customer/me/coupons`, `GET·POST /customer/calls/{call_id}/benefits`(GET은 명세에 없음. 이 호출에 잡아 둔 혜택) |
| 일행 주문 | `GET /customer/orders/{order_id}`, `.../fare-breakdown`(구간별 일행 요금), `.../shares`(누가 냈는지) |
| P15 이용 내역 | `GET /customer/trips`, 상세는 `GET /customer/trips/{trip_id}/receipt`(명세에 없음. 타지 않고 취소 수수료만 내는 승객에게는 `cancel_fee_krw`를 더 주고 `segments`는 비운다. 구간·혜택·결제 시도와 내가 요청한 카드 변경·신고를 한 번에) |
| P13, P13-1 분담금 | `GET /customer/orders/{order_id}/shares/me`, `GET /customer/order-shares/{share_id}/breakdown` |
| P13, P14 결제 | `POST /customer/order-shares/{share_id}/payments`, `GET /customer/payments/{payment_id}` |
| P15 영수증 | `GET /customer/payments/{payment_id}/receipt` (`?format=TXT`면 파일) |
| P15-3 카드 변경 | `POST /customer/payments/{payment_id}/card-changes`, 결과는 `GET /customer/payment-tasks/{task_id}` |
| 결제 정정 | `POST /customer/payments/{payment_id}/corrections`(현장에서도 냈다는 신고), `GET .../adjustments`(돌려준 돈과 혜택) |
| D12, D13 | `GET /driver/trips`, `GET /driver/trips/{trip_id}/fares`(명세에 없음. 일행별 운임) |
| O06 | `GET /admin/orders`, `GET /admin/orders/{order_id}`, `.../fare-breakdown`, `.../payments`, `GET /admin/payments/{payment_id}/transactions`, `GET /admin/transactions`, `GET /admin/transactions/{transaction_id}` |
| O07, O14 | `GET /admin/refunds`(명세에 없음. 환불 목록), `POST /admin/payments/{payment_id}/refunds`, `.../rechecks`, `GET /admin/payment-tasks/{task_id}`, `POST /admin/order-shares/{share_id}/hold-decisions`(명세에 없음. 보류한 금액 청구·취소) |
| O08 | `GET /admin/policies/{policy_id}`, `GET /admin/calls/{call_id}/fare-policy`(명세에 없음. 호출의 정책과 신청 조건) |

결제는 결과를 바로 돌려준다. **카드 변경, 환불, 재확인은 202로 접수만 하고 `worker-payments`가 처리한다.** 앞의 작업이 끝나기 전에는 같은 결제에 다시 요청할 수 없다(409).

모두 `/api/v1` 아래다. 카드 등록, 결제, 카드 변경, 이중 결제 신고, 쿠폰 등록, 환불, 재확인에는 `Idempotency-Key` 헤더(UUID)가 필요하다.

### 이중 결제 신고는 어떻게 끝나나

승객이 앱으로 결제했는데 기사에게 현장에서도 냈다고 신고하면 문의(`cases`)와 작업(`payment_tasks`)이 하나씩 생긴다. 신고만으로 돈을 돌려주지 않는다.

| 운영자가 한 일 | 신고의 결과 | 쿠폰·포인트 |
|---|---|---|
| 신고가 만든 문의 번호(`case_id`)를 적어 환불 | 환불이 끝나면 `SUCCEEDED` | 돌려주지 않는다. 운임은 현장에서 한 번 냈다 |
| 환불하지 않고 문의를 해결로 닫음 | `FAILED` (확인 결과 중복 결제가 아닙니다) | 그대로 |

같은 결제를 다시 신고하면 새로 만들지 않고 앞의 신고를 돌려준다. 확인하는 동안에는 카드를 바꿀 수 없다.

승객 앱은 이용 영수증에서 카드 변경과 신고를 시작한다. 화면을 나가도 영수증의 `tasks`로 요청한 결과를 다시 찾는다.

## 테스트

Docker가 켜져 있으면 compose 안에서 돌린다. `api`는 이미지에 든 코드를 쓰므로 고친 뒤에는 `--build`가 필요하다.

```powershell
docker compose run --rm --build api pytest -q tests/test_fares.py tests/test_payments.py tests/test_payment_records.py tests/test_payment_calls.py tests/test_trip_settlement.py
```

## 진짜 결제사 켜기 (포트원)

포트원 V2가 토스페이먼츠, KG이니시스 같은 결제사와 카드사로 이어 준다. 코드는 `payments/portone.py` 하나다.

```text
승객 앱 ──카드 번호──▶ 포트원 결제창 ──▶ 결제사·카드사
   ▲ 빌링키(카드 대신 쓰는 값)               │ 승인된 돈
   └─▶ 우리 서버 ──빌링키로 승인 요청──▶ 포트원   ▼
                                결제사 계약에 등록한 회사 계좌
```

카드 번호는 우리 서버에 오지 않는다. **받을 계좌는 코드에 적지 않고 결제사와 계약할 때 등록한다.** 기사에게 나눠 보내는 것은 별도 정산 서비스가 필요하고 아직 없다.

1. [포트원 콘솔](https://admin.portone.io)에 가입하고 **테스트** 결제 채널을 만든다. 빌링키(정기결제)를 지원하는 채널이어야 한다. 사업자등록은 필요 없다. 어느 결제사를 고를지는 아래 표를 본다.
2. `.env`에 적는다. 저장소에 올리지 않는다.

   ```dotenv
   FAKE_PG=0
   PORTONE_V2_API_SECRET=
   PORTONE_STORE_ID=
   PORTONE_PAYMENT_CHANNEL_KEY=
   PORTONE_PG=          # KG이니시스 채널이면 inicis, 토스페이먼츠면 비운다
   ```

3. `docker compose up -d --build`로 다시 켜고, 승객과 요금을 만든다.

   ```powershell
   docker compose exec api python tools/payments_demo.py --page
   ```

4. `apps/passenger`에서 `npm run web`으로 앱을 켜고, 나온 계정으로 로그인해 `내 정보` → `요금 결제`에서 카드를 등록하고 결제한다.

### 어느 채널로 해 보나

| 채널 | 상점 아이디(MID) | 돈 | 카드 등록 |
|---|---|---|---|
| 토스페이먼츠 테스트 | `iamporttest_4` | 나가지 않는다. 승인됐다는 답만 온다 | 인증 문자가 오지 않는다. 인증번호에 `000000`을 넣는다 |
| KG이니시스 테스트 | `INIBillTst` | **실제로 나갔다가** 그날 밤 11시~11시 50분에 자동 취소된다 | 전화번호와 이메일이 더 필요하다. `PORTONE_PG=inicis`를 적으면 앱이 묻는다 |
| 실제 채널 | 계약하고 받은 값 | 나가고, 계약에 등록한 회사 계좌로 들어온다 | `PORTONE_ALLOW_LIVE=1`이 있어야 받는다. 개발하다 진짜 돈이 나가는 것을 막는다 |

- KB국민카드와 NH농협카드는 테스트 채널에서 안 되는 일이 많다고 한다. NH농협카드는 두 채널 모두 됐다.
- KG이니시스가 밤에 자동 취소한 것은 포트원과 우리 서버에 전해지지 않아 `결제 완료`로 남는다. 그 뒤에 환불하면 이미 취소된 거래라 실패한다.
- 전화번호와 이메일은 우리 DB에 저장하지 않는다. 카드를 등록할 때 포트원에 남은 값을 승인할 때 읽어 보낸다. 결제사를 바꾸면 카드를 다시 등록한다.
- 실제 채널에는 사업자등록과 결제사 계약, 카드사 심사가 필요하다. 토스페이먼츠는 빌링키 결제를 정기 구독 서비스로 제한한다. 택시 요금은 구독이 아니니 계약 전에 쓸 수 있는지 결제사에 물어본다.

출처: [포트원 테스트 결제의 출금과 자동 취소](https://help.portone.io/content/test-mode-cancel), [포트원 KG이니시스](https://developers.portone.io/opi/ko/integration/pg/v2/inicis-v2?v=v2), [토스페이먼츠 자동결제](https://docs.tosspayments.com/guides/v2/billing/integration)

| 상황 | 처리 |
|---|---|
| 승인 응답이 끊김 | `CHECKING`으로 두고 워커가 포트원에 결제를 조회한다. 5초부터 두 배씩, 5분까지 간격을 늘린다 |
| 취소 응답이 끊김 | 취소 사유에 작업 번호를 남긴다. 다시 할 때 그 번호를 먼저 찾아 두 번 취소하지 않는다 |
| 남의 빌링키로 등록 | 포트원의 고객 id가 로그인한 회원과 다르면 거절한다 |

테스트(`tests/test_portone.py`)는 공식 스키마를 흉내 낸 서버로 한다. 진짜 키로는 아직 결제해 보지 않았다.

## 정한 것과 확인할 것

[노션 API 명세서](https://app.notion.com/p/API-65fcdce60fc7832891ba01a86191c3b6)(2026-12-28에 읽음)와 견준 결과다.

| 상태 | 명세 |
|---|---|
| 맞춤 | 결제수단 4개, 혜택 조회·이력·쿠폰 등록, 분담금 결제·결과·영수증·카드 변경, 결제 작업 결과, 정정 요청·내역, 이용 내역, 내 분담금과 계산 근거, 일행 주문·요금 근거·납부 상태, 기사 운행 내역, 운영자 주문·요금 근거·결제 시도·거래 검색·환불·재확인·정책 |
| 더한 것 | 결제 요청의 `coupon_id`·`point_krw`(호출할 때 고르지 않은 혜택을 결제할 때 고른다), 이용 내역의 `order_id` |
| 없음 | 파일 업로드(정정 요청의 `evidence_file_ids`는 받은 글자를 그대로 저장만 한다) |

| 정한 것 | 확인할 곳 |
|---|---|
| 남은 1원은 먼저 신청한 일행, 같은 일행이면 초대 순서가 앞선 사람부터 | 팀 |
| 상한을 나눌 때는 버린 소수가 큰 사람부터. 같으면 위 순서 | 팀 |
| `amount`는 할인 전, `effective_amount`는 실제로 낼 금액 | A·D (ERD) |
| 정산하면 바로 청구한다(`BILLED`) | 팀 |
| 외부 동승은 견적과 같은 방식으로 나눈다. 미터 합계와 호출료를 더해 일행의 단독 요금 비율로 나누고, 상한을 넘은 돈은 서비스가 낸다([연동 계약](contracts/fares-payments-v0.1.md)) | 팀(#600) |
| 외부 동승은 팀에 알리고 켜기 전까지 진짜 결제사로 청구하지 않는다. 정산할 때 청구 보류로 저장한다. 가짜 결제사에서는 청구한다 | 금액 담당과 합의 |
| 동승 호출료는 `booking_fee`에 넣고 분담금에 포함한다. `mode`가 `EXTERNAL_POOL`이면 "동승 호출료", 아니면 "예약료"로 보여 준다. 동승 호출료는 확정된 제안의 견적에 적힌 금액이고, 상한 안에 든다. 견적에서 한 팀의 호출료는 4,000원까지이고, 이 금액에도 승차 시각의 심야 할증률을 곱한다. 견적의 일행이 모두 탔을 때만 받는다 | 금액 담당과 합의 |
| 예약한 호출은 예약료 2,000원을 대표의 분담금에 넣는다. 상한에는 걸리지 않는다. 기사가 정해진 뒤 승객이 취소하면 예약료 대신 취소 수수료 2,000원만 청구한다(`fares/reservation_fees.py`) | 금액 담당과 합의 |
| 카드가 거절돼도 쿠폰·포인트를 잡아 둔다(명세). 다시 고르면 바뀐다. 포인트는 한 번에 1,000P까지(규칙 정의서) | - |
| 이용 내역의 `CANCELED`에는 배차 실패와 미탑승도 넣는다. 진행 중인 호출은 넣지 않는다 | 팀 |
| 호출 방식을 바꾸면 앞 호출은 이용 내역에서 숨기고, 수요 예측에서도 취소와 신규로 세지 않는다. 앞 호출의 `call_events`가 `after_status = 'CANCELED'`, `reason = 'MODE_CHANGED'`이고 새 호출의 `parent_call_id`가 앞 호출이어야 한다. 새 호출에 없는 동행자에게는 취소로 보인다. 저장할 값은 [수요 예측](forecast.md)에 있다 | 배차 담당과 합의 |
| 기사 운행 내역의 날짜는 끝난 시각(한국 시간)이다 | 팀 |
| 운행 번호는 운영자 화면과 같은 `T-0001`이다. 명세의 승객 예시는 `MT-1222-047`이다 | 팀 |
| 현장 결제(`ON_SITE`)는 정산할 때 낸 것으로 본다. 중단돼 보류한 사람은 빼고 | C |
| 중단된 운행에서 누구 책임인지 정하는 기준과, 보류를 푸는 사람 | 팀 |
| 전원 미탑승 일행은 주문을 만들지 않는다. 미탑승 수수료는 규칙이 없어 받지 않는다 | 팀 |
| 즉시 호출 취소 수수료는 기본적으로 청구하지 않는다. 배차된 모범 단독은 응답에 요금 정책의 금액만 보여 준다. `CALL_CANCEL_FEE=1`일 때만 아래 기준으로 대표에게 청구한다 | 꺼져 있음. 팀 결정 필요 |
| 분담금에 남은 청구액이 없게 환불하면 쓴 쿠폰·포인트를 돌려준다. 일부 환불, 카드 변경, 이중 결제 정정은 돌려주지 않는다 | 팀 |
| 호출할 때 잡은 혜택이 분담금보다 크면 쿠폰, 포인트 순서로 분담금까지만 쓴다. 남은 포인트는 돌려주고, 쿠폰의 남은 금액은 없어진다 | 팀 |
| 호출할 때 잡은 혜택으로 다 냈으면 정산할 때 바로 `PAID`다. 청구 보류면 `UNPAID`로 둔다 | 팀 |
| 같이 타기로 불렀지만 다른 일행과 타지 않았으면 같이 타기 쿠폰만 돌려주고 포인트는 그대로 쓴다 | 팀 |
| `FIRST_POOL` 쿠폰은 아직 같이 탄 적이 없는 사람에게 한 번 주고, 같이 탄 운행에만 쓴다. 다음 달 말일까지다 | 팀 |
| 정정 내역의 금액 이름은 모두 `amount_krw`다. 명세의 예시 하나만 `amount`로 적혀 있다 | 팀 |
| 환불은 `ADMIN`만 요청한다(`PAYMENT_WRITE`) | 팀 |

## 호출 접수·종료와 맞물리는 곳 (호출·배차 담당에게)

`payments/calls.py`의 두 함수를 호출을 저장하는 트랜잭션 안에서 부른다. 둘 다 받은 `conn`만 쓰고 커밋하지 않는다.

**`prepare_payment(conn, *, member_id, participant_id, payment_type, method_id, coupon_id, point_amount)`**: 접수할 때, `party_members`를 저장한 뒤 부른다. 카드를 확인해 `party_members.method_id`에 저장하고 쿠폰·포인트를 예약한다.

| 결과 | 언제 |
|---|---|
| `{"method_id", "coupon_id", "coupon_amount_krw", "point_amount"}` | 성공. 안 쓴 값은 `null` 또는 0 |
| 400 `INVALID_REQUEST` | `CARD`인데 카드가 없음. 포인트가 0보다 작거나 1,000보다 큼 |
| 404 `PAYMENT_METHOD_NOT_FOUND` | 카드가 없거나, 삭제됐거나, 본인 것이 아님 |
| 422 `BENEFIT_NOT_APPLICABLE` | 쓸 수 없는 쿠폰, 포인트 부족, 같이 타기 앱 결제가 아닌데 혜택을 씀 |

- 오류는 잡지 말고 그대로 올린다. 그래야 호출 저장까지 함께 취소된다.
- 같이 타기인지는 `parties.mode`가 `EXTERNAL_POOL`인지로 본다. 부르기 전에 이번 호출의 방식으로 저장해 둔다.
- `ON_SITE`에 카드가 함께 오면 저장하지 않고 `method_id`를 `null`로 돌려준다.

**`release_benefits(conn, participant_id)`**: 호출이 취소되거나 매칭 없이 끝날 때 부른다. 여러 번 불러도 한 번만 돌려준다. 매칭 없이 끝나는 곳은 `dispatch/repository.py`의 `end_call`(`UNMATCHED`)이고, 여기서 일행 전원의 혜택을 돌려준다. 승객이 취소한 호출(`CANCELED`)도 같은 곳에서 돌려준다. 시간 예약 취소는 `reservations/cancellation.py`가 대표의 혜택을 돌려준다. 전원이 타지 않아 출발 전에 끝난 운행은 `dispatch/cancel.py`의 `_end_trip`이 돌려준다. 운행이 끝난 뒤 타지 않은 사람의 혜택은 정산이 돌려준다.

**`POST /customer/calls/{call_id}/benefits`**: 승객이 호출한 뒤 혜택을 바꾼다. 일행마다 자기 혜택만 바꾸고, 쿠폰 `null`·포인트 0이면 예약을 푼다. 끝난 호출은 정산이 예약을 분담금으로 옮기므로 409 `BENEFIT_LOCKED`, 취소되거나 매칭 없이 끝난 호출은 422 `BENEFIT_NOT_APPLICABLE`이다.

## 운행 종료와 맞물리는 곳 (C 담당에게)

정산 워커가 2초마다 DB에서 끝난 운행을 찾는다. 이벤트를 받지 않으므로 `trip.ended`가 유실돼도 정산은 된다. 아래를 운행 종료와 같은 트랜잭션에서 저장한다.

| 표 | 저장할 값 |
|---|---|
| `trips` | `status`는 `COMPLETED` 또는 `INTERRUPTED`, `ended_at`, 중단이면 `interruption_reason` |
| `trip_segments` | `from_stop_id`, `to_stop_id`, `meter_fare`(누적이 아니라 그 구간 금액), `rider_count`, `status = CLOSED` |
| `trip_passengers` | `pickup_stop_id`, 실제로 내린 `dropoff_stop_id`, `status`는 `ALIGHTED`. 타지 않았으면 `NO_SHOW` |
| `trip_stops` | 중단한 곳도 `status = INTERRUPTED`로 한 줄. 남은 승객이 있으면 마지막 구간의 `to_stop_id`이고, 그 승객의 `dropoff_stop_id`다 |
| `trip_parties` | 출발 전에 빠진 일행은 `left_at`. 그 일행은 이 운행에서 정산하지 않고, 호출할 때 잡은 혜택도 그대로 둔다 |

서로 맞지 않으면 정산하지 않고 워커 로그에 남긴다.

종료 응답의 일행별 요금은 위 값을 저장한 뒤 같은 연결로 묻는다.

```python
from fares.service import calculate_party_fares

fares = await calculate_party_fares(conn, trip_id)  # {"call_1001": 15000, "call_1005": 10000}
fare_krw = fares.get(call_id)             # 계산할 수 없으면 None
```

- 기록이 맞지 않으면 `{}`를 준다. 요금 때문에 운행 종료가 막히지 않는다.
- 아무도 타지 않은 일행은 들어 있지 않다.
- 상한이 걸리면 합이 미터 금액보다 작다.
- 나중에 정산하는 금액과 같다. 같은 함수(`_calculate_shares`)로 센다.

### 미터 금액은 마지막에 한 번만 받는다

기사는 하차 때 금액을 넣지 않고, 모두 내린 뒤 최종 미터 금액을 한 번 넣는다. `POST /driver/calls/{call_id}/alighting`의 `meter_total_krw`는 없거나 `null`이다.

- 하차하면 구간은 0원으로 닫히고, 운행 종료나 중단 때 최종 금액을 구간별 경로 거리로 나눠 채운다. 합은 최종 금액과 같다.
- 경로를 찾지 못하면 직선거리로, 거리를 모두 잴 수 없으면 똑같이 나눈다.
- 그 뒤는 지금까지와 같다. 구간마다 타고 있던 일행끼리 나눈다.
- 예전처럼 하차마다 금액을 보내는 앱도 그대로 된다. 한 번 금액 없이 하차하면 그 뒤 하차에 금액을 보낼 때 422 `INVALID_METER_TOTAL`이다. 반대로 금액을 보내다가 생략하는 것은 되고, 최종 금액에서 이미 받은 금액을 뺀 나머지를 금액 없이 닫은 구간에 나눈다.

### 운행 중 예상 요금

`fares/trip_estimates.py`의 두 함수다. 계산하고 읽기만 한다. 저장은 운행 담당이 한다.

**`estimate_new_destination(trip_id, position, destination)`**: 혼자 타고 가는 중에 목적지를 바꾸면 낼 예상 요금. `position`은 지금 택시 위치이고, 둘 다 `(위도, 경도)`다.

| 결과 | 언제 |
|---|---|
| `fare_estimate_krw`, `remaining_meters`, `remaining_seconds`, `polyline` | 성공. 금액은 운행 전체, 거리와 시간은 지금 위치부터 남은 값이다 |
| `None` | 운행 중이 아니거나, 혼자 타기(`calls.mode = 'SOLO'`)가 아니거나, 없는 운행이다 |
| 422 `OUT_OF_SERVICE_AREA`, 503 `ROUTE_UNAVAILABLE` | 경로를 찾지 못했다 |

- 승차 지점 → 지금 위치 → 새 목적지를 한 번의 운행으로 본다. 기본요금은 한 번만 들어간다.
- 시간은 출발한 뒤 실제로 지난 시간 + 남은 예상 시간이다. 실제로 달린 거리는 저장하지 않아 경로 거리로 대신한다. 많이 돌아갔으면 미터 요금과 다를 수 있다.
- 요금 정책은 호출할 때 것(`calls.policy_id`), 심야 할증은 출발 시각을 쓴다.
- 스스로 연결을 열고 길찾기에 몇 초 걸릴 수 있다. 행을 잠그기 전, 트랜잭션 밖에서 부른다.
- 경유지는 계산에 넣지 않는다. 그래서 경유지가 있는 호출은 목적지를 바꿀 수 없다.

금액 조회(`GET /api/v1/customer/trips/{trip_id}/destination-estimate`)와 변경 API가 이 함수를 같이 쓴다. 두 API는 `trips/destination.py`에 있다. 아래는 함수가 하지 않으니 API가 한다.

두 API 모두 먼저 확인할 것:

- 요청한 사람이 그 운행의 승객인지. 결과의 `polyline`에 승차 지점과 지금 택시 위치가 들어 있다.
- 경유지(`calls.via`)가 없고 차종이 `MEDIUM`인지. 아니면 409 `DESTINATION_CHANGE_UNAVAILABLE`이다. 요금 계산에 경유지를 들른 거리가 없어서, 이미 지난 경유지라도 있으면 모두 막는다.
- 결과가 `None`이면 금액을 보여 주지 않고 목적지도 바꾸지 않는다.

변경할 때는 금액을 다시 계산해 승객이 확인한 금액과 견준다. 화면을 보는 동안에도 요금이 조금 오를 수 있어 500원까지는 다시 묻지 않는다.

| 다시 계산한 금액 | 결과 | `calls.fare_est`에 넣는 금액 |
|---|---|---|
| 확인한 금액보다 싸거나 같다 | 변경 | 다시 계산한 금액 |
| 500원까지 비싸다 | 변경 | 승객이 확인한 금액 |
| 500원 넘게 비싸다 | 409 `FARE_ESTIMATE_CHANGED` | 바꾸지 않는다 |

- 변경할 때 넣는 금액은 `min(확인한 금액, 다시 계산한 금액)`이다. `calls.agreed_cap`은 비운다.
- 409 응답에는 새 금액이 없다. 앱은 금액 조회를 다시 불러 새 금액을 확인받는다.
- 실제 청구액은 미터 금액으로 정한다. `calls.fare_est`는 정산에 쓰지 않는다.
- 한계: `Idempotency-Key`를 쓰지 않는다. 같은 요청을 바로 다시 보내면 저장된 값으로 성공하지만, A로 바꾸고 B로 바꾼 뒤 늦게 온 A 요청은 막지 못해 목적지가 다시 A로 바뀐다.

**`read_my_estimate(conn, trip_id, member_id)`**: 승객 운행 화면의 `my_provisional_fare_krw`에 넣을 본인의 예상 요금. 모르면 `None`이다.

- 혼자 타기는 `calls.fare_est`, 없으면 배차 견적의 금액이다. 같이 타면 배차 견적의 본인 몫이다.
- 실제 청구액과 다를 수 있으니 "예상"이라고 보여 준다. 예약 호출은 예약료 2,000원이 빠져 있다.

### 중단된 운행

중단한 곳까지의 요금을 구간마다 타고 있던 사람끼리 나눈다.

| 승객 | 처리 |
|---|---|
| 중단 전에 내린 사람 | 평소처럼 청구한다 |
| 중단할 때 타고 있던 사람(`dropoff_stop_id`가 `INTERRUPTED`인 지점) | `billing_hold = true`, `settlement_status = ESTIMATED`. 결제를 누르면 409 `BILLING_ON_HOLD` |

명세의 규칙은 "사업자 귀책이면 0원, 귀책 미확정이면 청구 보류"다. 어떤 사유를 사업자 귀책으로 볼지 팀이 정하지 않아 **모두 보류한다.** 운영자가 확인한 뒤 아래 API로 처리한다.

### 요금 확정 알림

본인 분담금이 청구 상태(`BILLED`)가 되면 `settlement.finalized`를 저장한다(실시간 통신 명세서 4.4). 정산할 때와 `CHARGE`로 보류를 풀 때이고, 상태를 바꾸는 트랜잭션 안에서 저장한다(`payments/finalized.py`). 보류한 분담금은 풀릴 때 알린다.

- 범위는 `SHARE`, 번호는 `share_id`다. `CALL`로 보내면 일행 모두가 받아서 본인만 받는 범위를 따로 뒀다. `state_version`은 `null`이다.
- `data`는 `trip_id`, `order_id`, `share_id`뿐이다. 금액은 넣지 않고 앱이 영수증을 다시 읽는다.
- 알림 분류는 `PAYMENT`, 제목은 "이용 요금이 확정됐어요"다. 누르면 그 운행의 영수증 화면(`/me/trips/{trip_id}`)이 열린다.

### 보류한 금액 처리

`POST /admin/order-shares/{share_id}/hold-decisions` (명세에 없음, `PAYMENT_WRITE` 권한, `Idempotency-Key` 필수)

```json
{ "decision": "CHARGE", "reason": "PIN과 위치 기록으로 탑승 확인" }
```

| `decision` | 언제 | 결과 |
|---|---|---|
| `CHARGE` | 탑승이 맞다 | 보류를 풀고 `BILLED`로 바꾼다. 현장 결제이거나 혜택으로 다 낸 금액이면 바로 `PAID`다 |
| `VOID` | 타지 않았거나 받지 않기로 했다 | `VOIDED`, 낼 금액 0원. 이미 낸 돈은 전액 환불을 접수하고 쿠폰·포인트를 돌려준다. `amount`는 그대로 남긴다 |

- `VOID`는 보류하지 않은 분담금도 된다. 단, 그 승객의 미탑승 신고(`REPORT`, `NO_SHOW`, `case_links.ride_id`)가 있거나, 운행이 중단된 곳에서 내린 승객이어야 한다. 이미 결제한 뒤에 신고하거나 사업자 책임으로 밝혀진 경우다.
- 쿠폰·포인트는 `VOID`할 때 바로 돌려준다. 환불이 끝나기를 기다리지 않는다.
- 현장 결제는 앱에서 돌려줄 돈이 없다. 기사에게 정말 냈다면 따로 확인해야 한다.
- 환불은 다른 환불처럼 `worker-payments`가 처리한다. 결제사가 거절하면 `POST /admin/payments/{payment_id}/refunds`로 다시 요청한다. 돌려줄 금액은 `GET /admin/orders/{order_id}/payments`의 `suggested_refund`에 나온다.
- 문의는 닫지 않는다. 문의 완료 API로 따로 닫는다.
- 뺀 금액을 같이 탄 사람에게 다시 나누지 않는다. 그만큼 서비스가 부담한다.

| 오류 | 언제 |
|---|---|
| 404 `ORDER_SHARE_NOT_FOUND` | 분담금이 없다. 정산 전에도 없다 |
| 409 `BILLING_NOT_HELD` | 보류하지 않았고 미탑승 신고도 없다 |
| 409 `SHARE_ALREADY_VOIDED` | 이미 취소했다 |
| 409 `PAYMENT_IN_PROGRESS` | 결제나 환불이 처리 중이다. 끝난 뒤 다시 한다 |
| 409 `BILLING_NOT_READY` | 진짜 결제사를 쓰는 외부 동승이다. 팀에 알리고 켜기 전이라 `CHARGE`할 수 없다(#600) |

보류한 금액은 미결제 금액에 넣지 않는다. 승객이 낼 방법이 없는데 탈퇴가 막히지 않게 하려는 것이다.

### 즉시 호출 취소 수수료 (꺼져 있음)

**꺼져 있음. 팀 규칙 CAN-02(동승 0원) · CAN-03(모범 단독과 예약만 2,000원)과 달라 켜기 전에 팀 결정이 필요함.**

서버 환경 변수 `CALL_CANCEL_FEE`가 정확히 `1`일 때만 일반 단독·모범 단독·동승에 다음 기준을 적용한다. 비어 있거나 다른 값이면 기존 응답과 횟수를 유지하고 즉시 호출의 수수료 주문을 만들지 않는다. 시간 예약의 취소 수수료 기준과 금액은 이 설정과 무관하다.

당일 자진 취소 횟수와 이용 제한은 즉시 호출과 시간 예약을 합쳐 계산한다. 스위치를 켜면 기사 지각으로 면제된 즉시 호출 취소는 시간 예약의 취소 횟수와 이용 제한을 계산할 때도 제외한다.

| 취소 요청을 받은 때의 상황 (위에서부터 적용) | 수수료 | 당일 자진 취소 횟수 | `fee_reason` |
|---|---|---|---|
| 배차 확정 전, 무료 취소, 상대 취소·미도착이나 승차장 변경 실패로 면제 | 0원 | 제외 | `FREE` |
| 약속한 승차 시각에서 5분이 넘도록 기사가 아직 도착하지 않음 | 0원 | 제외 | `DRIVER_LATE` |
| 배차 확정 후 60초 미만 | 0원 | 포함 | `FREE_MINUTE` |
| 그 밖의 자진 취소 | 호출의 요금 정책에 있는 `cancel_fee_krw` | 포함 | 양수면 `ASSIGNED_CANCEL`, 0원이면 `FREE` |

기사 취소는 무료다. 상대가 빠진 뒤 남은 인원으로 출발하기로 했다면 이후 취소는 자진 취소로 보되 승차장 변경 실패와 기사 지각은 계속 면제한다. 지각으로 면제하면 `trip_events`에 `DRIVER_LATE`와 호출 ID를 남긴다. 이후 승차장이 바뀌어도 이 기록으로 횟수에서 뺀다.

확정 시각은 현재 운행의 `assigned_at`이다. 재배차하면 새 운행부터 세고 승차장 변경으로는 초기화하지 않는다. 약속 시각은 승차 정차의 `eta`, 없으면 확정 제안의 `pickup_at`이다. 둘 다 없으면 지각으로 보지 않는다. 안내와 취소 모두 서버가 요청을 받은 시각을 기준으로 하므로 인증과 DB 연결·잠금 대기 시간은 계산에서 뺀다. DB 시계 응답이 늦어 수신 시각이 불확실할 때는 잘못된 청구를 막기 위해 1분 무료와 기사 지각 면제를 모두 배제할 수 있을 때만 수수료를 청구한다.

스위치를 켜면 `GET /customer/calls/{call_id}/cancellation-estimate`에 `free_until`이 추가된다. `FREE_MINUTE`일 때만 확정 후 60초가 되는 UTC 시각이고 나머지는 `null`이다. 끄면 이 키가 없고 기존 `fee_reason`을 쓴다. 취소 응답 형식은 그대로다.

취소 요청은 다음 순서로 확인한다. 어느 단계에서든 오류가 나면 호출을 취소하지 않고 수수료도 청구하지 않는다.

1. 지금 취소할 수 있는 상태인지, 승객이 보고 있던 운행이 맞는지 먼저 확인한다. 예를 들어 탑승 후 출발 전이면 409 `CALL_NOT_CANCELABLE`, 배차가 확정된 호출의 `trip_id`가 다르면 409 `CALL_ALREADY_CONFIRMED`를 반환한다.
2. 앞선 검사를 통과한 뒤 요청에 보낸 `state_version`이 현재 호출 버전과 다르면 409 `STATE_VERSION_CONFLICT`를 반환한다. 기사 도착도 호출 버전을 올린다.
3. 수수료를 계산해 승객이 확인한 금액과 다르면 409 `CANCEL_FEE_CHANGED`를 반환한다. 계산에 필요한 요금 정책을 읽지 못하면 503 `CANCEL_FEE_UNAVAILABLE`을 반환한다.

양수일 때만 취소와 같은 트랜잭션에서 취소한 대표의 탑승에 주문과 분담금을 한 건씩 만든다. 일행은 함께 취소되고 다른 사람에게 미납이 생기지 않는다. 대표가 나중에 앱에서 직접 결제하면 미납에 따른 새 호출 제한이 풀린다. 남은 일행의 운행 요금에는 수수료를 섞지 않는다.

### 같이 타다가 먼저 내린 승객 (꺼져 있음)

이 설정은 구간마다 탄 사람끼리 나누는 운행에 쓴다. 제안에서 본 비율로 나누는 외부 동승은 이 설정과 상관없이 먼저 내려도 비율이 그대로다(#600, 팀 확인 중).

**지금은 실제로 탄 구간만 받는다**(규칙 정의서 FEE-03). 원래 목적지까지 간 만큼 받는 계산도 들어 있지만, FEE-03과 다르고 Q22가 정해지지 않아 꺼 두었다.

팀이 정하면 `.env`에 아래 줄을 넣고 `docker compose up -d --build`를 한다. 그 뒤에 정산하는 운행부터 바뀌고, 이미 정산한 금액은 그대로다.

```dotenv
EARLY_EXIT_FARE=1
```

| 상황 | 켰을 때 먼저 내린 사람이 내는 돈 |
|---|---|
| 차가 원래 목적지에도 들렀다 | 거기까지 타고 있던 것으로 보고 미터 금액을 나눈다 |
| 들르지 않았다 | 견적의 1인 예상액까지. 더 낸 만큼 뒤 구간에서 남은 사람이 덜 낸다 |
| 뒤 구간이 없거나, 견적이 없거나, 중단된 운행이다 | 실제로 탄 구간만 |

12,000원 지점에서 먼저 내리고 총 25,000원이 나온 예:

| | 민지(먼저 내림, 예상액 6,000) | 윤서 | 지호 |
|---|---|---|---|
| 꺼짐 | 4,000 | 10,000 | 11,000 |
| 켜짐 | 6,000 | 9,000 | 10,000 |

구간마다 합은 미터 금액과 같고, 남은 사람은 이 규칙 때문에 더 내지 않는다. 달라진 운행은 `order_shares.basis`의 `ridden_only`에 탄 구간만 냈을 때의 금액이 남는다.

C 담당이 저장할 값:

| 표 | 저장할 값 |
|---|---|
| `trip_events` | `event_type = EARLY_ALIGHTED`, `ride_id`, `reason`에 원래 내릴 `stop_id` |
| `trip_stops` | `sequence`는 지나간 순서로. 원래 목적지 줄은 들르지 않아도 남긴다 |
| `trip_passengers`, `trip_segments` | 실제로 내린 `dropoff_stop_id`, 실제 인원 `rider_count` |

켜기 전에 남은 일: 1인 예상액을 계산하는 견적 기능(아직 없다. 없으면 들르지 않은 경우는 탄 구간만 받는다), 먼저 내리기 전에 요금을 알리는 앱 안내.

## 아직 없는 것

- KG이니시스 테스트 결제가 밤에 자동 취소되는지, 휴대폰 확인 (두 테스트 채널의 카드 등록과 승인은 2026-12-28에 포트원 기록과 대조했다)
- 시안에 있지만 화면이 없는 것: 같은 경로로 다시 호출
- 이중 결제 신고에 영수증 사진을 붙이는 기능. API는 `evidence_file_ids`를 받지만 파일을 올릴 곳이 없다
- 기사에게 돈을 나눠 보내는 지급
- 결제 실패와 환불 완료 알림. 실시간 통신 명세서에 이벤트가 없어 이름부터 정해야 한다
- 출발 전 예상 요금(P02). `fare_policies.fare_rule`의 형식이 정해져야 한다

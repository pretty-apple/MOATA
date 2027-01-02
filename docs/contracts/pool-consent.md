# 외부 동승 동의 API

호출을 접수하기 전인 `EXTERNAL_POOL` 일행에서 대표와 초대를 수락한 사람이 각자 동의한다. 경로 확인과 동승 동의는 별개다. 대표 혼자 타도 둘 다 필요하다.

## 동의 여부 조회

`GET /api/v1/customer/groups/{group_id}/members`에 다음 두 필드가 추가된다.

| 필드 | 의미 |
| --- | --- |
| `data.route_version` | 지금 일행의 버전. 아직 경로가 없어도 읽을 수 있다. |
| `data.members[].is_pool_agreed` | 동의했으면 `true`, 아직이면 `false`. 대표에게만 보이는 대기·만료 초대와 비활성 회원은 `null`이다. |

## 본인 동의 저장

`POST /api/v1/customer/groups/{group_id}/pool-consent`

승객의 `Authorization: Bearer <토큰>`과 `Idempotency-Key: <UUID>` 헤더가 필요하다.
화면에서 확인한 버전과 동의 값만 보낸다. 버전은 1 이상 2147483647 이하의 정수다. 동의 값은 JSON의 `true`만 허용한다.

```json
{"route_version": 2, "is_pool_agreed": true}
```

성공하면 HTTP 200으로 응답한다. 응답의 `data`에는 로그인한 사람의 참여 ID가 담긴다.

```json
{"group_id": "pty_example", "participant_id": "ptc_example", "route_version": 2, "is_pool_agreed": true}
```

통신 오류로 같은 요청을 다시 보낼 때는 같은 키를 쓴다. 서버는 재시도 때도 로그인과 참여 자격, 접수 여부, 버전을 다시 확인한다. 이미 동의했다면 새 키로 요청해도 첫 동의 시각을 유지한다.

| HTTP | 오류 | 앱에서 할 일 |
| --- | --- | --- |
| 400 | `INVALID_REQUEST` | 키, 버전, 동의 값을 확인하고 다른 필드는 빼고 보낸다. |
| 401 | `UNAUTHORIZED` | 로그인하고 일행을 다시 확인한다. |
| 403 | `NOT_GROUP_MEMBER` | 현재 일행과 초대 수락 여부를 확인한다. |
| 403 | `PHONE_VERIFICATION_REQUIRED`, `REQUIRED_CONSENT_MISSING` | 본인 휴대폰 인증이나 필수 약관 동의를 마친다. |
| 403 | `POOL_NOT_ELIGIBLE` | 외부 동승 일행인지, 전원이 이용 가능한 회원이며 휴대폰 인증과 본인 확인을 마친 같은 성별인지 확인한다. |
| 404 | `GROUP_NOT_FOUND` | 현재 일행을 다시 찾는다. |
| 409 | `ROUTE_VERSION_CONFLICT` | 구성원과 경로를 다시 보여 주고 동의를 새로 받는다. 버전만 바꿔 자동으로 보내지 않는다. |
| 409 | `GROUP_ALREADY_REQUESTED` | 이미 접수된 호출을 확인한다. |
| 409 | `GROUP_FULL` | 대표를 포함해 두 명 이하인지 확인한다. |
| 409 | `IDEMPOTENCY_KEY_REUSED` | 다른 요청에는 새 키를 쓴다. |

## 호출 접수 순서

아래 주소의 공통 앞부분은 `/api/v1/customer`다.

1. 대표가 `POST /groups`로 일행을 만든다. 두 명이면 초대를 보내고 상대가 수락할 때 본인 동의도 함께 보낸다.
2. 대표가 `POST /route-plans`로 경로를 만든다. 각자 `GET /groups/{group_id}/route-plan`으로 경로를 보고 `POST /route-plans/{route_plan_id}/confirmations`로 확인한다.
3. `GET /groups/{group_id}/members`에서 동의 여부를 확인한다. 아직 동의하지 않은 사람은 각자 `POST /groups/{group_id}/pool-consent`로 동의한다. 경로를 만들기 전에도 구성원 조회에서 본 버전으로 동의할 수 있다.
4. 전원이 경로 확인과 동의를 마치면 대표가 `POST /calls`로 `EXTERNAL_POOL` 호출을 신청한다.

누군가 합류하거나 빠지면 버전이 올라가고 기존 경로 확인과 동의가 지워진다. 새로 합류한 사람이 수락하면서 보낸 동의만 남는다. 이때는 경로를 새로 만들고 각자 다시 확인한다. 경로를 만드는 동작 자체는 동승 동의를 지우지 않는다.

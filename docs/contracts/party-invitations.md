# 일행 초대 API

대표가 번호나 전에 같이 탄 사람으로 초대하고, 상대가 직접 수락해야 일행에 들어온다. 주소의 공통 앞부분은 `/api/v1/customer`이고 모두 승객의 `Authorization: Bearer <토큰>`이 필요하다.

## 전에 같이 탄 사람

`GET /companions`

```json
{"items": [{"participant_id": "ptc_example", "display_name": "김도현"}]}
```

- 같은 일행으로 같은 운행에 실제로 탄 사람만 최근 순으로 20명까지 준다. 외부 동승으로 만난 다른 일행은 나오지 않는다.
- 탈퇴·정지했거나 휴대폰 인증이 없는 회원은 나오지 않는다.
- `participant_id`는 함께 탄 그 운행의 참여 번호이고 초대할 때만 쓴다. 전화번호와 회원 번호는 주지 않는다.

## 초대 만들기

`POST /groups/{group_id}/invitations`, `Idempotency-Key: <UUID>` 필요. 둘 중 하나를 보낸다.

```json
{"channel": "PHONE", "phone": "01012345678"}
```

```json
{"channel": "COMPANION", "participant_id": "ptc_example"}
```

답은 두 방식이 같다. 번호가 회원인지는 답으로 알리지 않는다. 앱은 회원 여부와 상관없이 `invite_url`을 공유하는 버튼을 보여 준다.

```json
{"invitation_id": "inv_example", "invite_status": "PENDING", "invite_url": "moata-passenger://invitations/inv_example", "expires_at": "2027-03-01T12:00:00Z"}
```

| HTTP | 오류 | 언제 |
|---|---|---|
| 404 | `COMPANION_NOT_FOUND` | 함께 탄 적이 없거나 지금 초대할 수 없는 사람 |
| 404 | `GROUP_NOT_FOUND` | 내 일행이 아니거나 끝난 일행 |
| 403 | `NOT_GROUP_REPRESENTATIVE` | 대표가 아님 |
| 409 | `ALREADY_GROUP_MEMBER` | 이 일행에 참여한 기록이 있는 사람 |
| 409 | `GROUP_FULL`, `GROUP_ALREADY_REQUESTED`, `GROUP_READY_AT_REQUIRED` | 정원이 참, 이미 접수함, 출발 시각이 없음 |

## 초대 알림

초대하면 `invitation.created` 이벤트를 남기고, 그 번호로 인증한 활성 회원에게 `INVITATION` 알림을 만든다. `target`은 `{"type": "INVITATION", "id": "<invitation_id>"}`이고 누르면 수락 화면이 열린다.

- 초대 하나에 알림은 한 번이다. 취소하거나 기한이 지난 초대는 만들지도 보내지도 않는다.
- 한 대표가 1시간 안에 같은 번호를 네 번째로 초대하거나 모두 합쳐 열한 번째로 초대하면 휴대폰을 울리지 않고 앱의 알림 목록에만 남긴다.
- 휴대폰 푸시는 지금 Android만 보낸다.

## 연락처

앱은 휴대폰의 연락처 선택 창에서 고른 한 명의 번호만 읽어 입력칸에 채운다. 대표가 번호를 확인하고 초대를 눌러야 그 번호만 서버로 간다. Android는 번호를 읽는 데 연락처 읽기 권한이 필요하다. 연락처 기능이 없는 옛 앱에는 버튼이 나오지 않는다.

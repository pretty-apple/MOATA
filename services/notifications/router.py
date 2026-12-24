from typing import Annotated

from fastapi import APIRouter, Query, Request

from core.auth import Customer, Driver
from core.http import ok
from notifications import notices, preferences, push
from notifications.schemas import NoticeQuery, NoticeRead, PushTokenIn, SettingsEdit

router = APIRouter(prefix="/api/v1")


@router.get("/customer/me/notification-preferences")
async def read_preferences(request: Request, user: Customer):
    return ok(request, await preferences.read(user), "알림·위치 동의 조회를 완료했습니다.")


@router.patch("/customer/me/notification-preferences")
async def edit_preferences(request: Request, user: Customer, body: SettingsEdit):
    return ok(request, await preferences.edit(user, body), "알림·위치 동의 수정을 완료했습니다.")


@router.get("/customer/me/notifications")
async def read_notifications(request: Request, user: Customer, query: Annotated[NoticeQuery, Query()]):
    return ok(request, await notices.read_list(user, query), "알림 목록 조회를 완료했습니다.")


@router.patch("/customer/me/notifications/{notification_id}")
async def read_notification(request: Request, user: Customer, notification_id: str, body: NoticeRead):
    return ok(request, await notices.mark_read(user, notification_id), "알림 읽음 처리를 완료했습니다.")


@router.post("/customer/me/push-tokens")
async def register_customer_push(request: Request, user: Customer, body: PushTokenIn):
    return ok(request, await push.register("customer", user, request.state.session_id, body), "승객 푸시 토큰 등록을 완료했습니다.")


@router.post("/driver/me/push-tokens")
async def register_driver_push(request: Request, user: Driver, body: PushTokenIn):
    return ok(request, await push.register("driver", user, request.state.session_id, body), "기사 푸시 토큰 등록을 완료했습니다.")

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from backoffice import field, pools, service
from backoffice.schemas import (AccuracyQuery, AuditQuery, DriverQuery, Page, PathId, PaymentTaskQuery, PeriodQuery, PoolQuery, RegistrationQuery, TripQuery,
                                ZoneQuery)
from core.http import ok
from core.permissions import allowed
from prediction import admin_views

router = APIRouter(prefix="/api/v1/admin")
DriverReader = Annotated[str, Depends(allowed("DRIVER_READ"))]
CaseReader = Annotated[str, Depends(allowed("CASE_READ"))]
TripReader = Annotated[str, Depends(allowed("TRIP_READ"))]
AUDIT, DRIVER, TRIP, PAYMENT = ([Depends(allowed(name))] for name in ("AUDIT_READ", "DRIVER_READ", "TRIP_READ", "PAYMENT_READ"))


@router.get("/audit-logs", dependencies=AUDIT)
async def read_audit_logs(request: Request, query: Annotated[AuditQuery, Query()]):
    return ok(request, await service.read_audit_logs(query), "작업 이력 목록 조회를 완료했습니다.")


@router.get("/audit-logs/{audit_id}", dependencies=AUDIT)
async def read_audit_log(request: Request, audit_id: PathId):
    return ok(request, await service.read_audit_log(audit_id), "작업 이력 상세 조회를 완료했습니다.")


@router.get("/drivers", dependencies=DRIVER)
async def read_drivers(request: Request, query: Annotated[DriverQuery, Query()]):
    return ok(request, await service.read_drivers(query), "기사·차량 검색을 완료했습니다.")


@router.get("/drivers/{driver_id}")
async def read_driver(request: Request, operator_id: DriverReader, driver_id: PathId):
    return ok(request, await service.read_driver(operator_id, driver_id), "기사 상세 조회를 완료했습니다.")


@router.get("/drivers/{driver_id}/applications", dependencies=DRIVER)
async def read_applications(request: Request, driver_id: PathId, query: Annotated[Page, Query()]):
    return ok(request, await service.read_applications(driver_id, query), "기사 심사 이력 조회를 완료했습니다.")


@router.get("/drivers/{driver_id}/calls", dependencies=DRIVER)
async def read_calls(request: Request, driver_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await service.read_calls(driver_id, query), "기사 호출 응답 이력 조회를 완료했습니다.")


@router.get("/drivers/{driver_id}/cases")
async def read_cases(request: Request, operator_id: CaseReader, driver_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await service.read_cases(operator_id, driver_id, query), "기사 신고 이력 조회를 완료했습니다.")


@router.get("/drivers/{driver_id}/trips", dependencies=DRIVER)
async def read_trips(request: Request, driver_id: PathId, query: Annotated[PeriodQuery, Query()]):
    return ok(request, await service.read_trips(driver_id, query), "기사 운행 이력 조회를 완료했습니다.")


@router.get("/drivers/{driver_id}/vehicle-registrations", dependencies=DRIVER)
async def read_registrations(request: Request, driver_id: PathId, query: Annotated[RegistrationQuery, Query()]):
    return ok(request, await service.read_registrations(driver_id, query), "차량 등록 이력 조회를 완료했습니다.")


@router.get("/trips", dependencies=TRIP)
async def search_trips(request: Request, query: Annotated[TripQuery, Query()]):
    return ok(request, await service.search_trips(query), "운행 검색을 완료했습니다.")


@router.get("/trips/{trip_id}")
async def read_trip(request: Request, operator_id: TripReader, trip_id: PathId):
    return ok(request, await service.read_trip(operator_id, trip_id), "운행 상세 조회를 완료했습니다.")


@router.get("/trips/{trip_id}/parties")
async def read_trip_parties(request: Request, operator_id: TripReader, trip_id: PathId):
    return ok(request, await service.read_trip_parties(operator_id, trip_id), "운행 일행 조회를 완료했습니다.")


@router.get("/pools", dependencies=TRIP)
async def search_pools(request: Request, query: Annotated[PoolQuery, Query()]):
    return ok(request, await pools.search_pools(query), "합승 이력 검색을 완료했습니다.")


@router.get("/pools/{pool_id}")
async def read_pool(request: Request, operator_id: TripReader, pool_id: PathId):
    return ok(request, await pools.read_pool(operator_id, pool_id), "합승 상세 조회를 완료했습니다.")


@router.get("/pickup-zones", dependencies=TRIP)
async def read_zones(request: Request, query: Annotated[ZoneQuery, Query()]):
    return ok(request, await field.read_zones(query.event_venue_id), "승차장 운영 현황 조회를 완료했습니다.")


@router.get("/pickup-zones/trends", dependencies=TRIP)
async def read_zone_trends(request: Request, query: Annotated[ZoneQuery, Query()]):
    return ok(request, await admin_views.list_trends(query.event_venue_id), "승차장 대기 인원 추이 조회를 완료했습니다.")


@router.get("/forecasts/accuracy", dependencies=TRIP)
async def read_forecast_accuracy(request: Request, query: Annotated[AccuracyQuery, Query()]):
    return ok(request, await admin_views.list_accuracy(query.hours), "예측 모델별 오차 조회를 완료했습니다.")


@router.get("/payment-tasks", dependencies=PAYMENT)
async def read_payment_tasks(request: Request, query: Annotated[PaymentTaskQuery, Query()]):
    return ok(request, await field.read_payment_tasks(query), "환불·재확인 작업 목록 조회를 완료했습니다.")

"""공연 공지(KOPIS)와 현장 운영자 실측을 관측 기록(계약 v1)으로 바꾼다.

services 폴더에서 한 번 실행하고 끝난다. 주기 실행은 밖에서 한다.

    python -m prediction.show_feed kopis --mt20id PF... --event-session-id ...
    python -m prediction.show_feed operator --file ... --event-session-id ...

공지는 SHOW_PLAN(source=KOPIS), 실측은 SHOW와 END(source=OPERATOR)로만 나간다. 공지의
소요시간으로 종료 시각을 만들지 않는다. 기본은 JSONL 출력이고 --store일 때만 DB에 쓴다.
사용법과 실측 파일 형식은 docs/show-feed.md.
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree

import httpx
import psycopg

from core.config import database_url

HOST = "www.kopis.or.kr"
URL = f"https://{HOST}/openApi/restful/pblprfr"
KOREA = timezone(timedelta(hours=9))
TRIES = 3
TIMEOUT = 5  # 연결·읽기 한 번
TOTAL = 15  # 한 번 부를 때 연결부터 헤더와 본문을 다 받을 때까지
MAX_BYTES = 1_000_000
MAX_TEXT = 2000
transport: httpx.AsyncBaseTransport | None = None

SHOW_ID = re.compile(r"PF[0-9]{1,12}")
ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
RUNTIME = re.compile(r"(?:(\d{1,2})\s*시간)?\s*(?:(\d{1,3})\s*분)?")
EXAMPLE = "EXAMPLE-"  # 문서와 시험의 회차. DB에 넣지 않는다
# event_sessions.kind 중 공연. OTHER는 공연인지 알 수 없어 받지 않는다
SHOW_KINDS = ("CONCERT", "FAN_MEETING")

LINE_FIELDS = {
    "source_event_id",
    "event_session_id",
    "kind",
    "revision",
    "op",
    "observed_at",
    "payload",
}
SHOW_LIMITS = {"delay_min": 600, "encore_min": 600, "attendance": 200_000}
MAX_REVISION = 2**31 - 1


class FeedError(Exception):
    """사용자에게 보여 줄 오류. 키, 주소, 입력 원문을 넣지 않는다."""


class KeyMissing(FeedError):
    pass


def _hide_kopis(record):
    return HOST not in record.getMessage()


# httpx는 INFO 로그에 주소를 통째로 적는다. KOPIS는 키가 주소에 들어간다
logging.getLogger("httpx").addFilter(_hide_kopis)


def utc_now():
    return datetime.now(timezone.utc)


def check_id(value, name):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise FeedError(f"{name}은 영문, 숫자, . _ : - 로 128자까지")
    return value


def make_record(source, source_event_id, session_id, kind, received_at, **rest):
    return {
        "schema_version": 1,
        "source": source,
        "source_event_id": source_event_id,
        "event_session_id": session_id,
        "kind": kind,
        "revision": rest.get("revision", 0),
        "op": rest.get("op", "UPSERT"),
        "observed_at": rest["observed_at"],
        "received_at": received_at.isoformat(),
        "payload": rest["payload"],
    }


# KOPIS 공지 ------------------------------------------------------------------


def require_api_key():
    key = os.getenv("KOPIS_API_KEY", "").strip()
    if not key:
        raise KeyMissing("KOPIS_API_KEY가 없어 KOPIS를 부르지 않음")
    return key


async def _get(show_id, key):
    # httpx의 시간제한은 읽기 한 번마다라 헤더나 본문을 조금씩 보내면 끝나지 않는다
    async with (
        asyncio.timeout(TOTAL),
        httpx.AsyncClient(
            timeout=TIMEOUT,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        ) as client,
        client.stream("GET", f"{URL}/{show_id}", params={"service": key}) as answer,
    ):
        if answer.status_code != 200:
            return answer.status_code, b""
        body = bytearray()
        async for part in answer.aiter_bytes():
            body += part
            if len(body) > MAX_BYTES:
                raise FeedError("KOPIS 응답이 너무 큼")
        return 200, bytes(body)


def fetch_detail(show_id):
    """공연 상세 XML. 끊김, 429, 5xx만 다시 부른다."""
    if not SHOW_ID.fullmatch(show_id):
        raise FeedError("KOPIS 공연 ID는 PF와 숫자")
    key = require_api_key()
    reason = ""
    for attempt in range(TRIES):
        if attempt:
            time.sleep(attempt)
        try:
            status, body = asyncio.run(_get(show_id, key))
        except (httpx.TransportError, TimeoutError) as e:
            reason = type(e).__name__
            continue
        except httpx.HTTPError as e:
            # 오류 글에 키가 든 주소가 있을 수 있어 원래 오류를 붙이지 않는다
            raise FeedError(f"KOPIS를 읽지 못함 ({type(e).__name__})") from None
        if status == 200:
            return body
        reason = f"HTTP {status}"
        if status != 429 and status < 500:
            break
    raise FeedError(f"KOPIS를 받지 못함 ({reason})")


def _read_date(text):
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y.%m.%d").date().isoformat()
    except ValueError:
        raise FeedError("KOPIS 공연기간의 모양이 다름") from None


def parse_runtime(text):
    """'1시간 30분' → 90. 다른 말이 섞였거나 비었으면 추측하지 않고 None."""
    found = RUNTIME.fullmatch(text or "")
    if not found:
        return None
    hours, minutes = (int(n or 0) for n in found.groups())
    return hours * 60 + minutes or None


def _read_updated_at(text):
    """KOPIS가 적은 최종 수정 시각(한국 시각). 없으면 받은 시각으로 메우지 않는다.

    초 아래 숫자는 버린다. 적혀 있는데 읽을 수 없으면 없는 것으로 보지 않고 멈춘다.
    """
    if not text:
        return None
    try:
        at = datetime.strptime(
            re.sub(r"\.[0-9]{1,9}\Z", "", text), "%Y-%m-%d %H:%M:%S"
        )
        return at.replace(tzinfo=KOREA).astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise FeedError("KOPIS 최종 수정 시각의 모양이 다름") from None


def parse_detail(body, show_id):
    """(공지한 시각 또는 None, payload)."""
    try:
        text = body.decode("utf-8-sig")
        if "<!doctype" in text.lower() or "<!entity" in text.lower():
            raise FeedError("KOPIS 응답에 허용하지 않는 XML 선언이 있음")
        root = ElementTree.fromstring(text)
    except (UnicodeDecodeError, ElementTree.ParseError):
        raise FeedError("KOPIS 응답이 XML이 아님") from None
    shows = root.findall("db") if root.tag == "dbs" else []
    if len(shows) != 1:
        raise FeedError("KOPIS 응답에 공연이 하나가 아님")

    def read(name):
        value = " ".join((shows[0].findtext(name) or "").split())
        if len(value) > MAX_TEXT:
            raise FeedError("KOPIS 응답의 글이 너무 김")
        return value or None

    code = read("returncode")
    if code:
        shown = code if re.fullmatch(r"[0-9]{1,4}", code) else "알 수 없음"
        raise FeedError(f"KOPIS가 거절함 (코드 {shown})")
    if read("mt20id") != show_id:
        raise FeedError("KOPIS가 다른 공연을 돌려줌")
    # findtext는 첫 항목의 바로 아래 글만 읽는다. 그대로 두면 틀린 값이 없는 값이 된다
    updated = shows[0].findall("updatedate")
    if len(updated) > 1 or any(len(item) for item in updated):
        raise FeedError("KOPIS 최종 수정 시각의 모양이 다름")
    first, last = _read_date(read("prfpdfrom")), _read_date(read("prfpdto"))
    if first and last and first > last:
        raise FeedError("KOPIS 공연기간의 앞뒤가 바뀜")
    payload = {
        "mt20id": show_id,
        "period_from": first,
        "period_to": last,
        "schedule_text": read("dtguidance"),
        "runtime_text": read("prfruntime"),
        "planned_runtime_min": parse_runtime(read("prfruntime")),
    }
    if not any(v for k, v in payload.items() if k != "mt20id"):
        raise FeedError("KOPIS 응답에 공연 시간 정보가 없음")
    return _read_updated_at(read("updatedate")), payload


def collect_plan(show_id, session_id):
    check_id(session_id, "event_session_id")
    body = fetch_detail(show_id)
    received_at = utc_now()
    observed_at, payload = parse_detail(body, show_id)
    # KOPIS에는 개정번호가 없다. 내용이 같으면 같은 ID라 다시 받아도 한 번만 남는다
    content = json.dumps([session_id, observed_at, payload], sort_keys=True)
    digest = hashlib.sha256(content.encode()).hexdigest()[:24]
    return make_record(
        "KOPIS",
        f"{show_id}:{digest}",
        session_id,
        "SHOW_PLAN",
        received_at,
        observed_at=observed_at,
        payload=payload,
    )


# 운영자 실측 -----------------------------------------------------------------


def _read_time(value, name, received_at):
    try:
        at = datetime.fromisoformat(value)
        if at.utcoffset() is None:
            raise ValueError
        at = at.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise FeedError(f"{name}은 시간대가 있는 ISO 8601 시각") from None
    if at > received_at:
        raise FeedError(f"{name}이 지금보다 뒤임")
    return at


def _is_count(value, most):
    return type(value) is int and 0 <= value <= most


def _check_show(payload):
    if not payload or not set(payload) <= {*SHOW_LIMITS, "status"}:
        raise FeedError(
            "SHOW payload는 delay_min, encore_min, attendance, status 중 아는 것만"
        )
    for name, most in SHOW_LIMITS.items():
        if name in payload and not _is_count(payload[name], most):
            raise FeedError(f"{name}은 0~{most} 정수. 모르면 항목을 뺀다")
    if payload.get("status", "CANCELLED") != "CANCELLED":
        raise FeedError("status는 CANCELLED만. 취소가 아니면 항목을 뺀다")
    return payload


def _check_end(payload, observed_at, received_at):
    if set(payload) != {"confirmed_end_at"}:
        raise FeedError("END payload는 confirmed_end_at 하나")
    ended_at = _read_time(payload["confirmed_end_at"], "confirmed_end_at", received_at)
    if observed_at and ended_at > observed_at:
        raise FeedError("confirmed_end_at이 기록한 시각(observed_at)보다 뒤임")
    return {"confirmed_end_at": ended_at.isoformat()}


def check_line(row, session_id, received_at):
    """실측 한 줄을 검사해 관측 기록으로 만든다."""
    if not isinstance(row, dict):
        raise FeedError("JSON 객체가 아님")
    if missing := sorted(LINE_FIELDS - set(row)):
        raise FeedError(f"빠진 항목: {', '.join(missing)}")
    if set(row) != LINE_FIELDS:
        raise FeedError("규격에 없는 항목이 있음")
    local_id = check_id(row["source_event_id"], "source_event_id")
    if row["event_session_id"] != session_id:
        raise FeedError("event_session_id가 명령에 적은 회차와 다름")
    if row["kind"] not in ("SHOW", "END"):
        raise FeedError("kind는 SHOW 또는 END")
    if row["op"] not in ("UPSERT", "CANCEL"):
        raise FeedError("op은 UPSERT 또는 CANCEL")
    if not _is_count(row["revision"], MAX_REVISION):
        raise FeedError("revision은 0 이상 정수")
    observed_at = (
        None
        if row["observed_at"] is None
        else _read_time(row["observed_at"], "observed_at", received_at)
    )
    payload = row["payload"]
    if not isinstance(payload, dict):
        raise FeedError("payload는 JSON 객체")
    if row["op"] == "CANCEL":
        # 잘못 적은 기록의 철회다. 행사 취소는 SHOW의 status=CANCELLED로 적는다
        if payload or not row["revision"]:
            raise FeedError("CANCEL은 payload를 {}로, revision을 1 이상으로 적는다")
    elif row["kind"] == "SHOW":
        payload = _check_show(payload)
    else:
        payload = _check_end(payload, observed_at, received_at)
    # 공연마다 gate-1 같은 이름을 써도 겹치지 않는다. 정정과 철회도 같은 규칙이라 원래
    # 기록을 찾아간다. kind는 넣지 않는다. 넣으면 kind를 잘못 적은 철회가 딴 기록이 된다.
    # 회차 ID의 :은 %3A로 바꾼다. 첫 :이 늘 경계라 a + b:c와 a:b + c가 같아지지 않는다
    return make_record(
        "OPERATOR",
        f"{session_id.replace(':', '%3A')}:{local_id}",
        session_id,
        row["kind"],
        received_at,
        revision=row["revision"],
        op=row["op"],
        observed_at=observed_at and observed_at.isoformat(),
        payload=payload,
    )


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _parse_line(line):
    try:
        return json.loads(line, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise FeedError("JSON이 아니거나 같은 항목이 두 번 있음") from None


def read_operator(path, session_id):
    """실측 파일 전체를 검사한다. 한 줄이라도 틀리면 아무것도 내보내지 않는다."""
    check_id(session_id, "event_session_id")
    try:
        text = Path(path).read_bytes().decode("utf-8-sig")
    except OSError as e:
        raise FeedError(f"실측 파일을 열지 못함 ({type(e).__name__})") from None
    except UnicodeDecodeError:
        raise FeedError("실측 파일이 UTF-8이 아님") from None
    received_at = utc_now()
    records, kinds = {}, {}
    for number, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            record = check_line(_parse_line(line), session_id, received_at)
            name = record["source_event_id"]
            if kinds.setdefault(name, record["kind"]) != record["kind"]:
                raise FeedError("같은 source_event_id의 kind가 바뀜")
            if records.setdefault((name, record["revision"]), record) != record:
                raise FeedError("같은 source_event_id와 revision인데 내용이 다름")
        except FeedError as e:
            raise FeedError(f"{number}번째 줄: {e}") from None
    return list(records.values())


# 저장과 명령 -----------------------------------------------------------------


def load_append():
    try:
        from prediction.observations import append
    except ImportError:
        raise FeedError(
            "저장 모듈 prediction.observations를 불러오지 못해 --store를 쓸 수 없음"
        ) from None
    return append


def check_session(conn, session_id):
    """운영 중인 실제 공연 회차가 아니면 멈춘다."""
    found = conn.execute(
        "select kind, replay_id from event_sessions where event_session_id = %s",
        (session_id,),
    ).fetchone()
    if not found:
        raise FeedError("등록되지 않은 회차라 저장하지 않음")
    kind, replay_id = found
    if replay_id is not None:
        raise FeedError("지난 행사를 재생한 회차라 저장하지 않음")
    if kind not in SHOW_KINDS:
        raise FeedError("공연 회차가 아니라 저장하지 않음")


@contextmanager
def open_show(session_id):
    """저장해도 되는 회차인지 확인한 DB 연결. 오류가 나면 모두 되돌린다."""
    if session_id.startswith(EXAMPLE):
        raise FeedError("예시 회차는 저장하지 않음")
    try:
        with psycopg.connect(database_url(), connect_timeout=5) as conn:
            check_session(conn, session_id)
            yield conn
    except FeedError:
        raise
    except Exception as e:
        # DB와 저장 모듈의 오류 글에는 저장하려던 값이나 주소가 있을 수 있다
        raise FeedError(f"DB 오류로 저장하지 못함 ({type(e).__name__})") from None


def store(records, session_id, append):
    """한 트랜잭션으로 저장하고 새로 들어간 수를 돌려준다."""
    # 여러 수집기가 동시에 저장해도 같은 순서로 잠가 서로 기다리다 멈추지 않는다
    records = sorted(
        records, key=lambda r: (r["source"], r["source_event_id"], r["revision"])
    )
    with open_show(session_id) as conn:
        return sum(bool(append(conn, record)) for record in records)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="prediction.show_feed", description="공연 공지와 현장 실측 수집"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    kopis = commands.add_parser("kopis", help="KOPIS 공지 한 건")
    kopis.add_argument("--mt20id", required=True, help="KOPIS 공연 ID (PF...)")
    operator = commands.add_parser("operator", help="한 회차의 운영자 실측 JSONL")
    operator.add_argument("--file", required=True, type=Path)
    for command in (kopis, operator):
        command.add_argument("--event-session-id", required=True, help="우리 회차 ID")
        command.add_argument(
            "--store", action="store_true", help="DB에 저장. 없으면 JSONL로 출력"
        )
    args = parser.parse_args(argv)
    session_id = args.event_session_id
    try:
        if args.command == "kopis":
            require_api_key()  # DB나 저장 모듈의 오류가 키 없음(3)을 가리지 않게 먼저 본다
        append = load_append() if args.store else None
        if args.command == "kopis":
            if append:
                # 저장할 수 없는 회차면 KOPIS도 부르지 않는다. 통신 전에 연결을 닫는다
                with open_show(session_id):
                    pass
            records = [collect_plan(args.mt20id, session_id)]
        else:
            records = read_operator(args.file, session_id)
        if unknown := sum(r["observed_at"] is None for r in records):
            print(
                f"경고: 관측 시각을 모르는 기록 {unknown}건은 실시간 예측에서 빠짐",
                file=sys.stderr,
            )
        if append:
            saved = store(records, session_id, append)
            print(
                f"저장 {saved}건, 이미 있음 {len(records) - saved}건", file=sys.stderr
            )
        else:
            for record in records:
                print(json.dumps(record))  # 터미널 인코딩과 상관없게 ASCII로 쓴다
    except FeedError as e:
        print(f"오류: {e}", file=sys.stderr)
        return 3 if isinstance(e, KeyMissing) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

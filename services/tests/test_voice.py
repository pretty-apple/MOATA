import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from threading import Event, Thread
from time import sleep

import pytest
from test_boarding import ASK, assign, board, key, make_shift, ride  # noqa: F401

SOUND, HEARD = b"\x01\x00" * 16000, "3번 표지판 앞이요"
CLEAR = {"heard": "3번 표지판 앞이요", "is_clear": True, "summary": "3번 표지판 앞에 있어요.", "is_wait_accepted": None, "follow_up_question": None}
UNCLEAR = {"heard": "어 거기요", "is_clear": False, "summary": None, "is_wait_accepted": None, "follow_up_question": "어느 표지판 앞에 계세요?"}


@pytest.fixture
def ai(monkeypatch):
    from boarding import voice
    monkeypatch.setattr(voice, "FAKE", True)

    class Ai:
        async def hear(self, pieces, sample_rate):
            try:
                got = []
                async for piece in pieces:
                    got.append(piece)
                    self.started.set()
                    if len(got) == self.stop_after:
                        break
                self.sounds.append((b"".join(got), sample_rate))
            except Exception:
                raise voice.Unavailable() from None
            return HEARD

        async def summarize(self, *args):
            self.asked.append(args)
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return voice.Answer(**answer)
    fake = Ai()
    fake.answers, fake.asked, fake.sounds, fake.stop_after, fake.started = [CLEAR], [], [], None, Event()
    monkeypatch.setattr(voice, "hear", fake.hear)
    monkeypatch.setattr(voice, "summarize", fake.summarize)
    return fake


def ask(api, x, **change):
    return api("POST", f"/customer/calls/{x.call.id}/contact-requests", x.people[0].token, 202, json={**ASK, **change}, headers=key())["request_id"]


def seen(api, x, request_id):
    return api("GET", f"/customer/contact-requests/{request_id}", x.people[0].token)


def waiting(api, x, driver=None, status=200, error=None):
    data = api("GET", f"/driver/calls/{x.call.id}/contact-requests", (driver or x.driver).token, status, error)
    return data and data["items"]


def answer(api, x, request_id, status=200, error=None, driver=None, sound=SOUND, **form):
    if sound is not None:
        form = {"sample_rate": "16000", **form}
    return api("POST", f"/driver/contact-requests/{request_id}/answers", (driver or x.driver).token, status, error,
               data={"turn": "1", **form}, files={"audio": ("a.pcm", sound)} if sound is not None else {"none": (None, "")})


def age(api, request_id, seconds):
    api.sql("update contact_attempts set approved_at = clock_timestamp() - make_interval(secs => %s), sent_at = null where request_id = %s",
            seconds, request_id)


def test_driver_hears_question_and_answers(api, ride, ai):  # noqa: F811
    x = ride()
    assert waiting(api, x) == []
    request_id = ask(api, x)
    [item] = waiting(api, x)
    assert item.pop("expires_at").endswith("Z")
    assert item == {"request_id": request_id, "call_id": x.call.id, "purpose": "FIND_VEHICLE", "message": ASK["message"], "turn": 1,
                    "follow_up_question": None, "location": None, "location_message": "승객 위치는 확인하지 못했어요.",
                    "speech_text": f"기사님, 승객이 전할 말이 있대요. {ASK['message']}"}
    assert seen(api, x, request_id)["status"] == "CONNECTING"
    assert answer(api, x, request_id) == {
        "request_id": request_id, "status": "COMPLETED", "summary": "3번 표지판 앞에 있어요.", "follow_up_question": None,
        "speech_text": "승객에게 이렇게 전했어요. 3번 표지판 앞에 있어요."}
    assert (ai.sounds, ai.asked) == ([(SOUND, 16000)], [(HEARD, "FIND_VEHICLE", ASK["message"], None, [])])
    done = seen(api, x, request_id)
    assert (done["status"], done["result"]["summary"], done["result"]["is_wait_accepted"]) == ("COMPLETED", "3번 표지판 앞에 있어요.", None)
    assert waiting(api, x) == []
    answer(api, x, request_id, 409, "CONTACT_ALREADY_ENDED")
    ask(api, x)


def test_unclear_answer_is_asked_once_more(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    age(api, request_id, 100)
    ai.answers = [UNCLEAR, UNCLEAR]
    first = answer(api, x, request_id)
    assert (first["status"], first["summary"], first["follow_up_question"]) == ("IN_CALL", None, "어느 표지판 앞에 계세요?")
    [item] = waiting(api, x)
    assert (item["turn"], item["follow_up_question"]) == (2, "어느 표지판 앞에 계세요?")
    assert (seen(api, x, request_id)["status"], seen(api, x, request_id)["result"]) == ("IN_CALL", None)
    answer(api, x, request_id, 409, "CONTACT_ALREADY_ENDED")
    assert len(ai.asked) == 1
    second = answer(api, x, request_id, turn="2")
    assert (second["status"], second["summary"], second["follow_up_question"]) == (
        "COMPLETED", "기사님의 답을 정확히 알아듣지 못했어요.", None)
    assert ai.asked[1][3] == "어느 표지판 앞에 계세요?"
    assert seen(api, x, request_id)["result"]["is_wait_accepted"] is None


@pytest.mark.parametrize("purpose,choice,accepted,summary", [
    ("ASK_TO_WAIT", "WAIT", True, "기사님이 기다리겠다고 했어요."),
    ("ASK_TO_WAIT", "CANNOT_WAIT", False, "기사님이 기다리기 어렵다고 했어요."),
    ("FIND_VEHICLE", "AT_PICKUP", None, "기사님이 승차 지점에 있다고 했어요."),
    ("ROAD_BLOCKED", "ON_THE_WAY", None, "기사님이 가는 중이라고 했어요.")])
def test_button_answer_needs_no_ai(api, ride, ai, purpose, choice, accepted, summary):  # noqa: F811
    x = ride()
    request_id = ask(api, x, purpose=purpose)
    assert answer(api, x, request_id, sound=None, choice=choice)["summary"] == summary
    result = seen(api, x, request_id)["result"]
    assert (result["summary"], result["is_wait_accepted"], ai.asked) == (summary, accepted, [])


def test_time_limit(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    age(api, request_id, 125)
    assert waiting(api, x) == []
    answer(api, x, request_id, 409, "CONTACT_ALREADY_ENDED")
    assert (seen(api, x, request_id)["status"], ai.asked) == ("CONNECTING", [])
    age(api, request_id, 155)
    late = seen(api, x, request_id)
    assert (late["status"], late["result"]["summary"]) == ("NO_ANSWER", None)
    again = ask(api, x)
    age(api, again, 155)
    ask(api, x)


def test_answer_in_time_is_kept_when_ai_is_slow(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)

    async def slow(*_):
        age(api, request_id, 140)
        return voice.Answer(**CLEAR)
    monkeypatch.setattr(voice, "summarize", slow)
    assert answer(api, x, request_id)["status"] == "COMPLETED"


def move(api, x):
    api.sql("update trip_parties set left_at = now() where trip_id = %s", x.trip.id)
    driver = make_shift(api)
    assign(api, x.call, driver)
    return driver


def test_new_driver_cannot_see_or_answer_old_question(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    answer(api, x, request_id, 403, "NOT_ASSIGNED_DRIVER", driver=make_shift(api))
    new = move(api, x)
    assert waiting(api, x, new) == []
    waiting(api, x, x.driver, 403, "NOT_ASSIGNED_DRIVER")
    answer(api, x, request_id, 404, "CONTACT_REQUEST_NOT_FOUND", driver=new)
    answer(api, x, "cta_none", 404, "CONTACT_REQUEST_NOT_FOUND")
    assert ai.asked == []


def test_answer_is_dropped_when_driver_changes_meanwhile(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)

    async def moving(*_):
        move(api, x)
        return voice.Answer(**CLEAR)
    monkeypatch.setattr(voice, "summarize", moving)
    answer(api, x, request_id, 403, "NOT_ASSIGNED_DRIVER")
    assert api.sql("select status, result from contact_attempts where request_id = %s", request_id) == [("CONNECTING", None)]


def test_ai_failure_can_be_retried_at_once(api, ride, ai):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)
    ai.answers = [voice.Unavailable(), CLEAR]
    answer(api, x, request_id, 503, "VOICE_UNAVAILABLE")
    assert waiting(api, x)[0]["turn"] == 1
    assert answer(api, x, request_id)["status"] == "COMPLETED"


def test_slow_ai_is_stopped(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import contacts, voice
    x = ride()
    request_id = ask(api, x)

    async def stuck(*_):
        import asyncio
        await asyncio.sleep(5)
    monkeypatch.setattr(voice, "summarize", stuck)
    monkeypatch.setattr(contacts, "AI_SECONDS", 0.1)
    answer(api, x, request_id, 503, "VOICE_UNAVAILABLE")


def test_ended_question_does_not_come_back(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import contacts
    x = ride()
    request_id = ask(api, x)
    check = contacts._question

    async def ended_after_check(conn, *args):
        found = await check(conn, *args)
        if ai.asked:
            api.sql("update contact_attempts set status = 'NO_ANSWER', ended_at = now() where request_id = %s", request_id)
        return found
    monkeypatch.setattr(contacts, "_question", ended_after_check)
    answer(api, x, request_id, 409, "CONTACT_ALREADY_ENDED")
    assert seen(api, x, request_id)["status"] == "NO_ANSWER"


def test_two_answers_at_once_use_ai_once(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)
    started, go = Event(), Event()
    calls = []

    async def held(*_):
        import asyncio
        calls.append(1)
        started.set()
        await asyncio.to_thread(go.wait, 10)
        return voice.Answer(**CLEAR)
    monkeypatch.setattr(voice, "summarize", held)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(answer, api, x, request_id)
        assert started.wait(10)
        try:
            answer(api, x, request_id, 409, "ANSWER_IN_PROGRESS")
        finally:
            go.set()
        assert first.result(10)["status"] == "COMPLETED"
    assert calls == [1]


@pytest.mark.parametrize("change", [
    {"heard": "010-1234-5678로 전화하세요"}, {"summary": "공일공 일이삼사 오육칠팔이에요"},
    {"is_clear": False, "follow_up_question": "공일공일이삼사오육칠팔 맞나요?"}])
def test_contact_in_answer_is_hidden(api, ride, ai, change):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    ai.answers = [{**CLEAR, **change}]
    done = answer(api, x, request_id)
    assert (done["status"], done["summary"], done["follow_up_question"]) == ("COMPLETED", "연락처가 들어 있어 전하지 못했어요.", None)
    assert seen(api, x, request_id)["result"]["summary"] == "연락처가 들어 있어 전하지 못했어요."
    assert api.sql("select follow_up_question from contact_attempts where request_id = %s", request_id) == [(None,)]


@pytest.mark.parametrize("form", [
    {"sound": None}, {"choice": "AT_PICKUP"}, {"sound": None, "choice": "WAIT"}, {"sound": None, "choice": "NOPE"}, {"turn": "3"}, {"turn": ""},
    {"sample_rate": "7999"}, {"sample_rate": "32001"}, {"sample_rate": "x"}, {"sound": b""}, {"sound": b"\x00" * 3},
    {"sound": b"\x00" * (16000 * 2 * 15 + 2)}, {"sound": b"\x00" * 1_000_000, "sample_rate": "32000"}])
def test_bad_answer_is_refused(api, ride, ai, form):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    answer(api, x, request_id, 400, "INVALID_REQUEST", **form)
    assert ai.asked == [] and waiting(api, x)[0]["turn"] == 1


def test_longest_answer_is_accepted(api, ride, ai):  # noqa: F811
    x = ride()
    answer(api, x, ask(api, x), sound=b"\x00" * (32000 * 2 * 15), sample_rate="32000")


@pytest.mark.parametrize("text,found", [
    ("공일공 일이삼사 오육칠팔입니다", True), ("공일공 일이삼사 오육칠팔이에요", True), ("공일공일이삼사오육칠팔이고요", True),
    ("영일영, 이삼사오, 육칠팔구", True), ("공이 일이삼사 오육칠팔", True), ("010 일이삼사 5678이에요", True),
    ("공일공에 일이삼사에 오육칠팔", True), ("공일공 일이삼사 다시 오육칠팔", True),
    ("3번 표지판 앞이에요", False), ("일이 분만 기다려 주세요", False), ("이삼 분 뒤에 도착해요", False), ("사거리 오른쪽 이 층 주차장이요", False),
    ("서울 32바 4829 이에요", False), ("이일이 끝나면 오 분 뒤 가요", False), ("오후 10시 20분에 3번 출구요", False),
    ("공일공에 일 이 삼 사에 오 육 칠 팔", True), ("공영주차장 123번 칸에 4567번 차가 있어요", False),
    ("제 번호는 공일공 하나둘삼사 오육칠팔입니다", True), ("공하나공 하나 둘 셋 넷 다섯 여섯 일곱 여덟이에요", True),
    ("하나 둘 셋 세고 넷째 줄로 오세요", False), ("영일공원 1번 출구에 여섯 명이 있고 둘은 서 있어요", False),
    ("공이에 일이삼사에 오육칠팔", True), ("공삼일에 일이삼사에 오육칠팔", True), ("공일공 일이삼사 그리고 오육칠팔", True),
    ("제 번호가 공일공이고요 중간은 일이삼사 끝은 오육칠팔입니다", True), ("공일공이고 가운데는 일이삼사 뒤는 오육칠팔이에요", True),
    ("제 연락처는 공일공 일 이 삼 사 오 육 칠 팔", True), ("010 구역 이쪽 일층 사거리 오른쪽 이층이에요", False),
    ("010번 출구 앞이에요. 이쪽 사거리에서 오른쪽으로 오시면 돼요", False), ("영일공원 사거리에서 오른쪽으로 오시면 2번 출구가 보여요", False),
    ("영일공원 1번 출구와 2번 출구 사이에 오세요", False),
    ("공원 이쪽 사거리에서 오른쪽 이층 일번 출구 사이 오 분이요", False),
    ("제 번호는 일이삼사 오육칠팔이요", True), ("뒷자리 일 이 삼 사 오 육 칠 팔이에요", True), ("이육이사 하나둘셋넷이요", True),
    ("일이삼사-오육칠팔이요", True), ("일 이 삼 사 오육칠팔이요", True), ("일이삼사 오 육 칠 팔이요", True), ("일이 삼사-오육 칠팔이요", True), ("1234 오육칠팔이요", True), ("주소는 1234-567이에요", False), ("1234 567이요", False),
    ("3417, 3318번 버스 정류장 앞이요", False), ("10 20 30 40번 기둥 가운데 30번이요", False), ("2026.12.27 행사장 앞이요", False),
    ("차 번호 4829 사이드미러 접힌 차요", False)])
def test_spoken_phone_number(text, found):
    from boarding.privacy import has_contact
    assert has_contact(text) is found


def sent(api, call_id):
    return api.sql("select entity_kind, payload from outbox where event_type = 'contact.updated' and payload->>'call_id' = %s order by outbox_id", call_id)


def test_both_apps_are_told_at_once(api, ride, ai):  # noqa: F811
    x = ride()
    ai.answers = [UNCLEAR, CLEAR]
    request_id = ask(api, x)
    told = {"call_id": x.call.id, "request_id": request_id}
    assert sent(api, x.call.id) == [("SHIFT", told)]
    answer(api, x, request_id)
    answer(api, x, request_id, turn="2")
    assert sent(api, x.call.id) == [("SHIFT", told), ("CONTACT", told), ("CONTACT", told)]


def test_only_the_asker_is_told_of_the_answer(api, ride, ai):  # noqa: F811
    from realtime import READERS
    x = ride(2)
    request_id = ask(api, x)
    answer(api, x, request_id)
    [key] = {k for k, in api.sql("select entity_key from outbox where entity_kind = 'CONTACT' and payload->>'request_id' = %s", request_id)}
    app, readers = READERS["CONTACT"]
    assert (app, api.sql(readers, key)) == ("customer", [(x.people[0].id,)])


def test_nobody_is_told_when_ai_is_off(api, ride):  # noqa: F811
    x = ride()
    ask(api, x)
    assert sent(api, x.call.id) == []


def test_next_question_carries_earlier_talk(api, ride, ai):  # noqa: F811
    x, other = ride(), ride()
    ai.answers = [CLEAR] * 6
    answer(api, other, ask(api, other))
    for n in range(4):
        answer(api, x, ask(api, x, message=f"{n}번째 질문이에요"))
    answer(api, x, ask(api, x, message="그 앞에 은행이 있나요?"))
    assert ai.asked[1][4] == []
    assert ai.asked[-1][4] == [{"승객": f"{n}번째 질문이에요", "기사": CLEAR["summary"]} for n in (1, 2, 3)]


@contextmanager
def live(api, request_id, driver, turn=1, sample_rate=16000, **more):
    with api.client.websocket_connect(f"/api/v1/driver/contact-requests/{request_id}/voice") as ws:
        ws.send_json({"type": "start", "data": {"access_token": driver.token, "turn": turn, "sample_rate": sample_rate, **more}})
        yield ws


def speak(api, request_id, driver, *pieces, **start):
    with live(api, request_id, driver, **start) as ws:
        for piece in pieces:
            ws.send_bytes(piece)
        ws.send_json({"type": "end"})
        return ws.receive_json()


def test_voice_is_heard_while_driver_speaks(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)
    first, got = Event(), []

    async def hear(pieces, _):
        async for piece in pieces:
            got.append(piece)
            first.set()
        return HEARD
    monkeypatch.setattr(voice, "hear", hear)
    with live(api, request_id, x.driver) as ws:
        ws.send_bytes(b"\x01\x00")
        assert first.wait(10) and got == [b"\x01\x00"]
        ws.send_bytes(b"\x02\x00")
        ws.send_json({"type": "end"})
        assert ws.receive_json() == {"type": "answer", "data": {
            "request_id": request_id, "status": "COMPLETED", "summary": CLEAR["summary"], "follow_up_question": None,
            "speech_text": "승객에게 이렇게 전했어요. 3번 표지판 앞에 있어요."}}
    assert got == [b"\x01\x00", b"\x02\x00"] and ai.asked == [(HEARD, "FIND_VEHICLE", ASK["message"], None, [])]
    assert seen(api, x, request_id)["status"] == "COMPLETED"


def test_voice_started_in_time_is_not_late(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id, started = ask(api, x), Event()

    async def hear(pieces, _):
        async for _ in pieces:
            started.set()
        return HEARD
    monkeypatch.setattr(voice, "hear", hear)
    with live(api, request_id, x.driver) as ws:
        ws.send_bytes(SOUND)
        assert started.wait(10)
        age(api, request_id, 121)
        ws.send_json({"type": "end"})
        assert ws.receive_json()["data"].get("status") == "COMPLETED"


def test_leaving_while_speaking_sends_nothing(api, ride, ai, redis_):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    with live(api, request_id, x.driver) as ws:
        ws.send_bytes(SOUND)
        assert ai.started.wait(10)
        ws.close()
        for _ in range(100):
            if not redis_.exists(f"voice:live:{x.driver.id}"):
                break
            sleep(0.05)
    assert (ai.asked, waiting(api, x)[0]["turn"]) == ([], 1)
    assert speak(api, request_id, x.driver, SOUND)["data"]["status"] == "COMPLETED"


@pytest.mark.parametrize("pieces", [[], [b""], [b"\x00" * 3], [b"\x00" * 32000] * 16])
def test_bad_live_sound_keeps_the_question(api, ride, monkeypatch, pieces):  # noqa: F811
    from boarding import voice
    monkeypatch.setattr(voice, "FAKE", True)
    x = ride()
    request_id = ask(api, x)
    said = speak(api, request_id, x.driver, *pieces)
    assert (said["type"], said["data"]["code"]) == ("error", "VOICE_UNAVAILABLE")
    assert waiting(api, x)[0]["turn"] == 1


def test_live_voice_follows_the_same_rules(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)

    def refused(driver, code, **start):
        said = speak(api, request_id, driver, SOUND, **start)
        assert (said["type"], said["data"]["code"]) == ("error", code)
    refused(make_shift(api), "NOT_ASSIGNED_DRIVER")
    refused(x.driver, "CONTACT_ALREADY_ENDED", turn=2)
    age(api, request_id, 125)
    refused(x.driver, "CONTACT_ALREADY_ENDED")
    assert (ai.sounds, ai.asked) == ([], [])


def test_one_live_voice_at_a_time(api, ride, ai, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    request_id = ask(api, x)
    hear, started = ai.hear, Event()

    async def held(pieces, sample_rate):
        started.set()
        return await hear(pieces, sample_rate)
    monkeypatch.setattr(voice, "hear", held)
    with live(api, request_id, x.driver):
        assert started.wait(10)
        assert speak(api, request_id, x.driver, SOUND)["data"]["code"] == "ANSWER_IN_PROGRESS"
        assert answer(api, x, request_id)["status"] == "COMPLETED"


def test_hands_free_answer_waits_for_the_app(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    ai.stop_after = 1
    with live(api, request_id, x.driver, is_auto=True) as ws:
        ws.send_bytes(SOUND)
        assert ws.receive_json() == {"type": "heard"}
        assert (ai.asked, seen(api, x, request_id)["status"]) == ([], "CONNECTING")
        ws.send_bytes(SOUND)
        ws.send_json({"type": "end"})
        assert ws.receive_json()["data"]["status"] == "COMPLETED"
    assert ai.sounds == [(SOUND, 16000)]


@pytest.mark.parametrize("leaves", [True, False])
def test_hands_free_answer_is_dropped_without_the_app(api, ride, ai, monkeypatch, leaves):  # noqa: F811
    from boarding import router
    monkeypatch.setattr(router, "CONFIRM_SECONDS", 0.2)
    x = ride()
    request_id = ask(api, x)
    ai.stop_after = 1
    with live(api, request_id, x.driver, is_auto=True) as ws:
        ws.send_bytes(SOUND)
        assert ws.receive_json() == {"type": "heard"}
        if not leaves:
            assert ws.receive_json()["data"]["code"] == "VOICE_UNAVAILABLE"
    assert (ai.asked, waiting(api, x)[0]["turn"]) == ([], 1)
    ai.stop_after = None
    assert speak(api, request_id, x.driver, SOUND)["data"]["status"] == "COMPLETED"


def test_broken_confirmation_is_refused(api, ride, ai):  # noqa: F811
    from starlette.websockets import WebSocketDisconnect
    x = ride()
    request_id = ask(api, x)
    ai.stop_after = 1
    with live(api, request_id, x.driver, is_auto=True) as ws:
        ws.send_bytes(SOUND)
        assert ws.receive_json() == {"type": "heard"}
        ws.send_text("{")
        assert ws.receive_json()["data"]["code"] == "INVALID_REQUEST"
    assert (ai.asked, waiting(api, x)[0]["turn"]) == ([], 1)


def test_second_silence_ends_without_answer(api, ride, monkeypatch):  # noqa: F811
    from boarding import voice
    monkeypatch.setattr(voice, "FAKE", True)
    x = ride()
    request_id = ask(api, x)

    def silent(turn):
        with live(api, request_id, x.driver, turn=turn, is_auto=True) as ws:
            ws.send_bytes(bytes(3200))
            ws.send_json({"type": "end"})
            assert ws.receive_json() == {"type": "heard"}
            return ws.receive_json()["data"]
    assert (silent(1)["status"], waiting(api, x)[0]["turn"]) == ("IN_CALL", 2)
    assert silent(2) == {"request_id": request_id, "status": "NO_ANSWER", "summary": None, "follow_up_question": None,
                         "speech_text": "답을 못 들었다고 승객에게 전했어요."}
    done = seen(api, x, request_id)
    assert (done["status"], done["result"]["summary"]) == ("NO_ANSWER", None) and done["result"]["ended_at"].endswith("Z")
    assert waiting(api, x) == []
    ask(api, x)


def every(api, driver):
    return api("GET", "/driver/contact-requests", driver.token)["items"]


def test_driver_sees_every_waiting_question(api, ride, ai):  # noqa: F811
    x, other = ride(), ride()
    first, second = ask(api, x), ask(api, other)
    assert every(api, x.driver) == waiting(api, x) and [q["request_id"] for q in every(api, x.driver)] == [first]
    api.sql("update trip_parties set trip_id = %s where call_id = %s", x.trip.id, other.call.id)
    assert [(q["request_id"], q["call_id"]) for q in every(api, x.driver)] == [(first, x.call.id), (second, other.call.id)]
    assert every(api, other.driver) == []
    age(api, first, 121)
    assert [q["request_id"] for q in every(api, x.driver)] == [second]
    api("GET", "/driver/contact-requests", x.people[0].token, 401, "UNAUTHORIZED")


def test_question_goes_away_once_the_asker_is_on_board(api, ride, ai):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    board(api, x, [x.people[1]])
    assert len(waiting(api, x)) == len(every(api, x.driver)) == 1
    api.sql("update trip_passengers set status = 'BOARDED' where ride_id = (select ride_id from meet_sessions join contact_attempts"
            " using (session_id) where request_id = %s)", request_id)
    assert waiting(api, x) == every(api, x.driver) == []
    answer(api, x, request_id, 409, "CONTACT_ALREADY_ENDED")


def test_boarded_asker_does_not_block_the_others(api, ride, ai):  # noqa: F811
    x = ride()
    ask(api, x)
    board(api, x, [x.people[0]])
    asked = api("POST", f"/customer/calls/{x.call.id}/contact-requests", x.people[1].token, 202, json=ASK, headers=key())
    assert [q["request_id"] for q in every(api, x.driver)] == [asked["request_id"]]


@pytest.mark.parametrize("north,words", [
    (0, "승객은 승차장 근처예요."), (29, "승객은 승차장 근처예요."), (30, "승객은 승차장 근처예요."), (84, "승객은 승차장에서 약 80미터 떨어져 있어요."),
    (497, "승객은 승차장에서 약 500미터 떨어져 있어요."), (700, "승객은 승차장에서 500미터 넘게 떨어져 있어요.")])
def test_question_carries_where_the_asker_is(api, ride, ai, north, words):  # noqa: F811
    x = ride()
    [[lng, lat]] = api.sql("select st_x(p::geometry), st_y(p::geometry) from (select st_project(z.location, %s, 0) p from trips t"
                           " join reservations r on r.proposal_id = t.final_proposal_id join bays using (bay_id) join zones z using (zone_id)"
                           " where t.shift_id = %s) found", north, x.driver.shift)
    ask(api, x, confirmed_location={"lat": lat, "lng": lng})
    [item] = every(api, x.driver)
    assert item["location_message"] == words
    assert item["location"] == {"lat": pytest.approx(lat), "lng": pytest.approx(lng)}


@pytest.mark.parametrize("first", ["x", [], {"type": "start"}, {"type": "start", "data": {"access_token": "abc", "turn": 1, "sample_rate": 16000}}])
def test_live_voice_needs_login(api, first):
    from starlette.websockets import WebSocketDisconnect
    with api.client.websocket_connect("/api/v1/driver/contact-requests/cta_none/voice") as ws:
        ws.send_json(first)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4401


def test_passenger_cannot_use_live_voice(api, ride, ai):  # noqa: F811
    from starlette.websockets import WebSocketDisconnect
    x = ride()
    with live(api, ask(api, x), x.people[0]) as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_json()
    assert e.value.code == 4401


class Bedrock:
    def __init__(self, content):
        self.content, self.asked = content, []

    def converse(self, **request):
        self.asked.append(request)
        return {"output": {"message": {"content": self.content}}}


@pytest.fixture
def aws(monkeypatch):
    from boarding import voice
    monkeypatch.setattr(voice, "FAKE", False)
    monkeypatch.setattr(voice, "MODEL", "test-model")

    def use(heard="3번 표지판 앞이요", content=None, **report):
        async def hear(pieces, sample_rate):
            if isinstance(heard, Exception):
                raise heard
            return heard
        bedrock = Bedrock([{"toolUse": {"input": {"quote": "3번 표지판 앞이요", "is_clear": True, "summary": "기사님이 3번 표지판 앞에 있다고 했어요.", **report}}}] if content is None else content)
        monkeypatch.setattr(voice, "_hear", hear)
        monkeypatch.setattr(voice, "_bedrock", lambda: bedrock)
        return bedrock
    return use


def understand(purpose="FIND_VEHICLE", follow_up=None, before=()):
    from boarding import voice

    async def run():
        return await voice.summarize(await voice.hear(voice.cut(SOUND, 16000), 16000), purpose, "어디에 계신가요?", follow_up, list(before))
    return asyncio.run(run())


def test_ask_landmark_only_for_first_vague_location(aws, monkeypatch):
    monkeypatch.setenv("MOATA_SUMO", "1")
    from boarding import voice

    bedrock = aws()
    answer = asyncio.run(voice.summarize("승차장에 있어요.", "FIND_VEHICLE", "어디세요?", None, []))
    assert not answer.is_clear and answer.follow_up_question == "앞에 무엇이 보이나요?"
    assert not bedrock.asked
    assert understand(follow_up=answer.follow_up_question).is_clear


def test_ai_summary(aws):
    bedrock = aws()
    done = understand(follow_up="한 번만 더 말씀해 주세요.")
    assert (done.heard, done.is_clear, done.summary, done.follow_up_question) == (
        "3번 표지판 앞이요", True, "기사님이 3번 표지판 앞에 있다고 했어요.", None)
    said = bedrock.asked[0]["messages"][0]["content"][0]["text"]
    assert all(part in said for part in ("어디에 계신가요?", "한 번만 더 말씀해 주세요.", "3번 표지판 앞이요"))
    assert bedrock.asked[0]["modelId"] == "test-model"


def test_earlier_talk_reaches_the_model_only_when_there_is_one(aws):
    bedrock = aws()
    understand()
    understand(before=[{"승객": "어디에 계신가요?", "기사": "기사님이 은행 앞에 있다고 했어요."}])
    first, second = ((asked["system"][0]["text"], asked["messages"][0]["content"][0]["text"]) for asked in bedrock.asked)
    assert "앞 대화" not in first[0] + first[1]
    assert "앞 대화" in second[0] and "은행 앞" in second[1]


@pytest.mark.parametrize("purpose,asks_wait", [("ASK_TO_WAIT", True), ("FIND_VEHICLE", False), ("ROAD_BLOCKED", False)])
def test_ai_is_asked_about_waiting_only_when_needed(aws, purpose, asks_wait):
    bedrock = aws()
    understand(purpose)
    asked = bedrock.asked[0]
    fields = asked["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["properties"]
    assert ("is_wait_accepted" in fields, "is_wait_accepted" in asked["system"][0]["text"]) == (asks_wait, asks_wait)


@pytest.mark.parametrize("purpose,said,kept", [
    ("ASK_TO_WAIT", True, True), ("ASK_TO_WAIT", False, False), ("ASK_TO_WAIT", None, None), ("FIND_VEHICLE", True, None), ("ROAD_BLOCKED", False, None)])
def test_wait_is_kept_only_when_asked_to_wait(aws, purpose, said, kept):
    aws(is_wait_accepted=said)
    assert understand(purpose).is_wait_accepted is kept


@pytest.mark.parametrize("report", [{"is_clear": False}, {"quote": " "}, {"quote": "5번 표지판 앞이요"}, {"summary": ""}, {"summary": "가" * 201}])
@pytest.mark.parametrize("purpose,again", [
    ("ASK_TO_WAIT", "죄송해요, 잘 못 들었어요. 기다려 주실 수 있으세요?"), ("ROAD_BLOCKED", "죄송해요, 잘 못 들었어요. 지금 어디에 계세요?")])
def test_unclear_answer_uses_fixed_question(aws, report, purpose, again):
    aws(**report)
    done = understand(purpose)
    assert (done.is_clear, done.summary, done.is_wait_accepted, done.follow_up_question) == (False, None, None, again)


def test_short_report_without_quote_is_unclear(aws):
    aws(content=[{"toolUse": {"input": {"is_clear": False}}}])
    assert understand().is_clear is False


def test_long_summary_is_kept(aws):
    aws(summary="가" * 200)
    assert understand().summary == "가" * 200


@pytest.mark.parametrize("heard", ["", "010-1234-5678로 전화 주세요", "공일공 일이삼사 오육칠팔이요"])
def test_silence_and_contact_do_not_reach_the_model(aws, heard):
    bedrock = aws(heard)
    done = understand()
    assert (done.heard, done.is_clear, bedrock.asked) == (heard, False, [])


@pytest.mark.parametrize("change", [
    {"heard": RuntimeError("끊김")}, {"content": [{"text": "네"}]}, {"content": []}, {"is_clear": None}, {"summary": "앞\x00뒤"}, {"is_wait_accepted": "글쎄요"}])
def test_broken_ai_is_unavailable(aws, change):
    from boarding import voice
    aws(**change)
    with pytest.raises(voice.Unavailable):
        understand("ASK_TO_WAIT")


def test_question_is_open_only_when_ai_is_on(api, ride, aws, monkeypatch):  # noqa: F811
    from boarding import voice
    x = ride()
    aws(is_wait_accepted=True)
    request_id = ask(api, x, purpose="ASK_TO_WAIT")
    assert seen(api, x, request_id)["status"] == "CONNECTING"
    answer(api, x, request_id)
    assert seen(api, x, request_id)["result"]["is_wait_accepted"] is True
    monkeypatch.setattr(voice, "MODEL", "")
    assert seen(api, x, ask(api, x))["status"] == "FAILED"


@pytest.fixture
def transcribe(monkeypatch):
    import aws_sdk_transcribe_streaming as sdk
    from aws_sdk_transcribe_streaming.models import TranscriptResultStreamTranscriptEvent
    from boarding import voice
    monkeypatch.setattr(voice, "_session", lambda: SimpleNamespace(get_credentials=lambda: SimpleNamespace(
        get_frozen_credentials=lambda: SimpleNamespace(access_key="a", secret_key="b", token="c"))))
    used = []

    def use(*words):
        items = [SimpleNamespace(content=content, confidence=confidence) for content, confidence in words]
        found = SimpleNamespace(is_partial=False, alternatives=[SimpleNamespace(transcript=" ".join(w[0] for w in words), items=items)])
        event = TranscriptResultStreamTranscriptEvent(value=SimpleNamespace(transcript=SimpleNamespace(results=[found])))

        async def events():
            yield event

        async def nothing(*_):
            pass

        async def output():
            return None, events()

        async def start(**_):
            return SimpleNamespace(input_stream=SimpleNamespace(send=nothing, close=nothing), await_output=output)

        def client(transport, **_):
            used.append(transport)
            return SimpleNamespace(start_stream_transcription=start)
        monkeypatch.setattr(sdk, "AsyncTranscribeStreamingClient", client)
        return used
    return use


def test_each_recording_uses_its_own_connection(transcribe):
    from boarding import voice
    used = transcribe(("네", 0.9), (".", None))

    async def twice():
        return [await voice._hear(voice.cut(SOUND, 16000), 16000) for _ in range(2)]
    assert asyncio.run(twice()) == ["네 .", "네 ."]
    assert used[0] is not used[1] and all(transport._closed for transport in used)


@pytest.mark.parametrize("words,heard", [
    ([("굽는", 0.04), ("앞에", 0.44), (".", None)], ""), ([("비상금", 0.16), ("앞에", 0.9), (".", None)], "비상금 앞에 ."), ([("네", None)], "네")])
def test_badly_heard_answer_is_dropped(transcribe, words, heard):
    from boarding import voice
    transcribe(*words)
    assert asyncio.run(voice._hear(voice.cut(SOUND, 16000), 16000)) == heard


class Transcribe:
    def __init__(self, events=(), stays=True):
        self.events, self.stays, self.got, self.done = events, stays, [], asyncio.Event()
        self.input_stream = self

    async def start_stream_transcription(self, **_):
        return self

    async def send(self, event):
        self.got.append(event.value.audio_chunk)

    async def close(self):
        self.done.set()

    async def await_output(self):
        return None, self.read()

    async def read(self):
        for event in self.events:
            if isinstance(event, Exception):
                raise event
            yield event
        if self.stays:
            await self.done.wait()


@pytest.fixture
def stream(monkeypatch):
    import aws_sdk_transcribe_streaming as sdk
    from contextlib import nullcontext

    from boarding import voice
    keys = SimpleNamespace(get_frozen_credentials=lambda: SimpleNamespace(access_key="a", secret_key="b", token=None))
    monkeypatch.setattr(voice, "FAKE", False)
    monkeypatch.setattr(voice, "_session", lambda: SimpleNamespace(get_credentials=lambda: keys))
    monkeypatch.setattr(voice, "_transport", nullcontext)

    def use(**how):
        made = Transcribe(**how)
        monkeypatch.setattr(sdk, "AsyncTranscribeStreamingClient", lambda **_: made)
        return made
    return use


def heard_event(words, is_partial=False):
    from aws_sdk_transcribe_streaming import models as m
    return m.TranscriptResultStreamTranscriptEvent(value=m.TranscriptEvent(transcript=m.Transcript(results=[
        m.Result(is_partial=is_partial, alternatives=[m.Alternative(transcript=words)])])))


async def sound(*pieces, pause=0.0, end=None):
    for piece in pieces:
        await asyncio.sleep(pause)
        yield piece
    if end:
        raise end


def test_whole_answer_is_heard(stream):
    from boarding import voice
    made = stream(events=[heard_event("은행"), heard_event("앞이요")])
    assert asyncio.run(voice.hear(sound(b"\x01\x00", b"\x02\x00"), 16000)) == "은행 앞이요"
    assert made.got == [b"\x01\x00", b"\x02\x00"]


def test_answer_cut_by_transcribe_is_not_used(stream):
    from boarding import voice
    stream(events=[heard_event("기다리기")], stays=False)

    async def run():
        async with asyncio.timeout(2):
            await voice.hear(sound(*[b"\x01\x00"] * 100, pause=0.1), 16000)
    with pytest.raises(voice.Unavailable):
        asyncio.run(run())


def test_log_tells_why_hearing_failed_without_the_words(stream, caplog):
    from starlette.websockets import WebSocketDisconnect

    from boarding import voice
    broken = OSError("은행 앞")
    broken.__cause__ = ValueError("은행 앞")

    def why(events, end):
        caplog.clear()
        stream(events=events)
        with pytest.raises(voice.Unavailable):
            asyncio.run(voice.hear(sound(b"\x01\x00", end=end), 16000))
        assert "은행" not in caplog.text
        return caplog.messages
    assert why([heard_event("은행 앞")], WebSocketDisconnect(1001)) == ["AI 음성 처리 실패: ExceptionGroup(WebSocketDisconnect)"]
    assert why([broken], None) == ["AI 음성 처리 실패: ExceptionGroup(OSError(ValueError))"]


LOUD, QUIET = b"\xff\x7f" * 1600, bytes(3200)


def listen(monkeypatch, *steps):
    from boarding import voice
    now = [0.0]
    monkeypatch.setattr(voice, "monotonic", lambda: now[0])

    async def pieces():
        for step in steps:
            wait, piece = step if isinstance(step, tuple) else (0.1, step)
            now[0] += wait
            yield piece
    ear = voice.Ear(pieces(), 16000)

    async def run():
        used = 0
        async for piece in ear:
            used += 1
            if piece == LOUD:
                ear.found(str(used), True)
        return used
    return asyncio.run(run())


@pytest.mark.parametrize("steps,used", [
    ([LOUD] * 3 + [QUIET] * 30, 3 + 12), ([QUIET] * 90, 60), ([LOUD] + [QUIET] * 10 + [LOUD] + [QUIET] * 30, 12 + 12),
    ([LOUD] * 200, 140), ([LOUD] * 5, 5), ([LOUD] + [(1, QUIET * 10)] * 20, 3)])
def test_talk_ends_by_itself(monkeypatch, steps, used):
    assert abs(listen(monkeypatch, *steps) - used) <= 1


def test_slow_network_is_not_silence(monkeypatch):
    stuck = [LOUD] * 3 + [(5, QUIET)] + [(0, QUIET)] * 30 + [(0, LOUD)] + [QUIET] * 30
    assert abs(listen(monkeypatch, *stuck) - (3 + 31 + 1 + 12)) <= 1


def test_new_words_keep_the_ear_open(transcribe):
    from boarding import voice
    transcribe(("네", 0.9))
    ear = voice.Ear(voice.cut(SOUND, 16000), 16000)
    assert asyncio.run(voice._hear(ear, 16000)) == "네"
    assert ear.words == ("네", False)


WAIT, FIND, BLOCKED = (
    ("ASK_TO_WAIT", "승차 지점으로 가고 있어요. 조금만 기다려 주실 수 있나요?"),
    ("FIND_VEHICLE", "승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?"),
    ("ROAD_BLOCKED", "가는 길이 막혀서 돌아가고 있어요. 차량이 계신 곳을 알려 주세요."))


@pytest.mark.parametrize("usual,meters,words", [
    (WAIT, 20, "기사님, 승객이 거의 다 왔대요. 조금만 기다려 주실 수 있으세요?"),
    (WAIT, None, "기사님, 승객이 지금 오고 있대요. 조금만 기다려 주실 수 있으세요?"),
    (WAIT, 84, "기사님, 승객이 지금 오고 있대요. 승차장에서 80미터쯤 떨어져 있대요. 조금만 기다려 주실 수 있으세요?"),
    (WAIT, 700, "기사님, 승객이 지금 오고 있대요. 승차장에서 500미터 넘게 떨어져 있대요. 조금만 기다려 주실 수 있으세요?"),
    (FIND, 0, "기사님, 승객이 차를 못 찾고 있어요. 지금 어디에 계세요?"),
    (BLOCKED, None, "기사님, 승객이 길이 막혀서 다른 길로 오고 있대요. 지금 어디에 계세요?"),
    (("ASK_TO_WAIT", "{who} 2분만요"), 20, "기사님, 승객이 전할 말이 있대요. {who} 2분만요")])
def test_question_words(usual, meters, words):
    from boarding import words as said
    asked = SimpleNamespace(turn=1, follow_up_question=None, purpose=usual[0], message=usual[1], meters=meters, call_id="a", last_call_id=None)
    assert said.question(asked) == words
    asked.last_call_id = "a"
    assert said.question(asked) == words
    asked.last_call_id = "b"
    assert said.question(asked) == words.replace("승객이", "다른 승객이", 1)
    asked.turn, asked.follow_up_question = 2, "한 번만 더요."
    assert said.question(asked) == "한 번만 더요."


@pytest.mark.parametrize("summary,words", [
    ("기사님이 3분 기다리겠다고 했어요.", "네, 3분 기다리겠다고 전했어요."),
    ("기사님의 답을 정확히 알아듣지 못했어요.", "승객에게 이렇게 전했어요. 기사님의 답을 정확히 알아듣지 못했어요."),
    ("연락처가 들어 있어 전하지 못했어요.", "답에 연락처가 들어 있어서 전하지 못했어요."),
    (None, "답을 못 들었다고 승객에게 전했어요.")])
def test_told_words(summary, words):
    from boarding import words as said
    assert said.told(summary) == words


@pytest.fixture
def spoken(monkeypatch):
    from boarding import voice
    said = []
    monkeypatch.setattr(voice, "speak", lambda words, who: said.append((words, who)) or b"mp3")
    return said


def speech(api, request_id, driver, status=200, error=None, who="WOMAN"):
    return api("GET", f"/driver/contact-requests/{request_id}/speech?voice={who}", driver.token, status, error)


def test_question_and_result_are_spoken(api, ride, ai, spoken):  # noqa: F811
    x = ride()
    request_id = ask(api, x)
    assert speech(api, request_id, x.driver) == {"audio": "bXAz"}
    ai.answers = [UNCLEAR, CLEAR]
    assert answer(api, x, request_id)["speech_text"] is None
    speech(api, request_id, x.driver, who="MAN")
    done = answer(api, x, request_id, turn="2")
    speech(api, request_id, x.driver)
    assert spoken == [(f"기사님, 승객이 전할 말이 있대요. {ASK['message']}", "WOMAN"), (UNCLEAR["follow_up_question"], "MAN"), (done["speech_text"], "WOMAN")]


def test_only_the_assigned_driver_hears(api, ride, ai, spoken):  # noqa: F811
    x, other = ride(), ride()
    request_id = ask(api, x)
    speech(api, request_id, other.driver, 403, "NOT_ASSIGNED_DRIVER")
    speech(api, "cta_none", x.driver, 404, "CONTACT_REQUEST_NOT_FOUND")
    speech(api, request_id, x.people[0], 401, "UNAUTHORIZED")
    speech(api, request_id, x.driver, 400, "INVALID_REQUEST", who="ROBOT")
    age(api, request_id, 121)
    speech(api, request_id, x.driver, 409, "CONTACT_ALREADY_ENDED")
    api.sql("update contact_attempts set status = 'FAILED' where request_id = %s", request_id)
    speech(api, request_id, x.driver, 409, "CONTACT_ALREADY_ENDED")
    assert spoken == []


def test_second_passenger_is_called_another(api, ride, ai):  # noqa: F811
    x, other = ride(), ride()
    api.sql("update trip_parties set trip_id = %s where call_id = %s", x.trip.id, other.call.id)
    answer(api, x, ask(api, x))
    ask(api, x)
    ask(api, other)
    assert [q["speech_text"].split(" 전할")[0] for q in every(api, x.driver)] == ["기사님, 승객이", "기사님, 다른 승객이"]


class Polly:
    def __init__(self):
        self.asked = []

    def synthesize_speech(self, **request):
        self.asked.append(request)
        return {"AudioStream": SimpleNamespace(read=lambda: b"mp3")}


def test_polly_speaks_each_sentence_once(aws, monkeypatch):
    from boarding import voice
    polly = Polly()
    monkeypatch.setattr(voice, "_polly", lambda: polly)
    voice.speak.cache_clear()
    for who in ("WOMAN", "WOMAN", "MAN"):
        assert voice.speak("<차> & 저", who) == b"mp3"
    assert [(asked["VoiceId"], asked["Text"]) for asked in polly.asked] == [
        ("Seoyeon", '<speak><prosody rate="108%">&lt;차&gt; &amp; 저</prosody></speak>'),
        ("Hyunduk", '<speak><prosody rate="112%">&lt;차&gt; &amp; 저</prosody></speak>')]


def test_polly_tries_again_when_the_connection_is_cut(aws, monkeypatch):
    from boarding import voice
    asked = []

    class Cut(BaseHTTPRequestHandler):
        def do_POST(self):
            asked.append(self.rfile.read(int(self.headers["Content-Length"])))
            if len(asked) == 1:
                self.close_connection = True
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"mp3")

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Cut) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        for name, value in {"AWS_ENDPOINT_URL_POLLY": f"http://127.0.0.1:{server.server_port}", "AWS_ACCESS_KEY_ID": "test",
                            "AWS_SECRET_ACCESS_KEY": "test"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("AWS_PROFILE", raising=False)
        for made in (voice._session, voice._polly, voice.speak):
            made.cache_clear()
        try:
            assert voice.speak("안녕하세요", "WOMAN") == b"mp3"
        finally:
            for made in (voice._session, voice._polly, voice.speak):
                made.cache_clear()
            server.shutdown()
    assert len(asked) == 2


@pytest.mark.parametrize("broken", ["fake", "aws"])
def test_no_speech_without_aws(api, ride, ai, monkeypatch, broken):  # noqa: F811
    from boarding import voice
    voice.speak.cache_clear()
    if broken == "aws":
        monkeypatch.setattr(voice, "FAKE", False)
        monkeypatch.setattr(voice, "MODEL", "test-model")

        def fail():
            raise RuntimeError
        monkeypatch.setattr(voice, "_polly", fail)
    x = ride()
    speech(api, ask(api, x), x.driver, 503, "SPEECH_UNAVAILABLE")

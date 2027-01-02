# 수요·혼잡 예측 (E 담당)

입출력 명세는 [be-forecast.v0.1](contracts/be-forecast-v0.1.md). 코드는 `services/prediction/`에 있고, 모든 명령은 `services/`에서 실행한다.

## 두 단계

| 단계 | 언제 | 무엇을 | 자료 |
|---|---|---|---|
| 시간별 (`hourly`) | 당일 새벽 | 송파구 27개 동의 시간별 출발 인원과 택시 승차 | `예측_학습데이터_2.zip` |
| 분 단위 (`predict`) | 매분 | A·B·C 구역의 5분·10분 뒤 신규, 미탑승, 진입로 통과시간 | B가 줄 SUMO 자료 |

두 자료는 단위가 달라서(동·1시간 / 구역·1분) 시간별 자료로 분 단위 모델을 학습할 수 없다. 시간별 결과는 연습용 자료의 수요 크기에만 쓴다.

## 준비

```powershell
uv venv --python 3.12 .venv
uv pip install -r services/requirements.txt -r services/prediction/requirements.txt
.venv\Scripts\activate
cd services
```

Windows에서는 짧은 경로(예: `C:\work\MOATA`)에 둔다. 경로가 길면 설치한 라이브러리를 읽지 못할 수 있다. 예측 명령에는 `.env`가 필요 없다. `store`만 DB 주소(`DATABASE_URL`)를 쓰고, 없으면 로컬 DB를 쓴다.

## 명령

받은 자료, 모델, 결과는 `prediction/runs/`에 둔다. 커밋되지 않는다.

```powershell
# 1. 기준선 한 분 예측과 점검
python -m prediction predict --input tests/forecast_kit/inputs/b_to_e.json --as-of 2026-12-24T13:00:00Z --history tests/forecast_kit/inputs/zone_minutes.csv --passages tests/forecast_kit/inputs/entrance_passages.csv --output prediction/runs/result.json
python -m prediction check --input tests/forecast_kit/inputs/b_to_e.json --result prediction/runs/result.json

# 2. 시간별 수요 예측 (zip을 prediction/runs/data에 푼 경우)
python -m prediction hourly --data prediction/runs/data/예측_학습데이터 --tables prediction/runs/data/SUMO_택시표 --rides prediction/runs/data/모델_코드/taxi/songpa_rides_2025.csv --output prediction/runs/hourly.csv

# 3. 연습용 자료로 학습과 비교
python -m prediction practice --taxi prediction/runs/data/예측_학습데이터/songpa_taxi_predictions.csv --events prediction/runs/data/예측_학습데이터/events.csv --output prediction/runs/practice
python -m prediction train --data prediction/runs/practice --output prediction/runs/model.json
python -m prediction evaluate --data prediction/runs/practice --model prediction/runs/model.json --output prediction/runs/report.md

# 4. 모델로 예측: 1번 predict에 --model prediction/runs/model.json 을 더한다. 한 공연을 분마다 재생하려면
python -m prediction replay --data prediction/runs/practice --show-id PRACTICE-20250701 --run-id R00-0 --model prediction/runs/model.json --output prediction/runs/replay

# 5. forecasts 표에 저장 (운영자 승차장 조회가 읽는다)
python -m prediction store --result prediction/runs/result.json --zone A=zone_... --zone B=zone_... --zone C=zone_...
```

SUMO 자료가 오면 3번의 `practice`를 빼고 `--data`만 받은 폴더로 바꾼다. `evaluate`는 기본이 검증(valid)이다. `--split test`는 모델과 규칙을 고정한 뒤 한 번만 쓴다.

## 파일

| 파일 | 하는 일 |
|---|---|
| `contract.py`, `targets.py`, `baseline.py` | B가 준 코드 그대로. 형식 검사, 정답 계산, 기준선. 고치지 않는다 |
| `features.py` | 모델 입력. 학습과 예측이 같은 함수를 쓴다 |
| `dataset.py` | 학습 폴더 읽기, 공연 묶음 분할, 유효한 정답만 남기기 |
| `model.py` | 목표별 LightGBM 학습, 저장, 예측 |
| `evaluate.py` | 기준선과 비교표 |
| `predictor.py` | 한 분 예측과 보내기 전 점검 |
| `store.py` | `forecasts` 표에 저장 |
| `hourly.py` | 시간별 수요와 택시 환산 |
| `practice.py` | 연습용 가상 자료 |
| `egress.py` | 행사가 끝날 때 10분마다 나올 사람과 택시를 탈 사람. 가정값은 `Assumptions` 한곳에 있다 |
| `event_day.py` | 행사 하루에 늘어나는 택시 승차를 `hourly.py`의 모델로 구한다 |
| `scenarios.py` | 다시 재생할 지난 행사와 시간별 택시 승차 |
| `live.py` | DB의 호출을 분 자료로 바꿔 예측하고 저장. `worker_predict.py`가 1분마다 부른다 |

## 실제 행사 일정

`services`에서 마이그레이션 0024를 올린 뒤 아래 예시로 행사장을 연결한다.
잠실종합운동장과 잠실학생체육관은 기존 `venue_jamsil`을 함께 쓴다.
올림픽공원은 별도 행사장으로 만들고, 공원 안의 공연장은 회차별 홀로 구분한다.
먼저 `select event_venue_id, name from event_venues`로 잠실 행사장의 ID를 확인한다.
잠실이 다른 ID로 있으면 첫 `insert`에서 잠실 줄을 빼고 예시의 `venue_jamsil`을 그 ID로 바꾼다.

```sql
begin;
insert into event_venues (event_venue_id, name)
values ('venue_jamsil', '잠실종합운동장'), ('venue_olympic_park', '올림픽공원')
on conflict (event_venue_id) do nothing;

insert into event_venue_sources (source, external_id, event_venue_id) values
  ('KOPIS', 'FC001837', 'venue_jamsil'),
  ('KOPIS', 'FC002049', 'venue_jamsil'),
  ('KOPIS', 'FC001247', 'venue_olympic_park'),
  ('FILE', 'jamsil-baseball', 'venue_jamsil'),
  ('FILE', 'jamsil-student', 'venue_jamsil'),
  ('FILE', 'olympic-park', 'venue_olympic_park');
commit;
```

공연 정보의 출처는 예술경영지원센터 공연예술통합전산망(KOPIS)이다.
`KOPIS_API_KEY`는 로컬에서는 환경 변수로, k8s에서는 `nmm-app` 시크릿으로 준다.
`python -m prediction.event_schedule`은 한국의 오늘부터 60일간의 일정을 한 번 받는다.
`event-schedule` CronJob은 6시간마다 실행하며 앞 실행이 끝나야 다음 실행을 시작한다.
키가 없거나 한 행사장이라도 수집에 실패하면 종료 코드가 0이 아니다.

- 행사장마다 DB 세션 잠금을 한 번 시도한다. 다른 실행이 수집 중이면 기다리지 않고 그 행사장을 건너뛰고 실패로 기록한다. 나머지 행사장은 계속 수집한다.
- KOPIS 응답을 받고 회차를 계산하는 동안에는 DB 트랜잭션을 열어 두지 않는다. 회차 저장, 취소, 수집 완료 기록을 한 번의 짧은 트랜잭션으로 처리한다. 성공과 실패 모두 마지막에 잠금을 푼다.
- 시설 이름이 없거나 공백이면 목록을 요청하지 않고 해당 행사장의 수집을 중단한다. 시간 초과, 연결 끊김, HTTP 5xx는 처음 요청 뒤 최대 세 번 더 시도한다. HTTP 4xx와 잘못된 XML은 다시 요청하지 않는다.
- 같은 공연의 시작이 바뀌면 예전 회차를 취소하고 새 회차를 만든다. 취소는 조회 기간 안에 아직 시작하지 않은 KOPIS 회차에만 적용한다.
- 공연 상세의 홀 ID(`mt13id`)로 해당 시설 상세에서 홀 이름(`prfplcnm`)과 좌석 수를 찾는다. 시작이 같고 홀만 바뀌면 같은 회차의 홀과 좌석 수를 고친다.
- 목록이나 상세를 받지 못하면 그 행사장은 그대로 둔다. 요일 시각을 읽지 못한 공연은 기존 회차를 유지하고 공연 ID를 로그에 남긴다. 읽은 공연은 저장한다.
- `event_schedule_receipts`에는 전부 받은 마지막 기간을 양 끝 날짜 포함으로 기록한다. 공연이 없어도 기록한다. 수집이 불완전하면 이전 기록을 유지한다.
- 공휴일은 `HOL` 시각을 우선하고 없으면 해당 요일의 시각을 쓴다. [우주항공청 월력요항](https://www.kasa.go.kr/prog/plcyBrf/brief/kor/sub01_01_04/view.do?plcyBrfNo=431)을 기준으로 2027년까지 반영했다. 수집 기간에 새해가 들어오기 전에 `prediction/event_schedule.py`의 `HOLIDAYS`를 보충해야 한다. 모르는 해가 있으면 수집을 중단한다.

### 앞 공연일 판매 수로 관객 수 추정

6시간마다 일정 저장을 마친 뒤 KOPIS 시설별 공연통계(`prfstsPrfByFct`)에서 어제까지 끝난 회차의 판매 수를 받는다.
한국 날짜로 지난 공연일과 7일 이내에 같은 공연 ID(`source_key`의 첫 콜론 앞)와 같은 홀 ID의 회차가 남아 있고,
지난 회차와 남은 회차 모두 관객 수가 비어 있을 때만 조회한다. 한 번 수집할 때 같은 시설·날짜는 한 번만 요청한다.
외부 요청 중에는 DB 트랜잭션을 열지 않는다. 통계가 비었거나 조회에 실패하면 경고를 남기고 저장한 일정은 유지한다.

그날 그 홀의 작품이 일정과 통계 모두 한 개이고 시설명과 홀 이름이 일치할 때만 쓴다.
판매 수(`totnmrs`)를 상연 횟수(`prfdtcnt`)로 나눠 반올림한 양수를 **지난 회차**의 `event_sessions.attendance`에 저장한다.
한 작품이 하루 두 번 공연하면 두 회차에 같은 평균을 쓴다. 기존 값은 덮어쓰지 않는다.

예측에는 현장 관측, 해당 회차의 저장값, 같은 공연·홀의 7일 이내 가장 최근 앞 공연일 판매 수, 좌석 수 × 홀별 판매 비율 순으로 쓴다.
기준 시각을 정하기 전에 회차와 이전 판매 수를 함께 읽는다. 앞 공연일이나 좌석 비율로 추정한 값은 예측에만 쓰고
`estimated`에 `attendance`를 표시한다. 실제 입장 인원이나 해당 회차의 사전 판매 수를 뜻하지 않는다.

잠실종합운동장 실내체육관(`FC001837-02`)은 KOPIS 좌석 11,032석에 **48.6%**를 곱해 5,362명으로 추정한다.
2024년 1월부터 2025년 6월까지 대중음악 공연 53일 중 두 작품이 잡힌 2일을 제외한 51일을 썼다.
하루 한 회당 판매 수의 중앙값은 5,359장이며, 11,032석으로 나눈 비율을 소수 셋째 자리로 반올림했다.

### 잠실 콘서트의 5분 예측

잠실학생체육관 본관(`FC002049-01`)과 잠실종합운동장 실내체육관(`FC001837-02`)에서
공지한 콘서트(`CONCERT`) 길이가 200분 미만이면 예측할 때만 종료를 30분 늦춘다.
공지 종료가 없으면 시작 180분 뒤로 한 번만 잡는다. 현장에서 종료를 확인하면 그 시각을 쓴다.
다른 홀과 연극·서커스에는 잠실 보정을 적용하지 않는다. 올림픽공원은 기존 기준을 유지한다.

잠실 공연의 퇴장 비율(`flow.show`)은 보정한 종료 60분 전부터 120분 뒤까지 15분씩 12칸이다.
2025년 6월까지 두 체육관의 대중음악 공연 전후에 종합운동장역 승차와 행정동 유출이 평소보다
얼마나 늘었는지 비교해 골랐다. 다른 행사와 겹친 시간을 빼면 67회 중 32회의 퇴장 구간이 남는다.
평균은 종료 뒤 약 34분이고 15~30분 사이에 가장 많이 나간다.
시간별 자료로 추정한 값이라 실제 출구에서 5분마다 센 인원과는 차이가 날 수 있다.

잠실 공연으로 늘어난 5분 택시 승차 건수는 관객 수에 해당 5분의 퇴장 비율을 곱해 구한 인원에
`car_share × rides_per_100[한국 시각의 시] / 100 × scale`을 곱한 값이다.
각 칸이 시작하는 시각을 쓴다. 23시 30분에 끝나도 자정부터 나가는 사람에게는 0시 값을 쓴다.
승차 건수에 `district_share`와 `people_per_ride`를 곱해 인원으로 바꾼다.
격자별 공연 승객은 나가는 사람 수를 넘지 않는다. 평시 승객은 별도로 더한다.

세 값은 `services/prediction/taxi_demand.json`의 `taxi.show_taxi`에 있다.
평시와 야구, 공연의 총량은 행사장을 덮는 500m 세 칸(`다사124091`, `다사124092`, `다사125092`)의
2025년 월별 승차 기록에 맞췄다. 법인택시와 개인택시가 모두 들어 있는 국토교통부 자료다.
송파구 나머지 동의 월별 변화로 계절 영향을 빼고, 한 달 승차를 평소·야구·공연의 몫으로 나눴다.

| 몫 | 승차 | 한 달씩 뺀 범위 |
|---|---|---|
| 평소 하루 | 320건 | 310~331건 |
| 야구 관객 1만 명 | 189건 | 181~203건 |
| 공연 관객 1만 명 | 250건 | 221~374건 |

- 빼 둔 달을 나머지 11개월로 맞히면 월 승차와 평균 10.8% 차이 난다. 전에는 잠실2동 승차의 80%를
  행사장 몫으로 보아 평소가 하루 약 1,000건이었고, 월 승차와 134% 차이 났다.
- 공연 값은 10~12월 서커스에 크게 좌우되고 관객 수도 추정이라 범위가 넓다.
- 월 자료라 시간별 정확도는 확인하지 못했다. 시간 모양은 아래 자료에서 빌렸다.

수·목·금 21시 평시 승차에는 야구 관객이 섞여 있었다. 2025년 6월까지 행사 없는 날 잠실2동에서 차로 떠난
사람과 견줘 다른 요일보다 1.5배 넘게 높은 시각만 고친다.

재학습은 `ml/train_jamsil_shows.py`에 `--taxi-hours`로 `SUMO_택시표/시간대.csv`, `--taxi-500m`으로 국토교통부 격자별 영업통계,
`--dong-rides`로 `taxi/songpa_rides_2025.csv`를 넘긴다.
아래의 10분 단위 재생 예시와 계산 방식이 다르다.

- **차로 떠난 비율**은 2025년 6월 30일까지 잠실2동에서 야구가 없고 그 시간 또는 직전 시간에
  관객 2천 명 이상이 공연을 마친 44시간으로 구했다. 야구와 공연 종료가 없는 같은 휴일 구분·시각의
  중앙값을 각각 빼면 차 이동이 17,184명, 지하철 승차가 31,405.5명 늘었다.
  두 증가분의 합에서 차가 차지한 몫은 35.37%다. 버스와 도보는 빠져 있다.
- **시간대별 승차**는 차로 떠나는 100명당 5.0~30.5건이다. 20~21시는 8.9건, 22~23시는 14.2건,
  0~1시는 24.3건이다. 송파구 하루 평균 8.6건에 서울 전체의 2시간별 이용 패턴을 적용하고
  휴대폰 자료에서 자정을 넘긴 이동이 빠지는 점을 보정한 추정치다. 잠실 공연 현장 관측값은 없다.
- **총량 배율**은 0.78759다. 학습 공연 67회의 평균 관객 4,892.69명과 평균 종료 시각 20시 24분을
  5분 단위로 맞춘 20시 25분을 적용하면 보정 전 155.24건이다. 배율을 곱해 1만 명당 250건에 맞췄다.

시간대 표의 원자료인 [서울특별시 택시정책과의 택시 현황](https://news.seoul.go.kr/traffic/archives/307)은
2026년 1월 말 기준으로 학습 기간보다 늦다. 과거 시점의 예측 검증에는 이 한계가 있다.
원문은 공공누리 제4유형(출처 표시·상업적 이용 금지·변경 금지)이다. 파생 추정치의 상업 이용 허가는
확인하지 못했다. 상업 적용 전 허가를 확인하거나 이용 가능한 시간대 자료로 교체해야 한다.
[서울시 자치구별 이용 건수](https://data.seoul.go.kr/dataList/OA-22365/F/1/datasetView.do)와
[국토교통부 격자별 영업통계](https://www.data.go.kr/data/15160181/fileData.do)는 이용허락범위에 제한이 없다.
상업 이용이 금지된 카카오모빌리티 글의 비 배수는 쓰지 않았다. 비·눈 표본도 4시간뿐이라 날씨 계수는 두지 않았다.

### 야구 등 일정 등록

잠실 야구는 `event-schedule` CronJob이 6시간마다 mykbostats.com의 앞으로 10주 일정을 받아 저장한다
(`prediction/baseball_schedule.py`). `event_venue_sources`에 `('FILE', 'jamsil-baseball', …)`이 있어야 받는다.
사이트의 robots.txt에 맞춰 요청 사이를 5초 띄운다. 우천취소와 일정 변경도 다음 수집 때 반영한다.
KBO 공식 사이트는 사전 승인 없는 자동 수집을 금지하므로 쓰지 않는다.
2026년까지는 `야구장`(23,750석), 2027년부터는 대체구장인 `올림픽주경기장`(18,000석)으로 저장한다.

그 밖의 경기는 다음 형식의 UTF-8 CSV를 `python tools/import_event_sessions.py 일정.csv`로 등록한다.

```csv
key,venue_external_id,hall,name,kind,starts_at,expected_end_at,status
2027-04-03-LG-DOOSAN,jamsil-baseball,,LG-두산,BASEBALL,2027-04-03T14:00:00+09:00,,SCHEDULED
KBL-2027-01-07-01,jamsil-student,본관,KBL 서울 삼성 vs 원주 DB,OTHER,2027-01-07T19:00:00+09:00,,SCHEDULED
HLEAGUE-2027-02-05-01,olympic-park,티켓링크 라이브 아레나 (핸드볼경기장),H리그 남자 충남도청 vs 인천도시공사,OTHER,2027-02-05T17:00:00+09:00,,SCHEDULED
```

`hall` 열은 반드시 넣고 이름을 모르면 값만 비운다. 예전 7열 형식은 받지 않는다.
연속 경기도 경기마다 다른 `key`로 한 줄씩 넣고 시각에는 시간대를 붙인다.
같은 `key`로 홀이나 시각을 고치거나 `status`를 `CANCELED`로 바꿔 다시 넣는다.
파일에 빠진 경기는 유지한다. 한 줄이라도 잘못되면 해당 줄 번호를 알리고 파일 전체를 반영하지 않는다.

`await prediction.event_schedule.list_actual_sessions(conn, event_venue_id, since, until)`은
시작이 `since` 이상 `until` 미만인 실제 예정 회차를 시간순으로 돌려준다. 모르는 종료 시각과 관객 수는
`None`이다. `kopis_hall_id`와 `hall`은 각각 홀 ID와 이름이며 모르는 값은 `None`이다.
CSV로 등록한 경기는 홀 이름만 받는다. 좌석 수는 `capacity`에만 들어간다.
시연용 예측은 이 회차를 사용하지 않는다. 새 호출 예상은 빈 값을 [어림해](contracts/demand-forecast.md#빈-종료와-관객-수의-어림) 사용한다.

## 행사가 끝날 때 나올 사람 (시연)

지난 행사를 지금 시각에 맞춰 재생하고, 앞으로 60분 동안 나올 사람을 10분마다 계산한다. 재생과 행사 정보만 DB에 저장하고, 예측은 조회할 때마다 계산한다(`prediction/replays.py`). 예시 응답은 [egress-forecast.json](contracts/examples/egress-forecast.json)이고 첫 명령으로 다시 만든다. 둘째 명령은 `scenarios.py`에 적어 둔 시간별 택시 승차를 구한다.

```powershell
python -m prediction egress --started-at 2027-01-05T05:00:00Z --output ../docs/contracts/examples/egress-forecast.json
python -m prediction event_day --data prediction/runs/data/예측_학습데이터 --tables prediction/runs/data/SUMO_택시표 --rides prediction/runs/data/모델_코드/taxi/songpa_rides_2025.csv --day 2024-08-03
```

- **나올 사람** (`leaving_people`): 행사장에서 나올 사람. 관중 수와 아래 식으로 구한다. 시간별 모델의 "동에서 차로 떠난 사람"과 다르다.
- **택시 탈 사람** (`taxi_people`): 시간별 모델이 구한 잠실2동의 **행사 때문에 늘어난** 승차 건수를, 그 시간에 나올 사람의 모양대로 10분으로 나누고 한 건에 타는 사람을 곱한다. 모두 끝난 뒤의 시간은 고르게 나눈다.

```text
끝나기 전: 나온 비율 = 일찍 나오는 비율 × (끝나기 전 한 시간 중 지난 비율)²
끝난 뒤:   나온 비율 = 일찍 나온 비율 + 나머지 × (1 - max(0, 1 - 지난 시간 ÷ 모두 나오는 시간)²)
```

조심할 점:

- 2024-08-03은 모델이 학습하는 기간이다. 그날만 빼고 학습해 예측했지만, 이 결과로 정확도를 말하지 않는다. 정확도는 2025년 7~12월 시험 결과로만 말한다.
- 늘어난 승차는 야구 날의 평균(하루 약 335건)을 나눈 것이다. 같은 날의 팬미팅과 콘서트는 따로 더하지 않아 실제보다 적을 수 있다. 모델이 예측한 21시대의 차로 떠난 사람은 3,112명인데 실제는 5,408명이었다.

| 값 | 지금 | 근거 |
|---|---|---|
| 행사로 늘어난 택시 승차 | 21시대 136건, 22시대 118건 | 시간별 모델. 20시대는 0건으로 나온다 |
| 한 건에 타는 사람 | 1.5명 | 없음 |
| 끝나기 전 한 시간에 나오는 비율, 야구 | 7점 차 이상 8.5%, 2점 차 이하 6.7%, 그 사이 7.6% | 그 시간에 지하철을 탄 비율을 옮겼다. 경기장에서 나온 비율과 다를 수 있다 |
| 같은 비율, 공연 | 2% | 없음 |
| 모두 나오는 시간 | 야구 60분, 공연 40분 | 없음 |
| 승차장마다 나누는 비율 | 똑같이 | 없음. `zone_jamsil_east` 동문, `zone_jamsil_arena` 잠실학생체육관입구, `zone_jamsil_station` 종합운동장역 1번 출구 |
| 20:45의 점수 차와 회차 | 10점, 9회 | 예시. 5:15는 최종 점수 |
| 공연이 끝난 시각 | 팬미팅 20:55, 콘서트 21:00 | 팬미팅은 예시, 콘서트는 기사 |

## 실시간 예측 (DB)

```text
calls, call_conditions, call_events → 구역별 최근 15분 ─┬→ 예측 → zone_metrics, forecasts → 운영자 승차장 조회
서울시 실시간 도시데이터 → city_snapshots ──────────────┘
```

식은 `prediction/live.py`의 `apply_flow()`에 있다.

```text
신규   = 최근 5분 신청 × 인구 비율(지금 → 그때)
대기   = 지금 대기 + (신규 - 최근 5분에 타거나 떠난 사람) ÷ 2
```

인구 비율은 서울시의 1시간 간격 인구 전망에서 구하고 0.5~2배로 막는다. 최근 5분에 줄이 끊겼으면 처리 능력을 몰라 대기는 그대로 둔다.
2로 나누는 이유: 최근 속도가 끝까지 이어지지는 않는다. 직접 만든 가상 자료(6,281건)에서 10분 뒤 평균 오차가 "지금 그대로" 13.95명, 나누지 않으면 11.58명, 반만 반영하면 10.91명이었다.
가짜 호출(`fake_calls.py`)에서는 나누지 않은 식이 "지금 그대로"보다 훨씬 나빴다(9건, 18.9명 대 2.3명). 두 자료 모두 지어낸 것이라 **실제 성능은 모른다.** 실제 기록이 쌓이면 채점해서 다시 정한다.

`worker_predict.py`가 1분마다 한 번 돈다. 앞 결과를 기억하지 않고 매번 DB에서 다시 세므로, 꺼졌다 켜져도 결과가 같다.

### 해 보기

```powershell
docker compose up -d --build
```

```powershell
docker compose exec api python tools/fake_calls.py
```

다른 터미널에서 본다. 1분마다 구역별 예측이 한 번씩 나온다.

```powershell
docker compose logs -f worker-predict
```

가짜 호출은 로컬 DB에만 들어가고, 지어낸 숫자라 성능 근거로 쓰지 않는다.

5분 넘게 돌린 뒤 예측이 맞았는지 채점한다. "지금 인원이 그대로"와 견준다.

```powershell
docker compose exec api python tools/forecast_score.py
```

### 외부 API

| API | 쓰는 곳 |
|---|---|
| 서울시 실시간 도시데이터 ([OA-21285](https://data.seoul.go.kr/dataList/OA-21285/A/1/datasetView.do)) | 인구 전망은 예측에 쓴다. 비, 지하철 승차, 도로 속도는 `city_snapshots`에 모으기만 한다. 얼마나 영향을 주는지 배울 기록이 아직 없다 |
| 기상청, ITS, 지하철 도착 | 쓰지 않는다. 위 API 하나에 날씨·도로·지하철이 같이 온다 |
| API-SPORTS | 쓰지 않는다. 경기 일정을 넣을 표가 없다 |

`.env`의 `SEOUL_API_KEY`에 열린데이터광장 일반 인증키를 적는다. `SEOUL_API_KEY=sample`이면 `CITY_AREA=광화문·덕수궁`만 볼 수 있다. 장소는 `CITY_AREA`이고 비우면 `잠실종합운동장`이다. 이 이름은 진짜 키로 확인하지 못했다.
키가 없거나 받지 못하면 서울시 정보 없이 예측한다. `forecasts.model_ver`가 썼으면 `LIVE-01+CITY`, 안 썼으면 `LIVE-01`이다. 서울시가 https를 주지 않아 키가 암호화되지 않은 채 간다. 이 키를 다른 곳에 쓰지 않는다.

### 조회 API

[노션 API 명세](https://app.notion.com/p/API-65fcdce60fc7832891ba01a86191c3b6)와 화면에 필요해 더한 것이다. 코드는 `prediction/router.py`, `prediction/views.py`, 운영자용은 `prediction/admin_views.py`.

| 누가 | 주소 | 내용 |
|---|---|---|
| 승객 P03 | `GET /api/v1/customer/pickup-zones` | 구역별 지금 대기, 혼잡도, 5분·10분 뒤 예측 |
| 승객 P03, P09-7 | `GET /api/v1/customer/pickup-zones/estimates` | 걷는 시간 + 기다리는 시간이 짧은 순서와 추천 구역 |
| 기사 D05 | `GET /api/v1/driver/entrances/congestion` | 진입로별 대기 인원과 혼잡도 |
| 기사 D05 | `GET /api/v1/driver/event-venues` | 진입로가 있는 행사장 목록 |
| 기사 D04 | `GET /api/v1/driver/pickup-zones` | 지도에 찍을 승차장의 이름과 좌표 |
| 기사 추천 길 안내 | `POST /api/v1/driver/pickup-zones/{pickup_zone_id}/route` | 지금 위치에서 승차장까지의 경로. 응답은 운행 경로와 같다 |
| 운영자 O01 | `GET /api/v1/admin/pickup-zones` | 원래 있던 것. 운영자 웹의 `운영 현황` |
| 운영자 O01 | `GET /api/v1/admin/pickup-zones/trends` | 행사장별 지난 30분의 대기 인원과 5분·10분 뒤 예측. 한 구역이라도 값이 없는 분은 뺀다 |
| 운영자 O01 | `GET /api/v1/admin/forecasts/accuracy?hours=24` | `model_ver`별 평균 오차. `unchanged_abs_error`는 인원이 그대로라고 볼 때의 오차이고, 모델이 이보다 작아야 쓸 이유가 있다 |
| 운영자 (시연) | `POST /api/v1/admin/event-sessions/replays` | 지난 행사를 `started_at`에 맞춰 재생. 같은 행사장의 앞 재생은 끝난다 |
| 운영자 (시연) | `PUT /api/v1/admin/event-sessions/replays/{replay_id}/clock` | 이야기 속 시각(`story_at`)을 지금으로 옮긴다 |
| 운영자 (시연) | `POST /api/v1/admin/event-sessions/replays/{replay_id}/end` | 재생을 끝낸다. 여러 번 불러도 같다 |
| 운영자 (시연) | `GET /api/v1/admin/egress-forecasts?event_venue_id=` | 앞으로 60분 동안 10분마다 나올 사람과 택시 탈 사람. 다른 서버 코드는 `load_egress_forecast(conn, event_venue_id)`를 부른다 |

혼잡도는 B와 정한 기준(대기 420초, 720초)을 쓴다. 걷는 시간은 직선 거리로 세고, 예상 요금은 목적지를 받지 않아 `null`이다. 기사 앱 D05와 운영자 웹에 화면이 있고, WebSocket `congestion.updated`는 아직 없어 기사 앱은 1분마다 다시 부른다.

### 호출·배차 코드가 지킬 것

| 할 일 | 안 하면 |
|---|---|
| `call_conditions.zone_id`에 승차 구역을 넣는다 | 그 호출은 세지 못한다 |
| `calls.status`를 바꿀 때 `call_events`에도 한 줄 넣는다 | 이미 탄 사람을 계속 기다리는 것으로 세거나, 탑승을 빠뜨린다 |
| 호출 방식을 바꾸면 앞 호출의 `call_events`에 `after_status = 'CANCELED'`, `reason = 'MODE_CHANGED'`를, 새 호출의 `parent_call_id`에 바로 앞 호출의 ID를 넣는다 | 취소 한 번과 새 신청 한 번으로 센다 |
| 방식을 바꿀 때 앞 호출이 끝난 시각과 새 호출의 `requested_at`을 같은 DB 시각으로 넣는다 | 그사이 대기 인원이 빠지거나 두 번 세어진다 |

기다리는 중인 호출에서 어긋나면 워커 로그에 `경고`가 나온다. 끝난 호출의 이력이 빠진 것은 잡지 못한다.

방식 전환은 즉시 호출만 대상이고 참여자와 인원을 그대로 둔다(배차 담당과 합의). 같은 구역이면 신규와 취소로 세지 않고 대기를 이어 센다. 구역이 다르면 앞 구역은 취소, 새 구역은 신규다. `parent_call_id`만 있고 이유가 `MODE_CHANGED`가 아니면(취소나 배차 실패 뒤 재예약) 새 신청으로 센다.

### 세는 방법

- 기다리는 사람: `REQUESTED`, `PROVISIONAL`, `CONFIRMED`. 탄 사람: `BOARDED`. 취소: `CANCELED`, `NO_SHOW`. 만료: `UNMATCHED`
- 예약은 신청한 때가 아니라 타려는 때(`scheduled_at`)부터 센다
- 대기줄이 5분 내내 있지 않았으면 처리 능력을 알 수 없다. 이때 예측은 저장하지 않는다(명세대로 0으로 채우지 않는다)

### 아직 없는 것

- KOPIS는 오늘과 미래 회차의 판매량을 주지 않아, 앞 공연일의 판매 수나 홀별 판매 비율로 관객 수를 추정한다.
- 진입로 센서가 없어 통과시간은 예측하지 않는다
- 빈 차는 `dispatch_presence`에 최근 2분 안에 남은 기사만 센다. 지금 식은 쓰지 않는다
- 신규 인원 예측은 `forecasts`에 칸이 없어 로그에만 나온다

## 정한 것

- 모델은 값을 바로 맞히지 않고 **기준선에서 얼마나 벗어나는지**를 배운다. 검증에서 기준선을 못 이긴 목표는 기준선을 쓴다.
- 신규 10분 = 5분 예측 + 뒤 5분 예측. 그래서 항상 5분 값 이상이다.
- 이력이 비어 최근 5분 신규를 모르면 신규 예측은 `null`이다. 도로 센서는 있는데 최근 5분에 나간 차가 없으면 평시 초에서 출발하고, 센서가 없으면 `null`이다.
- 입력에는 예정 종료 시각만 쓴다. 실제 종료 시각은 쓰지 않는다.
- 모델 버전 끝 8자리는 모델 내용으로 만든다. 내용이 같으면 `forecast_id`도 같다.
- 가상 자료로 만든 예측은 로컬 DB에만 저장된다.

## B와 확인할 것

명세에 열이 적혀 있지 않아 아래처럼 가정했다. 다르면 `dataset.py`만 고친다.

- `label_quality.csv`: 목표마다 한 줄, `target`에 `y_` 열 이름, `valid`는 0/1
- `splits.csv`: `scenario_id`, `run_id`, `show_id` 중 있는 열과 `split`. 없으면 공연을 날짜순으로 60/20/20
- `input_quality.csv`, `context.csv`: 열을 몰라 아직 읽지 않는다
- 가상 자료의 `source`는 `SIMULATION`

## 다른 코드와의 관계

- PR #16의 `forecasts` 표에는 미탑승, 대기(분), 여력만 들어간다. 신규와 진입로 통과시간은 칸이 없어 `result.json`에만 있다. 세 값 중 하나라도 `null`이면 그 줄은 저장하지 않는다.
- `forecasts`에 유니크 제약이 없다. 더하려면 새 마이그레이션이 필요하고, 번호는 `0013`부터다(공유사항의 `0010`부터는 이미 `0012`까지 쓰였다).
- AWS에서도 DB와 서울시 API를 읽도록 `k8s/workers.yaml`에 DB 비밀값과 `SEOUL_API_KEY`(없어도 됨)를 넣었다. 학습한 모델을 붙이려면 이미지에 `lightgbm`을 더해야 한다. 배포 뒤 로그는 `kubectl -n nmm logs deploy/worker-predict --tail 50`으로 본다. 팀원 계정은 보기 전용이다.
- 운영자 승차장 조회의 `congestion_level`은 기준이 없어 비어 있다. 명세의 기준(대기 420초, 720초)을 쓸지 팀이 정하면 채울 수 있다.

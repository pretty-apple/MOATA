# 부하 테스트 (k6 + k6-operator)

EKS의 부하 발생기 노드(Karpenter `loadgen`, Spot)에서 k6를 돌려 `https://api.<도메인>`을 친다.
결과는 Prometheus로 들어가 Grafana 대시보드 "nmm 부하 테스트"에 앱 지표와 겹쳐 보인다.
로컬·소규모는 `services/loadtest.py`를 그대로 쓴다.

## 시나리오 (`scenarios/`, 진입점 `main.js`)

| 환경 변수 | 시나리오 | 내용 |
|---|---|---|
| `RIDER_RATE` | 승객 몰림 (`rider_rush.js`) | 초당 N명 합승 신청, WebSocket으로 제안을 받아 바로 확정 |
| `WS_VUS` | 연결 유지 (`ws_hold.js`) | WebSocket N개를 열고 30초마다 ping |
| `DRIVER_RATE` + `DRIVER_API` | 기사 위치 (`driver_location.js`) | 기사 API가 생기면 켠다. 지금은 `DRIVER_API`가 없어 돌지 않는다 |

러너마다 시작할 때 `/api/auth/loadtest`로 가짜 로그인 토큰을 받는다(신청하는 승객, 연결만 유지하는 승객, 전체 이벤트를 보는 부하 테스트 역할 하나씩). api에서 `LOADTEST_AUTH`가 꺼져 있으면 바로 실패한다 → [infra/README.md](../infra/README.md) "부하 테스트". 토큰은 30분짜리라 `WS_RAMP`+`DURATION`이 25분을 넘으면 안 된다.

`DURATION`(기본 10m), `WS_RAMP`(기본 5m)로 시간을 바꾼다. 러너가 여럿이면 숫자는 러너끼리 나눠 맡는다.

## 단계 (`runs/stage-*.yaml`, 설계 §5.12)

| 단계 | 부하 | 러너 | 전에 할 것 |
|---|---|---|---|
| 1 | 신청 초당 84 × 10분 (5만 명) | 2 | |
| 2 | 신청 초당 417 × 10분 | 3 | |
| 3 | WebSocket 5만 + 신청 초당 500 | 5 | `load_profile = "load"` |
| 4 | WebSocket 10만 + 기사 위치 초당 1만 | 6 | load + ALB 용량 예약 |
| 5 | WebSocket 20만 + 기사 위치 초당 3만 | 10 | load + ALB 용량 예약 |

- 러너는 노드마다 하나씩 뜬다(`topologySpreadConstraints`). 노드 공인 IP 하나로 나가는 연결 수에 한계가 있어서다.
- 러너 메모리는 연결당 0.7MiB 이상으로 잡았다(테스트로 고정). 실제 값은 아직 재 보지 않았으니 3단계에서 러너 메모리를 보고 4·5단계 `resources`를 고친다.
- 붙잡아 둔 연결은 신청하지 않는 승객이라 조 이벤트를 받지 않는다(realtime은 조원과 부하 테스트 역할에게만 보낸다). 그래서 3~5단계는 연결 한도와 신청 처리량을 재고, 한 사람 한 사람에게 가는 전송량은 재지 않는다.
- 4·5단계의 기사 위치는 기사 API가 생겨 `DRIVER_API`를 env에 넣어야 돈다.

## 실행 (팀원 권한으로 됨)

```powershell
# 처음 한 번, 그리고 스크립트를 고칠 때마다: target.env의 BASE_URL을 실제 도메인으로 바꾸고
kubectl apply -k loadtest/
kubectl apply -f loadtest/runs/stage-1.yaml
kubectl -n loadtest get testrun stage-1 -w            # stage가 finished가 될 때까지
kubectl -n loadtest logs -l k6_cr=stage-1 --tail 50   # 러너 출력
kubectl -n loadtest delete testrun stage-1            # 끝나면 지운다 → 10분 뒤 부하 발생기 노드가 줄어든다
```

Grafana는 `kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80` 뒤 http://localhost:3000.

# 관리자 웹

React + Vite. 운영자 로그인과 권한, 기사·차량 심사, 기사·차량 검색과 이력, 운행·합승 이력, 분실물 대조와 인계, 운영 현황(대기 추이, 예측 오차), 주문·결제, 환불, 적용 정책, 작업 이력이 있다. 메뉴는 `src/App.tsx`의 `MENUS`에 한 줄로 더한다.

```powershell
cd web
npm ci
npm run dev   # http://localhost:5173/admin/  (/api 요청은 로컬 서버 localhost:8000으로 간다)
```

- 운영자 계정은 저장소 맨 위에서 만든다: `docker compose exec api python tools/create_operator.py OP-14 이하늘 ADMIN`
- 배포할 때는 서버 이미지에 함께 들어가고 api가 `/admin/`으로 보여 준다. 로컬에서는 `docker compose up --build -d` 뒤 http://localhost:8000/admin/.
- 검사: `web`에서 `npm test`. CI도 같은 명령을 실행한다.
- 토큰은 그 탭에만 남고 8시간이 지나면 다시 로그인한다.

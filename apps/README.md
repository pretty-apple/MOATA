# 승객 앱(passenger)·기사 앱(driver)

React Native(Expo) 앱이다. 가입·로그인, 승객의 내 정보·이용 내역·결제, 기사의 길 안내·승차장 현황·운행 내역이 있다. 두 앱이 같이 쓰는 서버 호출, 토큰, 화면 부품은 `packages/shared`에 있다.

Expo Go가 아니라 **개발용 빌드**로 켠다. 카카오 지도 같은 네이티브 모듈은 Expo Go에서 안 돌아가기 때문이다.

## 실행

준비: Node 22.18 이상, 저장소 맨 위에서 `docker compose up --build -d`(서버). Android는 Android Studio와 JDK 17, iOS는 맥과 Xcode.

```powershell
cd apps
npm ci                # 두 앱의 라이브러리를 한 번에 설치
cd passenger          # 기사 앱은 cd driver
npm run web           # 브라우저로 화면만 빨리 볼 때
npm run android       # 처음 한 번, 네이티브 모듈이나 app.json을 바꿨을 때. 맥에서 iOS는 npm run ios
npm start             # 평소에는 이것만. 설치된 앱이 여기에 붙는다
```

- 이미 `android/`, `ios/` 폴더가 있으면 네이티브 모듈, `app.json`, `app.config.js`, 지도 키를 바꾼 뒤 `npx expo prebuild --clean`을 먼저 실행한다. 안 하면 바뀐 설정이 앱에 들어가지 않는다.
- 지도는 승객 앱은 `apps/passenger/.env.local`, 기사 앱은 `apps/driver/.env.local`의 `NAVER_MAPS_CLIENT_ID`를 읽는다. 네이버 콘솔에 앱 ID(`com.moata.passenger`, `com.moata.driver`)도 등록해야 한다. 키를 넣거나 바꿨으면 그 앱 폴더에서 `npx expo prebuild --clean` 뒤 `npm run android`나 `npm run ios`로 다시 빌드한다. 키가 없어도 앱은 켜지고 지도 자리에 안내가 나온다.
- 승객 앱의 거리 사진(승차 안내의 "차가 안 보여요 · 주변 사진 보기")은 `apps/passenger/.env.local`의 `EXPO_PUBLIC_NAVER_MAPS_CLIENT_ID`를 읽는다. 네이버 콘솔의 Web 서비스 URL에 개발할 때는 `http://localhost:8000`, 배포 앱은 `EXPO_PUBLIC_API_URL`의 주소를 등록한다. 값이 없거나 인증에 실패하면 사진 대신 지도가 나온다. 이 값도 누구나 볼 수 있으므로 Client ID만 적는다.
- 기사 앱을 브라우저로 열면 그림으로 된 예시 지도가 나온다. `apps/driver/.env.local`에 `EXPO_PUBLIC_NAVER_MAPS_CLIENT_ID`를 적고 네이버 콘솔의 Web 서비스 URL에 여는 주소(예: `http://localhost:8082`)를 등록하면 네이버 지도가 나온다. 이 값은 화면 코드에 들어가 누구나 볼 수 있으므로 Client ID만 적고 Secret은 적지 않는다.
- 휴대폰 푸시는 Android만 된다. Firebase에서 받은 `google-services.json`은 저장소 밖에 두고, `apps/passenger/.env.local`과 `apps/driver/.env.local`의 `GOOGLE_SERVICES_JSON`에 그 파일의 전체 경로를 적은 뒤 앱을 다시 만든다. 서버는 `FCM_SERVICE_ACCOUNT`를 읽는다. 둘 중 하나라도 없으면 푸시만 오지 않는다.
- 인증번호는 `docker compose logs api`에 찍힌다.
- 배차 기능 없이 승차 안내, 탑승 확인, 알림, 운영자 화면을 눌러 보려면 `docker compose exec api python tools/demo.py`로 가짜 데이터를 넣는다. 계정과 열어 볼 주소가 나온다. 실행할 때마다 새로 만들고, 로컬에서만 된다. 로컬에서는 AI 음성도 가짜라서, 기사 앱에서 1초보다 짧게 답하면 한 번 더 묻고 길게 답하면 정해진 말로 끝난다. AWS에서는 `VOICE_MODEL_ID`가 있으면 진짜 음성 인식과 AI를 쓰고, 없으면 AI로 물어볼 수 없다.
- 서버 주소: 브라우저와 iOS 시뮬레이터는 내 컴퓨터의 8000번, Android 에뮬레이터는 `10.0.2.2:8000`. 실제 휴대폰은 `EXPO_PUBLIC_API_URL`에 서버 주소를 적는다.
- 브라우저에서 카카오 로그인을 하려면 `.env`에 `KAKAO_REDIRECT_URI=http://localhost:8081/kakao`를 적고 서버를 다시 켠다. 이 주소는 카카오 콘솔에도 등록해야 한다. 앱은 이 설정 그대로도 된다.
- 기사 앱의 AI 추천 승차장은 서버 API(#500)가 아직 없다. `apps/driver/.env.local`에 `EXPO_PUBLIC_MOCK_ZONES=1`을 적으면 배차 대기 중에 앱이 만든 가짜 추천이 뜬다. 적지 않으면 뜨지 않는다. 배포용 빌드에는 적지 않는다.
- 기사 앱은 승차장 100m 안에 5초 멈추면 도착을 보내고 일행마다 탑승을 묻는다. GPS가 안 되면 `승차장 도착`과 `탑승 확인`을 직접 누른다.
- 기사 앱은 길 안내 중에 화면이 저절로 꺼지지 않는다. 개발용 빌드는 어느 화면에서나 꺼지지 않으므로 이 동작은 배포용(release) 빌드로 확인한다.
- 검사: `apps`에서 `npm run typecheck`, `npm test`.

## 길 안내 시연 (기사 앱)

준비: [길찾기 지도](../README.md#길찾기-지도-선택) 파일, `apps/driver/.env.local`의 `NAVER_MAPS_CLIENT_ID`.

1. 저장소 맨 위에서 `NAV_DEMO=1 docker compose up -d --build --force-recreate api`로 서버를 켜고, `docker compose exec api python tools/demo.py`로 기사 계정을 만든다.
2. `apps/driver`에서 앱을 켜고 로그인한 뒤 `길 안내 시연 (개발용)` → `길 안내 시작`을 누른다.
3. 화면 아래 개발용 버튼으로 위치를 고른다. 개발용 빌드에만 보인다.
   - `GPS`: 휴대폰(시뮬레이터)의 실제 위치. 앱이 화면에 떠 있을 때만 받는다.
   - `1배속`, `5배속`: 시속 40km 모의 주행. `멈춤`은 그 자리에 선다.
   - `경로 벗어나기`: 모의 주행을 경로에서 60m 옮긴다. 위치 시각으로 5초가 지나면 "경로를 다시 찾고 있어요"가 나오고 새 경로를 받는다. 새 경로를 받은 뒤 15초 동안은 다시 찾지 않는다.
4. `승차장 도착`, `○○ 하차 확인`을 차례로 누르면 석촌역에서 운행이 끝난다. `운행 종료`를 누르고 2번부터 다시 할 수 있다.

시뮬레이터에 다른 도로의 GPS를 흘려 재탐색을 보려면 `xcrun simctl location booted start --speed=15 --interval=1 37.508788,127.063106 37.504,127.066`처럼 좌표를 넣는다.

## 규칙

- 서버는 `api.request('GET', '/customer/...')`로 부른다. 토큰을 붙이고, 만료되면 한 번 갱신하고, 실패하면 화면에 그대로 보여 줘도 되는 문장이 든 `ApiError`를 던진다.
- 로그인해야 볼 수 있는 화면은 `src/app/_layout.tsx`의 `guard={!!tokens}` 안에 적는다. 로그인 여부가 바뀌면 `/`로 돌아온다.
- `android/`, `ios/` 폴더는 자동으로 만들어지고 git에 올리지 않는다. 설정은 `app.json`에서 바꾼다.
- 라이브러리는 앱 폴더에서 `npx expo install <이름>`으로 넣는다. Expo 버전에 맞는 것을 골라 준다.
- 앱 ID는 `com.moata.passenger`, `com.moata.driver`다. 카카오 개발자 콘솔에 등록하기 전에 확정한다. 등록한 뒤에 바꾸면 다시 등록해야 한다.
- 아이콘은 Expo 기본 그림이고, 머리의 로고는 아직 글자다.

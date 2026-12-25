# 승객 앱(passenger)·기사 앱(driver)

React Native(Expo) 앱이다. 지금은 가입·로그인과 승객의 내 정보까지 있다. 두 앱이 같이 쓰는 서버 호출, 토큰, 화면 부품은 `packages/shared`에 있다.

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
- 기사 앱 지도는 `apps/driver/.env.local`의 `NAVER_MAPS_CLIENT_ID`를 읽는다.
- 인증번호는 `docker compose logs api`에 찍힌다.
- 배차 기능 없이 승차 안내, 탑승 확인, 알림, 운영자 화면을 눌러 보려면 `docker compose exec api python tools/demo.py`로 가짜 데이터를 넣는다. 계정과 열어 볼 주소가 나온다. 실행할 때마다 새로 만들고, 로컬에서만 된다. 로컬에서는 AI 음성도 가짜라서, 기사 앱에서 1초보다 짧게 답하면 한 번 더 묻고 길게 답하면 정해진 말로 끝난다. AWS에서는 `VOICE_MODEL_ID`가 있으면 진짜 음성 인식과 AI를 쓰고, 없으면 AI로 물어볼 수 없다.
- 서버 주소: 브라우저와 iOS 시뮬레이터는 내 컴퓨터의 8000번, Android 에뮬레이터는 `10.0.2.2:8000`. 실제 휴대폰은 `EXPO_PUBLIC_API_URL`에 서버 주소를 적는다.
- 브라우저에서 카카오 로그인을 하려면 `.env`에 `KAKAO_REDIRECT_URI=http://localhost:8081/kakao`를 적고 서버를 다시 켠다. 이 주소는 카카오 콘솔에도 등록해야 한다. 앱은 이 설정 그대로도 된다.
- 검사: `apps`에서 `npm run typecheck`, `npm test`.

## 규칙

- 서버는 `api.request('GET', '/customer/...')`로 부른다. 토큰을 붙이고, 만료되면 한 번 갱신하고, 실패하면 화면에 그대로 보여 줘도 되는 문장이 든 `ApiError`를 던진다.
- 로그인해야 볼 수 있는 화면은 `src/app/_layout.tsx`의 `guard={!!tokens}` 안에 적는다. 로그인 여부가 바뀌면 `/`로 돌아온다.
- `android/`, `ios/` 폴더는 자동으로 만들어지고 git에 올리지 않는다. 설정은 `app.json`에서 바꾼다.
- 라이브러리는 앱 폴더에서 `npx expo install <이름>`으로 넣는다. Expo 버전에 맞는 것을 골라 준다.
- 앱 ID는 `com.moata.passenger`, `com.moata.driver`다. 카카오 개발자 콘솔에 등록하기 전에 확정한다. 등록한 뒤에 바꾸면 다시 등록해야 한다.
- 아이콘은 Expo 기본 그림이고, 머리의 로고는 아직 글자다.

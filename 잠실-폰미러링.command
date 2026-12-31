#!/bin/bash
# 창을 직접 고를 때만 쓰는 선택 기능. 발표 데모 자체는 무선 디버깅 없이 동작한다.
set -e
cd "$(dirname "$0")"
CACHE="$PWD/.cache/jamsil-mirror"
case "$(uname -m)" in
  arm64)   ARCH=aarch64; SUM=d17e8898825532316eb8b15fb1cd2a2c23059d621b1d5ff5918469c7b2ecf454 ;;
  x86_64)  ARCH=x86_64; SUM=52abe47b42f851d0514c123fee6973e7973603a4f9fa61edadc77aac710daecc ;;
  *) echo '지원하지 않는 Mac 프로세서예요.'; exit 1 ;;
esac
# https://github.com/Genymobile/scrcpy/blob/v5.2/doc/macos.md
NAME="scrcpy-macos-$ARCH-v5.2"
BINDIR="$CACHE/$NAME"
if [ ! -x "$BINDIR/scrcpy" ] || [ ! -x "$BINDIR/adb" ]; then
  mkdir -p "$CACHE"
  echo '공식 scrcpy 5.2를 프로젝트 캐시에 준비합니다.'
  curl --fail --location --proto '=https' --retry 2 "https://github.com/Genymobile/scrcpy/releases/download/v5.2/$NAME.tar.gz" -o "$BINDIR.tar.gz"
  (cd "$CACHE"; echo "$SUM  $NAME.tar.gz" | shasum -a 256 -c -; tar -xzf "$NAME.tar.gz")
fi
export ADB="$BINDIR/adb"
export PATH="$BINDIR:$PATH"
valid_address() {
  [[ "$1" =~ ^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)[0-9.]+:[0-9]{1,5}$ ]]
}
echo 'Android 11 이상에서 사용할 수 있습니다. 본인 또는 팀원이 시연에 동의한 폰만 연결하세요.'
echo '화면 전체가 보이므로 알림을 가리고, 신뢰할 수 있는 같은 Wi-Fi에서 진행하세요.'
echo '휴대폰 설정 → 개발자 옵션 → 무선 디버깅을 켜세요. 앱 로그인과 별개입니다.'
seen=' '
for role in 기사 강남역 사당역; do
  echo
  echo "[$role] 이미 페어링했다면 첫 입력은 Enter, 이 폰을 건너뛰려면 두 번 Enter를 누르세요."
  while true; do
    read -r -p '‘페어링 코드로 기기 페어링’ 창의 IP:포트 → ' addr || exit 0
    if [ -z "$addr" ]; then break; fi
    if valid_address "$addr" && "$ADB" pair "$addr"; then break; fi
    echo '페어링 창에서 주소와 일회용 코드를 다시 확인하세요.'
  done
  while true; do
    read -r -p '‘무선 디버깅’ 기본 화면의 IP:포트 → ' addr || exit 0
    if [ -z "$addr" ]; then break; fi
    if ! valid_address "$addr" || [[ "$seen" == *" $addr "* ]]; then
      echo '같은 사설망에서 다른 역할과 겹치지 않는 폰의 주소를 입력하세요.'
      continue
    fi
    if "$ADB" connect "$addr" && [ "$("$ADB" -s "$addr" get-state 2>/dev/null)" = 'device' ]; then
      seen="$seen$addr "
      "$BINDIR/scrcpy" --serial="$addr" --window-title="모아타 · $role" \
        --no-control --no-audio --max-size=1024 --max-fps=20 --video-bit-rate=2M &
      break
    fi
    echo '연결용 포트를 다시 확인하세요. 페어링 창의 포트와 다를 수 있어요.'
  done
done
if [ "$seen" != ' ' ]; then
  echo '발표 화면의 기사, 강남, 사당 버튼에서 역할에 맞는 창을 각각 지정하세요.'
  echo '끝나면 각 창을 닫고 휴대폰에서 페어링을 해제한 뒤 무선 디버깅을 끄세요.'
  wait
fi

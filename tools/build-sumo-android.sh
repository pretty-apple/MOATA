#!/bin/bash
# 팀 앱의 동일 패키지명과 네이티브 화면을 사용한다. 기존 android/ios 프로젝트를 덮어쓰지 않는다.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
mkdir -p "$ROOT/dist/sumo" "$HOME/.cache"
STAGE=$(mktemp -d "$HOME/.cache/moata-native.XXXXXXXX")
echo "Android 작업 폴더 $STAGE"
sync_apps() {
  rsync -a --exclude=node_modules --exclude=android --exclude=ios --exclude='.env*' --exclude=.expo "$ROOT/apps/" "$STAGE/"
}
sync_apps
cd "$STAGE"
npm ci --include=dev --ignore-scripts --no-audit --no-fund
export JAVA_HOME="${JAVA_HOME:-$(/usr/libexec/java_home -v 17)}" ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
export EXPO_PUBLIC_SUMO=1 NODE_ENV=production CI=1
unset GOOGLE_SERVICES_JSON
if [[ -f "$ROOT/.env" ]]; then
  export NAVER_MAPS_CLIENT_ID=$(node --env-file="$ROOT/.env" -p 'process.env.NAVER_MAPS_CLIENT_ID||""')
fi
ip=${SUMO_HOST:-$(ipconfig getifaddr en0 || echo 127.0.0.1)}
export EXPO_PUBLIC_API_URL="http://$ip:8780"
for role in driver passenger; do
  sync_apps
  cd "$STAGE/$role"
  ../node_modules/.bin/expo prebuild --no-install --platform android
  cd android
  ./gradlew :app:assembleRelease -PreactNativeArchitectures=arm64-v8a --max-workers=1 --no-parallel \
    -Pkotlin.compiler.execution.strategy=in-process -Pandroid.enableMinifyInReleaseBuilds=false \
    -Pandroid.enableShrinkResourcesInReleaseBuilds=false --console=plain \
    '-Dorg.gradle.jvmargs=-Xmx1400m -XX:MaxMetaspaceSize=512m -XX:+UseSerialGC'
  cp app/build/outputs/apk/release/app-release.apk "$ROOT/dist/sumo/moata-$role.apk"
done

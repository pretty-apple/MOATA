#!/bin/bash
# Mac에서 기존 API, 실시간 서비스, 팀 워커들과 SUMO를 함께 실행한다.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
export ROOT="$PWD" PYTHONPATH="$PWD/services" PYTHONDONTWRITEBYTECODE=1
export PATH="$HOME/.docker/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"
mode="${1:-}"
case "$mode" in ""|--check) ;; *) echo '사용법  ./잠실-연동.command [--check]'; exit 2;; esac
if [[ ! -f "${MOATA_SUMO_NET:-}" ]]; then
  for map in "$PWD"/../*/moata30/map/jamsil.net.xml.gz "$HOME"/Documents/ChatGPT/*/moata30/map/jamsil.net.xml.gz; do
    if [[ -f "$map" ]]; then export MOATA_SUMO_NET="$map"; break; fi
  done
fi
if [[ ! -f "${MOATA_SUMO_NET:-}" || ! -f "$(dirname "${MOATA_SUMO_NET:-.}")/prepared.osm.gz" ]]; then
  echo '원본 moata30/map 폴더의 jamsil.net.xml.gz와 prepared.osm.gz가 필요합니다. MOATA_SUMO_NET에 첫 파일의 경로를 지정하세요.'
  exit 1
fi
if ! docker info >/dev/null 2>&1; then echo 'Docker Desktop을 실행한 뒤 다시 열어 주세요.'; exit 1; fi
for port in 8780 8781 15541 16541; do
  if lsof -nP -iTCP:$port -sTCP:LISTEN >/dev/null; then
    echo "$port 포트가 사용 중입니다. 기존 연동 터미널이 있으면 먼저 종료해 주세요."
    exit 1
  fi
done
venv="$ROOT/.cache/jamsil"
if [[ ! -x "$venv/bin/python" ]]; then
  if command -v python3.12 >/dev/null; then python3.12 -m venv "$venv"
  elif command -v uv >/dev/null; then uv venv --python 3.12 --seed "$venv"
  else echo 'Python 3.12 또는 uv를 설치하고 다시 실행하세요.'; exit 1; fi
fi
export PATH="$venv/bin:$PATH"
if [[ ! -f "$venv/.dependencies" || services/sumo_link/requirements.txt -nt "$venv/.dependencies" || services/requirements.txt -nt "$venv/.dependencies" ]]; then
  python -m pip install -q -r services/sumo_link/requirements.txt
  touch "$venv/.dependencies"
fi
python -m sumo_link.prepare
set -a
source "$ROOT/.cache/sumo-live.env"
set +a
unset DB_HOST FCM_SERVICE_ACCOUNT AWS_PROFILE
export AWS_EC2_METADATA_DISABLED=true
if [[ "$mode" == --check ]]; then
  bind=127.0.0.1
  export SUMO_RATE=85
  unset ITS_API_KEY
else
  bind=0.0.0.0
  export ITS_API_KEY="${ITS_API_KEY:-$(python -c 'from dotenv import dotenv_values; print(dotenv_values(".env").get("ITS_API_KEY") or "")')}"
fi
# 매 실행마다 별도의 새 연습 DB만 사용한다. 기존 프로젝트 볼륨은 정리 대상이 아니다.
project="moata-sumo-run-$(date +%s)-$$"
compose=(docker compose -f "$ROOT/tools/sumo-compose.yml" -p "$project")
pids=()
cleanup() {
  trap - INT TERM EXIT
  if [[ ${#pids[@]} -gt 0 ]]; then
    for pid in "${pids[@]}"; do kill -TERM "$pid" 2>/dev/null || true; done
    wait || true
  fi
  if [[ "$project" == moata-sumo-run-* ]]; then "${compose[@]}" down --volumes --timeout 6 || true; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM
"${compose[@]}" up -d --wait
cd services
alembic upgrade head
python -m sumo_link.seed
launch() {
  local tag=$1
  shift
  "$@" >"$ROOT/.cache/live-$tag.log" 2>&1 &
  pids+=("$!")
}
check_children() {
  for pid in "${pids[@]}"; do
    if ! kill -0 "$pid" 2>/dev/null; then echo '서비스 실행 중 오류가 발생했습니다. .cache/live-*.log를 확인하세요.'; exit 1; fi
  done
}
launch api python -m uvicorn api:app --host "$bind" --port 8780 --no-proxy-headers --no-access-log
launch ws python -m uvicorn realtime:app --host "$bind" --port 8781 --no-proxy-headers --no-access-log
launch dispatch python -u worker_dispatch.py
launch outbox python -u worker_outbox.py
launch pay python -u worker_payments.py
echo '잠실 SUMO 도로망과 팀 서비스를 불러오고 있습니다.'
until curl -fs --max-time 3 http://127.0.0.1:8780/api/health >/dev/null; do check_children; sleep 1; done
if [[ "$mode" == --check ]]; then
  python -u -m sumo_link.rehearse
  exit
fi
ip=${SUMO_HOST:-$(ipconfig getifaddr en0 || ipconfig getifaddr en1 || echo 'Mac의 Wi-Fi 주소')}
echo "신뢰할 수 있는 Wi-Fi에 세 폰을 연결하세요. 로그인 화면의 Mac 주소는 $ip 입니다."
echo "기사   http://$ip:8780/sumo/install/driver.apk    01000000803"
echo "승객   http://$ip:8780/sumo/install/passenger.apk    gangnam / sadang"
echo "세 연습 계정의 공통 비밀번호    $SUMO_LOGIN_PASSWORD"
echo '발표 화면    http://127.0.0.1:8780/sumo'
echo 'Ctrl+C로 종료하면 이번 실행의 연습 DB와 Redis만 지웁니다.'
if [[ "${SUMO_OPEN:-1}" == 1 ]]; then open -a 'Google Chrome' http://127.0.0.1:8780/sumo || open http://127.0.0.1:8780/sumo; fi
while true; do check_children; sleep 4; done

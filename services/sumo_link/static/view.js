import { draw, loadRoads, setLayout } from './map.js';

const $ = id => document.getElementById(id);
const roles = ['기사 · 1234', '개인 · 강남역', '대표 · 사당역'];
const buttons = [...document.querySelectorAll('[data-role]')];
const videos = new Map();
const colors = ['#c05b33','#2963ea','#9757cf'];
const number = value => Math.round(value).toLocaleString('ko-KR');
const won = value => number(value) + '원';
const time = minutes => Math.floor(minutes / 60) + ':' + String(Math.floor(minutes % 60)).padStart(2,'0');
const heading = (tag,title) => '<div class="eyebrow">' + tag + '</div><h1>' + title + '</h1>';
const row = (key,value) => '<div class="row"><span>' + key + '</span><b>' + value + '</b></div>';
const item = (i, label, value) => row('<i style="--t:' + colors[i] + '"></i>' + label, value);
const note = text => '<p>' + text + '</p>';
let all = false, last, start = null, uiError = '', reconnect = false, layoutTag = null;
$('start').onclick = () => {
  if (!last || last.taxi.leg >= 0) return;
  start = performance.now();
  $('start').textContent = '처음부터';
};
$('all').onclick = () => {
  all = !all;
  $('all').textContent = all ? '자동 전환' : '세 화면 보기';
  if (last) render(last);
};
function release(i) {
  const screen = videos.get(i);
  videos.delete(i);
  buttons[i].classList.remove('active');
  if (screen) {
    for (const track of screen.querySelector('video').srcObject.getTracks()) track.stop();
    screen.remove();
  }
}
buttons.forEach((button,i) => {
  button.title = roles[i] + ' 창 선택 또는 공유 종료';
  button.onclick = async () => {
    uiError = '';
    if (videos.has(i)) return release(i);
    try {
      const stream = await navigator.mediaDevices.getDisplayMedia({video:{displaySurface:'window', frameRate:20},audio:false});
      const track = stream.getVideoTracks()[0];
      if (['monitor', 'browser'].includes(track.getSettings().displaySurface)) {
        track.stop();
        uiError = '전체 화면 대신 해당 모아타 미러링 창을 선택하세요.';
        return;
      }
      const figure = document.createElement('figure');
      const label = document.createElement('figcaption');
      label.textContent = roles[i];
      const video = document.createElement('video');
      video.muted = video.playsInline = video.autoplay = true;
      video.srcObject = stream;
      figure.append(label,video);
      videos.set(i,figure);
      track.onended = () => release(i);
      button.classList.add('active');
      if (last) render(last);
    } catch (e) {
      if (e.name !== 'NotAllowedError') uiError = 'Chrome에서 창 공유 권한을 확인하세요.';
    }
  };
});
window.addEventListener('pagehide', () => buttons.forEach((_,i) => release(i)));
function showPhones(p) {
  const indices = all ? [0,1,2]
    : ['calls','search','proposal'].includes(p) ? [1,2]
    : ['ready','forecast','spread','venues','replay','done'].includes(p) ? []
    : ['bay','boarding','receipt'].includes(p) ? [0,1,2]
    : ['toGangnam','gangnam'].includes(p) ? [0,1]
    : ['toSadang','sadang'].includes(p) ? [0,2] : [0];
  const figures = indices.map(i => videos.get(i)).filter(Boolean);
  const area = $('phones');
  if (area.childElementCount !== figures.length || figures.some((f,i) => f !== area.children[i])) area.replaceChildren(...figures);
}

function chart(buckets) {
  const sums = buckets[0].map((_,i) => buckets.reduce((s,line) => s+line[i],0));
  const max = Math.max(1,...sums);
  return '<div class="chart">' + sums.map((sum,i) =>
    '<div class="col" title="' + number(sum) + '명">' +
    buckets.map((line,j) => '<i style="background:'+colors[j]+';height:'+line[i]/max*100+'%"></i>').join('') +
    (sum > 0 ? '<b style="bottom:'+(sum/max*100+3)+'%">'+number(sum)+'</b>' : '') +
    '<span>'+time(1240+10*i)+'</span></div>').join('') + '</div>';
}

function content(s) {
  const p = s.phase, t = s.taxi;
  const departed = t.departures.length;
  const count = departed * 3 - (t.leg > 0 && departed ? 2 - s.size : 0);
  const place = row('동문 승차장','2번 칸') + row('흰색 쏘나타','서울 99바 1234');
  const dist = t.meters >= 1000 ? (t.meters/1000).toFixed(1)+' km' : number(t.meters)+' m';
  if (['ready','venues'].includes(p)) return [1245, '행사가 끝나기 전에 어느 출구로 관객이 몰릴지 예측합니다.',
    heading('잠실종합운동장 · 2024년 8월 3일','한곳에 모인<br>세 행사의 관객들') +
    item(0,'야구 · 두산 5 대 15 키움','15,527명')+item(1,'실내체육관 팬미팅','약 1만 명')+item(2,'학생체육관 콘서트','2,880명')+
    note('야구는 최종 점수입니다. 20시 45분의 10점 차와 공연 종료 시각은 가정입니다.')+
    (p === 'ready' ? note('앱 연결 '+s.online.filter(Boolean).length+'/3 · 배차 대기 '+(s.shift?'켜짐':'꺼짐')+'<br>위의 역할 버튼으로 각 폰의 미러링 창을 선택하세요.') : '')];
  if (p === 'forecast') return [1246,'야구 점수 차와 두 공연의 종료 시각을 반영해 10분 단위로 계산합니다.',
    heading('관객 퇴장 예측 · 단위 명','언제 가장 많이 나올까요?') +
    item(0,'야구 · 10점 차로 조기 퇴장','21:25 종료')+item(1,'동문 옆 팬미팅','20:55 가정')+item(2,'콘서트 · 약 3시간','21:00 가정')+chart(s.plan.buckets)];
  if (p === 'spread') return [1248,'출구별 수요와 남은 자리를 보고 각 승차장에 최대 10대까지 배치합니다.',
    heading('택시 분산 계획','30대를 세 곳으로') +
    ['C','A','B'].map((code,i) => row(['동문','학생체육관 입구','종합운동장역 1번 출구'][i],s.plan.order.slice(0,Math.round(s.progress*30)).filter(z => z === code).length+'대')).join('')+
    note('동문 2번 칸은 석촌호수에서 오는 시연 택시에 배정합니다.')];
  if (['done','replay'].includes(p)) return [1266 + s.progress*19,'같은 날 21시대 종합운동장역에는 10,783명이 탑승했습니다.',
    heading('SUMO · 분산 결과 다시 보기','몰리기 전 먼저 출발한 승객') +
    '<div class="big">'+number(count)+'명</div>'+note('출발 차량 '+departed+'대 · 배경 택시는 대당 3명으로 가정했습니다.')+
    '<h3>2호선 종합운동장역 실제 탑승</h3>'+row('20시대','2,922명')+row('21시대','10,783명')+row('22시대','2,314명')];
  if (p === 'receipt') {
    const f = s.fares;
    let body = heading('운행 종료 · 테스트 결제','함께 탄 사람들의 요금');
    if (f?.people) {
      const paid = f.people.reduce((n,a)=>n+a.amount,0);
      body += f.people.map(a=>row(a.name+(a.paid?' · 승인':' · 미결제'),won(a.amount))).join('')+
        row('총 분담금',won(paid))+row('단독 견적 대비 절약',won(f.solo-paid))+row('미터 누계',won(f.meter))+row('기사 총 운임',won(f.driver));
    } else body += note(f?.error || '기존 정산 워커에서 계산하고 있어요.');
    return [1294,'운행을 마쳤습니다. 기사 총 운임은 운행 내역 기준이며 테스트 카드는 실제 과금되지 않습니다.',body];
  }
  const waiting = p === 'boarding';
  const next = {
    recommend:[1250,'동문으로 안내','기사 앱에서 배차 대기를 켜고 동문으로 안내를 눌러 주세요.'],
    approach:[1250+7*s.progress, t.sim>=300?'팬미팅이 끝났어요':'석촌호수에서 동문으로','점수 차가 커지자 대표 일행이 먼저 나와 동문으로 걷습니다.'],
    calls:[1257,'동문 300 m 앞','강남역과 사당역을 각각 고른 뒤 같이 타기를 눌러 주세요.'],
    search:[1257,'동승 조합을 찾는 중','두 요청의 이동 방향과 도착 예정 시각, 요금을 비교합니다.'],
    proposal:[1258,'동승 제안 도착','두 승객이 각각 금액과 하차 순서를 확인하고 제안을 수락합니다.'],
    offer:[1259,'기사에게 배차 요청','기사 앱에서 15초 안에 배차를 수락하세요.'],
    arriving:[1260,'동문으로 진입 중','차량 번호와 승차 위치를 두 승객에게 알렸습니다.'],
    bay:[1261,'동문에 도착했어요','기사 앱에서 승차장 도착을 확인해 주세요.'],
    boarding:[1261+Math.min(4,s.boarded*2),'차를 찾는 중',s.boarded?'두 일행의 탑승 확인을 마치고 기사님이 직접 출발합니다.':'대표가 차를 못 찾겠어요를 누르면 기사 폰에서 질문을 읽습니다.'],
    toGangnam:[1266+14*s.progress,'첫 하차지로 이동','두 일행이 함께 이동합니다.'],
    gangnam:[1280,'강남역 도착','기사 앱에 미터 누계액을 입력하고 개인 승객의 하차를 확인합니다.'],
    toSadang:[1280+14*s.progress,'사당역으로 이동','남은 일행이 사당역으로 갑니다.'],
    sadang:[1294,'사당역 도착','두 번째 미터 누계액과 하차를 확인한 뒤 운행을 종료하세요.'],
  }[p];
  if (waiting && s.boarded) next[1] = s.boarded === s.size+1 ? '모두 탑승했어요' : '일행별 탑승 확인';
  let body = heading(t.leg>0?'운행 중 · SUMO':p==='recommend'?'배차 대기 · 기사 추천':'잠실 동문 · 실시간 연동',next[1]);
  if (t.leg <= 0) body += place;
  if (waiting) body += row('탑승 확인',s.boarded+' / '+(1+s.size)+'명')+note('차량 찾기 · 기사님이 장소만 답하면 눈앞에 보이는 물건을 다시 물어봅니다.');
  else body += row('남은 거리',dist)+(t.leg <= 0 ? row('승객 호출',s.calls+' / 2건') : row('하차 순서','강남역 → 사당역'));
  if (!s.online[0]) body += note('기사 앱의 연결을 기다리고 있어요.');
  return [next[0],next[2],body];
}

function render(raw) {
  const s={...raw};
  if (raw.phase === 'ready' && start!==null) {
    const sec=(performance.now()-start)/1000;
    s.phase=sec<6?'venues':sec<19?'forecast':sec<30?'spread':'recommend';
    s.progress=Math.min(1,sec<6?sec/6:Math.max(0,sec-19)/8);
  }
  $('start').hidden=raw.phase!=='ready';
  buttons.forEach((button,i)=>button.classList.toggle('online',s.online[i]));
  $('traffic').textContent=s.traffic?'도로 정보 수신 '+s.traffic:'기본 도로 속도';
  $('notice').hidden=!uiError && !s.error;
  $('notice').textContent=s.error || uiError;
  const [at,words,body]=content(s);
  $('clock').textContent=time(at);
  $('explain').textContent=words;
  $('panel').classList.toggle('wide',s.phase==='forecast');
  if ($('panel').innerHTML!==body) $('panel').innerHTML=body;
  showPhones(s.phase);
  draw(s);
}
async function read(path) {
  const response = await fetch('/sumo/'+path,{cache:'no-store'});
  if (!response.ok) throw new Error(response.status);
  return response.json();
}
async function poll() {
  try {
    const state=await read('state');
    const tag=String(state.traffic)+'/'+(state.taxi.leg>=0);
    if (reconnect || tag!==layoutTag) {
      setLayout(await read('layout'));
      layoutTag=tag;
    }
    reconnect=false;
    last=state;
    render(state);
  } catch(e) {
    if (!reconnect) console.warn(e);
    reconnect=true;
    $('notice').hidden=false;
    $('notice').textContent='SUMO 연결을 다시 확인하고 있어요.';
  } finally {
    setTimeout(poll,440);
  }
}
loadRoads().catch(() => { uiError='도로를 읽지 못했어요. 새로고침해 주세요.'; });
poll();

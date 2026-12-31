// 도로, 정차지, 택시 모두 SUMO의 미터 좌표계를 사용한다.
const BLUE = '#2357ef',
  INK = '#142641',
  GREEN = '#008369';
let layers = [],
  layout;
const paths = [];
export function setLayout(value) {
  layout = value;
  paths.length = 0;
  for (const shape of value.paths) paths.push(line(shape));
}
export async function loadRoads() {
  const rows = await (await fetch('/sumo/roads')).json();
  layers = rows.map((edges) => {
    const p = new Path2D();
    for (const e of edges) {
      p.moveTo(e[0], e[1]);
      for (let n = 2; n < e.length; n += 2) p.lineTo(e[n], e[n + 1]);
    }
    return p;
  });
}
function line(points) {
  const p = new Path2D();
  for (const [x, y] of points) p.lineTo(x, y);
  return p;
}
function round(c, x, y, w, h, r, fill) {
  c.fillStyle = fill;
  c.beginPath();
  if (c.roundRect) c.roundRect(x, y, w, h, r);
  else c.rect(x, y, w, h);
  c.fill();
}
function oval(c, x, y, w, h, fill, stroke, lw = 1) {
  c.beginPath();
  c.ellipse(x, y, w, h, 0, 0, Math.PI * 2);
  c.fillStyle = fill;
  c.fill();
  if (stroke) {
    c.strokeStyle = stroke;
    c.lineWidth = lw;
    c.stroke();
  }
}
function label(c, pt, txt, color = INK, size = 15) {
  c.save();
  c.font = '800 ' + size + 'px SUIT,sans-serif';
  const w = c.measureText(txt).width + size * 1.44,
    h = size * 1.95;
  c.shadowColor = '#15335024';
  c.shadowBlur = 5;
  c.shadowOffsetY = 2;
  round(c, pt[0] - w / 2, pt[1] - h / 2, w, h, h * 0.26, color);
  c.shadowColor = 'transparent';
  c.fillStyle = color === 'white' ? INK : 'white';
  c.textAlign = 'center';
  c.textBaseline = 'middle';
  c.fillText(txt, pt[0], pt[1] + 0.8);
  c.restore();
}
function car(c, pt, angle, color, r) {
  c.save();
  c.translate(...pt);
  c.rotate((angle * Math.PI) / 180);
  round(c, -r * 0.55 - 1.4, -r - 1.4, r * 1.1 + 2.8, r * 2 + 2.8, r * 0.33, 'white');
  round(c, -r * 0.55, -r, r * 1.1, r * 2, r * 0.27, color);
  round(c, -r * 0.43, -r * 0.54, r * 0.86, r * 0.37, r * 0.11, '#d2f0fc');
  round(c, -r * 0.39, r * 0.52, r * 0.78, r * 0.18, r * 0.06, '#d2f0fc');
  c.restore();
}
function camera(phase, taxi, mini) {
  const [x, y] = taxi.xy;
  if (mini) {
    if (['bay', 'question', 'clarify', 'boarding', 'view'].includes(phase)) return [31460, 30712, 312, 202];
    return [x, y, 890, 740];
  }
  if (['ready', 'venues', 'forecast', 'spread', 'replay', 'done'].includes(phase)) return [31177, 30557, 1110, 862];
  if (phase === 'recommend') return [32260, 30460, 3590, 1690];
  if (phase === 'approach') return [x, y, 2040, 1380];
  if (['calls', 'search', 'proposal', 'near', 'offer', 'arriving'].includes(phase)) return [31245, 30650, 1190, 890];
  if (['bay', 'question', 'clarify', 'view', 'boarding'].includes(phase)) return [31378, 30714, 542, 472];
  if (['toGangnam', 'gangnam'].includes(phase)) return [29200, 29870, 5400, 2950];
  return [27230, 28734, 9850, 5470];
}
function district(c, k) {
  const water = new Path2D(
    'M 17500 35000 L 17500 28800 L 22400 29600 L 24300 31080 L 26300 31840 L 28700 32000 L 30200 31450 L 31200 31063 L 32230 30970 L 33000 31090 L 34400 31640 L 37000 34250 L 37000 35000 Z',
  );
  c.fillStyle = '#c6e0ef';
  c.fill(water);
  c.fillStyle = '#d2e8da';
  c.fill(new Path2D('M30783 30900L31398 30836L31472 30405Q31472 30355 31376 30340L30793 30248Z'));
  c.fillStyle = '#c4e2f2';
  c.fill(
    new Path2D('M33200 29940Q33061 29731 33354 29751L33668 29835Q33898 29780 33960 30020L33700 29938L33440 29890Z'),
  );
  c.lineCap = 'round';
  c.lineJoin = 'round';
  for (const [border, color] of [
    [true, '#d6e0e6'],
    [false, '#fff'],
  ]) {
    layers.forEach((p, i) => {
      if (i === 0 && k < 0.22) return;
      c.lineWidth = Math.max([3.7, 6.5, 10.3][i], ((i + 1) * 0.9) / k) + (border ? Math.max(2.9, 1.5 / k) : 0);
      c.strokeStyle = color;
      c.stroke(p);
    });
  }
  if (k < 0.14) return;
  oval(c, 31012, 30704, 155, 113, 'white', '#61748d', 8);
  oval(c, 31012, 30704, 121, 81, '#dae9e3', '#ccdae3', 10);
  round(c, 30940, 30655, 144, 98, 7, '#bedfc8');
  oval(c, 31314, 30762, 62, 48, 'white', BLUE, 8);
  oval(c, 31317, 30414, 49, 39, 'white', '#8051ce', 7);
  oval(c, 30959, 30380, 87, 87, 'white', '#b74612', 9);
  c.save();
  c.translate(30959, 30380);
  c.rotate(Math.PI / 4);
  c.fillStyle = '#c4e5ce';
  c.fillRect(-38, -38, 76, 76);
  c.strokeStyle = '#bd510e';
  c.lineWidth = 5;
  c.strokeRect(-38, -38, 76, 76);
  c.restore();
}
function plot(canvas, state, mini) {
  if (!layout || !canvas) return;
  const w = canvas.clientWidth,
    h = canvas.clientHeight;
  if (!w || !h) return;
  const dpi = Math.min(2, window.devicePixelRatio || 1);
  if (canvas.width !== Math.round(w * dpi) || canvas.height !== Math.round(h * dpi)) {
    canvas.width = Math.round(w * dpi);
    canvas.height = Math.round(h * dpi);
  }
  const c = canvas.getContext('2d');
  c.setTransform(dpi, 0, 0, dpi, 0, 0);
  c.fillStyle = '#eaf0f3';
  c.fillRect(0, 0, w, h);
  const p = state.phase,
    t = state.taxi,
    pl = layout.places;
  let [x, y, span, rise] = camera(p, t, mini);
  const left = mini
    ? 0
    : document.querySelector('#panel').clientWidth
      ? document.querySelector('#panel').getBoundingClientRect().right
      : 0;
  const right = mini ? w : document.querySelector('#phones').getBoundingClientRect().left;
  const roomy = right - left > w * 0.21;
  const cx = mini ? w / 2 : roomy ? (left + right) / 2 : w / 2,
    cy = mini ? h * 0.54 : h * 0.51;
  const k = Math.min(((roomy ? right - left : w) * 0.94) / span, (h * 0.93) / rise);
  const point = ([a, b]) => [cx + (a - x) * k, cy + (y - b) * k];
  const unit = mini ? 13 : Math.max(12, Math.min(20, w * 0.0116));
  c.save();
  c.translate(cx, cy);
  c.scale(k, -k);
  c.translate(-x, -y);
  district(c, k);
  const leg = t.leg < 0 ? 0 : t.leg;
  const journey = !['ready', 'venues', 'forecast', 'spread', 'replay', 'done'].includes(p);
  if (journey && paths[leg]) {
    for (const [color, thick] of [
      ['white', 9],
      [leg ? BLUE : GREEN, 5],
    ]) {
      c.strokeStyle = color;
      c.lineWidth = thick / k;
      c.stroke(paths[leg]);
    }
  }
  c.restore();
  if (!mini && k > 0.2) {
    const waves = p === 'venues' ? state.progress * 0.25 : p === 'ready' ? 0 : p === 'forecast' ? 0.32 : 1;
    for (let n = 0; n < Math.floor(114 * waves); n++) {
      const a = n * 2.39996,
        rr = ((n % 7) + 2) * 3;
      const [u, v] = point([31460 - 135 * (n % 3 === 0), 30712 - ((n * 13) % 392)]);
      oval(c, u + Math.sin(a) * rr, v + Math.cos(a) * rr, 2.8, 2.8, n % 3 ? BLUE : '#788aa4', 'white', 0.7);
    }
    if (['ready', 'venues', 'forecast', 'spread', 'done', 'replay'].includes(p)) {
      const intro = ['ready', 'venues'].includes(p);
      for (const [tx, ty, name, count] of [
        [30959, 30238, '잠실야구장', '15,527명'],
        [31270, 30867, '실내체육관', '약 1만 명'],
        [31283, 30502, '학생체육관', '2,880명'],
      ]) {
        label(c, point([tx, ty]), name + (intro ? '  ·  ' + count : ''), 'white', unit);
      }
    }
  }
  for (const [u, v, angle, done] of t.fleet)
    if (!mini) car(c, point([u, v]), angle, done ? '#8495a6' : GREEN, Math.max(4, Math.min(11, 13 * k)));
  if (!mini && ['spread', 'done', 'replay'].includes(p)) {
    const count = p === 'spread' ? Math.round(state.progress * 30) : 30;
    for (const [key, name] of [
      ['A', '학생체육관 입구'],
      ['B', '종합운동장역 1번 출구'],
      ['C', '동문'],
    ]) {
      const [u, v] = point(pl[key]);
      oval(c, u, v, 7, 7, 'white', GREEN, 3);
      label(
        c,
        [u + (key === 'B' ? -78 : 55), v + (key === 'B' ? 25 : -25)],
        name + '  ' + state.plan.order.slice(0, count).filter((z) => z === key).length + '대',
        GREEN,
        unit * 0.88,
      );
    }
  } else if (leg === 0 || !mini) {
    const [u, v] = point(pl.east);
    oval(c, u, v, 8, 8, 'white', INK, 3);
    label(c, [u + 10, v + 31], journey ? '동문 2번 칸' : '동문', INK, unit);
  }
  if (journey || mini) {
    if (t.leg >= 1 && !mini) {
      for (const [key, name] of [
        ['gangnam', '강남역'],
        ['sadang', '사당역'],
      ]) {
        const [u, v] = point(pl[key]);
        oval(c, u, v, 7, 7, 'white', BLUE, 4);
        label(c, [u, v + 34], name, 'white', unit);
      }
    }
    if (['approach', 'calls', 'search', 'proposal', 'near', 'offer', 'arriving', 'bay'].includes(p)) {
      const walk = state.walk.team;
      if (p !== 'approach' || walk > 0) {
        const solo = state.walk.solo;
        oval(c, ...point([31415 + 45*solo, 30748 - 36*solo]), 6, 6, GREEN, 'white', 2);
        for (let n = 0; n < state.size; n++) {
          const [u, v] = point([31012 + 448 * walk + n * 12, 30354 + 356 * walk]);
          oval(c, u, v, 6, 6, BLUE, 'white', 2);
        }
      }
    }
    const pt = point(t.xy);
    oval(c, ...pt, 18, 18, '#ffffffdd', BLUE, 2);
    car(c, pt, t.heading, BLUE, 13);
    if (!mini && p !== 'receipt' && pt[0] > left && pt[0] < right) {
      label(
        c,
        [Math.max(left + 68, Math.min(right - 68, pt[0])), Math.max(42, pt[1] - 40)],
        t.leg === 1
          ? '함께 탄 ' + (state.size + 1) + '명'
          : t.leg === 2
            ? '대표 일행 ' + state.size + '명'
            : '시연 택시 1234',
        BLUE,
        unit * 0.93,
      );
    }
  }
}
export function draw(state) {
  plot(document.querySelector('main:not([hidden]) #map'), state, false);
  document.querySelectorAll('canvas.minimap').forEach((c) => plot(c, state, true));
}

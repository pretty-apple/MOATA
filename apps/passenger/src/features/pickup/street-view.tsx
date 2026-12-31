import { Note, fileUrl } from '@moata/shared';
import Constants from 'expo-constants';
import { useState } from 'react';
import { WebView } from 'react-native-webview';

import { useJamsil } from '../ride-request/sumo';

const key = Constants.expoConfig?.extra?.sumoMapId;
const east = [
  { test: /주황(색)?기둥/, name: '주황색 기둥', pan: -72 },
  { test: /요금소/, name: '요금소', pan: -84 },
];

// 지도 SDK만 WebView 안에서 연다. 말한 내용은 URL·페이지·외부 서비스에 보내지 않는다.
export function StreetView({ words }: { words: string }) {
  const { car } = useJamsil() ?? {};
  const [failed, setFailed] = useState(false);
  const mark = east.find(({ test }) => test.test(words.replace(/\s/g, '')));
  if (!mark) return null;
  if (failed || !key || !car) return <Note title="동문 2번 칸 · 거리뷰를 불러오지 못했어요">{mark.name + ' 방향에서 차량 번호를 확인하세요.'}</Note>;
  const { lat, lng } = car;
  const html = `<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1">
  <style>html,body,#p{width:100%;height:100%;padding:0;margin:0}</style><div id="p"></div>
  <script>const fail=()=>window.ReactNativeWebView.postMessage('failed');
    const wait=setTimeout(fail,8500);window.navermap_authFailure=fail;</script>
  <script src="https://oapi.map.naver.com/openapi/v3/maps.js?ncpKeyId=${encodeURIComponent(key)}&submodules=panorama" onerror="fail()"></script>
  <script>try{
    const p=new naver.maps.Panorama('p',{position:new naver.maps.LatLng(${lat},${lng}),pov:{pan:${mark.pan},tilt:0,fov:90}});
    naver.maps.Event.addListener(p,'pano_changed',()=>{
      const here=p.getPosition();
      if(!here || Math.hypot((here.lat()-${lat})*111000,(here.lng()-${lng})*88500)>70) return fail();
      p.setPov({pan:${mark.pan},tilt:0,fov:90});clearTimeout(wait);
    });
  }catch(e){fail()}</script>`;
  return <>
    <Note title="택시는 이 근처예요">{`동문 2번 칸 · ${mark.name} 방향이에요. 거리뷰와 실제 모습이 다를 수 있어요.`}</Note>
    <WebView style={{ height: 245, flex: 0 }} source={{ html, baseUrl: fileUrl('/') }}
      onMessage={event => { if (event.nativeEvent.data === 'failed') setFailed(true); }}
      onError={() => setFailed(true)} onShouldStartLoadWithRequest={({ url }) => url === 'about:blank' || url === fileUrl('/')} />
  </>;
}

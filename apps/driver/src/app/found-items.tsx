import { Button, Failure, Field, Note, Screen, useIdempotencyKey, useTask } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../features/auth/api';

export default function FoundItems() {
  const router = useRouter();
  const { tripId } = useLocalSearchParams<{ tripId?: string }>();
  const [name, setName] = useState('');
  const [features, setFeatures] = useState('');
  const [place, setPlace] = useState('');
  const [caseNo, setCaseNo] = useState('');
  const keyFor = useIdempotencyKey();
  const { busy, error, run } = useTask();
  const back = () => (router.canGoBack() ? router.back() : router.replace('/'));

  const send = () =>
    run(async () => {
      const body = { item_name: name.trim(), features: features.trim() || null, found_location: place.trim() || null };
      const path = `/driver/trips/${tripId}/found-items`;
      setCaseNo((await api.request<{ case_no: string }>('POST', path, { body, idempotencyKey: keyFor({ path, body }) })).case_no);
    });

  if (!tripId || caseNo)
    return (
      <Screen
        title={caseNo ? '습득물을 신고했어요' : '습득물 신고'} onBack={back}
        footer={caseNo ? <Button title="내 문의에서 보기" onPress={() => router.replace('/support')} /> : null}>
        {caseNo ? <Note title={`접수 번호 ${caseNo}`}>운영자가 승객의 분실 신고와 맞춰 볼게요. 물건은 안전하게 보관해 주세요.</Note> : <Failure>운행 정보를 찾지 못했어요. 운행 화면에서 다시 열어 주세요.</Failure>}
      </Screen>
    );
  return (
    <Screen
      title="습득물 신고" subtitle="차에서 찾은 물건을 알려 주세요." onBack={back}
      footer={
        <>
          <Failure>{error}</Failure>
          <Button title="신고하기" busy={busy} disabled={!name.trim()} onPress={send} />
        </>
      }>
      <Field label="물건 이름" value={name} onChangeText={setName} maxLength={100} editable={!busy} placeholder="예: 무선 이어폰" />
      <Field label="특징 (선택)" value={features} onChangeText={setFeatures} maxLength={500} multiline editable={!busy} placeholder="예: 흰색, 파란색 케이스" />
      <Field label="찾은 위치 (선택)" value={place} onChangeText={setPlace} maxLength={200} editable={!busy} placeholder="예: 오른쪽 뒷좌석 밑" />
    </Screen>
  );
}

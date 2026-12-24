import { Button, Check, Failure, Field, Note, Screen, useIdempotencyKey, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { StyleSheet, Text, View } from 'react-native';

import { api } from '../auth/api';
import { pickAndUpload, type Registration, type Uploaded } from './api';
import { missingKinds, type Application, type Kind, type TaxiType } from './documents';
import { KINDS, TAXI_TYPES } from './labels';

const PLATE = /^[가-힣]{2}\s*[0-9]{2,3}\s*[가-힣]\s*[0-9]{4}$/;

export function ApplicationForm({ application, vehicle }: { application: Application | null; vehicle: Registration | null }) {
  const router = useRouter();
  const type = vehicle ? 'VEHICLE_CHANGE' : 'SIGNUP';
  const previous = application?.type === type && (application.status === 'NEEDS_INFO' || application.status === 'REJECTED') ? application : null;
  const [licenseNo, setLicenseNo] = useState('');
  const [plate, setPlate] = useState(previous?.vehicle.plate_number ?? '');
  const [taxiType, setTaxiType] = useState<TaxiType>(previous?.vehicle.taxi_type ?? 'MEDIUM');
  const [capacity, setCapacity] = useState(String(previous?.vehicle.capacity ?? 4));
  const [files, setFiles] = useState<Partial<Record<Kind, Uploaded>>>({});
  const upload = useTask();
  const submit = useTask();
  const keyFor = useIdempotencyKey();

  const seats = Number(capacity);
  const validSeats = seats >= 1 && seats <= 10;
  const validPlate = PLATE.test(plate.trim());
  const needed = missingKinds(type, previous, { plate_number: plate, taxi_type: taxiType, capacity: seats }, licenseNo.trim());
  const ready = validPlate && validSeats && needed.every((kind) => files[kind]) && (type === 'VEHICLE_CHANGE' || !!licenseNo.trim() || !!previous);

  const pick = (kind: Kind) =>
    upload.run(async () => {
      const uploaded = await pickAndUpload(kind);
      if (uploaded) setFiles((now) => ({ ...now, [kind]: uploaded }));
    });

  const send = () =>
    submit.run(async () => {
      const body = {
        type, previous_application_id: previous?.application_id ?? null, taxi_license_no: licenseNo.trim() || null,
        plate_number: plate.trim(), taxi_type: taxiType, capacity: seats, document_ids: needed.map((kind) => files[kind]!.document_id),
      };
      await api.request('POST', '/driver/applications', { body, idempotencyKey: keyFor(body) });
      router.dismissTo('/');
    });

  return (
    <Screen
      label="자격과 차량" title={type === 'SIGNUP' ? '자격과 차량을 등록해 주세요' : '바꿀 차량을 알려 주세요'}
      subtitle="승인되면 배차를 받을 수 있어요." onBack={() => router.dismissTo('/')}
      footer={
        <>
          <Failure>{submit.error}</Failure>
          <Button title="심사 신청하기" busy={submit.busy} disabled={!ready || upload.busy} onPress={send} />
        </>
      }>
      {previous?.reason ? <Note title={previous.status === 'REJECTED' ? '반려된 이유' : '보완할 내용'}>{previous.reason}</Note> : null}
      {type === 'SIGNUP' ? (
        <Field label={previous ? '택시운전자격번호 (바뀐 때만)' : '택시운전자격번호'} value={licenseNo} onChangeText={setLicenseNo} maxLength={30} />
      ) : null}
      <Field
        label="차량번호" value={plate} onChangeText={setPlate} maxLength={20} placeholder="서울 32바 4821"
        hint={plate.length >= 9 && !validPlate ? '지역까지 써 주세요. 예: 서울 32바 4821' : ''}
      />
      <View accessibilityRole="radiogroup" accessibilityLabel="차종">
        <Text style={styles.label}>차종</Text>
        {(Object.keys(TAXI_TYPES) as TaxiType[]).map((value) => (
          <Check key={value} label={TAXI_TYPES[value]} checked={taxiType === value} onChange={() => setTaxiType(value)} />
        ))}
      </View>
      <Field
        label="최대 탑승 인원" value={capacity} onChangeText={(value) => setCapacity(value.replace(/[^0-9]/g, ''))} maxLength={2} keyboardType="number-pad"
        hint={capacity && !validSeats ? '1명부터 10명까지 쓸 수 있어요.' : ''}
      />
      <View style={styles.files}>
        <Text style={styles.label}>서류 (JPG, PNG, PDF · 10MB까지)</Text>
        {needed.map((kind) => (
          <View key={kind} style={styles.file}>
            <View style={styles.fileText}>
              <Text style={styles.name}>{KINDS[kind]}</Text>
              <Text style={styles.sub} numberOfLines={1}>{files[kind]?.name ?? '아직 올리지 않았어요'}</Text>
            </View>
            <Button small kind="soft" title={files[kind] ? '다시 올리기' : '올리기'} disabled={upload.busy || submit.busy} onPress={() => pick(kind)} />
          </View>
        ))}
        {upload.busy ? <Text style={styles.sub}>서류를 올리고 있어요.</Text> : null}
        <Failure>{upload.error}</Failure>
        {previous?.status === 'NEEDS_INFO' && !needed.length ? <Text style={styles.sub}>다시 낼 서류가 없어요.</Text> : null}
      </View>
    </Screen>
  );
}

const styles = StyleSheet.create({
  label: { marginBottom: 8, fontSize: 14, fontWeight: '600', color: '#122440' },
  files: { gap: 12 },
  file: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  fileText: { flex: 1, minWidth: 0 },
  name: { fontSize: 14, fontWeight: '700', color: '#122440' },
  sub: { fontSize: 13, color: '#62728a' },
});

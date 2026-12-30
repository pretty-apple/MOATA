import { Button, Choices, color, Done, Failure, Field, Icon, Note, Screen, size, useIdempotencyKey, useTask, Text } from '@moata/shared';
import { useState, type ReactNode } from 'react';
import { Image, StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { pickAndUpload, type State, type Uploaded } from './api';
import { missingKinds, type Kind, type TaxiType } from './documents';
import { KINDS, TAXI_TYPES } from './labels';

const PLATE = /^[가-힣]{2}\s*[0-9]{2,3}\s*[가-힣]\s*[0-9]{4}$/;

type Props = State & { onBack?: () => void; onSent: () => void; extra?: ReactNode };

export function ApplicationForm({ application, vehicle, onBack, onSent, extra }: Props) {
  const type = vehicle ? 'VEHICLE_CHANGE' : 'SIGNUP';
  const previous = application?.type === type && (application.status === 'NEEDS_INFO' || application.status === 'REJECTED') ? application : null;
  const [page, setPage] = useState<'LICENSE' | 'VEHICLE'>(type === 'SIGNUP' ? 'LICENSE' : 'VEHICLE');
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
  const shown = needed.filter((kind) => (kind === 'VEHICLE_REGISTRATION') === (page === 'VEHICLE'));
  const licenseReady = (type === 'VEHICLE_CHANGE' || !!licenseNo.trim() || !!previous) && needed.every((kind) => kind === 'VEHICLE_REGISTRATION' || files[kind]);
  const ready = licenseReady && validPlate && validSeats && needed.every((kind) => files[kind]);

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
      onSent();
    });

  return (
    <Screen
      key={page}
      label={type === 'VEHICLE_CHANGE' ? '차량 변경' : previous ? '다시 신청' : page === 'LICENSE' ? '회원가입 2 / 3' : '회원가입 3 / 3'}
      title={type === 'VEHICLE_CHANGE' ? '바꿀 차량을 알려 주세요' : page === 'LICENSE' ? '자격 정보를 등록해 주세요' : '운행할 차량을 등록해 주세요'}
      subtitle={page === 'LICENSE' ? '얼굴 사진은 배차된 승객에게 보여요.' : '심사가 끝나면 결과를 알려 드려요.'}
      progress={type === 'VEHICLE_CHANGE' || previous ? undefined : page === 'LICENSE' ? 2 / 3 : 1}
      onBack={type === 'SIGNUP' && page === 'VEHICLE' ? () => setPage('LICENSE') : onBack}
      footer={
        <>
          <Failure>{submit.error}</Failure>
          {page === 'LICENSE' ? (
            <Button title="차량 정보 입력하기" disabled={!licenseReady || upload.busy} onPress={() => setPage('VEHICLE')} />
          ) : (
            <Button title="등록 신청하기" busy={submit.busy} disabled={!ready || upload.busy} onPress={send} />
          )}
          {extra}
        </>
      }>
      {previous?.reason ? <Note title={previous.status === 'REJECTED' ? '반려된 이유' : '보완할 내용'}>{previous.reason}</Note> : null}
      {page === 'LICENSE' ? (
        <Field icon="license" label={previous ? '택시운전자격번호 (바뀐 때만)' : '택시운전자격번호'} value={licenseNo} onChangeText={setLicenseNo} maxLength={30} />
      ) : (
        <>
          <Field
            label="차량번호" icon="car" value={plate} onChangeText={setPlate} maxLength={20} placeholder="서울 32바 4821"
            hint={/[0-9]{4}$/.test(plate.trim()) && !validPlate ? '지역까지 써 주세요. 예: 서울 32바 4821' : ''}
          />
          <View>
            <Text style={styles.label}>차종</Text>
            <Choices label="차종" items={(Object.keys(TAXI_TYPES) as TaxiType[]).map((value) => [value, TAXI_TYPES[value]] as const)} value={taxiType} onChange={setTaxiType} />
          </View>
          <Field
            label="최대 탑승 인원" icon="seat" value={capacity} onChangeText={(value) => setCapacity(value.replace(/[^0-9]/g, ''))} maxLength={2} keyboardType="number-pad"
            hint={capacity && !validSeats ? '1명부터 10명까지 쓸 수 있어요.' : ''}
          />
        </>
      )}
      <View style={styles.files}>
        <Text style={styles.label}>{page === 'LICENSE' ? '사진과 서류' : '서류'} (JPG, PNG, PDF · 10MB까지)</Text>
        {shown.map((kind) => (
          <View key={kind} style={styles.file}>
            {kind === 'DRIVER_PHOTO' && files[kind]
              ? <Image source={{ uri: files[kind].uri }} accessibilityLabel="찍은 얼굴 사진" style={styles.photo} />
              : <Icon name={files[kind] ? 'filed' : 'doc'} size={23} tint={files[kind] ? undefined : color.faint} />}
            <View style={styles.fileText}>
              <Text style={styles.name}>{KINDS[kind]}</Text>
              <Text style={styles.sub} numberOfLines={1}>{files[kind]?.name ?? (kind === 'DRIVER_PHOTO' ? '밝은 곳에서 정면을 찍어 주세요' : '아직 올리지 않았어요')}</Text>
              {files[kind] ? <Done text="첨부 완료" /> : null}
            </View>
            <Button small kind="soft" title={(files[kind] ? '다시 ' : '') + (kind === 'DRIVER_PHOTO' ? '찍기' : '올리기')} disabled={upload.busy || submit.busy} onPress={() => pick(kind)} />
          </View>
        ))}
        {upload.busy ? <Text style={styles.sub}>서류를 올리고 있어요.</Text> : null}
        <Failure>{upload.error}</Failure>
        {previous?.status === 'NEEDS_INFO' && !shown.length ? <Text style={styles.sub}>다시 낼 서류가 없어요.</Text> : null}
      </View>
    </Screen>
  );
}

const styles = StyleSheet.create({
  label: { marginBottom: 7, fontSize: size.text, fontWeight: '700', color: color.ink },
  files: { paddingTop: 18, gap: 16, borderTopWidth: 1, borderTopColor: color.line },
  file: { flexDirection: 'row', alignItems: 'center', gap: 12 },
  photo: { width: 56, height: 56, borderRadius: 28 },
  fileText: { flex: 1, minWidth: 0, gap: 3 },
  name: { fontSize: size.body, fontWeight: '700', color: color.ink },
  sub: { fontSize: size.note, color: color.sub },
});

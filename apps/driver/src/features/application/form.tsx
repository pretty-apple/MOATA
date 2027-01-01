import { Button, Choices, color, Done, Failure, Field, Icon, Note, Screen, size, useIdempotencyKey, useTask, Text } from '@moata/shared';
import { useState, type ReactNode } from 'react';
import { Image, StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { pickAndUpload, type State, type Uploaded } from './api';
import { missingKinds, type Kind, type Ownership, type TaxiType } from './documents';
import { KINDS, OWNERSHIPS, TAXI_TYPES } from './labels';

const SEATS: Record<TaxiType, string> = { MEDIUM: '4', LARGE: '8', DELUXE: '4' };
const PLATE = /^[가-힣]{2}\s*[0-9]{2,3}\s*[가-힣]\s*[0-9]{4}$/;

type Props = State & { onBack?: () => void; onSent: () => void; extra?: ReactNode };

export function ApplicationForm({ application, vehicle, onBack, onSent, extra }: Props) {
  const type = vehicle ? 'VEHICLE_CHANGE' : 'SIGNUP';
  const previous = application?.type === type && (application.status === 'NEEDS_INFO' || application.status === 'REJECTED') ? application : null;
  const [page, setPage] = useState<'LICENSE' | 'VEHICLE'>(type === 'SIGNUP' ? 'LICENSE' : 'VEHICLE');
  const [licenseNo, setLicenseNo] = useState('');
  const before = previous?.vehicle;
  const [ownership, setOwnership] = useState<Ownership | ''>(before?.ownership ?? vehicle?.ownership ?? '');
  const [company, setCompany] = useState(before?.company_name ?? vehicle?.company_name ?? '');
  const [plate, setPlate] = useState(before?.plate_number ?? '');
  const [model, setModel] = useState(before?.model ?? '');
  const [paint, setPaint] = useState(before?.color ?? '');
  const [taxiType, setTaxiType] = useState<TaxiType>(before?.taxi_type ?? 'MEDIUM');
  const [capacity, setCapacity] = useState(String(before?.capacity ?? SEATS.MEDIUM));
  const [files, setFiles] = useState<Partial<Record<Kind, Uploaded>>>({});
  const upload = useTask();
  const submit = useTask();
  const keyFor = useIdempotencyKey();

  const seats = Number(capacity);
  const validSeats = seats >= 1 && seats <= 10;
  const validPlate = PLATE.test(plate.trim());
  const isCompany = ownership === 'CORPORATE';
  const owner = { ownership: ownership || 'PERSONAL', company_name: isCompany ? company.trim() : null } as const;
  const needed = missingKinds(type, previous, { plate_number: plate, taxi_type: taxiType, capacity: seats, ...owner }, licenseNo.trim());
  const shown = needed.filter((kind) => (kind === 'VEHICLE_REGISTRATION') === (page === 'VEHICLE'));
  const licenseReady = (type === 'VEHICLE_CHANGE' || !!licenseNo.trim() || !!previous) && needed.every((kind) => kind === 'VEHICLE_REGISTRATION' || files[kind]);
  const ready = licenseReady && !!ownership && (!isCompany || !!company.trim()) && validPlate && !!model.trim() && !!paint.trim() && validSeats && needed.every((kind) => files[kind]);

  const pick = (kind: Kind) =>
    upload.run(async () => {
      const uploaded = await pickAndUpload(kind);
      if (uploaded) setFiles((now) => ({ ...now, [kind]: uploaded }));
    });

  const send = () =>
    submit.run(async () => {
      const body = {
        type, previous_application_id: previous?.application_id ?? null, taxi_license_no: licenseNo.trim() || null,
        plate_number: plate.trim(), taxi_type: taxiType, capacity: seats, ...owner, model: model.trim(), color: paint.trim(),
        document_ids: needed.map((kind) => files[kind]!.document_id),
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
          <View>
            <Text style={styles.label}>운행 형태</Text>
            <Choices label="운행 형태" items={(Object.keys(OWNERSHIPS) as Ownership[]).map((value) => [value, OWNERSHIPS[value]] as const)} value={ownership} onChange={setOwnership} />
          </View>
          {isCompany ? <Field label="소속 회사" value={company} onChangeText={setCompany} maxLength={50} placeholder="택시운전자격증명에 적힌 회사 이름" /> : null}
          <Field
            label="차량번호" icon="car" value={plate} onChangeText={setPlate} maxLength={20} placeholder="서울 32바 4821"
            hint={/[0-9]{4}$/.test(plate.trim()) && !validPlate ? '지역까지 써 주세요. 예: 서울 32바 4821' : ''}
          />
          <View>
            <Text style={styles.label}>차종</Text>
            <Choices label="차종" items={(Object.keys(TAXI_TYPES) as TaxiType[]).map((value) => [value, TAXI_TYPES[value]] as const)} value={taxiType} onChange={(value) => { setTaxiType(value); setCapacity(SEATS[value]); }} />
          </View>
          <Field label="차량 모델" value={model} onChangeText={setModel} maxLength={30} placeholder="예: 쏘나타" />
          <Field label="차량 색상" value={paint} onChangeText={setPaint} maxLength={20} placeholder="예: 은색" />
          <Field
            label="최대 탑승 인원" icon="seat" value={capacity} onChangeText={(value) => setCapacity(value.replace(/[^0-9]/g, ''))} maxLength={2} keyboardType="number-pad"
            hint={capacity && !validSeats ? '1명부터 10명까지 쓸 수 있어요.' : ''}
          />
        </>
      )}
      <View style={styles.files}>
        <Text style={styles.label}>{page === 'LICENSE' ? '사진과 서류' : '서류'} (JPG, PNG, PDF · 10MB까지)</Text>
        {shown.some((kind) => kind === 'DRIVER_LICENSE' || kind === 'VEHICLE_REGISTRATION') ? (
          <Note title="주민등록번호 뒷자리는 가리고 올려 주세요">{page === 'VEHICLE' && isCompany ? '차량등록증의 소유자가 소속 회사와 같은지 확인해요.' : '보이면 다시 올려 달라고 요청할 수 있어요.'}</Note>
        ) : null}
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

import { Button, Failure, Note, Rows } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { useApplication } from './api';
import { vehicleRows } from './labels';

export function ApplicationStatus() {
  const router = useRouter();
  const { state, error, load } = useApplication();
  const open = () => router.push('/application');
  if (error)
    return (
      <>
        <Failure>{error}</Failure>
        <Button kind="soft" title="다시 시도" onPress={load} />
      </>
    );
  if (!state) return <ActivityIndicator accessibilityLabel="불러오는 중" />;
  const { application, vehicle } = state;
  const status = application?.status;
  return (
    <>
      {!application ? (
        <Note title="자격과 차량을 등록하고 승인받으면 배차를 받을 수 있어요.">운전면허증, 택시운전자격증, 차량등록증을 준비해 주세요.</Note>
      ) : status === 'SUBMITTED' ? (
        <Note title="심사하고 있어요">결과가 나오면 이 화면에서 볼 수 있어요.</Note>
      ) : status === 'APPROVED' ? (
        <Note title="심사를 통과했어요">영업 화면을 준비하고 있어요.</Note>
      ) : (
        <Note title={status === 'REJECTED' ? '신청이 반려됐어요' : '보완이 필요해요'}>{application.reason ?? ''}</Note>
      )}
      {vehicle ? <Rows items={vehicleRows(vehicle)} /> : null}
      {application && status !== 'APPROVED' ? <Rows items={[['신청한 차량', ''], ...vehicleRows(application.vehicle)]} /> : null}
      {status === 'SUBMITTED' ? (
        <Button kind="soft" title="새로고침" onPress={load} />
      ) : (
        <Button
          kind={status === 'APPROVED' ? 'soft' : 'primary'}
          title={!application ? '등록하기' : status === 'APPROVED' ? '차량 바꾸기' : '다시 신청하기'} onPress={open}
        />
      )}
    </>
  );
}

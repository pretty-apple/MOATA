import { Button, Note, Rows } from '@moata/shared';
import { useRouter } from 'expo-router';

import type { State } from './api';
import { KINDS, RESULTS, vehicleRows } from './labels';

export function statusTitle({ application, vehicle }: State): string {
  if (vehicle) return '기사님, 반가워요';
  if (application?.status === 'NEEDS_INFO') return '서류를 다시 확인해 주세요';
  if (application?.status === 'REJECTED') return '등록 신청이 반려됐어요';
  return '서류를 확인하고 있어요';
}

export function ApplicationStatus({ application, vehicle, onRefresh }: State & { onRefresh: () => void }) {
  const router = useRouter();
  if (!application) return null;
  const { status, reason, documents } = application;
  return (
    <>
      {status === 'APPROVED' ? (
        <Note title="심사를 통과했어요">배차 대기를 시작할 수 있어요.</Note>
      ) : status === 'SUBMITTED' ? (
        <Note title="결과는 알림으로 알려 드려요">앱을 닫아도 괜찮아요. 서류가 부족하면 보완을 요청해요.</Note>
      ) : (
        <Note title="운영자가 남긴 사유">{reason ?? ''}</Note>
      )}
      {vehicle ? <Rows items={vehicleRows(vehicle)} /> : null}
      {status === 'APPROVED' ? null : (
        <>
          <Rows items={documents.map(({ kind, result }) => [KINDS[kind], status === 'REJECTED' ? '다시 제출' : RESULTS[result]])} />
          <Rows items={[['신청한 차량', ''], ...vehicleRows(application.vehicle)]} />
        </>
      )}
      {vehicle ? null : <Note title="승인 전에는 출근할 수 없어요.">승인되면 배차 대기를 시작할 수 있어요.</Note>}
      {status === 'SUBMITTED' ? (
        <Button title="심사 상태 새로고침" onPress={onRefresh} />
      ) : (
        <Button kind={status === 'APPROVED' ? 'soft' : 'primary'} title={status === 'APPROVED' ? '차량 바꾸기' : '다시 신청하기'} onPress={() => router.push('/application')} />
      )}
    </>
  );
}

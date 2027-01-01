import { Button, color, Done, LinkRow, Note, Rows, size, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import { StyleSheet, View } from 'react-native';

import type { State } from './api';
import type { Application } from './documents';
import { KINDS, RESULTS, vehicleRows } from './labels';

export function statusTitle({ application }: State): string {
  if (application?.status === 'APPROVED') return '심사를 통과했어요';
  if (application?.status === 'NEEDS_INFO') return '서류를 다시 확인해 주세요';
  if (application?.status === 'REJECTED') return '등록 신청이 반려됐어요';
  return '서류를 확인하고 있어요';
}

export function ApplicationStatus({ application, vehicle }: State) {
  if (!application) return null;
  const { status, reason, documents } = application;
  if (status === 'APPROVED') return <Note title="배차 대기를 시작할 수 있어요" />;
  return (
    <>
      <View>
        {documents.map(({ document_id, kind, result }) => {
          const isRejected = status === 'REJECTED' || result === 'RESUBMIT';
          return <LinkRow key={document_id} icon="doc" title={KINDS[kind]} right={isRejected ? <Text style={styles.again}>{RESULTS.RESUBMIT}</Text> : <Done text={RESULTS[result]} />} />;
        })}
      </View>
      <View style={styles.part}>
        {status === 'SUBMITTED' ? (
          <>
            <LinkRow icon="bell" title="결과는 알림으로 알려 드려요" sub="앱을 닫아도 괜찮아요." />
            <LinkRow icon="edit" title="서류가 부족하면 보완을 요청해요" />
          </>
        ) : (
          <>
            <LinkRow icon="memo" tint={color.bad} title="운영자가 남긴 사유" sub={reason ?? ''} />
            <LinkRow icon="refresh" title="다시 신청하면 새로 심사해요" />
          </>
        )}
      </View>
      <Rows items={[['신청한 차량', ''], ...vehicleRows(application.vehicle)]} />
      {vehicle ? null : <Note title="승인 전에는 출근할 수 없어요.">승인되면 배차 대기를 시작할 수 있어요.</Note>}
    </>
  );
}

export function ApplicationAction({ status, onRefresh }: { status: Application['status']; onRefresh: () => void }) {
  const router = useRouter();
  if (status === 'SUBMITTED') return <Button title="심사 상태 새로고침" onPress={onRefresh} />;
  return <Button title={status === 'APPROVED' ? '차량 바꾸기' : '다시 신청하기'} onPress={() => router.push('/application')} />;
}

const styles = StyleSheet.create({
  part: { paddingTop: 12, borderTopWidth: 1, borderTopColor: color.line },
  again: { fontSize: size.text, fontWeight: '800', color: color.bad },
});

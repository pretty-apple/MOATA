import { Button, color, Failure, Note, Rows, Screen, useTask } from '@moata/shared';
import { useLocalSearchParams, useRouter } from 'expo-router';
import { useEffect, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import { api } from '../../features/auth/api';
import { categoryName, STATUS, timeOf, type CaseDetail } from '../../features/support';

export default function SupportCase() {
  const router = useRouter();
  const { caseId } = useLocalSearchParams<{ caseId: string }>();
  const [found, setFound] = useState<CaseDetail | null>(null);
  const { error, run } = useTask();
  const load = () => run(async () => setFound(await api.request<CaseDetail>('GET', `/driver/cases/${caseId}`)));
  useEffect(() => void load(), [caseId]);

  return (
    <Screen title="문의 내용" onBack={() => router.dismissTo('/support')}>
      {error ? (
        <>
          <Failure>{error}</Failure>
          <Button kind="soft" title="다시 불러오기" onPress={load} />
        </>
      ) : found ? (
        <>
          <Rows items={[['접수 번호', found.case_no], ['분류', categoryName(found.category)], ['상태', STATUS[found.status]], ['보낸 시각', timeOf(found.created_at)]]} />
          <Note title="보낸 내용">{found.body}</Note>
          {found.replies.map((reply) => (
            <Note key={reply.reply_id} title={`답변 · ${timeOf(reply.sent_at)}`}>{reply.body}</Note>
          ))}
          {found.replies.length ? null : <Note title="답변을 준비하고 있어요." />}
        </>
      ) : (
        <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
      )}
    </Screen>
  );
}

import { Button, Failure, Note, useTask } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';

import { api } from '../auth/api';
import { createPartyApi } from '../party/api';
import { isRefused, recoveryOf } from './call';
import type { RideKind, RideRoute } from './handoff';
import { openOnly, openParty } from './restart';

type Problem = { isUnsure: boolean; fix: 'PAY' | 'RESTRICTED' | 'PARTY' | { callId: string } | null };

export function useApply(session: number, kind: RideKind) {
  const { busy, error, run } = useTask();
  const [problem, setProblem] = useState<Problem | null>(null);
  const [sent, setSent] = useState(kind);
  const findFix = async (e: unknown): Promise<Problem['fix']> => {
    const recovery = recoveryOf(e);
    if (recovery === 'CARD' || recovery === 'UNPAID') return 'PAY';
    if (recovery === 'RESTRICTED') return recovery;
    if (recovery !== 'CALL') return null;
    const callId = await createPartyApi(api.inSession(session)).currentCall().catch(() => null);
    return callId ? { callId } : 'PARTY';
  };
  const start = (send: () => Promise<void>) =>
    run(async () => {
      setProblem(null);
      setSent(kind);
      try {
        await send();
      } catch (e) {
        setProblem({ isUnsure: !isRefused(e), fix: await findFix(e) });
        throw e;
      }
    });
  return { busy, error: sent === kind ? error : '', problem, run: start };
}

export function ApplyFailure({ applying: { error, problem }, route }: { applying: ReturnType<typeof useApply>; route: RideRoute }) {
  const router = useRouter();
  if (!error) return null;
  const fix = problem?.fix;
  return (
    <>
      <Failure>{error}</Failure>
      {problem?.isUnsure ? <Note title="신청 결과를 확인하지 못했어요">같은 내용으로 다시 눌러도 두 번 접수되지 않아요.</Note> : null}
      {fix === 'PAY' ? <Button kind="soft" title="카드와 미결제 요금 확인하기" onPress={() => router.push('/me/pay')} /> : null}
      {fix === 'RESTRICTED' ? <Button kind="soft" title="내 이용 제한 확인하기" onPress={() => router.push('/me/restrictions')} /> : null}
      {fix === 'PARTY' ? <Button kind="soft" title="일행 확인하기" onPress={() => openParty(router, route)} /> : null}
      {fix && typeof fix === 'object' ? <Button kind="soft" title="진행 중인 호출 보기" onPress={() => openOnly(router, { pathname: '/calls/[callId]', params: { callId: fix.callId } })} /> : null}
    </>
  );
}

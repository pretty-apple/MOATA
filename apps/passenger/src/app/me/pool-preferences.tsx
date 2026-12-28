import { Button, Failure, Note, Screen } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { LimitControls, LimitRows, LoadFailure } from '../../features/pool/controls';
import { PoolSession, pool, useDraft, useLive, useWrite } from '../../features/pool/session';
import { changedFields, isSupported } from '../../features/pool/state';

export default function PoolPreferencesScreen() {
  return (
    <PoolSession>
      <PoolPreferences />
    </PoolSession>
  );
}

function PoolPreferences() {
  const router = useRouter();
  const { seen, failure, busy, isReady, load, current, drop } = useLive(() => pool.readPreferences());
  const [draft, setDraft] = useDraft(seen?.value ?? null, failure);
  const saving = useWrite(load, () => {
    drop();
    setDraft({});
  }, draft);
  const canEdit = !!seen && isSupported(seen.value);
  const isChanged = !!seen && Object.keys(changedFields(seen.value, draft)).length > 0;
  const save = () => {
    const fresh = current();
    const changes = fresh && isSupported(fresh.value) ? changedFields(fresh.value, draft) : {};
    if (!Object.keys(changes).length) return;
    void saving.write(changes, (key) => pool.savePreferences(changes, key), () => setDraft({}));
  };

  return (
    <Screen
      title="기본 동승 조건" subtitle="다음에 동승을 신청할 때 이 조건으로 시작해요." onBack={() => (router.canGoBack() ? router.back() : router.replace('/me'))}
      footer={canEdit ? <Button title="저장하기" busy={saving.busy} disabled={!isChanged || !isReady} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={load} />
      {seen && canEdit ? (
        <>
          <Note title="중형 택시 · 같은 성별끼리">지금 이용 중인 호출의 조건은 바뀌지 않아요.</Note>
          <LimitControls saved={seen.value} draft={draft} disabled={saving.busy} onChange={setDraft} />
        </>
      ) : seen ? (
        <>
          <Note title="저장된 조건은 여기서 바꿀 수 없어요">지금은 중형 택시를 같은 성별끼리 타는 조건만 바꿀 수 있어요.</Note>
          <LimitRows saved={seen.value} />
        </>
      ) : busy ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      <Failure>{saving.error}</Failure>
    </Screen>
  );
}

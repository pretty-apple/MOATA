import { Button, Failure, Note, Screen, color } from '@moata/shared';
import { useRouter } from 'expo-router';
import { ActivityIndicator } from 'react-native';

import { LimitControls, LimitRows, LoadFailure } from '../../features/pool/controls';
import { PoolSession, usePreferences } from '../../features/pool/session';
import { TEXT, isSupported } from '../../features/pool/state';

export default function PoolPreferencesScreen() {
  return (
    <PoolSession>
      <PoolPreferences />
    </PoolSession>
  );
}

function PoolPreferences() {
  const router = useRouter();
  const { seen, failure, busy, isReady, load, edits, edit, save, isSaving, error } = usePreferences();
  const canEdit = !!seen && isSupported(seen.value);
  const isChanged = Object.keys(edits).length > 0;

  return (
    <Screen
      title={TEXT.title} subtitle={TEXT.subtitle} onBack={() => (router.canGoBack() ? router.back() : router.replace('/me'))}
      footer={canEdit ? <Button title={TEXT.save} busy={isSaving} disabled={!isChanged || !isReady} onPress={save} /> : null}>
      <LoadFailure failure={failure} busy={busy} onRetry={load} />
      {seen && canEdit ? (
        <>
          <Note title={TEXT.editable.title}>{TEXT.editable.body}</Note>
          <LimitControls saved={seen.value} draft={edits} disabled={isSaving || !isReady} onChange={edit} />
        </>
      ) : seen ? (
        <>
          <Note title={TEXT.locked.title}>{TEXT.locked.body}</Note>
          <LimitRows saved={seen.value} />
        </>
      ) : busy ? (
        <ActivityIndicator color={color.primary} accessibilityLabel={TEXT.loading} />
      ) : null}
      <Failure>{error}</Failure>
    </Screen>
  );
}

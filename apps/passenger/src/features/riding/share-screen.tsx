import { Button, Failure, Note, Rows, color, koreaTime, useTask } from '@moata/shared';
import { useState } from 'react';
import { Share, StyleSheet, Text } from 'react-native';

import { DangerLink, Page, VehicleCard } from './parts';
import type { Vehicle } from './ride';
import type { createShare, Shared } from './share';

type Props = { share: ReturnType<typeof createShare>; record: Shared | null; vehicle: Vehicle; onBack: () => void; onEmergency: () => void };

export function ShareScreen({ share, record, vehicle, onBack, onEmergency }: Props) {
  const { busy, error, run } = useTask();
  const [isLinkShown, setLinkShown] = useState(false);

  const send = async ({ share_url }: Shared) => {
    try {
      await Share.share({ message: share_url });
      setLinkShown(false);
    } catch {
      setLinkShown(true);
    }
  };

  if (!record)
    return (
      <Page title="안심 귀가 공유" subtitle="보호자에게 링크로 알려요." onBack={onBack} footer={<Button title="공유 시작" busy={busy} onPress={() => run(async () => send(await share.start()))} />}>
        <Failure>{error}</Failure>
        <Note title="이 휴대폰에서 시작한 공유가 없어요">전에 보낸 링크가 있으면 다시 시작할 때 같은 링크를 보내요.</Note>
        <VehicleCard vehicle={vehicle} />
        <Shares />
        <Note title="최대 3시간 동안 볼 수 있고, 내리면 바로 끝나요." />
        <DangerLink title="긴급 도움 및 신고" onPress={onEmergency} />
      </Page>
    );
  return (
    <Page
      title="안심 귀가 공유" subtitle={`공유 중 · ${koreaTime(record.started_at)}부터 · 내리면 자동으로 끝나요.`} onBack={onBack}
      footer={
        <>
          <Button kind="soft" title="공유 링크 다시 보내기" disabled={busy} onPress={() => run(() => send(record))} />
          <Button title="공유 종료" busy={busy} onPress={() => run(share.stop)} />
        </>
      }>
      <Failure>{error}</Failure>
      <VehicleCard vehicle={vehicle} />
      <Shares />
      <Note title="공유 창을 닫아도 공유는 켜져 있어요">{`늦어도 ${koreaTime(record.expires_at)}에 끝나요. 필요하면 직접 끝낼 수 있어요.`}</Note>
      {isLinkShown ? (
        <>
          <Note title="공유 창을 열지 못했어요">아래 링크를 길게 눌러 복사해 보내 주세요.</Note>
          <Text selectable style={styles.link}>{record.share_url}</Text>
        </>
      ) : null}
      <DangerLink title="긴급 도움 및 신고" onPress={onEmergency} />
    </Page>
  );
}

const Shares = () => <Rows items={[['공유하는 정보', '탑승 중인 택시 위치 · 차량 번호'], ['공유하지 않는 정보', '다른 승객과 하차지']]} />;

const styles = StyleSheet.create({ link: { fontSize: 14, lineHeight: 20, color: color.ink } });

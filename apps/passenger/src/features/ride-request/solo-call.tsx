import { color, Heading, Choices, size, Text, useIdempotencyKey } from '@moata/shared';
import { useRouter } from 'expo-router';
import { useState } from 'react';
import { StyleSheet, View } from 'react-native';

import { api } from '../auth/api';
import { CardChoice, type useCards } from '../reservation/CardChoice';
import { fillAddress } from '../reservation/reservation';
import { createCall, inSession } from './api';
import type { useApply } from './apply';
import { createApply, createdCall, ON_SITE, pickMethod } from './call';
import { matchingHref, SOLO_HEADCOUNTS, soloConditions, type RideRoute } from './handoff';
import { openOnly } from './restart';

type Given = { session: number; route: RideRoute | null; headcount: number; choice: ReturnType<typeof useCards>; applying: ReturnType<typeof useApply> };

export function useSoloCall({ session, route, headcount, choice, applying }: Given) {
  const router = useRouter();
  const keyOf = useIdempotencyKey();
  const [isOnSite, setOnSite] = useState(false);
  const [send] = useState(() => inSession(session));
  const [post] = useState(() => createApply((body) => createCall(body, keyOf(body), send), () => api.clock.past() ?? Date.now()));
  const methodId = pickMethod(isOnSite ? ON_SITE : choice.cardId, choice.cards);
  const apply = () =>
    applying.run(async () => {
      if (!route || !methodId) return;
      const ends = { origin: fillAddress(route.origin), destination: fillAddress(route.destination) };
      openOnly(router, matchingHref(createdCall(await post(ends, soloConditions(headcount), methodId))));
    });
  return { methodId, setOnSite, apply };
}

type Props = { solo: ReturnType<typeof useSoloCall>; choice: Given['choice']; busy: boolean };

export function SoloPane({ solo, choice, busy }: Props) {
  return (
    <>
      <Text style={styles.sub}>{`신청하면 지금 출발하는 택시를 최대 ${soloConditions(1).waitLimitMinutes}분 동안 찾아요. 승차장은 택시가 정해지면 알려 드려요.`}</Text>
      <CardChoice choice={choice} busy={busy} onSite={{ isOn: solo.methodId === ON_SITE, onChange: solo.setOnSite }} />
    </>
  );
}

export function HeadcountChoice({ value, busy, onChange }: { value: number; busy: boolean; onChange: (count: (typeof SOLO_HEADCOUNTS)[number]) => void }) {
  return (
    <View style={styles.section}>
      <Heading title="타는 사람 (나 포함)" />
      <Choices label="타는 사람 (나 포함)" items={SOLO_HEADCOUNTS.map((count) => [count, `${count}명`] as const)} value={value as (typeof SOLO_HEADCOUNTS)[number]} disabled={busy} onChange={onChange} />
    </View>
  );
}

const styles = StyleSheet.create({
  section: { gap: 10 },
  sub: { fontSize: size.note, lineHeight: 19, color: color.sub },
});

import { color, Icon, Logo, size, Text } from '@moata/shared';
import { useRouter } from 'expo-router';
import type { ReactNode } from 'react';
import { Image, ImageBackground, type ImageSourcePropType, Pressable, ScrollView, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api } from '../auth/api';
import type { Favorite } from '../places/api';
import { nameLabel, toPlace } from '../places/places';
import { destinationHref, rideHref } from '../ride-request/handoff';
import { agoText, couponText, usableCoupons } from './home';
import { type Here, useHere } from './useHere';
import { useHome } from './useHome';

const ART = {
  hero: require('../../../assets/home/hero.jpg'),
  coupon: require('../../../assets/home/coupon.jpg'),
  taxi: require('../../../assets/home/taxi.png'),
  clock: require('../../../assets/home/clock.png'),
  people: require('../../../assets/home/people.png'),
  house: require('../../../assets/home/house.png'),
  office: require('../../../assets/home/office.png'),
};
const HERE: Record<Exclude<Here['state'], 'FOUND'>, string> = { FINDING: '찾는 중', OFF: '위치 켜기', FAILED: '다시 찾기' };
const BASIC = ['HOME', 'WORK'] as const;

type Props = { status: ReactNode; canCall: boolean; canAskLocation: boolean; bar: ReactNode };

export function HomeScreen({ status, canCall, canAskLocation, bar }: Props) {
  const router = useRouter();
  const { me, wallet, favorites, trip } = useHome();
  const { here, retry } = useHere(canAskLocation);
  const place = here.state === 'FOUND' ? here.district : HERE[here.state];
  const coupon = couponText(wallet);
  const openPlaces = () => router.push('/me/places');

  return (
    <SafeAreaView edges={['top', 'left', 'right', 'bottom']} style={styles.screen}>
      <View style={styles.header}>
        <Logo />
        <Pressable onPress={retry} accessibilityRole="button" accessibilityLabel={`현재 위치 ${place}`} accessibilityHint="누르면 지금 위치를 다시 찾아요" style={({ pressed }) => [styles.here, pressed ? styles.pressed : null]}>
          <Icon name="pin" size={18} />
          <View style={styles.shrink}>
            <Text numberOfLines={1} maxFontSizeMultiplier={1.3} style={styles.district}>{place}</Text>
            <Text numberOfLines={1} maxFontSizeMultiplier={1.3} style={styles.tiny}>현재 위치</Text>
          </View>
        </Pressable>
      </View>
      <ScrollView contentContainerStyle={styles.body}>
        <View style={styles.greeting}>
          <Text accessibilityRole="header" style={styles.hello}>{me ? `안녕하세요, ${me.name}님!` : '안녕하세요!'}</Text>
          <Text style={styles.sub}>🚕 오늘도 모아타와 함께 안전하게 이동하세요.</Text>
        </View>

        {status}
        {canCall ? (
          <Pressable onPress={() => router.push(rideHref('SOLO'))} accessibilityRole="button" accessibilityLabel="택시 부르기" style={({ pressed }) => (pressed ? styles.pressed : null)}>
            <ImageBackground source={ART.hero} style={styles.hero} imageStyle={styles.round}>
              <Text style={styles.heroTitle}>{'같이 타면 나눠 내요,\n택시 부르기'}</Text>
              <Text style={styles.heroSub}>목적지만 고르면 바로 출발해요</Text>
              <View style={styles.go}>
                <Text style={styles.goText}>바로 가기</Text>
                <Icon name="next" size={14} tint={color.white} />
              </View>
            </ImageBackground>
          </Pressable>
        ) : null}

        <View style={styles.menu}>
          <Shortcut art={ART.taxi} name="택시 호출" onPress={canCall ? () => router.push(rideHref('SOLO')) : undefined} />
          <Shortcut art={ART.clock} name="예약 호출" onPress={canCall ? () => router.push(rideHref('RESERVATION')) : undefined} />
          <Shortcut art={ART.people} name="같이 타기" onPress={canCall ? () => router.push(rideHref('PARTY')) : undefined} />
        </View>

        <Pressable onPress={() => router.push('/me/benefits')} accessibilityRole="button" accessibilityLabel={`${coupon.title}, ${coupon.note}`} style={({ pressed }) => (pressed ? styles.pressed : null)}>
          <ImageBackground source={ART.coupon} style={styles.coupon} imageStyle={styles.round}>
            <Text style={styles.couponNote}>{coupon.note}</Text>
            <Text style={styles.couponTitle}>{coupon.title}</Text>
          </ImageBackground>
        </Pressable>

        <Text accessibilityRole="header" style={styles.heading}>자주 가는 목적지</Text>
        <ScrollView horizontal showsHorizontalScrollIndicator={false} style={styles.chips} contentContainerStyle={styles.chipRow}>
          {favorites
            ? BASIC.filter((label) => !favorites.some((one) => one.label === label)).map((label) => (
                <Chip key={label} label={label} title={`${nameLabel(label)} 등록하기`} onPress={openPlaces} />
              ))
            : null}
          {[...(favorites ?? [])].sort((a, b) => rank(a) - rank(b)).map((one) => (
            <Chip
              key={one.favorite_place_id} label={one.label} title={one.label === 'ETC' ? one.name : `${nameLabel(one.label)}${one.label === 'HOME' ? '으로' : '로'} 바로 가기`}
              onPress={canCall ? () => router.push(destinationHref(toPlace(one))) : undefined}
            />
          ))}
          <Chip title="+ 목적지 추가" onPress={openPlaces} />
        </ScrollView>

        <View style={styles.headingRow}>
          <Text accessibilityRole="header" style={styles.heading}>내 이용 현황</Text>
          <Pressable onPress={() => router.push('/me/trips')} accessibilityRole="button" hitSlop={12}><Text style={styles.more}>전체 보기</Text></Pressable>
        </View>
        <Card
          title="최근 이용 내역"
          note={trip ? `${trip.origin_name ?? '출발지'} → ${trip.destination_name ?? '목적지'} · ${agoText(trip.started_at, api.clock.now() ?? Date.now())}` : trip === null ? '아직 이용한 내역이 없어요.' : '이용 내역에서 확인해 주세요.'}
          onPress={() => router.push(trip ? { pathname: '/me/trips/[tripId]', params: { tripId: trip.trip_id } } : '/me/trips')}
        />
        <Card isTinted title="내 정보 바로가기" note={me?.name ?? '내 정보 보기'} right={wallet ? `쿠폰 ${usableCoupons(wallet)}장` : undefined} onPress={() => router.push('/me')} />
      </ScrollView>
      {bar}
    </SafeAreaView>
  );
}

const ORDER: Favorite['label'][] = ['HOME', 'WORK', 'SCHOOL', 'ETC'];
const rank = (one: Favorite) => ORDER.indexOf(one.label);

function Shortcut({ art, name, onPress }: { art: ImageSourcePropType; name: string; onPress?: () => void }) {
  return (
    <Pressable onPress={onPress} disabled={!onPress} accessibilityRole="button" accessibilityLabel={name} accessibilityState={{ disabled: !onPress }} style={({ pressed }) => [styles.shortcut, !onPress ? styles.off : pressed ? styles.pressed : null]}>
      <Image source={art} accessible={false} style={styles.art} />
      <Text maxFontSizeMultiplier={1.3} style={styles.shortcutName}>{name}</Text>
    </Pressable>
  );
}

function Chip({ label, title, onPress }: { label?: Favorite['label']; title: string; onPress?: () => void }) {
  const art = label === 'HOME' ? ART.house : label === 'WORK' ? ART.office : null;
  return (
    <Pressable onPress={onPress} disabled={!onPress} accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ disabled: !onPress }} style={({ pressed }) => [styles.chip, !onPress ? styles.off : pressed ? styles.pressed : null]}>
      {art ? <Image source={art} accessible={false} style={styles.chipArt} /> : label ? <Icon name="pin" size={18} /> : null}
      <Text numberOfLines={1} style={styles.chipText}>{title}</Text>
    </Pressable>
  );
}

function Card({ title, note, right, isTinted, onPress }: { title: string; note: string; right?: string; isTinted?: boolean; onPress: () => void }) {
  return (
    <Pressable onPress={onPress} accessibilityRole="button" accessibilityLabel={[title, note, right].filter(Boolean).join(', ')} style={({ pressed }) => [styles.card, isTinted ? styles.tinted : null, pressed ? styles.pressed : null]}>
      <View style={styles.fill}>
        <Text style={styles.cardTitle}>{title}</Text>
        <Text style={styles.cardNote}>{note}</Text>
      </View>
      {right ? <Text style={styles.cardRight}>{right}</Text> : null}
      <Icon name="next" size={18} tint={color.faint} />
    </Pressable>
  );
}

const styles = StyleSheet.create({
  screen: { flex: 1, backgroundColor: color.white },
  header: { minHeight: 60, paddingHorizontal: 20, paddingVertical: 6, flexDirection: 'row', alignItems: 'center', gap: 4 },
  here: { marginLeft: 'auto', flexShrink: 1, minHeight: 44, paddingHorizontal: 10, paddingVertical: 4, flexDirection: 'row', alignItems: 'center', gap: 6, borderWidth: 1, borderColor: color.line, borderRadius: 12, backgroundColor: color.white },
  shrink: { flexShrink: 1 },
  district: { fontSize: size.note, fontWeight: '700', color: color.ink },
  tiny: { fontSize: size.tiny, color: color.sub },
  body: { paddingHorizontal: 20, paddingTop: 10, paddingBottom: 28, gap: 14 },
  greeting: { gap: 4 },
  hello: { fontSize: size.title, fontWeight: '800', letterSpacing: -0.4, color: color.ink },
  sub: { fontSize: size.text, color: color.sub },
  round: { borderRadius: 18 },
  hero: { minHeight: 145, paddingHorizontal: 20, paddingVertical: 13, justifyContent: 'center', alignItems: 'flex-start', borderRadius: 18, backgroundColor: color.primary },
  heroTitle: { fontSize: size.title, lineHeight: 29, fontWeight: '800', letterSpacing: -0.5, color: color.white },
  heroSub: { marginTop: 4, fontSize: size.note, color: color.white },
  go: { marginTop: 8, minHeight: 32, paddingHorizontal: 14, flexDirection: 'row', alignItems: 'center', gap: 4, borderRadius: 16, borderWidth: 1, borderColor: '#FFFFFF66', backgroundColor: '#FFFFFF33' },
  goText: { fontSize: size.note, fontWeight: '700', color: color.white },
  menu: { marginVertical: 4, flexDirection: 'row' },
  shortcut: { flex: 1, minHeight: 76, alignItems: 'center', justifyContent: 'center', gap: 6 },
  art: { width: 46, height: 42, resizeMode: 'contain' },
  shortcutName: { fontSize: size.note, fontWeight: '600', letterSpacing: -0.3, textAlign: 'center', color: color.ink },
  coupon: { minHeight: 76, paddingLeft: 20, paddingRight: 110, paddingVertical: 14, justifyContent: 'center', gap: 3, borderRadius: 18, backgroundColor: color.primaryText },
  couponNote: { fontSize: size.note, color: color.tint },
  couponTitle: { fontSize: size.lead, fontWeight: '800', letterSpacing: -0.3, color: color.white },
  heading: { marginTop: 6, fontSize: size.lead, fontWeight: '800', letterSpacing: -0.3, color: color.ink },
  headingRow: { flexDirection: 'row', alignItems: 'flex-end', justifyContent: 'space-between' },
  more: { fontSize: size.note, fontWeight: '600', color: color.primaryText },
  chips: { marginHorizontal: -20 },
  chipRow: { paddingHorizontal: 20, gap: 8 },
  chip: { minHeight: 44, maxWidth: 220, paddingHorizontal: 14, flexDirection: 'row', alignItems: 'center', gap: 6, borderWidth: 1, borderColor: color.line, borderRadius: 14, backgroundColor: color.white },
  chipArt: { width: 22, height: 22 },
  chipText: { flexShrink: 1, fontSize: size.text, fontWeight: '600', color: color.ink },
  card: { minHeight: 72, paddingHorizontal: 16, paddingVertical: 14, flexDirection: 'row', alignItems: 'center', gap: 10, borderWidth: 1, borderColor: color.line, borderRadius: 16, backgroundColor: color.white },
  tinted: { borderColor: color.tint, backgroundColor: color.tint },
  fill: { flex: 1, minWidth: 0, gap: 4 },
  cardTitle: { fontSize: size.item, fontWeight: '700', color: color.ink },
  cardNote: { fontSize: size.note, lineHeight: 18, color: color.sub },
  cardRight: { fontSize: size.text, fontWeight: '700', color: color.primaryText },
  pressed: { opacity: 0.7 },
  off: { opacity: 0.45 },
});

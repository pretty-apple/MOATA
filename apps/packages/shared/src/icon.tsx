import { useContext } from 'react';
import { Image } from 'react-native';

import { Theme } from './context';

const ICONS = {
  absent: require('../assets/icon/absent.png'),
  ban: require('../assets/icon/ban.png'),
  bell: require('../assets/icon/bell.png'),
  calendar: require('../assets/icon/calendar.png'),
  call: require('../assets/icon/call.png'),
  car: require('../assets/icon/car.png'),
  card: require('../assets/icon/card.png'),
  check: require('../assets/icon/check.png'),
  checked: require('../assets/icon/checked.png'),
  clock: require('../assets/icon/clock.png'),
  coupon: require('../assets/icon/coupon.png'),
  doc: require('../assets/icon/doc.png'),
  down: require('../assets/icon/down.png'),
  edit: require('../assets/icon/edit.png'),
  filed: require('../assets/icon/filed.png'),
  gender: require('../assets/icon/gender.png'),
  headset: require('../assets/icon/headset.png'),
  help: require('../assets/icon/help.png'),
  info: require('../assets/icon/info.png'),
  late: require('../assets/icon/late.png'),
  license: require('../assets/icon/license.png'),
  lock: require('../assets/icon/lock.png'),
  logout: require('../assets/icon/logout.png'),
  memo: require('../assets/icon/memo.png'),
  next: require('../assets/icon/next.png'),
  people: require('../assets/icon/people.png'),
  phone: require('../assets/icon/phone.png'),
  pin: require('../assets/icon/pin.png'),
  point: require('../assets/icon/point.png'),
  receipt: require('../assets/icon/receipt.png'),
  refresh: require('../assets/icon/refresh.png'),
  seat: require('../assets/icon/seat.png'),
  share: require('../assets/icon/share.png'),
  shield: require('../assets/icon/shield.png'),
  siren: require('../assets/icon/siren.png'),
  talk: require('../assets/icon/talk.png'),
  taxi: require('../assets/icon/taxi.png'),
  user: require('../assets/icon/user.png'),
  walk: require('../assets/icon/walk.png'),
  wallet: require('../assets/icon/wallet.png'),
  warn: require('../assets/icon/warn.png'),
};

export const PICTURES = { symbol: require('../assets/logo/large.png'), done: require('../assets/icon/done.png') };

export type IconName = keyof typeof ICONS;

export function Icon({ name, size = 20, tint }: { name: IconName; size?: number; tint?: string }) {
  const theme = useContext(Theme);
  return <Image source={ICONS[name]} resizeMode="contain" tintColor={tint ?? theme.primary} accessible={false} style={{ width: size, height: size }} />;
}

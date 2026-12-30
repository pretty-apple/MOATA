import { useContext } from 'react';
import { Image } from 'react-native';

import { Theme } from './context';

const ICONS = {
  calendar: require('../assets/icon/calendar.png'),
  car: require('../assets/icon/car.png'),
  card: require('../assets/icon/card.png'),
  check: require('../assets/icon/check.png'),
  checked: require('../assets/icon/checked.png'),
  clock: require('../assets/icon/clock.png'),
  coupon: require('../assets/icon/coupon.png'),
  gender: require('../assets/icon/gender.png'),
  help: require('../assets/icon/help.png'),
  info: require('../assets/icon/info.png'),
  lock: require('../assets/icon/lock.png'),
  next: require('../assets/icon/next.png'),
  people: require('../assets/icon/people.png'),
  phone: require('../assets/icon/phone.png'),
  pin: require('../assets/icon/pin.png'),
  point: require('../assets/icon/point.png'),
  share: require('../assets/icon/share.png'),
  shield: require('../assets/icon/shield.png'),
  siren: require('../assets/icon/siren.png'),
  talk: require('../assets/icon/talk.png'),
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

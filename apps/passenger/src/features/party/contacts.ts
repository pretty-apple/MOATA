import { requireOptionalNativeModule } from 'expo';
import { Platform } from 'react-native';

import { firstMobile } from './api';

export const canPickContact = Platform.OS !== 'web' && !!requireOptionalNativeModule('ExpoContactsNext');

export async function pickPhone(): Promise<string | null> {
  const { Contact, requestPermissionsAsync } = await import('expo-contacts');
  if (!(await requestPermissionsAsync()).granted) throw new Error('연락처를 볼 수 없어요. 번호를 직접 입력해 주세요.');
  const picked = await Contact.presentPicker();
  if (!picked) return null;
  const phone = firstMobile((await picked.getPhones()).map((one) => one.number ?? ''));
  if (!phone) throw new Error('이 연락처에는 010으로 시작하는 번호가 없어요.');
  return phone;
}

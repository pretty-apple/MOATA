import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';

import { api, type Me } from '../auth/api';
import { getWallet, type Wallet } from '../benefits/api';
import { listTrips } from '../pay/api';
import { type Favorite, listFavorites } from '../places/api';
import { latestTrip } from './home';

type Data = { me: Me | null; wallet: Wallet | null; favorites: Favorite[] | null; trip: ReturnType<typeof latestTrip> | undefined };

export function useHome(): Data {
  const [data, setData] = useState<Data>({ me: null, wallet: null, favorites: null, trip: undefined });
  useFocusEffect(
    useCallback(() => {
      let isHere = true;
      const fill = (load: Promise<Partial<Data>>) => void load.then((part) => isHere && setData((old) => ({ ...old, ...part })), () => {});
      fill(api.request<Me>('GET', '/customer/accounts/me').then((me) => ({ me })));
      fill(getWallet().then((wallet) => ({ wallet })));
      fill(listFavorites().then((favorites) => ({ favorites })));
      fill(listTrips('COMPLETED', 1).then(({ items }) => ({ trip: latestTrip(items) })));
      return () => {
        isHere = false;
      };
    }, []),
  );
  return data;
}

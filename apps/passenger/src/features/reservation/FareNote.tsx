import { Button, Failure, Note, color } from '@moata/shared';
import { ActivityIndicator } from 'react-native';

import type { TaxiType } from './api';
import type { useFares } from './useFares';

type Props = { estimate: ReturnType<typeof useFares>; taxiType: TaxiType };

/** 예상 요금을 기다리거나 받지 못했을 때의 안내. 받았으면 아무것도 보이지 않는다. */
export function FareNote({ estimate, taxiType }: Props) {
    if (estimate.isLoading)
        return <ActivityIndicator color={color.primary} accessibilityLabel="예상 요금을 불러오는 중" />;
    if (estimate.error)
        return (
            <>
                <Failure>{estimate.error}</Failure>
                <Button
                    kind="soft"
                    title="예상 요금 다시 불러오기"
                    onPress={estimate.reload}
                />
            </>
        );
    if (estimate.fares && estimate.fares[taxiType] == null)
        return <Note title="이 차종의 예상 요금을 아직 알 수 없어요." />;
    return null;
}

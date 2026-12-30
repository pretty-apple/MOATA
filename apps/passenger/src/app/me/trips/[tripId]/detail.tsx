import { Button, color, Failure, Note, Rows, Screen, useTask, Text } from '@moata/shared';
import { useFocusEffect, useLocalSearchParams, useRouter } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator, StyleSheet } from 'react-native';

import { getTripReceipt } from '../../../../features/pay/api';
import { getTrip, type TripDetail } from '../../../../features/trip/api';
import {
    describeReview,
    drawStars,
    getReviewState,
} from '../../../../features/trip/review';
import { ReviewForm } from '../../../../features/trip/ReviewForm';
import { buildFareRows, buildRideRows } from '../../../../features/trip/trip';

type Loaded = { trip: TripDetail; isPaid: boolean };

export default function TripDetailScreen() {
    const { tripId } = useLocalSearchParams<{ tripId: string }>();
    return <Detail key={tripId} tripId={tripId} />;
}

async function read(tripId: string): Promise<Loaded> {
    const trip = await getTrip(tripId);
    // 쿠폰으로 0원이 되거나 환불받으면 낸 금액만으로 결제를 마쳤는지 알 수 없다
    const isPaid =
        !!trip.share_id && (await getTripReceipt(tripId)).status !== 'UNPAID';
    return { trip, isPaid };
}

/** 이용 상세. 요금이 정해지기 전에도 볼 수 있고, 여기서 평가와 문의를 한다. */
function Detail({ tripId }: { tripId: string }) {
    const router = useRouter();
    const [data, setData] = useState<Loaded | null>(null);
    const { busy, error, run } = useTask();
    const refresh = async () => setData(await read(tripId));
    const load = () => run(refresh);
    useFocusEffect(useCallback(() => void load(), []));

    const trip = data?.trip;
    const state = data && getReviewState(data.trip, data.isPaid);
    return (
        <Screen
            title="이용 상세"
            subtitle={trip?.trip_no}
            onBack={() =>
                router.canGoBack() ? router.back() : router.replace('/me/trips')
            }
        >
            {error ? (
                <>
                    <Failure>{error}</Failure>
                    <Button kind="soft" title="다시 불러오기" onPress={load} />
                </>
            ) : null}
            {!trip && busy ? (
                <ActivityIndicator accessibilityLabel="불러오는 중" />
            ) : null}
            {trip ? (
                <>
                    <Rows items={buildRideRows(trip)} />
                    <Text accessibilityRole="header" style={styles.heading}>
                        요금
                    </Text>
                    {trip.share_id ? (
                        <>
                            <Rows items={buildFareRows(trip)} />
                            <Button
                                kind="soft"
                                title="요금 계산과 결제 보기"
                                onPress={() =>
                                    router.push({
                                        pathname: '/me/trips/[tripId]',
                                        params: { tripId },
                                    })
                                }
                            />
                        </>
                    ) : (
                        <Note title="아직 정해진 요금이 없어요" />
                    )}
                    {state === 'NONE' ? null : (
                        <Text accessibilityRole="header" style={styles.heading}>
                            기사와 차량 평가
                        </Text>
                    )}
                    {trip.review ? (
                        <Note title={drawStars(trip.review.rating)}>
                            {describeReview(trip.review)}
                        </Note>
                    ) : null}
                    {state === 'UNPAID' ? (
                        <Note title="결제를 마치면 평가할 수 있어요" />
                    ) : null}
                    {state === 'OPEN' ? (
                        <ReviewForm tripId={tripId} onDone={refresh} />
                    ) : null}
                    <Text accessibilityRole="header" style={styles.heading}>
                        도움이 필요하세요?
                    </Text>
                    {trip.boarded_at ? (
                        <Button
                            kind="soft"
                            title="물건을 두고 내렸어요"
                            onPress={() =>
                                router.push({
                                    pathname: '/me/trips/[tripId]/lost-item',
                                    params: { tripId },
                                })
                            }
                        />
                    ) : null}
                    <Button
                        kind="soft"
                        title="이 운행 문의·신고하기"
                        onPress={() =>
                            router.push({
                                pathname: '/me/support/new',
                                params: { tripId },
                            })
                        }
                    />
                </>
            ) : null}
        </Screen>
    );
}

const styles = StyleSheet.create({
    heading: { fontSize: 17, fontWeight: '700', color: color.ink },
});

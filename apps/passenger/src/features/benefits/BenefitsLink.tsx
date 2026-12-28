import { Button } from '@moata/shared';
import { useRouter } from 'expo-router';

/** 호출 화면에서 혜택 변경으로 가는 버튼. 쓸 수 있는 호출인지는 그 화면이 알려 준다. */
export function BenefitsLink({ callId }: { callId: string }) {
    const router = useRouter();
    return (
        <Button
            kind="soft"
            title="쿠폰·포인트 바꾸기"
            onPress={() =>
                router.push({
                    pathname: '/calls/[callId]/benefits',
                    params: { callId },
                })
            }
        />
    );
}

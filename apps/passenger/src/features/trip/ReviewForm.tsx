import {
    Button,
    Check,
    color,
    Failure,
    Field,
    Theme,
    useTask,
    Text,
} from '@moata/shared';
import { useContext, useState } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';

import { createReview } from './api';
import { buildReview, listTags, RATINGS } from './review';

type Props = { tripId: string; onDone: () => Promise<void> };

/** 기사와 차량 평가. 한 번 보내면 고칠 수 없다. */
export function ReviewForm({ tripId, onDone }: Props) {
    const theme = useContext(Theme);
    const [rating, setRating] = useState(0);
    const [tags, setTags] = useState<string[]>([]);
    const [comment, setComment] = useState('');
    const { busy, error, run } = useTask();
    const review = buildReview(rating, tags, comment);

    const handleSend = () =>
        run(async () => {
            if (!review) return;
            await createReview(tripId, review);
            await onDone();
        });
    return (
        <>
            <View role="radiogroup" aria-label="별점" style={styles.ratings}>
                {RATINGS.map((one) => (
                    <Pressable
                        key={one}
                        role="radio"
                        aria-checked={rating === one}
                        aria-label={`${one}점`}
                        disabled={busy}
                        onPress={() => setRating(one)}
                    >
                        <Text
                            style={[
                                styles.star,
                                one <= rating ? { color: theme.text } : null,
                            ]}
                        >
                            ★
                        </Text>
                    </Pressable>
                ))}
            </View>
            {rating ? (
                <>
                    {listTags(rating).map(([code, name]) => (
                        <Check
                            key={code}
                            label={name}
                            checked={tags.includes(code)}
                            disabled={busy}
                            onChange={(isOn) =>
                                setTags(
                                    isOn
                                        ? [...tags, code]
                                        : tags.filter((tag) => tag !== code),
                                )
                            }
                        />
                    ))}
                    <Field
                        label="남길 말 (선택)"
                        value={comment}
                        onChangeText={setComment}
                        maxLength={300}
                        multiline
                        editable={!busy}
                    />
                </>
            ) : null}
            <Failure>{error}</Failure>
            <Button
                kind="soft"
                title="평가 보내기"
                busy={busy}
                disabled={!review}
                onPress={handleSend}
            />
            <Text style={styles.sub}>보낸 평가는 고칠 수 없어요.</Text>
        </>
    );
}

const styles = StyleSheet.create({
    ratings: { flexDirection: 'row', gap: 12 },
    star: { fontSize: 38, lineHeight: 46, color: color.line },
    sub: { fontSize: 13, color: color.sub },
});

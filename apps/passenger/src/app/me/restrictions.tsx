import { ApiError, Button, Failure, Field, koreaTime, Note, Rows, Screen, Theme, Text, color } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { Redirect, useFocusEffect, useRouter } from 'expo-router';
import { useCallback, useContext, useEffect, useState, useSyncExternalStore } from 'react';
import { ActivityIndicator, Pressable, View } from 'react-native';

import { api, useSession } from '../../features/auth/api';

type Restriction = {
  restriction_id: string;
  source_type: string;
  action: string;
  reason: string;
  starts_at: string | null;
  ends_at: string | null;
  appeal_status: string | null;
};
/** 보내는 순간부터 답이 확정될 때까지의 신청. 키와 본문은 처음 보낸 그대로다. isLost는 답을 받지 못했다는 뜻이다. */
type Sent = { key: string; grounds: string; busy: boolean; isLost: boolean };
/** answers는 제한을 다시 읽어야 하는 답(접수나 명시적 거절)의 수, received는 제한마다 접수가 확정된 때의 answers다. notice와 error는 마지막 신청의 안내다. */
type State = { sent: Record<string, Sent | undefined>; answers: number; received: Record<string, number>; notice: string; error: string };

const PATH = '/customer/me/restrictions';
/** 명시적 거절이다. 그 시도만의 답이라, 앞서 답을 잃은 적이 없을 때만 신청의 결과로 본다. */
const REFUSED = [400, 401, 403, 404, 409, 422];

// 화면을 나갔다 와도 같은 키와 본문으로 다시 보내도록 화면 밖의 메모리에 둔다. 기기에는 저장하지 않는다
const EMPTY: State = { sent: {}, answers: 0, received: {}, notice: '', error: '' };
let state = EMPTY;
let owner = api.getSession(); // state를 만든 로그인
const watchers = new Set<() => void>();

function put(change: Partial<State>) {
  state = { ...state, ...change };
  watchers.forEach((notify) => notify());
}

function watch(notify: () => void) {
  watchers.add(notify);
  return () => void watchers.delete(notify);
}

// 로그아웃하거나 다시 로그인하면 바로 지운다. 토큰만 갱신하면 번호가 그대로라 남는다
api.subscribe(() => {
  if (owner === api.getSession()) return;
  owner = api.getSession();
  put(EMPTY);
});

const isSending = (sent: State['sent']) => Object.values(sent).some((one) => one?.busy);

function messageOf(e: unknown) {
  if (e instanceof ApiError) return e.message;
  console.error(e);
  return '잠시 후 다시 시도해 주세요.';
}

/** 확정되지 않은 신청이 있으면 grounds 대신 처음 보낸 본문과 키를 그대로 보낸다. 사람이 누를 때만 부른다. */
async function deliver(id: string, grounds: string) {
  if (isSending(state.sent)) return;
  const sent = state.sent[id] ?? { key: randomUUID(), grounds, busy: false, isLost: false };
  put({ sent: { ...state.sent, [id]: { ...sent, busy: true } }, notice: '', error: '' });
  let error = '';
  let isAccepted = false;
  let isRefused = false;
  try {
    await api.request('POST', `${PATH}/${encodeURIComponent(id)}/appeals`, { body: { grounds: sent.grounds }, idempotencyKey: sent.key });
    isAccepted = true;
  } catch (e) {
    error = messageOf(e);
    isRefused = e instanceof ApiError && REFUSED.includes(e.status);
  }
  if (state.sent[id]?.key !== sent.key) return; // 로그인이 바뀌어 지운 신청이다. 늦은 답을 다음 로그인에 남기지 않는다
  // 거절은 서버의 상태가 화면과 다르다는 뜻이라, 신청이 확정되지 않았어도 제한은 다시 읽는다
  const answers = isAccepted || isRefused ? state.answers + 1 : state.answers;
  // 답을 잃은 신청은 다시 보낸 시도가 거절돼도 앞선 시도의 결과를 알 수 없다. 성공할 때까지 키와 본문을 남긴다
  const isUnknown = !isAccepted && (sent.isLost || !isRefused);
  const accepted = isAccepted ? { notice: id, received: { ...state.received, [id]: answers } } : {};
  put({ sent: { ...state.sent, [id]: isUnknown ? { ...sent, busy: false, isLost: true } : undefined }, answers, error, ...accepted });
}

const ACTIONS: Record<string, string> = { WARNING: '경고', SUSPENSION: '기간 정지', CALL_LIMIT: '새 호출 제한' };

const when = (at: string) => {
  const korea = new Date(Date.parse(at) + 9 * 3600_000);
  return `${korea.getUTCMonth() + 1}월 ${korea.getUTCDate()}일 ${koreaTime(at)}`;
};

// _layout의 로그인 구분에 없는 주소라 여기서 막는다. 로그인이 바뀌면 key가 달라져 앞 사람의 내용이 사라진다
export default function RestrictionsScreen() {
  const { ready, tokens, session } = useSession();
  if (!ready) return null;
  return tokens ? <Restrictions key={session} session={session} /> : <Redirect href="/" />;
}

/** 지금 적용 중인 제한의 사유와 해제 시각을 보고 이의를 낸다(P19-1). */
function Restrictions({ session }: { session: number }) {
  const router = useRouter();
  const [read, setRead] = useState<{ items: Restriction[]; answers: number } | null>(null);
  const { sent, answers, received, notice, error } = useSyncExternalStore(watch, () => state, () => EMPTY);
  const [loading, setLoading] = useState({ busy: true, error: '' });
  const [tries, setTries] = useState(0);

  // 화면이 보일 때만 읽는다. 답이 오거나 화면을 나가면 앞선 조회의 늦은 결과는 버리고, 돌아오면 새로 읽는다
  useFocusEffect(
    useCallback(() => {
      let current = true;
      const finish = (error: string) => current && setLoading({ busy: false, error });
      setLoading({ busy: true, error: '' });
      api.request<{ items: Restriction[] }>('GET', PATH).then(
        ({ items }) => {
          if (current) setRead({ items, answers });
          finish('');
        },
        (e) => finish(messageOf(e)),
      );
      return () => {
        current = false;
      };
    }, [answers, tries]),
  );
  useEffect(() => () => put({ notice: '', error: '' }), []); // 본 안내만 지운다. 확정되지 않은 신청은 남긴다

  const appeal = (id: string, grounds: string) => {
    if (session === api.getSession()) void deliver(id, grounds);
  };
  // 접수가 확정됐으면 뒤의 조회가 실패해도 심사 중으로 보인다. 그 뒤에 읽은 상태가 있으면 그것을 따른다
  const items = read?.items.map((item) => ((received[item.restriction_id] ?? 0) > read.answers ? { ...item, appeal_status: 'RECEIVED' } : item));
  const isReceived = items?.some((item) => item.restriction_id === notice && item.appeal_status === 'RECEIVED');
  const busy = isSending(sent);

  return (
    <Screen title="이용 제한" subtitle="지금 적용 중인 제한과 풀리는 시각을 확인해요." onBack={() => (router.canGoBack() ? router.back() : router.replace('/me'))}>
      {loading.error ? (
        <>
          <Failure>{loading.error}</Failure>
          <Button kind="soft" title="다시 불러오기" busy={loading.busy} onPress={() => setTries(tries + 1)} />
        </>
      ) : null}
      <Failure>{error}</Failure>
      {isReceived ? <Note title="이의 신청을 접수했어요">담당자가 확인한 뒤 결과를 알림으로 알려 드려요.</Note> : null}
      {!items && loading.busy ? <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" /> : null}
      {items?.length === 0 ? <Note title="적용 중인 이용 제한이 없어요" /> : null}
      {items?.map((item) => (
        // 접수가 확정되면 key가 달라져 입력을 비운다. 다음 신청은 새로 적어 새 키로 보낸다
        <RestrictionCard
          key={`${item.restriction_id}-${received[item.restriction_id] ?? 0}`} item={item} sent={sent[item.restriction_id]} busy={busy} onAppeal={appeal}
        />
      ))}
      {items?.some((item) => item.action !== 'WARNING') ? (
        <Note title="새 호출을 제한하고 있어요">이미 진행 중인 이용과 안전 신고, 문의는 그대로 할 수 있어요.</Note>
      ) : null}
    </Screen>
  );
}

type CardProps = { item: Restriction; sent?: Sent; busy: boolean; onAppeal: (id: string, grounds: string) => void };

function RestrictionCard({ item, sent, busy, onAppeal }: CardProps) {
  const theme = useContext(Theme);
  const [grounds, setGrounds] = useState('');
  const words = grounds.trim();
  const title = sent?.isLost ? '같은 내용으로 다시 보내기' : '이의 신청하기';
  const disabled = !sent && !words;
  const off = busy || disabled;
  const isWarning = item.action === 'WARNING';
  const rows: [string, string][] = [
    ['종류', ACTIONS[item.action] ?? '이용 제한'],
    ['사유', item.reason],
  ];
  if (item.starts_at) rows.push(['시작', when(item.starts_at)]);
  if (!isWarning) rows.push(['해제 시각', item.ends_at ? when(item.ends_at) : '정해지지 않음']);

  return (
    <View style={{ gap: 12 }}>
      <Rows items={rows} />
      {isWarning ? <Note title="경고만으로는 이용이 막히지 않아요" /> : null}
      {item.appeal_status === 'RECEIVED' ? (
        <>
          <Note title="이의 신청을 심사하고 있어요">심사가 끝날 때까지 제한은 그대로예요.</Note>
          {/* 담당자가 대신 접수한 이의일 수 있어, 심사 중이라는 조회만으로 보낸 신청을 확정하지 않는다 */}
          {sent?.isLost ? (
            <Note title="앞서 보낸 신청은 접수됐는지 확인하지 못했어요">
              심사가 끝나면 같은 내용으로 다시 보내 결과를 확인해 주세요. 확인하기 전에는 새 내용을 적을 수 없어요.
            </Note>
          ) : null}
        </>
      ) : (
        <>
          {item.appeal_status === 'UPHELD' ? (
            <Note title="앞선 이의 신청은 받아들여지지 않았어요">{sent?.isLost ? undefined : '새로 알릴 내용이 있으면 다시 신청할 수 있어요.'}</Note>
          ) : null}
          <Field
            label="이의 사유" value={sent ? sent.grounds : grounds} onChangeText={setGrounds} multiline maxLength={2000} editable={!busy && !sent}
            placeholder="승차장이 통제돼 안내된 곳에 갈 수 없었어요."
          />
          {sent?.isLost ? <Note title="접수됐는지 확인하지 못했어요">같은 내용으로 다시 보내면 두 번 접수되지 않아요. 결과를 확인하기 전에는 새 내용을 적을 수 없어요.</Note> : null}
          <Pressable
            onPress={() => onAppeal(item.restriction_id, words)}
            disabled={off}
            accessibilityRole="button"
            accessibilityLabel={title}
            accessibilityState={{ disabled: off, busy }}
            aria-busy={busy}
            style={({ pressed }) => ({
              minHeight: 50, paddingHorizontal: 16, borderRadius: 12, alignItems: 'center', justifyContent: 'center',
              backgroundColor: theme.primary, opacity: disabled ? 0.45 : pressed ? 0.8 : 1,
            })}>
            {busy ? <ActivityIndicator color={color.white} /> : <Text style={{ fontSize: 15, fontWeight: '700', color: color.white }}>{title}</Text>}
          </Pressable>
        </>
      )}
    </View>
  );
}

import { birthInput, Button, Check, digits, Failure, Field, Heading, Icon, LinkRow, Note, Person, phoneInput, Rows, Screen, useTask, Text, Badge, Choices, color, size } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect, useRouter } from 'expo-router';
import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import { ActivityIndicator, Image, Share, StyleSheet, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';

import { api as account, useSession } from '../auth/api';
import { MainBar } from '../entry/main-bar';
import { showToast } from '../entry/toast';
import { conditionsHref, type RideRoute } from '../ride-request/handoff';
import { PlacePickerModal } from '../ride-request/place-picker';
import {
  EMPTY_DETAIL, EMPTY_PARTY, EMPTY_RESPONSE, NOT_READY, acceptBlockers, acceptBody, checkReady, createDetailSession, createMemories, createPartySession,
  createResponseSession, isMobile, readEligibility, timeInput, timeText, unsureAnswer,
  type Companion, type Current, type Dropoff, type Eligibility, type Mode, type PartyApi, type PartyMemory, type PhoneInvitation, type Readiness, type ResponseBody, type Roster, type RosterMember,
} from './api';
import { canPickContact, pickPhone } from './contacts';

// 화면을 닫았다가 다시 열어도 같은 로그인 동안은 남는다. 로그아웃, 탈퇴, 만료로 로그인이 바뀌면 이 화면이 열려 있지 않아도 모든 계정의 기억을 바로 비운다
export const partyMemory = createMemories(account.getSession);
account.subscribe(() => void partyMemory(account.getSession()));

type Props = { api: PartyApi; memory: PartyMemory; onBack: () => void };

const STATUS_TEXT = { PENDING: '응답 기다리는 중', ACCEPTED: '수락함', DECLINED: '거절함', EXPIRED: '초대 만료됨' };
const MODES: [Mode, string][] = [['PARTY_ONLY', '우리 일행끼리만 타기 (최대 3명)'], ['EXTERNAL_POOL', '다른 일행과 함께 타기 (우리 일행 최대 2명)']];
const COMPANIONS_SHOWN = 3;
const modeText = (mode: Mode) => (mode === 'EXTERNAL_POOL' ? '다른 일행과 함께 타기' : '우리 일행끼리만 타기');

// start는 신청하다가 일행을 만들러 왔을 때 새 일행에 먼저 채워 둘 위치와 방식이다
type HomeProps = Props & { start?: (RideRoute & { mode?: Mode }) | null };

export function PartyScreen(props: HomeProps) {
  const [isAnswering, setAnswering] = useState(false);
  return isAnswering ? <Answer {...props} onBack={() => setAnswering(false)} onParty={() => setAnswering(false)} /> : <Home {...props} onAnswer={() => setAnswering(true)} />;
}

// 링크나 알림처럼 초대 번호를 이미 아는 곳에서 여는 화면. 번호나 로그인이 바뀌면 앞 초대의 상태를 남기지 않는다
export function InvitationScreen({ invitationId, ...props }: Props & { invitationId: string; onParty: () => void }) {
  const { session } = useSession();
  return <Answer key={JSON.stringify([session, invitationId])} {...props} given={invitationId} />;
}

// 기존 이름과 props로 부르는 곳을 위한 화면. readiness는 받기만 하고 쓰지 않는다. 자격은 항상 서버에서 다시 읽는다
export function InvitationResponseScreen({ api, accountId, invitationId, onBack }: {
  api: PartyApi; accountId: string; invitationId?: string; readiness?: Readiness; onBack: () => void;
}) {
  const { session } = useSession();
  return (
    <Answer
      key={JSON.stringify([session, accountId, invitationId ?? null])}
      api={api} memory={partyMemory(session, accountId)} given={invitationId} onBack={onBack} onParty={onBack}
    />
  );
}

function PlacePick({ label, place, canUseHere, isRow, disabled, onChange }: {
  label: string; place: Dropoff | null; canUseHere?: boolean; isRow?: boolean; disabled: boolean; onChange: (place: Dropoff) => void;
}) {
  const [isPicking, setPicking] = useState(false);
  const confirm = (found: Dropoff) => {
    onChange(found);
    setPicking(false);
  };
  return (
    <>
      {isRow && place ? (
        <LinkRow
          icon="pin" title={place.name} sub={place.address}
          right={<Button small kind="outline" title="바꾸기" label={`${label} 바꾸기`} disabled={disabled} onPress={() => setPicking(true)} />}
        />
      ) : (
        <>
          {place ? <Rows items={[[label, place.name], ['주소', place.address]]} /> : null}
          <Button
            kind="soft" title={isRow ? '지도에서 고르기' : place ? `${label} 바꾸기` : `${label} 지도에서 고르기`} label={`${label} ${place ? '바꾸기' : '지도에서 고르기'}`}
            disabled={disabled} onPress={() => setPicking(true)}
          />
        </>
      )}
      {isPicking ? <PlacePickerModal label={label} start={place} canUseHere={canUseHere} onConfirm={confirm} onBack={() => setPicking(false)} /> : null}
    </>
  );
}

function Home({ api, memory, onBack, onAnswer, start }: HomeProps & { onAnswer: () => void }) {
  const [state, setState] = useState({ ...EMPTY_PARTY, mine: memory.mine });
  const [session] = useState(() => createPartySession(api, memory, randomUUID, setState));
  const [mode, setMode] = useState<Mode>(start?.mode ?? 'PARTY_ONLY');
  const [origin, setOrigin] = useState<Dropoff | null>(start?.origin ?? null);
  const [dropoff, setDropoff] = useState<Dropoff | null>(start?.destination ?? null);
  const [day, setDay] = useState('');
  const [time, setTime] = useState('');
  const router = useRouter();
  useFocusEffect(
    useCallback(() => {
      const leave = session.enter();
      void session.load();
      return leave;
    }, [session]),
  );

  const { mine, current, roster, callId, canEdit, isLoading, isSending } = state;
  if (callId) {
    return (
      <Screen title="진행 중인 호출이 있어요" onBack={onBack} bar={<MainBar active="택시 호출" />}>
        <Failure>{state.error}</Failure>
        <Note title="일행은 호출이 끝난 뒤에 새로 만들 수 있어요">지금 상태는 호출 화면에서 확인해 주세요.</Note>
        <Button title="호출 보기" onPress={() => {
          const activeCallId = session.callToOpen();
          if (activeCallId) router.push({ pathname: '/calls/[callId]', params: { callId: activeCallId } });
        }} />
        <Button kind="plain" title="새로고침" busy={isLoading} onPress={() => void session.load()} />
      </Screen>
    );
  }
  if (mine) {
    const destination = roster?.myDropoff;
    const route = current?.origin && destination && (current.mode === 'EXTERNAL_POOL' || (roster.confirmedCount ?? 0) > 1) ? { origin: current.origin, destination } : null;
    return (
      <Screen title="내 일행" subtitle="수락한 사람만 인원에 들어가요." onBack={onBack} bar={<MainBar active="택시 호출" />}>
        {state.notice ? <Note title={state.notice} /> : null}
        <Failure>{state.error}</Failure>
        {current ? <Rows items={[['출발지', current.originName ?? '제공되지 않음', 'pin'], ['출발 시각', timeText(current.readyAt), 'clock']]} /> : null}
        {roster ? (
          <>
            <Members roster={roster} isSending={isSending} canEdit={canEdit} onRemove={(participantId) => void session.remove(participantId)} />
            {current && roster.canManage ? (
              <Invite api={api} current={current} made={state.invitation} isSending={isSending} canEdit={canEdit} onInvite={(to) => void session.invite(to)} />
            ) : null}
          </>
        ) : isLoading ? (
          <ActivityIndicator color={color.primary} accessibilityLabel="불러오는 중" />
        ) : null}
        {route ? (
          <>
            <Note title="일행 모두 경로를 확인해야 택시를 부를 수 있어요" />
            <Button title="일행 경로 확인하기" disabled={isSending} onPress={() => router.dismissTo(conditionsHref(route))} />
          </>
        ) : null}
        <Button kind="plain" title="새로고침" busy={isLoading} onPress={() => void session.load()} />
        <Button kind="outline" title="받은 초대에 답하기" disabled={isSending} onPress={onAnswer} />
      </Screen>
    );
  }
  // 서버가 일행이 없다고 답하기 전에는 만들기 화면을 보여 주지 않는다. 읽지 못한 것과 없는 것은 다르다
  if (!state.isChecked) {
    return (
      <Screen title="일행" onBack={onBack} bar={<MainBar active="택시 호출" />}>
        {state.notice ? <Note title={state.notice} /> : null}
        <Failure>{state.error}</Failure>
        {state.error && !isLoading ? (
          <Button title="내 일행 다시 찾기" onPress={() => void session.load()} />
        ) : (
          <ActivityIndicator color={color.primary} accessibilityLabel="내 일행을 찾는 중" />
        )}
        <Button kind="outline" title="받은 초대에 답하기" disabled={isSending} onPress={onAnswer} />
      </Screen>
    );
  }
  const ready = checkReady(day, time, account.clock.now() ?? Date.now());
  const unsure = isSending ? null : memory.creating;
  const create = () => {
    if (origin && dropoff && ready.readyAt) void session.create({ mode, origin, dropoff, ready_at: ready.readyAt });
  };
  return (
    <Screen
      title="일행" subtitle="함께 탈 일행을 만들거나 받은 초대에 답해 주세요." onBack={onBack} bar={<MainBar active="택시 호출" />}
      footer={
        <>
          <Failure>{state.error}</Failure>
          {unsure ? (
            <>
              <Note title="보낸 만들기의 결과를 확인하지 못했어요">
                {`${unsure.origin.name}에서 ${timeText(unsure.ready_at ?? null)}에 출발하는 일행이 이미 만들어졌을 수 있어요. 같은 내용을 다시 보내면 결과를 확인할 수 있어요.`}
              </Note>
              <Button title="같은 내용 다시 보내기" onPress={() => void session.create(unsure)} />
            </>
          ) : null}
          <Button kind={unsure ? 'soft' : 'primary'} title="일행 만들기" busy={isSending} disabled={!origin || !dropoff || !ready.readyAt} onPress={create} />
          <Button kind="outline" title="받은 초대에 답하기" disabled={isSending} onPress={onAnswer} />
        </>
      }>
      {state.notice ? <Note title={state.notice} /> : null}
      <Field
        label="출발 날짜 (한국 시각)" icon="calendar" value={day} onChangeText={(text) => setDay(birthInput(text))} keyboardType="number-pad" maxLength={12}
        placeholder="2026. 12. 31" editable={!isSending}
      />
      <Field
        label="출발 시각 (24시간)" icon="clock" value={time} onChangeText={(text) => setTime(timeInput(text))} keyboardType="number-pad" maxLength={5}
        placeholder="18:30" editable={!isSending} hint={ready.hint} ok={!!ready.readyAt}
      />
      <Choices label="이용 방식" items={MODES} value={mode} disabled={isSending} onChange={setMode} />
      <PlacePick label="출발지" place={origin} canUseHere disabled={isSending} onChange={setOrigin} />
      <PlacePick label="내 하차지" place={dropoff} disabled={isSending} onChange={setDropoff} />
    </Screen>
  );
}

function Invite({ api, current, made, isSending, canEdit, onInvite }: {
  api: PartyApi; current: Current; made: PhoneInvitation | null; isSending: boolean; canEdit: boolean; onInvite: (to: string | Companion) => void;
}) {
  const [phone, setPhone] = useState('');
  const [companions, setCompanions] = useState<Companion[]>([]);
  const [problem, setProblem] = useState('');
  const [showsAll, setShowsAll] = useState(false);
  const [showsPhone, setShowsPhone] = useState(!canPickContact);
  const loading = useTask();
  useEffect(() => void loading.run(async () => setCompanions(await api.companions())), [api]);
  const pick = async () => {
    setProblem('');
    try {
      const picked = await pickPhone();
      if (!picked) return;
      setPhone(phoneInput(picked));
      setShowsPhone(true);
    } catch (e) {
      setShowsPhone(true);
      setProblem(e instanceof Error ? e.message : '연락처를 열지 못했어요.');
    }
  };
  const share = async (one: PhoneInvitation) => {
    setProblem('');
    try {
      await Share.share({ message: `모아타에서 함께 타자고 초대했어요. 앱에서 초대받은 휴대폰 번호로 로그인하고 열어 주세요.\n${one.url ?? ''}\n초대 번호: ${one.invitationId}` });
    } catch {
      setProblem('공유 창을 열지 못했어요. 위 초대 번호를 직접 전해 주세요.');
    }
  };
  if (!current.readyAt) {
    return (
      <Note title="출발 시각이 없어 초대할 수 없어요">
        예전에 만든 일행이라 출발 시각이 없어요. 다른 일행과 기다리는 초대를 정리하고 일행을 끝낸 뒤, 출발 시각을 정해 다시 만들어 주세요.
      </Note>
    );
  }
  return (
    <>
      <Heading title="초대하기" />
      {companions.length ? <Text>전에 같이 탄 사람</Text> : null}
      {loading.busy && !companions.length ? <ActivityIndicator color={color.primary} accessibilityLabel="전에 같이 탄 사람을 불러오는 중" /> : null}
      {(showsAll ? companions : companions.slice(0, COMPANIONS_SHOWN)).map((one) => (
        <Person
          key={one.participantId} mark={one.name.slice(0, 1)} title={one.name}
          right={<Button small kind="outline" title="초대" label={`${one.name}님 초대하기`} disabled={!canEdit || isSending} onPress={() => onInvite(one)} />}
        />
      ))}
      {!showsAll && companions.length > COMPANIONS_SHOWN ? (
        <Button kind="plain" title="더 보기" label={`전에 같이 탄 사람 ${companions.length - COMPANIONS_SHOWN}명 더 보기`} onPress={() => setShowsAll(true)} />
      ) : null}
      {loading.error ? <Button kind="plain" title="전에 같이 탄 사람 다시 불러오기" busy={loading.busy} onPress={() => void loading.run(async () => setCompanions(await api.companions()))} /> : null}
      {canPickContact ? <Button kind="soft" title="연락처에서 고르기" disabled={!canEdit || isSending} onPress={() => void pick()} /> : null}
      <Failure>{problem}</Failure>
      {showsPhone ? (
        <>
          <Field
            label="초대할 휴대폰 번호" icon="phone" value={phone} onChangeText={(text) => setPhone(phoneInput(text))} keyboardType="number-pad" maxLength={13}
            placeholder="010 1234 5678" editable={!isSending} hint={phone && !isMobile(phone) ? '010으로 시작하는 번호 11자리를 입력해 주세요.' : ''}
          />
          <Button title="이 번호로 초대하기" busy={isSending} disabled={!canEdit || !isMobile(phone)} onPress={() => onInvite(digits(phone))} />
        </>
      ) : (
        <Button kind="plain" title="번호 직접 입력" disabled={!canEdit || isSending} onPress={() => setShowsPhone(true)} />
      )}
      {made ? (
        <>
          <Rows items={[made.name ? ['초대한 사람', made.name] : ['초대한 번호', phoneInput(made.phone ?? '')], ['응답 기한', timeText(made.expiresAt)]]} />
          <Text selectable accessibilityLabel={`초대 번호 ${made.invitationId}`}>{made.invitationId}</Text>
          <Note title="모아타 회원이면 초대 알림이 가요">상대가 알림을 눌러 수락하면 일행에 들어와요. 회원이 아니거나 알림을 못 받았으면 초대 링크를 보내 주세요.</Note>
          <Button kind="soft" title="초대 링크 보내기" onPress={() => void share(made)} />
        </>
      ) : (
        <Note title="같은 번호를 다시 초대하면 앞 초대는 취소돼요">초대는 1시간 동안 열려 있어요.</Note>
      )}
    </>
  );
}

function Members({ roster, isSending, canEdit, onRemove }: {
  roster: Roster; isSending: boolean; canEdit: boolean; onRemove: (participantId: string) => void;
}) {
  const [asking, setAsking] = useState<string | null>(null); // 한 번 더 확인할 사람
  const { members, isRepresentative, canManage } = roster;
  const me = members.find((one) => one.isMe);
  const isLast = members.length === 1;
  const joined = members.filter((one) => one.status === 'ACCEPTED');
  const invited = members.filter((one) => one.status !== 'ACCEPTED');
  const row = (one: RosterMember) => {
    const isAccepted = one.status === 'ACCEPTED';
    return (
      <Person
        key={one.participantId} mark={one.name?.slice(0, 1)} isMe={one.isMe} title={`${members.indexOf(one) + 1}. ${one.name ?? '일행'}${one.isMe ? ' · 나' : ''}`}
        sub={isAccepted && !one.name ? '지금 이용할 수 없는 계정' : one.isMe && one.dropoffName ? `내 하차지 · ${one.dropoffName}` : one.dropoffName ?? undefined}
        right={
          one.isRepresentative ? <Badge text="대표" /> : isAccepted && !one.name ? null : isAccepted ? (
            <View style={styles.joined}><Icon name="checked" size={18} /><Text style={styles.joinedText}>{STATUS_TEXT.ACCEPTED}</Text></View>
          ) : <Badge text={STATUS_TEXT[one.status]} tone="plain" />
        }
      />
    );
  };
  const remove = (participantId: string) => {
    setAsking(null);
    onRemove(participantId);
  };
  const ask = (participantId: string, title: string, sure: string) =>
    asking === participantId ? (
      <>
        <Button kind="danger" title={sure} busy={isSending} disabled={!canEdit} onPress={() => remove(participantId)} />
        <Button kind="plain" title="그만두기" disabled={isSending} onPress={() => setAsking(null)} />
      </>
    ) : (
      <Button small kind="outline" title={title} busy={isSending} disabled={!canEdit} onPress={() => setAsking(participantId)} />
    );

  return (
    <>
      <Heading title={`함께 타는 인원 ${roster.confirmedCount === null ? '제공되지 않음' : `${roster.confirmedCount}명`}`} />
      {joined.map(row)}
      {me && !me.dropoffName ? <Rows items={[['내 하차지', '제공되지 않음']]} /> : null}
      {invited.length ? <Heading title="초대 내역" /> : null}
      {invited.map(row)}
      {canManage
        ? members.map((one, i) =>
            one.isMe ? null : (
              <Fragment key={one.participantId}>
                {ask(
                  one.participantId,
                  `${i + 1}번 ${one.status === 'ACCEPTED' ? '일행에서 빼기' : '초대 취소하기'}`,
                  one.status === 'ACCEPTED' ? '정말 뺄게요' : '정말 취소할게요',
                )}
              </Fragment>
            ),
          )
        : null}
      {me && (!isRepresentative || (canManage && isLast)) ? (
        ask(me.participantId, isRepresentative ? '일행 끝내기' : '일행에서 나가기', isRepresentative ? '정말 끝낼게요' : '정말 나갈게요')
      ) : canManage ? (
        <Note title="아직 일행을 끝낼 수 없어요">다른 일행과 기다리는 초대를 모두 정리한 뒤 끝낼 수 있어요.</Note>
      ) : null}
    </>
  );
}

function Answer({ api, memory, onBack, onParty, given }: Props & { onParty: () => void; given?: string }) {
  const [state, setState] = useState(EMPTY_RESPONSE);
  const router = useRouter();
  const [session] = useState(() => createResponseSession(api, randomUUID, setState, memory));
  const [found, setFound] = useState(EMPTY_DETAIL);
  const [reading] = useState(() => createDetailSession(api, setFound, memory.isLive));
  const [eligibility, setEligibility] = useState<Eligibility | null>(null);
  const checking = useTask();
  // 결과를 모르는 응답이 있으면 그 초대부터 보여 준다. 다시 보내지는 않는다
  const [invitationId, setInvitationId] = useState(() => given ?? [...memory.unsure.values()][0]?.invitationId ?? '');
  const opened = useRef(given ?? ''); // 내용을 확인한 초대. 화면에 돌아오면 다시 읽는다
  const [dropoff, setDropoff] = useState<Dropoff | null>(null);
  const [methodId, setMethodId] = useState<string | null>(null);
  const [agreed, setAgreed] = useState({ pool: false, mixed: false });
  const [isAccepting, setAccepting] = useState(false);

  // 앞에서 확인한 값을 그대로 믿지 않는다. 다시 확인하는 동안과 실패한 뒤에는 수락할 수 없다
  const check = () =>
    checking.run(async () => {
      setEligibility(null);
      const next = await readEligibility(api, memory);
      if (memory.isLive()) setEligibility(next);
    });
  useFocusEffect(
    useCallback(() => {
      const leave = session.enter();
      void check();
      if (opened.current) void reading.load(opened.current);
      return () => {
        leave();
        reading.clear(); // 떠난 사이 닫혔을 수 있는 내용과 늦게 온 답을 남기지 않는다
      };
    }, [session, reading]),
  );
  // 고른 카드만 쓸 수 없게 됐다. 초대는 그대로이므로 카드 목록을 다시 읽어 고르게 한다
  useEffect(() => {
    if (!state.isCardLost) return;
    setMethodId(null);
    void check();
  }, [state.isCardLost]);
  useEffect(() => {
    if (state.result !== 'ACCEPTED') return;
    showToast('초대를 수락했어요. 대표가 경로를 다시 만들면 출발할 수 있어요');
    onParty();
  }, [state.result]);

  const target = invitationId.trim();
  const { detail } = found;
  const unsure = target ? unsureAnswer(memory, target) : null;
  const open = () => {
    opened.current = target;
    void reading.load(target);
  };
  const changeTarget = (text: string) => {
    setInvitationId(text);
    opened.current = '';
    reading.clear();
    // 다른 초대에 고른 하차지와 동의를 그대로 쓰지 않는다
    setDropoff(null);
    setAgreed({ pool: false, mixed: false });
    session.enter();
  };

  const respond = (id: string, body: ResponseBody) => {
    setAccepting(body.decision === 'ACCEPTED');
    void session.respond(id, body);
  };

  if (state.result === 'ACCEPTED' || (state.isSending && isAccepting)) return <Accepting />;
  if (state.result) {
    return (
      <Screen title="초대 응답" onBack={onBack} footer={<Button title="확인" onPress={onBack} />}>
        <Note title="초대를 거절했어요">일행에 들어가지 않았어요.</Note>
      </Screen>
    );
  }

  const isPool = detail?.mode === 'EXTERNAL_POOL';
  const card = eligibility?.cards.find((one) => one.methodId === methodId);
  const readiness: Readiness = !detail || !eligibility ? NOT_READY : {
    isPhoneVerified: eligibility.isPhoneVerified,
    // 서비스·개인정보 약관은 조회할 수 없어 여기서 확인했다고 하지 않는다. 서버가 수락할 때 셋을 모두 본다
    hasRequiredConsents: eligibility.isLocationAgreed,
    isPaymentReady: !!card, methodId: card?.methodId ?? null, dropoff,
    needsPoolConsent: isPool,
    needsMixedConsent: false, // 외부 동승은 같은 성별끼리만 탄다
  };
  const blockers = acceptBlockers(readiness, agreed);
  const { isSending, isClosed } = state;
  const unmet = !eligibility ? [] : ([
    ['휴대폰 인증', '인증 필요', eligibility.isPhoneVerified],
    ['본인 확인', '확인 필요', !isPool || eligibility.isIdentityVerified],
    ['위치 이용 동의', '동의 필요', eligibility.isLocationAgreed],
  ] as const).filter(([, , isMet]) => !isMet);

  return (
    <Screen
      title={given ? undefined : '받은 초대에 답하기'} subtitle={given ? undefined : '받은 초대 번호를 입력하고 내용을 확인해 주세요.'} onBack={onBack}
      footer={
        <>
          {isClosed && detail ? null : <Failure>{state.error}</Failure>}
          {state.isCardLost ? <Note title="초대는 그대로예요">다른 카드를 골라 다시 수락하거나 거절할 수 있어요.</Note> : null}
          {unsure && !isSending ? (
            <>
              <Note title="보낸 응답의 결과를 확인하지 못했어요">
                {`${unsure.decision === 'ACCEPTED' ? '수락' : '거절'}이 이미 저장됐을 수 있어요. 초대가 닫혔다고 나와도 같은 응답을 다시 보내면 결과를 확인할 수 있어요.`}
              </Note>
              <Button title="같은 응답 다시 보내기" onPress={() => respond(target, unsure)} />
            </>
          ) : null}
          {isSending && !detail ? <ActivityIndicator color={color.primary} accessibilityLabel="보내는 중" /> : null}
          {detail && isClosed ? <Button kind="outline" title="확인" onPress={onBack} /> : null}
          {detail && !isClosed ? (
            <>
              <Button
                kind={unsure ? 'soft' : 'primary'} title="수락하기" disabled={isSending || blockers.length > 0}
                onPress={() => respond(detail.invitationId, acceptBody(readiness, agreed))}
              />
              <Button kind="outline" title="거절하기" busy={isSending} onPress={() => respond(detail.invitationId, { decision: 'DECLINED' })} />
            </>
          ) : null}
        </>
      }>
      {given ? null : <Field label="초대 번호" value={invitationId} onChangeText={changeTarget} maxLength={200} editable={!isSending} />}
      {given && found.error ? <Text accessibilityRole="header" style={styles.lead}>초대를 불러오지 못했어요</Text> : null}
      <Failure>{found.error}</Failure>
      {detail ? null : given && !found.error ? <Skeleton /> : (
        <Button kind="soft" title={given ? '다시 불러오기' : '초대 확인하기'} busy={found.isLoading} disabled={!target} onPress={open} />
      )}
      {detail ? (
        <>
          <View style={styles.inviter}>
            {detail.inviterName ? (
              <View style={styles.face}><Text maxFontSizeMultiplier={1.3} style={styles.faceText}>{detail.inviterName.slice(0, 1)}</Text></View>
            ) : null}
            <Text accessibilityRole="header" style={styles.lead}>
              {isClosed ? `${detail.inviterName ? `${detail.inviterName}님의 ` : ''}초대가\n끝났어요` : detail.inviterName ? `${detail.inviterName}님이\n함께 타자고 했어요` : '함께 타자는\n초대가 왔어요'}
            </Text>
            {isClosed ? <Failure>{state.error}</Failure> : null}
          </View>
          <Rows
            items={[
              ['출발지', detail.originName, 'pin'],
              ...(detail.originAddress ? [['출발 주소', detail.originAddress, 'pin'] as [string, string, 'pin']] : []),
              ['출발 시각', timeText(detail.readyAt), 'clock'],
              ['이용 방식', modeText(detail.mode), 'people'],
              ['응답 기한', timeText(detail.expiresAt), 'clock'],
            ]}
          />
        </>
      ) : null}
      {detail && !isClosed ? (
        <>
          <View style={styles.part}>
            <Heading title="내 하차지" />
            <PlacePick isRow label="내 하차지" place={dropoff} disabled={isSending} onChange={setDropoff} />
          </View>
          <View style={styles.section}>
            <Heading title="결제 카드" />
            {checking.busy ? <ActivityIndicator color={color.primary} accessibilityLabel="확인하는 중" /> : null}
            {checking.error ? (
              <>
                <Failure>{checking.error}</Failure>
                <Button kind="soft" title="다시 확인하기" onPress={() => void check()} />
              </>
            ) : null}
            {eligibility?.cards.length === 0 ? (
              <>
                <Note title="등록한 카드가 없어요">카드를 등록하고 돌아오면 이어서 답할 수 있어요.</Note>
                <Button kind="soft" title="카드 등록하기" disabled={isSending} onPress={() => router.push('/me/pay')} />
              </>
            ) : null}
            {eligibility?.cards.map((one) => (
              <Check key={one.methodId} label={one.label} checked={one.methodId === methodId} disabled={isSending} onChange={() => setMethodId(one.methodId)} />
            ))}
          </View>
          {isPool ? (
            <View style={styles.part}>
              <Check label="다른 일행과 함께 타는 데 동의해요" checked={agreed.pool} disabled={isSending} onChange={(pool) => setAgreed({ ...agreed, pool })} />
            </View>
          ) : null}
          {unmet.length ? <Rows items={unmet.map(([name, value]) => [name, value, 'warn'])} /> : null}
          {eligibility && !eligibility.isPhoneVerified ? <Button kind="soft" title="휴대폰 번호 인증하기" disabled={isSending} onPress={() => router.push('/me/phone')} /> : null}
          {eligibility && !eligibility.isLocationAgreed ? <Button kind="soft" title="위치 이용 동의하러 가기" disabled={isSending} onPress={() => router.push('/me/notification-settings')} /> : null}
          {eligibility && blockers.length ? <Note title="아직 수락할 수 없어요">{`남은 것: ${blockers.join(', ')}`}</Note> : null}
        </>
      ) : null}
    </Screen>
  );
}

function Skeleton() {
  return (
    <View accessible accessibilityLabel="초대 내용을 불러오는 중" style={styles.inviter}>
      <View style={styles.face} />
      <View style={[styles.blank, { width: '58%', height: 30 }]} />
      <View style={[styles.blank, { width: '75%', height: 30 }]} />
      <Text style={styles.sub}>초대 내용을 불러오고 있어요</Text>
      {[70, 120, 150, 130].map((width, i) => (
        <View key={i} style={styles.blankRow}>
          <View style={[styles.blank, { width: 64, height: 18 }]} />
          <View style={[styles.blank, { width, height: 18 }]} />
        </View>
      ))}
    </View>
  );
}

function Accepting() {
  return (
    <SafeAreaView accessibilityLiveRegion="polite" style={styles.accepting}>
      <Image source={require('@moata/shared/assets/logo/symbol.png')} accessible={false} style={{ width: 100, height: 84 }} />
      <Text accessibilityRole="header" style={styles.acceptingText}>초대를 수락하고 있어요</Text>
      <Text style={styles.sub}>잠시만 기다려 주세요.</Text>
      <ActivityIndicator color={color.primary} accessibilityLabel="수락하는 중" />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  joined: { flexDirection: 'row', alignItems: 'center', gap: 6 },
  joinedText: { fontSize: size.text, fontWeight: '700', color: color.primaryText },
  inviter: { gap: 14 },
  face: { width: 56, height: 56, borderRadius: 28, alignItems: 'center', justifyContent: 'center', backgroundColor: color.tint },
  faceText: { fontSize: size.title, fontWeight: '800', color: color.primaryText },
  lead: { fontSize: size.large, lineHeight: 37, fontWeight: '800', letterSpacing: -0.5, color: color.ink },
  section: { gap: 10 },
  part: { paddingTop: 18, gap: 10, borderTopWidth: 1, borderTopColor: color.line },
  sub: { fontSize: size.text, lineHeight: 20, color: color.sub },
  blank: { borderRadius: 8, backgroundColor: color.line },
  blankRow: { flexDirection: 'row', justifyContent: 'space-between' },
  accepting: { flex: 1, padding: 20, alignItems: 'center', justifyContent: 'center', gap: 14, backgroundColor: color.white },
  acceptingText: { marginTop: 10, fontSize: size.title, fontWeight: '800', textAlign: 'center', color: color.ink },
});

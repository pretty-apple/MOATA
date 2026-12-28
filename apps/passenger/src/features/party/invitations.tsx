import { Button, Check, Failure, Field, Note, Rows, Screen } from '@moata/shared';
import { randomUUID } from 'expo-crypto';
import { useFocusEffect } from 'expo-router';
import { useCallback, useState } from 'react';
import { ActivityIndicator } from 'react-native';

import {
  EMPTY_GROUP, EMPTY_RESPONSE, NOT_READY, acceptBlockers, acceptBody, createGroupSession, createResponseSession, readinessFor,
  type PartyApi, type Readiness,
} from './api';

type GroupProps = {
  api: PartyApi;
  accountId: string;
  groupId: string;
  // 아래 셋은 초안 응답에 없다. 모르면 목록만 보여 주고 초대는 막는다
  myParticipantId?: string;
  isRepresentative?: boolean;
  isBeforeRequest?: boolean;
  onBack: () => void;
};

const NOT_GIVEN = '제공되지 않음';
const STATUS_TEXT = { PENDING: '응답 기다리는 중', ACCEPTED: '수락함', DECLINED: '거절함', EXPIRED: '초대 만료됨' };

// 계정이나 일행이 바뀌면 화면을 새로 만들어 앞사람의 내용이 남지 않게 한다
export function InvitationsScreen(props: GroupProps) {
  return <Invitations key={JSON.stringify([props.accountId, props.groupId])} {...props} />;
}

function Invitations({ api, groupId, myParticipantId, isRepresentative, isBeforeRequest, onBack }: GroupProps) {
  const [state, setState] = useState(EMPTY_GROUP);
  const [session] = useState(() => createGroupSession(api, groupId, randomUUID, setState));
  useFocusEffect(
    useCallback(() => {
      const leave = session.enter();
      void session.load();
      return leave;
    }, [session]),
  );

  const { group, invitation } = state;
  return (
    <Screen title="일행" subtitle="수락한 사람만 인원에 들어가요." onBack={onBack}>
      {state.error ? (
        <>
          <Failure>{state.error}</Failure>
          <Button kind="soft" title="다시 불러오기" busy={state.isLoading} onPress={() => void session.load()} />
        </>
      ) : null}
      {group ? (
        <>
          <Rows
            items={[
              ['수락한 인원', group.confirmedCount === null ? NOT_GIVEN : `${group.confirmedCount}명`],
              ...group.members.map((one, i): [string, string] => [
                `${i + 1}. ${one.name ?? '일행'}${myParticipantId && one.participantId === myParticipantId ? ' (나)' : ''}`,
                one.status ? STATUS_TEXT[one.status] : '상태를 확인할 수 없음',
              ]),
            ]}
          />
          {isRepresentative === false ? (
            <Note title="초대는 대표만 할 수 있어요" />
          ) : isBeforeRequest === false ? (
            <Note title="이미 신청해서 더 초대할 수 없어요" />
          ) : isRepresentative && isBeforeRequest ? (
            <Button title="초대 만들기" busy={state.isSending} onPress={() => void session.invite()} />
          ) : (
            <Note title="지금은 초대할 수 없어요">대표인지, 신청 전인지 확인하지 못했어요.</Note>
          )}
          <Button kind="plain" title="새로고침" busy={state.isLoading} onPress={() => void session.load()} />
        </>
      ) : state.isLoading ? (
        <ActivityIndicator accessibilityLabel="불러오는 중" />
      ) : null}
      {invitation ? (
        <>
          <Note title="초대를 만들었어요">
            상대에게 보내지는 않았고 초대 링크도 아직 없어요. 초대 번호를 직접 알려 주세요. 상대가 수락해야 일행이 돼요.
          </Note>
          <Rows
            items={[
              ['초대 번호', invitation.invitationId],
              ['유효 시간', invitation.expiresAt ? `${new Date(invitation.expiresAt).toLocaleString('ko-KR')}까지` : NOT_GIVEN],
            ]}
          />
        </>
      ) : null}
    </Screen>
  );
}

type ResponseProps = {
  api: PartyApi;
  accountId: string;
  invitationId?: string;
  readiness?: Readiness; // 인증, 약관, 하차지, 결제 기능이 invitationId의 초대에 대해 확인한 값. 없으면 수락할 수 없다
  onBack: () => void;
};

export function InvitationResponseScreen(props: ResponseProps) {
  return <InvitationResponse key={JSON.stringify([props.accountId, props.invitationId])} {...props} />;
}

function InvitationResponse({ api, invitationId: given = '', readiness: checked = NOT_READY, onBack }: ResponseProps) {
  const [state, setState] = useState(EMPTY_RESPONSE);
  const [session] = useState(() => createResponseSession(api, randomUUID, setState));
  const [invitationId, setInvitationId] = useState(given);
  const [agreed, setAgreed] = useState({ pool: false, mixed: false });
  useFocusEffect(useCallback(() => session.enter(), [session]));

  const target = invitationId.trim();
  const readiness = readinessFor(given, target, checked);
  const blockers = acceptBlockers(readiness, agreed);
  const mark = (name: string) => (blockers.includes(name) ? '확인 필요' : '확인됨');
  const changeTarget = (text: string) => {
    setInvitationId(text);
    setAgreed({ pool: false, mixed: false }); // 다른 초대에 한 동의를 그대로 쓰지 않는다
    session.enter();
  };

  if (state.result) {
    const isAccepted = state.result === 'ACCEPTED';
    return (
      <Screen title="초대 응답" onBack={onBack}>
        <Note title={isAccepted ? '초대를 수락했어요' : '초대를 거절했어요'}>
          {isAccepted ? '일행이 바뀌어 대표가 경로를 다시 만들어야 해요.' : '일행에 들어가지 않았어요.'}
        </Note>
      </Screen>
    );
  }
  return (
    <Screen
      title="초대 응답" subtitle="받은 초대 번호를 입력해 주세요." onBack={onBack}
      footer={
        <>
          <Failure>{state.error}</Failure>
          {state.isClosed ? null : (
            <>
              <Button
                title="수락하기" busy={state.isSending} disabled={!target || blockers.length > 0}
                onPress={() => void session.respond(target, acceptBody(readiness, agreed))}
              />
              <Button kind="soft" title="거절하기" busy={state.isSending} disabled={!target} onPress={() => void session.respond(target, { decision: 'DECLINED' })} />
            </>
          )}
        </>
      }>
      <Field label="초대 번호" value={invitationId} onChangeText={changeTarget} maxLength={200} editable={!state.isSending} />
      <Rows
        items={[
          ['휴대폰 인증', mark('휴대폰 인증')],
          ['필수 약관 동의', mark('필수 약관 동의')],
          ['내 하차지', readiness.dropoff && !blockers.includes('내 하차지') ? readiness.dropoff.name : '확인 필요'],
          ['결제수단', mark('결제수단')],
        ]}
      />
      {readiness.needsPoolConsent ? (
        <Check label="다른 일행과 함께 타는 데 동의해요" checked={agreed.pool} disabled={state.isSending} onChange={(pool) => setAgreed({ ...agreed, pool })} />
      ) : null}
      {readiness.needsMixedConsent ? (
        <Check label="성별이 다른 사람과 함께 타는 데 동의해요" checked={agreed.mixed} disabled={state.isSending} onChange={(mixed) => setAgreed({ ...agreed, mixed })} />
      ) : null}
      {blockers.length ? <Note title="아직 수락할 수 없어요">{`확인할 것: ${blockers.join(', ')}. 거절은 지금도 할 수 있어요.`}</Note> : null}
    </Screen>
  );
}

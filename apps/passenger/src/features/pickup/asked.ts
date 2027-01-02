export const PURPOSES = {
  FIND_VEHICLE: ['차량을 못 찾겠어요', '승차 지점에 도착했는데 차량이 보이지 않아요. 어디에 계신가요?'],
  ASK_TO_WAIT: ['조금만 기다려 주세요', '승차 지점으로 가고 있어요. 조금만 기다려 주실 수 있나요?'],
  ROAD_BLOCKED: ['길이 막혔어요', '가는 길이 막혀서 돌아가고 있어요. 차량이 계신 곳을 알려 주세요.'],
} as const;
export type Purpose = keyof typeof PURPOSES;
export type Contact = {
  request_id: string;
  message: string;
  status: 'CONNECTING' | 'IN_CALL' | 'COMPLETED' | 'NO_ANSWER' | 'FAILED';
  result: { summary: string | null } | null;
};
type Question = { about: Purpose; sending: Promise<Contact>; requestId: string | null };

export function createAsked() {
  const questions = new Map<string, Question>();
  return {
    has: (ride: string) => questions.has(ride),
    get: (ride: string) => questions.get(ride)?.sending,
    isFinding: (ride: string) => questions.get(ride)?.about === 'FIND_VEHICLE',
    async send(ride: string, about: Purpose, post: () => Promise<Contact>) {
      const before = questions.get(ride);
      const mine: Question = { about, sending: post(), requestId: null };
      questions.set(ride, mine);
      try {
        const contact = await mine.sending;
        mine.requestId = contact.request_id;
        return contact;
      } catch (e) {
        if (questions.get(ride) === mine) {
          if (before) questions.set(ride, before);
          else questions.delete(ride);
        }
        throw e;
      }
    },
    canFind(ride: string, shown: Contact | null) {
      const last = questions.get(ride);
      if (!last) return true;
      if (!shown || shown.request_id !== last.requestId || shown.status === 'CONNECTING' || shown.status === 'IN_CALL') return false;
      return shown.status !== 'COMPLETED' || last.about !== 'FIND_VEHICLE' || shown.message !== PURPOSES.FIND_VEHICLE[1];
    },
  };
}

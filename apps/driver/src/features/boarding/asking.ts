export type Purpose = 'FIND_VEHICLE' | 'ASK_TO_WAIT' | 'ROAD_BLOCKED';
export type Question = {
  request_id: string;
  call_id: string;
  purpose: Purpose;
  message: string;
  turn: 1 | 2;
  follow_up_question: string | null;
  location: { lat: number; lng: number } | null;
  location_message: string;
};
export type Ways = {
  isWanted: () => boolean;
  isReady: () => boolean;
  isSpeaking: () => Promise<boolean>;
  sleep: (ms: number) => Promise<void>;
  speak: (words: string) => Promise<'done' | 'cut' | 'broken'>;
  listen: () => Promise<'answered' | 'cut' | 'failed'>;
};

export const LOOK_MS = 300;
const CALM_LOOKS = 2;

export const questionWords = (question: Question, lastCallId: string | null) =>
  question.turn === 2 && question.follow_up_question
    ? question.follow_up_question
    : `${lastCallId && lastCallId !== question.call_id ? '다른 승객이' : '승객이'} 물었어요. ${question.location_message} ${question.message}`;

export function toldWords(summary: string | null) {
  if (!summary) return '답을 듣지 못했다고 승객에게 알렸어요.';
  const said = /^기사님이 (.+고) 했어요\./.exec(summary);
  return said ? `${said[1]} 전했어요.` : `승객에게 이렇게 전했어요. ${summary}`;
}

export async function waitForCalm({ isWanted, isReady, isSpeaking, sleep }: Pick<Ways, 'isWanted' | 'isReady' | 'isSpeaking' | 'sleep'>) {
  let calm = 0;
  while (isWanted() && calm < CALM_LOOKS) {
    await sleep(LOOK_MS);
    calm = isReady() && !(await isSpeaking()) ? calm + 1 : 0;
  }
}

export async function ask(question: Question, words: string, isAuto: boolean, ways: Ways): Promise<'read' | 'answered' | 'failed' | 'gone'> {
  let triesLeft = 3 - question.turn;
  while (ways.isWanted()) {
    await waitForCalm(ways);
    if (!ways.isWanted()) break;
    const spoken = await ways.speak(words);
    if (spoken === 'broken') return 'failed';
    if (spoken === 'cut' || !ways.isWanted()) continue;
    if (!isAuto) return 'read';
    const heard = await ways.listen();
    if (heard === 'answered') return 'answered';
    if (heard === 'failed' && !--triesLeft) return 'failed';
  }
  return 'gone';
}

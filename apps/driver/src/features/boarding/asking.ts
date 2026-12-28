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
  speech_text: string;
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

type Waiting = Pick<Ways, 'isWanted' | 'isReady' | 'isSpeaking' | 'sleep'>;

async function waitForCalm({ isWanted, isReady, isSpeaking, sleep }: Waiting) {
  let calm = 0;
  while (isWanted() && calm < CALM_LOOKS) {
    await sleep(LOOK_MS);
    calm = isReady() && !(await isSpeaking()) ? calm + 1 : 0;
  }
}

export async function tell(ways: Waiting, speak: () => ReturnType<Ways['speak']>) {
  while (ways.isWanted()) {
    await waitForCalm(ways);
    if (ways.isWanted() && (await speak()) !== 'cut') return;
  }
}

export async function ask(question: Question, isAuto: boolean, ways: Ways): Promise<'read' | 'answered' | 'failed' | 'gone'> {
  let triesLeft = 3 - question.turn;
  while (ways.isWanted()) {
    await waitForCalm(ways);
    if (!ways.isWanted()) break;
    const spoken = await ways.speak(question.speech_text);
    if (spoken === 'broken') return 'failed';
    if (spoken === 'cut' || !ways.isWanted()) continue;
    if (!isAuto) return 'read';
    const heard = await ways.listen();
    if (heard === 'answered') return 'answered';
    if (heard === 'failed' && !--triesLeft) return 'failed';
  }
  return 'gone';
}

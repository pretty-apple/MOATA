const OPEN_AFTER = 24;
const CLOSE_BELOW = 0.45;

export type Drag = { from: number; least: number; natural: number };

/** 끄는 동안의 시트 높이. 위쪽 한계는 화면이 지도에 남길 자리로 정한다. */
export const heightOf = ({ from, least }: Drag, dy: number) => Math.max(least, from - dy);

/** 끌어서 바뀐 높이에 맞는 내용. 접힌 채 더 끌어 올리면 펼친 내용을, 펼친 채 많이 줄이면 접은 내용을 보인다. */
export function wideAt(height: number, { natural }: Drag, wide: boolean) {
  if (wide) return height <= natural + OPEN_AFTER;
  return height < natural * CLOSE_BELOW;
}

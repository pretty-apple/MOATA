export type Drag = { from: number; least: number };

/** 끄는 동안의 시트 높이. 위쪽 한계는 화면이 지도에 남길 자리로 정한다. */
export const heightOf = ({ from, least }: Drag, dy: number) => Math.max(least, from - dy);

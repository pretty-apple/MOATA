/** 읽는 동안 또 부탁받으면 그 답은 버리고 다시 읽는다. 앞선 조회가 늦게 끝나도 마지막 부탁보다 오래된 답을 주지 않는다. */
export function createLatest<T>(read: () => Promise<T>) {
    let asked = 0;
    return {
        ask: () => {
            asked += 1;
        },
        read: async (): Promise<T> => {
            for (;;) {
                const mine = asked;
                try {
                    const found = await read();
                    if (mine === asked) return found;
                } catch (e) {
                    if (mine === asked) throw e;
                }
            }
        },
    };
}

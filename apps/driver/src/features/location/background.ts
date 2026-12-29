type Links = { start: () => Promise<void>; stop: () => Promise<void> };

export function createBackground<T>({ start, stop }: Links) {
  let listener: ((item: T) => void) | null = null;
  let last: Promise<void> = Promise.resolve();
  const next = (work: () => Promise<void>) => (last = last.then(work, work));
  const stopUnused = () => void next(async () => (listener ? undefined : stop())).catch(() => {});
  return {
    receive(item: T) {
      if (listener) listener(item);
      else stopUnused();
    },
    async watch(onItem: (item: T) => void) {
      listener = onItem;
      try {
        await next(async () => (listener === onItem ? start() : undefined));
      } catch (e) {
        if (listener === onItem) listener = null;
        throw e;
      }
      return {
        remove() {
          if (listener !== onItem) return;
          listener = null;
          stopUnused();
        },
      };
    },
  };
}

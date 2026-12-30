type Ask = () => Promise<void>;

export function createKeepAwake(activate: Ask, deactivate: Ask) {
  let last = Promise.resolve();
  return (on: boolean) => {
    last = last.then(on ? activate : deactivate).catch((e) => console.error(e));
  };
}

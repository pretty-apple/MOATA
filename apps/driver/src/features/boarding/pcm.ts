export const MAX_SECONDS = 15;
const TARGET_RATE = 16000;

export type Shrinker = ReturnType<typeof shrinker>;

export function shrinker(from: number, channels: number) {
  const step = Math.max(1, Math.floor(from / TARGET_RATE));
  const sampleRate = Math.floor(from / step);
  const size = step * channels;
  let room = MAX_SECONDS * sampleRate;
  let rest = new Int16Array(0);

  function push(chunk: ArrayBuffer): Uint8Array<ArrayBuffer> {
    const fresh = new Int16Array(chunk);
    const input = new Int16Array(rest.length + fresh.length);
    input.set(rest);
    input.set(fresh, rest.length);
    const output = new Int16Array(Math.min(Math.floor(input.length / size), room));
    for (let i = 0; i < output.length; i++) {
      let sum = 0;
      for (let j = 0; j < size; j++) sum += input[i * size + j];
      output[i] = Math.round(sum / size);
    }
    room -= output.length;
    rest = room ? input.slice(output.length * size) : new Int16Array(0);
    return new Uint8Array(output.buffer);
  }
  return { sampleRate, push };
}

export function join(pieces: Uint8Array[]): Uint8Array<ArrayBuffer> {
  const all = new Uint8Array(pieces.reduce((sum, piece) => sum + piece.byteLength, 0));
  let at = 0;
  for (const piece of pieces) {
    all.set(piece, at);
    at += piece.byteLength;
  }
  return all;
}

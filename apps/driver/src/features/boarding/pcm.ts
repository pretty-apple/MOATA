export const MAX_SECONDS = 15;
const TARGET_RATE = 16000;

export function shrink(chunks: ArrayBuffer[], sampleRate: number, channels: number): { data: Uint8Array<ArrayBuffer>; sampleRate: number } {
  const step = Math.max(1, Math.floor(sampleRate / TARGET_RATE));
  const rate = Math.floor(sampleRate / step);
  const size = step * channels;
  const input = new Int16Array(chunks.reduce((sum, chunk) => sum + chunk.byteLength, 0) / 2);
  let at = 0;
  for (const chunk of chunks) {
    input.set(new Int16Array(chunk), at);
    at += chunk.byteLength / 2;
  }
  const output = new Int16Array(Math.min(Math.floor(input.length / size), MAX_SECONDS * rate));
  for (let i = 0; i < output.length; i++) {
    let sum = 0;
    for (let j = 0; j < size; j++) sum += input[i * size + j];
    output[i] = Math.round(sum / size);
  }
  return { data: new Uint8Array(output.buffer), sampleRate: rate };
}

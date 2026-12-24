// Browser stand-in for the only Buffer feature desktop/connection.mjs uses:
// `Buffer.concat(chunks)`, as bytes or as `.toString('utf8')`.
class WebBytes extends Uint8Array {
  toString(encoding = 'utf8') {
    if (encoding !== 'utf8') throw new TypeError('Only utf8 decoding is supported.');
    return new TextDecoder('utf-8', { ignoreBOM: true }).decode(this);
  }
}

export const WebBuffer = Object.freeze({
  concat(chunks) {
    const joined = new WebBytes(chunks.reduce((size, chunk) => size + chunk.byteLength, 0));
    let offset = 0;
    for (const chunk of chunks) { joined.set(chunk, offset); offset += chunk.byteLength; }
    return joined;
  },
});

export function installBuffer(target = globalThis) {
  if (target.Buffer === undefined) target.Buffer = WebBuffer;
}

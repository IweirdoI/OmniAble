// 浏览器侧音频工具（TASK-028）。只做内存转换：录音 Blob → PCM WAV →
// base64 交给本地 API；不写 localStorage、IndexedDB 或磁盘。
export function floatTo16BitWav(samples, sampleRate = 16000) {
  const source = samples instanceof Float32Array ? samples : Float32Array.from(samples || [])
  const dataLength = source.length * 2
  const buffer = new ArrayBuffer(44 + dataLength)
  const view = new DataView(buffer)
  const write = (offset, value) => {
    for (let i = 0; i < value.length; i += 1) view.setUint8(offset + i, value.charCodeAt(i))
  }
  write(0, 'RIFF')
  view.setUint32(4, 36 + dataLength, true)
  write(8, 'WAVE')
  write(12, 'fmt ')
  view.setUint32(16, 16, true)
  view.setUint16(20, 1, true)
  view.setUint16(22, 1, true)
  view.setUint32(24, sampleRate, true)
  view.setUint32(28, sampleRate * 2, true)
  view.setUint16(32, 2, true)
  view.setUint16(34, 16, true)
  write(36, 'data')
  view.setUint32(40, dataLength, true)
  for (let i = 0; i < source.length; i += 1) {
    const sample = Math.max(-1, Math.min(1, source[i] || 0))
    view.setInt16(44 + i * 2, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true)
  }
  return new Uint8Array(buffer)
}

export function bytesToBase64(bytes) {
  let binary = ''
  const chunk = 0x8000
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk))
  }
  return btoa(binary)
}

export function base64ToBytes(encoded) {
  const binary = atob(encoded)
  const bytes = new Uint8Array(binary.length)
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i)
  return bytes
}

export async function blobToWav(blob, { AudioContextClass = globalThis.AudioContext || globalThis.webkitAudioContext } = {}) {
  if (!blob || !blob.size) throw new Error('没有录到音频。')
  if (!AudioContextClass) throw new Error('浏览器不支持音频解码。')
  const context = new AudioContextClass()
  try {
    const decoded = await context.decodeAudioData(await blob.arrayBuffer())
    return floatTo16BitWav(decoded.getChannelData(0), decoded.sampleRate)
  } finally {
    await context.close()
  }
}
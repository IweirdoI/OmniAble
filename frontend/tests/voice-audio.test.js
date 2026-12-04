import test from 'node:test'
import assert from 'node:assert/strict'

import { base64ToBytes, bytesToBase64, floatTo16BitWav } from '../src/voice-audio.js'

const ascii = (bytes, start, length) => String.fromCharCode(...bytes.subarray(start, start + length))
const u32 = (bytes, offset) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(offset, true)
const i16 = (bytes, offset) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getInt16(offset, true)

test('encodes mono 16-bit PCM WAV with a valid RIFF header', () => {
  const wav = floatTo16BitWav(new Float32Array([0, 0.5, -0.5, 1]), 16000)
  assert.equal(ascii(wav, 0, 4), 'RIFF')
  assert.equal(u32(wav, 4), wav.length - 8)
  assert.equal(ascii(wav, 8, 4), 'WAVE')
  assert.equal(ascii(wav, 12, 4), 'fmt ')
  assert.equal(u32(wav, 16), 16)
  assert.equal(u32(wav, 24), 16000)
  assert.equal(u32(wav, 28), 32000)
  assert.equal(u32(wav, 40), 8)
  assert.equal(i16(wav, 44), 0)
  assert.equal(i16(wav, 46), 16383)
  assert.equal(i16(wav, 48), -16384)
  assert.equal(i16(wav, 50), 32767)
})

test('base64 helpers round-trip arbitrary bytes', () => {
  const bytes = new Uint8Array([0, 1, 2, 127, 128, 254, 255])
  assert.deepEqual(base64ToBytes(bytesToBase64(bytes)), bytes)
})

test('empty and clipped audio still produces a header-only or bounded WAV', () => {
  const empty = floatTo16BitWav(new Float32Array(0))
  assert.equal(u32(empty, 40), 0)
  const clipped = floatTo16BitWav(new Float32Array([2, -2]))
  assert.equal(i16(clipped, 44), 32767)
  assert.equal(i16(clipped, 46), -32768)
})
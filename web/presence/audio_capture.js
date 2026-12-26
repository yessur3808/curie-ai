/**
 * Local-only Web Audio PCM16 capture helper for Curie Wake & Voice ID.
 *
 * Security invariant:
 *   - Captures audio strictly inside the local browser session, resamples to
 *     16 kHz mono signed 16-bit little-endian PCM, and encodes to base64 ONLY
 *     for loopback `curie-presence` DSP (`cloudAudioPolicy = forbidden_local_only`).
 *   - Gracefully returns `{ captured: false }` in headless or permission-denied
 *     environments so UI controls stay responsive without crashing.
 */

export const TARGET_SAMPLE_RATE = 16000;

/**
 * Downsamples a Float32 mono audio buffer (`[-1, 1]`) to 16 kHz signed PCM16 LE bytes.
 */
export function float32ToPcm16Le(floatSamples, inputSampleRate = TARGET_SAMPLE_RATE) {
  const srcRate = Math.max(8000, Number(inputSampleRate) || TARGET_SAMPLE_RATE);
  const ratio = srcRate / TARGET_SAMPLE_RATE;
  const outLen = Math.max(1, Math.floor(floatSamples.length / ratio));
  const out = new Uint8Array(outLen * 2);
  const view = new DataView(out.buffer);
  for (let i = 0; i < outLen; i += 1) {
    const srcIdx = Math.min(floatSamples.length - 1, Math.floor(i * ratio));
    const clamped = Math.max(-1, Math.min(1, floatSamples[srcIdx] || 0));
    const sample = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
    view.setInt16(i * 2, sample, true);
  }
  return out;
}

export function bytesToBase64(bytes) {
  if (typeof Buffer === 'function') {
    return Buffer.from(bytes).toString('base64');
  }
  let binary = '';
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary);
}

/**
 * Attempts to capture `durationMs` of local microphone audio via Web Audio API.
 * Falls back cleanly with `{ captured: false }` if unavailable or denied.
 */
export async function captureLocalPcm16Snippet({ durationMs = 1500 } = {}) {
  const mediaDevices = globalThis.navigator?.mediaDevices;
  const AudioCtx = globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!mediaDevices || typeof mediaDevices.getUserMedia !== 'function' || !AudioCtx) {
    return { captured: false, reason: 'media_devices_unavailable' };
  }

  let stream = null;
  let ctx = null;
  try {
    stream = await mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    });
    ctx = new AudioCtx();
    const source = ctx.createMediaStreamSource(stream);
    const processor = ctx.createScriptProcessor(2048, 1, 1);
    const chunks = [];
    let totalSamples = 0;

    processor.onaudioprocess = (ev) => {
      const ch = ev.inputBuffer.getChannelData(0);
      const copy = new Float32Array(ch.length);
      copy.set(ch);
      chunks.push(copy);
      totalSamples += copy.length;
    };

    source.connect(processor);
    processor.connect(ctx.destination);

    await new Promise((resolve) => setTimeout(resolve, Math.max(300, Math.min(4000, durationMs))));

    processor.disconnect();
    source.disconnect();

    const merged = new Float32Array(totalSamples);
    let offset = 0;
    for (const chunk of chunks) {
      merged.set(chunk, offset);
      offset += chunk.length;
    }
    const pcmBytes = float32ToPcm16Le(merged, ctx.sampleRate);
    return {
      captured: true,
      pcm16_b64: bytesToBase64(pcmBytes),
      sampleRateHz: TARGET_SAMPLE_RATE,
      durationMs: Math.round((pcmBytes.length / 2 / TARGET_SAMPLE_RATE) * 1000),
      cloudAudioSent: false,
    };
  } catch (err) {
    return { captured: false, reason: err?.name || 'mic_capture_failed' };
  } finally {
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
    }
    if (ctx && typeof ctx.close === 'function') {
      ctx.close().catch(() => {});
    }
  }
}

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';
import { createChannelSounds, omitSilentSamples } from '../../site/player.js';

const SAMPLE_HEADER = `if (typeof(MIDI) === 'undefined') var MIDI = {};
if (typeof(MIDI.Soundfont) === 'undefined') MIDI.Soundfont = {};
MIDI.Soundfont.church_organ = {
`;
const SAMPLE_SOURCE = `${SAMPLE_HEADER}"A0": "data:audio/mp3;base64,QTA=",
"C3": "data:audio/mp3;base64,QzM=",
"A3": "data:audio/mp3;base64,QTM=",
"Bb3": "data:audio/mp3;base64,QmIz",
"C4": "data:audio/mp3;base64,QzQ=",

}
`;

function midiJsToJson(source) {
  const header = source.indexOf('MIDI.Soundfont.');
  if (header < 0) throw Error('Invalid MIDI.js Soundfont format');
  const start = source.indexOf('=', header) + 2;
  const end = source.lastIndexOf(',');
  return JSON.parse(source.slice(start, end) + '}');
}

function fixture(fetchSample = () => Promise.resolve(new Response(new Uint8Array())), overrides = {}) {
  const instances = [], gains = [];
  const context = { destination: {}, createGain() {
    const gain = { connect() {}, disconnect() { this.disconnected = true; } };
    gains.push(gain); return gain;
  } };
  class Soundfont {
    constructor(context, options) {
      this.options = options;
      this.ready = new Promise((resolve, reject) => { this.resolve = resolve; this.reject = reject; });
      this.disposed = false;
      instances.push(this);
    }
    dispose() { assert.equal(this.disposed, false, 'dispose exactly once'); this.disposed = true; }
  }
  const samples = { ...Object.fromEntries([0, 6, 19].map((p) => [p, { url: `sample-${p}`, integrity: 'pinned' }])), ...overrides };
  const scheduler = (ctx, options) => { assert.equal(options.lookaheadMs, 2000); return {}; };
  return { bank: createChannelSounds(context, samples, Soundfont, scheduler, fetchSample), instances, gains };
}
const turn = async () => { await new Promise((resolve) => setImmediate(resolve)); };
async function load(f, channel, program) {
  const pending = f.bank.select(channel, program);
  await turn(); f.instances.at(-1).resolve();
  assert.equal(await pending, true);
}

test('one shared gain, old tails retained until last voice ends, cycling frees every replaced sound', async () => {
  const f = fixture();
  await load(f, 0, 19);
  const old = f.bank.channels.get(0).record, voice = {};
  old.voices.add(voice);
  await load(f, 0, 0);
  assert.equal(f.gains.length, 1);
  assert.equal(f.instances[0].options.destination, f.instances[1].options.destination);
  assert.equal(f.instances[0].disposed, false, 'tail must finish');
  f.bank.ended(old, voice);
  assert.equal(f.instances[0].disposed, true);
  assert.equal(old.sound, null, 'drop AudioBuffer owner');
  for (const p of [6, 19, 0, 19]) await load(f, 0, p);
  assert.equal(f.instances.filter((s) => !s.disposed).length, 1);
  f.bank.release();
  assert.equal(f.instances.filter((s) => !s.disposed).length, 0);
  assert.equal(f.gains[0].disconnected, true);
});

test('Piano then harpsichord: obsolete load finishes, is disposed, and never replaces the old sound', async () => {
  const f = fixture(); await load(f, 0, 19);
  const piano = f.bank.select(0, 0); await turn();
  const harpsichord = f.bank.select(0, 6); await turn();
  assert.equal(f.instances.length, 2, 'one candidate decode per channel');
  f.instances[1].resolve();
  assert.equal(await piano, false);
  assert.deepEqual(f.bank.sounds, { 0: 19 });
  await turn();
  assert.equal(f.instances[1].disposed, true);
  f.instances[2].resolve(); assert.equal(await harpsichord, true);
  assert.deepEqual(f.bank.sounds, { 0: 6 });
});

test('Stop cancellation, fresh Play and a work switch cannot apply an old load', async () => {
  const f = fixture(); await load(f, 0, 19);
  const stopped = f.bank.select(0, 0); await turn(); f.bank.cancel();
  f.instances[1].resolve(); assert.equal(await stopped, false);
  assert.deepEqual(f.bank.sounds, { 0: 19 });
  const switching = f.bank.select(0, 6); await turn();
  f.bank.release();
  await load(f, 0, 0);
  f.instances[2].resolve(); assert.equal(await switching, false);
  assert.deepEqual(f.bank.sounds, { 0: 0 });
  assert.equal(f.instances.filter((s) => !s.disposed).length, 1);
});

test('failed candidate keeps the old instance and gain; latest selection can retry', async () => {
  const f = fixture(); await load(f, 0, 19);
  const failed = f.bank.select(0, 6);
  const rejection = assert.rejects(failed, /network blocked/);
  await turn(); f.instances[1].reject(new Error('network blocked')); await rejection;
  assert.deepEqual(f.bank.sounds, { 0: 19 });
  assert.equal(f.instances[1].disposed, true);
  await load(f, 0, 0);
  assert.deepEqual(f.bank.sounds, { 0: 0 });
});

test('All parts shares one pinned file request across both organ staves, and retries after HTTP failure', async () => {
  let finish;
  const requests = [];
  const f = fixture((url, options) => {
    requests.push({ url, options });
    return new Promise((resolve) => { finish = resolve; });
  });
  const first = f.bank.select(0, 19), second = f.bank.select(1, 19);
  assert.equal(requests.length, 1);
  assert.deepEqual(requests[0].options, { integrity: 'pinned', mode: 'cors' });
  finish(new Response('bytes'));
  await turn();
  assert.equal(f.instances.length, 2);
  for (const instance of f.instances) instance.resolve();
  assert.deepEqual(await Promise.all([first, second]), [true, true]);
  assert.deepEqual(f.bank.sounds, { 0: 19, 1: 19 });
  const failed = f.bank.select(0, 6);
  const rejected = assert.rejects(failed, /Sample HTTP 503/);
  finish(new Response('', { status: 503 })); await rejected;
  assert.equal(f.bank.sounds[0], 19);
  const retry = f.bank.select(0, 6);
  assert.equal(requests.length, 3, 'a failed file must not poison retries');
  finish(new Response('bytes')); await turn(); f.instances.at(-1).resolve();
  assert.equal(await retry, true);
});

test('omitSilentSamples returns unlisted bytes by identity and filters listed keys safely', () => {
  const bytes = new TextEncoder().encode(SAMPLE_SOURCE).buffer;
  assert.equal(omitSilentSamples(bytes), bytes);
  assert.equal(omitSilentSamples(bytes, []), bytes);
  const filtered = new TextDecoder().decode(omitSilentSamples(bytes, ['Bb3', 'C4']));
  const parsed = midiJsToJson(filtered);
  assert.deepEqual(Object.keys(parsed), ['A0', 'C3', 'A3']);
});

test('viewer SAMPLE_FILES pins exactly keyboard/organ GM programs 0, 6, 19 with sha384 SRI', () => {
  const viewer = readFileSync(new URL('../../site/viewer.js', import.meta.url), 'utf8');
  const block = viewer.match(/const SAMPLE_FILES = \{[\s\S]*?\n\};/);
  assert.ok(block, 'SAMPLE_FILES is defined inline');
  const samples = runInNewContext(`${block[0]}\nSAMPLE_FILES;`, { SOUNDFONT_ROOT: 'pinned/' });
  assert.deepEqual(Object.keys(samples).map(Number).sort((a, b) => a - b), [0, 6, 19]);
  for (const prog of [0, 6, 19]) {
    assert.match(samples[prog].integrity, /^sha384-/);
    assert.ok(samples[prog].url.endsWith('-mp3.js'));
  }
});

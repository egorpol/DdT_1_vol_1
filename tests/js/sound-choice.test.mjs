import test from 'node:test';
import assert from 'node:assert/strict';
import { SOUND_CHOICES, soundProgram, soundFile, needsConsent, restoredChoice, allSound } from '../../site/sound-choice.js';

const parts = [
  { role: 'organ_upper', channel: 0, program: 19 },
  { role: 'organ_lower', channel: 1, program: 19 },
];
const none = new Set();

test('encoded program and chosen sample are separate; files follow the sample', () => {
  const part = parts[0];
  assert.equal(soundProgram(part, 'encoded'), 19);
  assert.equal(soundFile(part, 'encoded'), 'church_organ-mp3.js');
  for (const [key, choice] of Object.entries(SOUND_CHOICES)) {
    assert.equal(soundProgram(part, key), choice.program);
    assert.equal(soundFile(part, key), choice.file);
  }
  assert.equal(part.program, 19);
  assert.equal(soundProgram(part, 'untrusted'), 19);
});

test('consent is per file; church organ never asks when encoded, harpsichord and piano ask once', () => {
  assert.equal(needsConsent(parts, parts[0], 'encoded', none), false);
  assert.equal(needsConsent(parts, parts[0], 'church_organ', none), false);
  for (const key of ['harpsichord', 'piano']) {
    assert.equal(needsConsent(parts, parts[0], key, none), true);
    const agreed = new Set([SOUND_CHOICES[key].file]);
    for (const part of parts) assert.equal(needsConsent(parts, part, key, agreed), false);
  }
  // Generic rules still require consent when a work has no encoded church organ.
  const harpsichordWork = [{ role: 'organ_upper', channel: 0, program: 6 }];
  assert.equal(needsConsent(harpsichordWork, harpsichordWork[0], 'church_organ', none), true);
});

test('restored preference without consent remains visible but Play uses encoded', () => {
  assert.deepEqual(restoredChoice(parts, parts[0], { organ_upper: 'piano' }, none), {
    key: 'piano', pending: true, playable: 'encoded',
  });
  assert.deepEqual(restoredChoice(parts, parts[0], { organ_upper: 'piano' }, new Set(['acoustic_grand_piano-mp3.js'])), {
    key: 'piano', pending: false, playable: 'piano',
  });
  assert.equal(restoredChoice(parts, parts[0], { organ_upper: 'church_organ' }, none).playable, 'church_organ');
  assert.equal(restoredChoice(parts, parts[0], { organ_upper: 'constructor' }, none).playable, 'encoded');
});

test('All parts reports encoded, common actual sound, or Mixed', () => {
  assert.equal(allSound(), 'encoded');
  assert.equal(allSound(parts, {}), 'encoded');
  assert.equal(allSound(parts, { organ_upper: 'piano' }), 'mixed');
  const choices = Object.fromEntries(parts.map((p) => [p.role, 'harpsichord']));
  assert.equal(allSound(parts, choices), 'harpsichord');
  assert.equal(allSound(parts, { organ_upper: 'church_organ', organ_lower: 'church_organ' }), 'church_organ');
});

test('preferences follow roles across works, never reused channel numbers', () => {
  const other = [{ role: 'keyboard_upper', channel: 0, program: 19 }, { role: 'organ_upper', channel: 1, program: 19 }];
  const choices = { organ_upper: 'piano' }, agreed = new Set(['acoustic_grand_piano-mp3.js']);
  assert.equal(restoredChoice(other, other[0], choices, agreed).playable, 'encoded');
  assert.equal(restoredChoice(other, other[1], choices, agreed).playable, 'piano');
});

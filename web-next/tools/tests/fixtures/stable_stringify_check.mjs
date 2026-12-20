import fs from 'node:fs';
import crypto from 'node:crypto';

// Identical to cloud/native-features.mjs stableStringify at b8f3d992.
function stableStringify(value) {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(',')}]`;
  const keys = Object.keys(value).sort();
  return `{${keys.map((key) => `${JSON.stringify(key)}:${stableStringify(value[key])}`).join(',')}}`;
}

function sha256(text) {
  return crypto.createHash('sha256').update(text, 'utf8').digest('hex');
}

const mode = process.argv[2];
if (mode === 'numbers') {
  const values = JSON.parse(process.argv[3]);
  process.stdout.write(JSON.stringify(values.map((value) => JSON.stringify(value))));
} else if (mode === 'feature') {
  const patch = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
  const canonical = stableStringify(patch.to.feature);
  process.stdout.write(JSON.stringify({
    canonical,
    featureSha256: sha256(canonical),
  }));
} else {
  process.stderr.write('unknown mode');
  process.exit(2);
}

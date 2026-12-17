#!/usr/bin/env node
// Read-only acceptance check for annual ZIP responses. No uploads or output files.
// node qa/public_annual_formats.mjs [--worker <entry>] [--years 1949,1980]
// With no --years, all 78 years are required. Exit 0 on pass, 1 on failure, 2 on usage/setup error.
import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { stat } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { Readable } from 'node:stream';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const release = join(root, 'runtime', 'cloud-release');
const formats = ['shp', 'kml', 'geojson'];
const usage = 'Usage: node qa/public_annual_formats.mjs [--worker <path>] [--years 1949,1980]';

function argumentsFrom(argv) {
  let worker = join(root, 'cloud', 'worker.mjs');
  let years = Array.from({ length: 78 }, (_, index) => 1949 + index);
  const seen = new Set();
  for (let i = 0; i < argv.length; i += 1) {
    const option = argv[i];
    if (option === '--help' || option === '-h') return { help: true };
    if (!['--worker', '--years'].includes(option) || seen.has(option) || !argv[i + 1] || argv[i + 1].startsWith('--')) {
      throw new Error(`Invalid argument: ${option}\n${usage}`);
    }
    seen.add(option);
    const value = argv[++i];
    if (option === '--worker') worker = resolve(value);
    else {
      const tokens = value.split(',');
      if (tokens.some((s) => !/^\d{4}$/.test(s) || Number(s) < 1949 || Number(s) > 2026) || new Set(tokens).size !== tokens.length) {
        throw new Error(`Invalid years: ${value}\n${usage}`);
      }
      years = tokens.map(Number);
    }
  }
  return { worker, years };
}

async function hashStream(stream) {
  const hash = createHash('sha256');
  let bytes = 0;
  for await (const chunk of stream) {
    hash.update(chunk);
    bytes += chunk.length;
  }
  return { sha256: hash.digest('hex'), bytes };
}

async function main() {
  let options;
  let worker;
  try {
    options = argumentsFrom(process.argv.slice(2));
    if (options.help) { console.log(usage); return; }
    const module = await import(pathToFileURL(options.worker).href);
    worker = module.default ?? module.worker;
    if (typeof worker?.fetch !== 'function') throw new Error('Worker does not export fetch');
    if (!(await stat(release)).isDirectory()) throw new Error('Release root is not a directory');
  } catch (error) {
    console.error(`Setup error: ${error.message}`);
    process.exitCode = 2;
    return;
  }

  const calls = [];
  const env = { DATA: { async get(key) {
    calls.push(key);
    if (!/^annual-formats\/(?:19[4-9][0-9]|20[0-2][0-9])\/(?:shp|kml|geojson)\.zip$/.test(key)) return null;
    const path = join(release, ...key.split('/'));
    let info;
    try { info = await stat(path); } catch (error) {
      if (error.code === 'ENOENT') return null;
      throw error;
    }
    if (!info.isFile()) throw new Error(`Not a file: ${path}`);
    return { size: info.size, body: Readable.toWeb(createReadStream(path)) };
  } } };
  let passed = 0;
  const failures = [];
  for (const year of options.years) {
    for (const format of formats) {
      const key = `annual-formats/${year}/${format}.zip`;
      const label = `${year} ${format}`;
      try {
        const local = await hashStream(createReadStream(join(release, ...key.split('/'))));
        calls.length = 0;
        const response = await worker.fetch(new Request(`https://ctamap.invalid/api/download?year=${year}&format=${format}`), env, {});
        if (response.status !== 200) throw new Error(`HTTP ${response.status}`);
        if (calls.length !== 1 || calls[0] !== key) throw new Error(`unexpected R2 reads: ${JSON.stringify(calls)}`);
        if (response.headers.get('content-type') !== 'application/zip') throw new Error('incorrect Content-Type');
        if (response.headers.get('content-disposition') !== `attachment; filename="CTAmap_${year}_${format.toUpperCase()}.zip"`) throw new Error('incorrect filename');
        if (response.headers.get('content-length') !== String(local.bytes)) throw new Error('incorrect Content-Length');
        if (!response.body) throw new Error('missing response body');
        const actual = await hashStream(Readable.fromWeb(response.body));
        if (actual.bytes !== local.bytes || actual.sha256 !== local.sha256) throw new Error('response content differs from local ZIP');
        console.log(`PASS ${label} ${local.bytes} bytes sha256=${local.sha256}`);
        passed += 1;
      } catch (error) {
        failures.push(`${label}: ${error.message}`);
        console.error(`FAIL ${label}: ${error.message}`);
      }
    }
  }
  console.log(`Checked ${passed}/${options.years.length * formats.length} archives; ${failures.length} failed.`);
  if (failures.length) process.exitCode = 1;
}

await main();

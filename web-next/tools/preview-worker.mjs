#!/usr/bin/env node
// Pure-local preview host for the production build + real Cloud Worker.
//
// It serves exactly the static build given by --dist, supplements only the
// whitelisted read-only data paths passed on the CLI (baseline public
// /home/map/*.json and /overview/*, a changes directory, region-event index),
// forwards a strict GET/HEAD whitelist of existing map/annual read APIs to the
// local read-only data service (default http://127.0.0.1:8911), and dispatches
// every other request to the real cloud/worker.mjs with a node:sqlite
// DatabaseSync-backed D1 shim (tools/preview-d1.mjs).
//
// Defaults are deliberately conservative:
//   * loopback bind only (127.0.0.1), Host/Origin validation;
//   * no process environment is passed to the Worker (no production
//     credentials, no mail provider); optional local admin tokens require an
//     explicit --allow-admin-token-env flag;
//   * global fetch is restricted to loopback hosts (no external network);
//   * the database defaults to a fresh in-memory SQLite (no persistent data);
//   * the source tree is refused as a static root.
//
// Usage:
//   node tools/preview-worker.mjs --dist <build/dist> --port 8915 \
//     [--baseline-public <dir>] [--changes-dir <dir>] \
//     [--region-events-dir <dir>] [--data-dir <read-only-r2-root>] \
//     [--db <new.sqlite> | --reuse-db] [--proxy-origin http://127.0.0.1:8911] \
//     [--no-proxy] [--public-origin https://127.0.0.1:8915] \
//     [--allow-admin-token-env]

import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';
import { Readable } from 'node:stream';
import { DatabaseSync } from 'node:sqlite';
import { fileURLToPath, pathToFileURL } from 'node:url';

import { createD1 } from './preview-d1.mjs';
import {
  createAssetsAdapter, createDataBucket, createRegionEventsBucket,
} from './preview-static.mjs';
import {
  READ_PROXY_ROUTES, inspectReadProxy, forwardReadProxy, validateProxyOrigin,
} from './preview-proxy.mjs';

const MODULE_DIR = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.resolve(MODULE_DIR, '..');
const CLOUD_DIR = path.join(PROJECT_ROOT, 'cloud');

export const DEFAULT_PORT = 8915;
export const DEFAULT_PROXY_ORIGIN = 'http://127.0.0.1:8911';
const MAX_BODY_BYTES = 8 * 1024 * 1024;
const MAX_URL_LENGTH = 8192;
const ALLOWED_METHODS = new Set(['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']);
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const HOP_BY_HOP = new Set([
  'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te',
  'trailer', 'transfer-encoding', 'upgrade',
]);
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1']);
const ADMIN_TOKEN_ENV_NAMES = Object.freeze(['CTA_ADMIN_TOKEN', 'CTA_REVIEW_AGENT_TOKEN']);

export const USAGE = `CTAmap 本地预览 Worker（仅 127.0.0.1；不改正式服务 8910/8911/18966）

用法:
  node tools/preview-worker.mjs --dist <dist目录> [选项]

必需:
  --dist <dir>               生产构建产物目录（必须含 index.html；禁止指向源码树）

只读数据补充（全部可选；源码不含任何本地绝对路径）:
  --baseline-public <dir>    基准 public 目录；仅用于 /home/map/*.json 与 /overview/*.json
  --changes-dir <dir>        改动/差异目录；仅用于 /changes/index.json 与 /changes/diffs/YYYY.json
                             （缺省回退 <dist>/changes）
  --changes-index <file>     单独指定 /changes/index.json 的真实文件（不提供 diffs）
  --region-events-dir <dir>  事件索引目录（含 v1/index.json 与 v1/shards/*.json，或含 region-events/v1/...）
  --data-dir <dir>           真实只读 R2 数据根（native-features/、native-annual/、packages/、manifest.json 等）
  --native-registry-sha256 <sha[,sha]>  独立批准的全量范围登记 SHA（配合 --data-dir 使 /api/v1/regions 与提案基线可用）
  --search-history-dir <dir> 全历史搜索静态资产目录（其下含 <64hex>/manifest.json 与 objects/*.json）
  --search-history-manifest-sha256 <sha> 全历史搜索 manifest 的独立发布 SHA

数据库（默认全新内存库，不落盘）:
  --db <file>                新建隔离 SQLite 文件（目标已存在则拒绝启动）
  --reuse-db                 显式允许复用已存在的 --db 文件（不重置、不跑迁移）

网络与服务:
  --port <n>                 监听端口（默认 ${DEFAULT_PORT}；0 表示临时端口）
  --proxy-origin <url>       GET/HEAD 只读数据代理目标（默认 ${DEFAULT_PROXY_ORIGIN}，仅回环）
  --no-proxy                 关闭只读代理（地图/年度读由 Worker 本地处理，可能显式缺失）
  --public-origin <url>      Worker 的 https PUBLIC_ORIGIN（默认 https://127.0.0.1:<port>）
  --allow-origin <origin>    额外信任的本机回环来源（可重复；例如 Vite dev 代理的 http://127.0.0.1:8916）
  --allow-admin-token-env    仅显式开启后才从本地进程环境读取 CTA_ADMIN_TOKEN / CTA_REVIEW_AGENT_TOKEN
  --quiet                    不输出启动摘要
  -h, --help                 显示本帮助

只读代理白名单（仅 GET/HEAD，逐端点查询参数白名单）:
${Object.entries(READ_PROXY_ROUTES).map(([route, keys]) => `  ${route}${keys.length ? `  [${keys.join(', ')}]` : '  (无参数)'}`).join('\n')}
`;

class PreviewHttpError extends Error {
  constructor(status, message, extra = null) {
    super(message);
    this.name = 'PreviewHttpError';
    this.status = status;
    this.extra = extra;
  }
}

// ---- SQL migration runner --------------------------------------------------

function hasSqlContent(statement) {
  const stripped = statement
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .replace(/--[^\n]*/g, '')
    .trim();
  return stripped.length > 0 && stripped !== ';';
}

// Split a SQL script into top-level statements while respecting strings,
// comments and BEGIN/CASE ... END blocks (SQLite trigger bodies).
export function splitSqlStatements(sql) {
  const text = String(sql ?? '');
  if (text.includes('\u0000')) {
    throw new Error('SQL 文本包含 NUL 字节');
  }
  const out = [];
  let start = 0;
  let index = 0;
  let depth = 0;
  let state = 'code';
  while (index < text.length) {
    const ch = text[index];
    const next = text[index + 1];
    if (state === 'lineComment') {
      if (ch === '\n') state = 'code';
      index += 1;
      continue;
    }
    if (state === 'blockComment') {
      if (ch === '*' && next === '/') {
        state = 'code';
        index += 2;
        continue;
      }
      index += 1;
      continue;
    }
    if (state === 'single') {
      if (ch === "'") {
        if (next === "'") {
          index += 2;
          continue;
        }
        state = 'code';
      }
      index += 1;
      continue;
    }
    if (state === 'double') {
      if (ch === '"') {
        if (next === '"') {
          index += 2;
          continue;
        }
        state = 'code';
      }
      index += 1;
      continue;
    }
    if (state === 'backtick') {
      if (ch === '`') {
        if (next === '`') {
          index += 2;
          continue;
        }
        state = 'code';
      }
      index += 1;
      continue;
    }
    if (state === 'bracket') {
      if (ch === ']') state = 'code';
      index += 1;
      continue;
    }
    if (ch === '-' && next === '-') {
      state = 'lineComment';
      index += 2;
      continue;
    }
    if (ch === '/' && next === '*') {
      state = 'blockComment';
      index += 2;
      continue;
    }
    if (ch === "'") {
      state = 'single';
      index += 1;
      continue;
    }
    if (ch === '"') {
      state = 'double';
      index += 1;
      continue;
    }
    if (ch === '`') {
      state = 'backtick';
      index += 1;
      continue;
    }
    if (ch === '[') {
      state = 'bracket';
      index += 1;
      continue;
    }
    if (/[A-Za-z_]/.test(ch)) {
      let end = index + 1;
      while (end < text.length && /[A-Za-z0-9_$]/.test(text[end])) end += 1;
      const word = text.slice(index, end).toUpperCase();
      if (word === 'BEGIN' || word === 'CASE') depth += 1;
      else if (word === 'END') depth = Math.max(0, depth - 1);
      index = end;
      continue;
    }
    if (ch === ';' && depth === 0) {
      const statement = text.slice(start, index + 1).trim();
      if (hasSqlContent(statement)) out.push(statement);
      start = index + 1;
    }
    index += 1;
  }
  const tail = text.slice(start).trim();
  if (hasSqlContent(tail)) out.push(tail);
  return out;
}

function stripSqlComments(statement) {
  return String(statement)
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/--[^\n]*/g, ' ')
    .trim();
}

function normalizeSqlType(value) {
  return String(value ?? '').replace(/\s+/g, ' ').trim().toUpperCase();
}

function normalizeSqlDefault(raw) {
  if (raw === null || raw === undefined) return null;
  let value = String(raw).trim();
  if (/^'(?:''|[^'])*'$/.test(value)) value = value.slice(1, -1).replace(/''/g, "'");
  else if (/^"(?:""|[^"])*"$/.test(value)) value = value.slice(1, -1).replace(/""/g, '"');
  else if (/^\((?:[^()]*)\)$/.test(value)) value = value.slice(1, -1).trim();
  return value.toUpperCase();
}

function parseAddColumnStatement(statement) {
  const stripped = stripSqlComments(statement);
  const identifier = '(?:"([^"]+)"|`([^`]+)`|\\[([^\\]]+)\\]|([A-Za-z_][A-Za-z0-9_]*))';
  const pattern = new RegExp(
    `^ALTER\\s+TABLE\\s+${identifier}\\s+ADD\\s+(?:COLUMN\\s+)?${identifier}\\s+([\\s\\S]+?)\\s*;?\\s*$`,
    'i',
  );
  const match = pattern.exec(stripped);
  if (!match) return null;
  const table = match[1] || match[2] || match[3] || match[4];
  const column = match[5] || match[6] || match[7] || match[8];
  const definition = match[9];
  if (!table || !column || !definition) return null;
  return { table, column, definition };
}

function expectedColumnShape(definition) {
  const keyword = /\b(NOT\s+NULL|NULL|DEFAULT|CHECK|PRIMARY\s+KEY|UNIQUE|COLLATE|REFERENCES|GENERATED|AS)\b/i.exec(definition);
  const typePart = (keyword ? definition.slice(0, keyword.index) : definition).trim();
  const constraintPart = keyword ? definition.slice(keyword.index) : '';
  let dflt = null;
  const defaultMatch = /\bDEFAULT\s+((?:'(?:''|[^'])*')|(?:"(?:""|[^"])*")|(?:\([^()]*\))|(?:[^\s,]+))/i.exec(constraintPart);
  if (defaultMatch) dflt = normalizeSqlDefault(defaultMatch[1]);
  return {
    type: normalizeSqlType(typePart),
    notNull: /\bNOT\s+NULL\b/i.test(constraintPart),
    pk: /\bPRIMARY\s+KEY\b/i.test(constraintPart),
    dflt,
  };
}

function quoteSqlIdentifier(name) {
  return `"${String(name).replace(/"/g, '""')}"`;
}

// A duplicate column error is tolerated ONLY when the existing column has the
// exact same definition shape (type/NOT NULL/PRIMARY KEY/DEFAULT) as the
// ALTER TABLE ADD COLUMN statement. Any other migration error is fatal.
function duplicateColumnVerified(sqlite, statement, errorMessage) {
  const duplicate = /duplicate column name:\s*(.+)$/i.exec(errorMessage);
  if (!duplicate) return false;
  const target = parseAddColumnStatement(statement);
  if (!target) return false;
  if (duplicate[1].trim().toLowerCase() !== target.column.toLowerCase()) return false;
  let rows;
  try {
    rows = sqlite.prepare(`PRAGMA table_info(${quoteSqlIdentifier(target.table)})`).all();
  } catch {
    return false;
  }
  const existing = rows.find((row) => String(row.name).toLowerCase() === target.column.toLowerCase());
  if (!existing) return false;
  const expected = expectedColumnShape(target.definition);
  const actual = {
    type: normalizeSqlType(existing.type),
    notNull: Number(existing.notnull) === 1,
    pk: Number(existing.pk) > 0,
    dflt: existing.dflt_value === null || existing.dflt_value === undefined
      ? null : normalizeSqlDefault(existing.dflt_value),
  };
  return actual.type === expected.type
    && actual.notNull === expected.notNull
    && actual.pk === expected.pk
    && actual.dflt === expected.dflt;
}

export function applySqlMigrations(sqlite, options = {}) {
  const cloudDir = options.cloudDir || CLOUD_DIR;
  const baseFiles = options.baseFiles || ['schema.sql', 'accounts.sql', 'clues.sql'];
  const migrationDir = path.join(cloudDir, 'migrations');
  const result = { applied: 0, skipped: 0, errors: [], warnings: [], files: [] };
  const runScript = (fileName, fullPath, mandatory) => {
    let raw;
    let sql;
    try {
      raw = fs.readFileSync(fullPath);
      const nulCount = raw.reduce((count, byte) => count + (byte === 0 ? 1 : 0), 0);
      if (nulCount > 0) {
        result.errors.push({
          file: fileName,
          statement: 0,
          kind: 'nul_byte',
          message: `SQL 文件包含 ${nulCount} 个 NUL 字节，拒绝应用该文件`,
        });
        return;
      }
      sql = new TextDecoder('utf-8', { fatal: true }).decode(raw);
    } catch (error) {
      result.errors.push({
        file: fileName,
        statement: 0,
        kind: 'read_error',
        message: String(error.message || error).slice(0, 240),
      });
      return;
    }
    result.files.push(fileName);
    const statements = splitSqlStatements(sql);
    for (let i = 0; i < statements.length; i += 1) {
      try {
        sqlite.exec(statements[i]);
        result.applied += 1;
      } catch (error) {
        const message = String(error?.message || error);
        if (duplicateColumnVerified(sqlite, statements[i], message)) {
          result.skipped += 1;
        } else {
          result.errors.push({
            file: fileName,
            statement: i + 1,
            kind: 'sql_error',
            message: message.slice(0, 240),
          });
        }
      }
    }
  };
  for (const file of baseFiles) {
    runScript(file, path.join(cloudDir, file), file === 'schema.sql');
  }
  let migrationFiles = [];
  try {
    migrationFiles = fs.readdirSync(migrationDir)
      .filter((name) => /^\d+.*\.sql$/i.test(name))
      .sort();
  } catch { /* optional */ }
  for (const file of migrationFiles) runScript(`migrations/${file}`, path.join(migrationDir, file), false);
  return result;
}

function migrationFailure(migrations) {
  const first = migrations.errors[0];
  const extra = migrations.errors.length > 1 ? `（另有 ${migrations.errors.length - 1} 条）` : '';
  return new Error(`SQL 迁移失败: ${first.file}#${first.statement}: ${first.message}${extra}`);
}

// Objects that every real Worker handler package depends on. A migration that
// silently applies nothing (e.g. NUL-truncated statement, broken trigger) or a
// partial database must never be served as healthy.
export const CORE_TABLES = Object.freeze([
  'account_email_codes', 'account_identities', 'account_oauth_states', 'account_users',
  'account_sessions', 'admin_publish_jobs', 'admin_publish_approvals', 'clue_rate_limits',
  'contribution_contacts', 'contribution_contact_access', 'contribution_items',
  'contribution_advices', 'contribution_decisions', 'guest_message_contacts',
  'guest_public_replies', 'guest_clue_replies', 'guest_reply_mail_outbox',
  'owner_notification_outbox', 'public_clues', 'public_intake_proposals',
  'review_identity_keys', 'reviewed_attribute_applied', 'reviewed_attribute_patches',
  'reviewed_overlay_clock', 'topology_base_locks', 'topology_features', 'topology_neighbors',
  'topology_proposals', 'topology_review_events', 'web_clues', 'web_proposal_baselines',
  'web_proposals', 'web_rate_limits', 'web_review_events',
]);
export const CORE_TRIGGERS = Object.freeze([
  'web_review_check', 'web_review_apply', 'topology_review_check', 'topology_review_apply',
  'web_clues_review_check', 'web_clues_public_review_sync', 'web_attribute_accept',
  'web_attribute_revert', 'web_proposal_baselines_no_update', 'web_proposal_baselines_no_delete',
  'contribution_items_status_guard', 'contribution_items_content_immutable',
  'contribution_decisions_check', 'contribution_decisions_apply', 'contribution_advices_apply',
  'contribution_contacts_no_delete', 'guest_message_contacts_no_update',
  'guest_message_contacts_no_delete', 'guest_public_replies_no_update',
  'guest_clue_replies_no_update',
]);

export function verifyCoreSchema(sqlite) {
  let rows;
  try {
    rows = sqlite.prepare("SELECT type, name FROM sqlite_master WHERE type IN ('table', 'trigger')").all();
  } catch (error) {
    return [`无法读取 schema: ${String(error?.message || error).slice(0, 160)}`];
  }
  const present = new Set(rows.map((row) => `${row.type}:${row.name}`));
  const missing = [];
  for (const table of CORE_TABLES) {
    if (!present.has(`table:${table}`)) missing.push(`table:${table}`);
  }
  for (const trigger of CORE_TRIGGERS) {
    if (!present.has(`trigger:${trigger}`)) missing.push(`trigger:${trigger}`);
  }
  return missing;
}

function schemaFailure(sqlite) {
  const missing = verifyCoreSchema(sqlite);
  if (!missing.length) return null;
  const head = missing.slice(0, 8).join(', ');
  const extra = missing.length > 8 ? `（另有 ${missing.length - 8} 项）` : '';
  return new Error(`SQL 迁移后缺少核心对象: ${head}${extra}`);
}

export function openPreviewDatabase(options = {}) {
  const rawPath = options.dbPath || ':memory:';
  const reuseDb = options.reuseDb === true;
  const cloudDir = options.cloudDir || CLOUD_DIR;
  if (rawPath === ':memory:') {
    const sqlite = new DatabaseSync(':memory:');
    const migrations = applySqlMigrations(sqlite, { cloudDir });
    if (migrations.errors.length > 0) {
      try { sqlite.close(); } catch { /* ignore */ }
      throw migrationFailure(migrations);
    }
    const missing = schemaFailure(sqlite);
    if (missing) {
      try { sqlite.close(); } catch { /* ignore */ }
      throw missing;
    }
    return { sqlite, d1: createD1(sqlite), mode: 'memory', migrations };
  }
  const absolute = path.resolve(String(rawPath));
  const directory = path.dirname(absolute);
  let dirStat;
  try {
    dirStat = fs.statSync(directory);
  } catch {
    throw new Error('--db 所在目录不存在');
  }
  if (!dirStat.isDirectory()) throw new Error('--db 所在目录不是目录');
  let exists = false;
  try {
    const stat = fs.lstatSync(absolute);
    if (!stat.isFile()) throw new Error('--db 目标不是普通文件');
    exists = true;
  } catch (error) {
    if (error && error.code !== 'ENOENT') throw error;
  }
  if (exists && !reuseDb) {
    throw new Error('--db 目标已存在；为避免覆盖真实数据，请使用全新路径或显式 --reuse-db');
  }
  let sqlite;
  let migrations = null;
  let createdNew = false;
  if (!exists) {
    // Atomic create to avoid two previews racing on the same fresh path.
    const fd = fs.openSync(absolute, 'wx');
    fs.closeSync(fd);
    createdNew = true;
    sqlite = new DatabaseSync(absolute);
    migrations = applySqlMigrations(sqlite, { cloudDir });
    if (migrations.errors.length > 0) {
      try { sqlite.close(); } catch { /* ignore */ }
      if (createdNew) {
        try { fs.unlinkSync(absolute); } catch { /* ignore */ }
      }
      throw migrationFailure(migrations);
    }
    const missing = schemaFailure(sqlite);
    if (missing) {
      try { sqlite.close(); } catch { /* ignore */ }
      if (createdNew) {
        try { fs.unlinkSync(absolute); } catch { /* ignore */ }
      }
      throw missing;
    }
  } else {
    sqlite = new DatabaseSync(absolute);
    const missing = schemaFailure(sqlite);
    if (missing) {
      try { sqlite.close(); } catch { /* ignore */ }
      throw missing;
    }
  }
  return {
    sqlite,
    d1: createD1(sqlite),
    mode: exists ? 'file-reused' : 'file-fresh',
    migrations,
  };
}

// ---- Loopback-only global fetch guard --------------------------------------

function loopbackHost(hostname) {
  const host = String(hostname || '').toLowerCase();
  return LOOPBACK_HOSTS.has(host);
}

const FETCH_GUARD_KEY = Symbol.for('ctamap.preview.fetchGuardState');

export function installLoopbackFetchGuard() {
  let state = globalThis[FETCH_GUARD_KEY];
  if (!state) {
    const original = globalThis.fetch;
    const guarded = function guardedFetch(input, init) {
      let rawUrl = null;
      if (typeof input === 'string') rawUrl = input;
      else if (input instanceof URL) rawUrl = input.href;
      else if (input && typeof input.url === 'string') rawUrl = input.url;
      let parsed;
      try {
        parsed = new URL(rawUrl);
      } catch {
        return Promise.reject(new Error('preview-worker: 已禁用外部网络（无效 URL）'));
      }
      if (!loopbackHost(parsed.hostname)) {
        return Promise.reject(new Error('preview-worker: 已禁用外部网络访问'));
      }
      return original.call(this, input, init);
    };
    state = { original, guarded, count: 0 };
    globalThis[FETCH_GUARD_KEY] = state;
    globalThis.fetch = guarded;
  }
  state.count += 1;
  let released = false;
  return () => {
    if (released || !state) return;
    released = true;
    state.count -= 1;
    if (state.count <= 0 && globalThis[FETCH_GUARD_KEY] === state) {
      globalThis.fetch = state.original;
      delete globalThis[FETCH_GUARD_KEY];
    }
  };
}

// Validate an explicitly allowed local loopback origin (for Vite dev proxy).
export function validateDevOrigin(raw) {
  let url;
  try {
    url = new URL(String(raw));
  } catch {
    throw new Error('--allow-origin 不是合法 URL');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error('--allow-origin 仅支持 http(s)');
  }
  if (!loopbackHost(url.hostname)) throw new Error('--allow-origin 仅允许本机回环地址');
  if (url.username || url.password || url.search || url.hash) {
    throw new Error('--allow-origin 不得包含凭据、查询或片段');
  }
  if (url.pathname !== '/' && url.pathname !== '') throw new Error('--allow-origin 不得包含路径');
  if (!url.port) throw new Error('--allow-origin 必须显式包含端口');
  return url.origin;
}

function normalizeShaList(raw, label) {
  const values = Array.isArray(raw) ? raw : String(raw ?? '').split(',');
  const out = [];
  for (const item of values) {
    const sha = String(item).trim().toLowerCase();
    if (!sha) continue;
    if (!/^[0-9a-f]{64}$/.test(sha)) throw new Error(`${label} 必须是 64 位小写十六进制 SHA-256`);
    out.push(sha);
  }
  if (!out.length) throw new Error(`${label} 不能为空`);
  return [...new Set(out)];
}

// ---- Origin / Host validation ----------------------------------------------

export function validatePublicOrigin(raw) {
  let url;
  try {
    url = new URL(String(raw));
  } catch {
    throw new Error('--public-origin 不是合法 URL');
  }
  if (url.protocol !== 'https:') throw new Error('--public-origin 必须是 https 源（Worker 模块要求）');
  if (url.origin !== String(raw).trim() && url.origin !== String(raw).trim().replace(/\/$/, '')) {
    throw new Error('--public-origin 不得包含路径、查询或片段');
  }
  if (url.username || url.password || url.search || url.hash) {
    throw new Error('--public-origin 不得包含凭据、查询或片段');
  }
  if (url.pathname !== '/' && url.pathname !== '') {
    throw new Error('--public-origin 不得包含路径');
  }
  return url.origin;
}

export function hostHeaderIsLoopback(hostHeader, expectedPort) {
  if (typeof hostHeader !== 'string') return false;
  const host = hostHeader.trim().toLowerCase();
  if (!host || host.length > 255) return false;
  let hostname;
  let portText = '';
  if (host.startsWith('[')) {
    const end = host.indexOf(']');
    if (end < 0) return false;
    hostname = host.slice(1, end);
    const rest = host.slice(end + 1);
    if (rest) {
      if (!rest.startsWith(':')) return false;
      portText = rest.slice(1);
    }
  } else {
    const first = host.indexOf(':');
    const last = host.lastIndexOf(':');
    if (first >= 0 && first === last) {
      hostname = host.slice(0, first);
      portText = host.slice(first + 1);
    } else if (first === -1) {
      hostname = host;
    } else {
      return false; // unbracketed IPv6 or malformed
    }
  }
  if (!LOOPBACK_HOSTS.has(hostname)) return false;
  if (portText === '') return expectedPort === 80;
  if (!/^[0-9]{1,5}$/.test(portText)) return false;
  return Number(portText) === expectedPort;
}

function localOriginsFor(port) {
  return new Set([
    `http://127.0.0.1:${port}`,
    `http://localhost:${port}`,
    `http://[::1]:${port}`,
  ]);
}

// Rewrite a loopback preview Origin/Referer to the configured https public
// origin. Anything else is returned unchanged so Worker CSRF checks still
// reject it; this never widens the Worker's origin policy.
export function mapLoopbackOrigin(value, publicOrigin, localOrigins) {
  if (typeof value !== 'string' || !value) return value;
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return value;
  }
  if (parsed.origin === publicOrigin) return value;
  if (!localOrigins.has(parsed.origin)) return value;
  const rest = value.slice(parsed.origin.length);
  return `${publicOrigin}${rest}`;
}

// ---- HTTP helpers ----------------------------------------------------------

function sendJson(res, status, payload, extraHeaders = {}) {
  if (res.writableEnded || res.destroyed) return;
  const body = JSON.stringify(payload);
  const headers = {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Content-Length': String(Buffer.byteLength(body)),
    ...extraHeaders,
  };
  if (res.headersSent) {
    res.destroy();
    return;
  }
  res.writeHead(status, headers);
  res.end(body);
}

function readRequestBody(req, maxBytes) {
  return new Promise((resolve, reject) => {
    const declared = req.headers['content-length'];
    if (declared !== undefined) {
      if (!/^\d+$/.test(String(declared).trim())) {
        reject(new PreviewHttpError(400, '请求体长度无效'));
        req.resume();
        return;
      }
      if (Number(String(declared).trim()) > maxBytes) {
        reject(new PreviewHttpError(413, '请求体过大'));
        req.resume();
        return;
      }
    }
    const chunks = [];
    let size = 0;
    let overflow = false;
    let done = false;
    req.on('data', (chunk) => {
      if (done) return;
      size += chunk.length;
      if (size > maxBytes) {
        overflow = true;
        chunks.length = 0;
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => {
      if (done) return;
      done = true;
      if (overflow) reject(new PreviewHttpError(413, '请求体过大'));
      else resolve(size === 0 ? null : Buffer.concat(chunks, size));
    });
    req.on('error', (error) => {
      if (done) return;
      done = true;
      reject(error);
    });
    req.on('aborted', () => {
      if (done) return;
      done = true;
      reject(new PreviewHttpError(400, '请求已中止'));
    });
  });
}

function buildWorkerHeaders(req, publicOrigin, localOrigins) {
  const headers = new Headers();
  for (const [name, raw] of Object.entries(req.headers)) {
    const lower = name.toLowerCase();
    if (HOP_BY_HOP.has(lower) || lower === 'host' || lower === 'content-length' || lower === 'expect') continue;
    if (lower === 'set-cookie') continue;
    if (lower === 'cookie') {
      const value = Array.isArray(raw) ? raw.join('; ') : String(raw);
      if (value) headers.set('cookie', value);
      continue;
    }
    const values = Array.isArray(raw) ? raw : [raw];
    for (const value of values) {
      if (typeof value === 'string') headers.append(name, value);
    }
  }
  for (const name of ['origin', 'referer']) {
    const value = headers.get(name);
    if (value) headers.set(name, mapLoopbackOrigin(value, publicOrigin, localOrigins));
  }
  return headers;
}

function writeWorkerResponse(res, response, method) {
  if (!(response instanceof Response)) {
    sendJson(res, 500, { error: '预览处理器返回无效响应' });
    return;
  }
  if (res.writableEnded || res.destroyed) return;
  if (res.headersSent) {
    res.destroy();
    return;
  }
  const headers = {};
  for (const [name, value] of response.headers) {
    const lower = name.toLowerCase();
    if (HOP_BY_HOP.has(lower) || lower === 'set-cookie') continue;
    headers[name] = value;
  }
  if (typeof response.headers.getSetCookie === 'function') {
    const cookies = response.headers.getSetCookie();
    if (cookies.length) headers['Set-Cookie'] = cookies;
  }
  res.writeHead(response.status, response.statusText || undefined, headers);
  const bodyless = method === 'HEAD' || response.status === 204 || response.status === 304 || !response.body;
  if (bodyless) {
    if (response.body && typeof response.body.cancel === 'function') response.body.cancel().catch(() => {});
    res.end();
    return;
  }
  const stream = Readable.fromWeb(response.body);
  stream.on('error', () => {
    res.destroy();
  });
  res.on('close', () => {
    if (!res.writableEnded) stream.destroy();
  });
  stream.pipe(res);
}

function validateRawUrl(rawUrl) {
  if (typeof rawUrl !== 'string' || !rawUrl) return null;
  if (rawUrl.length > MAX_URL_LENGTH) return null;
  if (!rawUrl.startsWith('/') || rawUrl.startsWith('//')) return null;
  if (rawUrl.includes('\\') || rawUrl.includes('#')) return null;
  if (/[\x00-\x20\x7f]/.test(rawUrl)) return null;
  return rawUrl;
}

// ---- Server ----------------------------------------------------------------

export async function startPreviewServer(options = {}) {
  const port = options.port === undefined ? DEFAULT_PORT : Number(options.port);
  if (!Number.isInteger(port) || port < 0 || port > 65535) throw new Error('--port 必须是 0 至 65535 的整数');
  if (!options.dist) throw new Error('缺少 --dist（生产构建目录）');
  const assets = createAssetsAdapter({
    dist: options.dist,
    baselinePublic: options.baselinePublic,
    changesDir: options.changesDir,
    changesIndexFile: options.changesIndexFile,
    regionEventsDir: options.regionEventsDir,
    searchHistoryDir: options.searchHistoryDir,
  });
  const dataBucket = createDataBucket({ root: options.dataDir });
  const regionBucket = createRegionEventsBucket({ regionEventsDir: options.regionEventsDir });
  const proxyTarget = options.noProxy ? null : validateProxyOrigin(options.proxyOrigin || DEFAULT_PROXY_ORIGIN);
  const publicOriginOption = options.publicOrigin ? validatePublicOrigin(options.publicOrigin) : null;
  const extraOrigins = (Array.isArray(options.allowOrigins) ? options.allowOrigins : [])
    .map((item) => validateDevOrigin(item));
  const registryPins = options.nativeRegistrySha256
    ? normalizeShaList(options.nativeRegistrySha256, '--native-registry-sha256')
    : null;
  const searchHistoryManifestPin = options.searchHistoryManifestSha256
    ? normalizeShaList(options.searchHistoryManifestSha256, '--search-history-manifest-sha256')[0]
    : null;
  const db = openPreviewDatabase({ dbPath: options.dbPath, reuseDb: options.reuseDb });

  const workerFile = path.join(CLOUD_DIR, 'worker.mjs');
  let workerModule;
  try {
    workerModule = await import(pathToFileURL(workerFile).href);
  } catch (error) {
    try { db.sqlite.close(); } catch { /* ignore */ }
    throw new Error(`无法加载 cloud/worker.mjs: ${error?.message || error}`);
  }
  const worker = workerModule?.default;
  if (!worker || typeof worker.fetch !== 'function') {
    try { db.sqlite.close(); } catch { /* ignore */ }
    throw new Error('cloud/worker.mjs 未导出默认 fetch 处理器');
  }

  const env = {
    DB: db.d1,
    DATA: dataBucket,
    REGION_EVENTS: regionBucket,
    ASSETS: assets,
    PUBLIC_ORIGIN: publicOriginOption || '',
  };
  if (registryPins) env.NATIVE_FULL_SCOPE_REGISTRY_SHA256 = registryPins.join(',');
  if (searchHistoryManifestPin) env.SEARCH_HISTORY_MANIFEST_SHA256 = searchHistoryManifestPin;
  const adminTokensPresent = [];
  if (options.allowAdminTokenEnv === true) {
    for (const name of ADMIN_TOKEN_ENV_NAMES) {
      const raw = process.env[name];
      if (typeof raw === 'string' && raw.trim()) {
        env[name] = raw.trim();
        adminTokensPresent.push(name);
      }
    }
  }

  const state = {
    started: false,
    port: null,
    publicOrigin: null,
    localOrigins: new Set(),
    releaseFetchGuard: null,
  };
  const server = http.createServer((req, res) => {
    handleRequest(req, res).catch((error) => {
      if (!(error instanceof PreviewHttpError)) {
        process.stderr.write(`[preview-worker] request error: ${error?.stack || error}\n`);
      }
      if (!res.headersSent) {
        sendJson(res, error instanceof PreviewHttpError ? error.status : 500,
          { error: error instanceof PreviewHttpError ? error.message : '本地预览服务内部错误' });
      } else if (!res.writableEnded) {
        res.destroy();
      }
    });
  });

  async function handleRequest(req, res) {
    if (!state.started) {
      sendJson(res, 503, { error: '预览服务尚未就绪' });
      return;
    }
    const method = String(req.method || '').toUpperCase();
    if (!ALLOWED_METHODS.has(method)) {
      sendJson(res, 405, { error: '不支持的请求方法' }, { Allow: [...ALLOWED_METHODS].join(', ') });
      return;
    }
    if (!hostHeaderIsLoopback(req.headers.host, state.port)) {
      sendJson(res, 403, { error: '仅允许本机回环 Host 访问' });
      return;
    }
    const rawUrl = validateRawUrl(req.url);
    if (!rawUrl) {
      sendJson(res, 400, { error: '请求路径无效' });
      return;
    }
    let parsed;
    try {
      parsed = new URL(rawUrl, 'http://127.0.0.1');
    } catch {
      sendJson(res, 400, { error: '请求路径无效' });
      return;
    }
    const originHeader = typeof req.headers.origin === 'string' ? req.headers.origin : null;
    if (MUTATING_METHODS.has(method)) {
      if (originHeader !== null) {
        const mapped = mapLoopbackOrigin(originHeader, state.publicOrigin, state.localOrigins);
        if (mapped !== state.publicOrigin) {
          sendJson(res, 403, { error: '请求来源无效' });
          return;
        }
      }
      const site = String(req.headers['sec-fetch-site'] || '').toLowerCase();
      if (site === 'cross-site') {
        sendJson(res, 403, { error: '请求来源无效' });
        return;
      }
    }

    if (method === 'GET' && parsed.pathname === '/__ctamap/preview/health') {
      sendJson(res, 200, health());
      return;
    }

    const proxyDecision = inspectReadProxy({
      method,
      pathname: parsed.pathname,
      query: parsed.searchParams,
    });
    if (proxyDecision.action === 'reject') {
      sendJson(res, proxyDecision.status || 400, { error: proxyDecision.error, code: proxyDecision.code });
      return;
    }
    // 编辑器取点和提案回放必须使用同一原精度数据及本次审核库。
    // 未绑定本机数据根时，保留原来的只读代理行为。
    const workerTopology = options.dataDir && proxyDecision.pathname === '/api/topology';
    if (proxyDecision.action === 'proxy' && proxyTarget && !workerTopology) {
      await forwardReadProxy({
        req,
        res,
        target: proxyTarget,
        pathname: proxyDecision.pathname,
        search: proxyDecision.search,
        timeoutMs: options.proxyTimeoutMs,
      });
      return;
    }

    // Everything else (including whitelisted reads when --no-proxy is set)
    // goes to the real Worker handler.
    let body = null;
    if (method !== 'GET' && method !== 'HEAD') body = await readRequestBody(req, MAX_BODY_BYTES);
    const headers = buildWorkerHeaders(req, state.publicOrigin, state.localOrigins);
    if (body !== null) headers.set('Content-Length', String(body.length));
    const workerRequestUrl = new URL(`${parsed.pathname}${parsed.search}`, state.publicOrigin);
    const init = { method, headers, redirect: 'manual' };
    if (body !== null) init.body = body;
    const request = new Request(workerRequestUrl.toString(), init);
    const response = await worker.fetch(request, env, {});
    writeWorkerResponse(res, response, method);
  }

  function health() {
    const safety = assets.describe();
    return {
      ok: true,
      service: 'ctamap-preview-worker',
      bind: '127.0.0.1',
      port: state.port,
      static: safety,
      db: {
        mode: db.mode,
        migrations: db.migrations
          ? {
            applied: db.migrations.applied,
            skipped: db.migrations.skipped,
            errorCount: db.migrations.errors.length,
            errors: db.migrations.errors.slice(0, 8),
            warnings: (db.migrations.warnings || []).slice(0, 8),
          }
          : null,
      },
      data: { readOnlyRoot: Boolean(options.dataDir) },
      regionEvents: { provided: Boolean(options.regionEventsDir) },
      nativePins: {
        fullScopeRegistry: Boolean(registryPins),
        searchHistoryManifest: Boolean(searchHistoryManifestPin),
        searchHistoryAssets: Boolean(options.searchHistoryDir),
      },
      extraOrigins: extraOrigins.length,
      proxy: proxyTarget
        ? { enabled: true, origin: proxyTarget.origin, routes: Object.keys(READ_PROXY_ROUTES) }
        : { enabled: false },
      adminTokenEnv: {
        enabled: options.allowAdminTokenEnv === true,
        present: adminTokensPresent,
      },
    };
  }

  state.releaseFetchGuard = installLoopbackFetchGuard();

  await new Promise((resolve, reject) => {
    const onError = (error) => {
      server.removeListener('listening', onListening);
      reject(error);
    };
    const onListening = () => {
      server.removeListener('error', onError);
      const address = server.address();
      state.port = typeof address === 'object' && address ? address.port : port;
      state.publicOrigin = publicOriginOption || `https://127.0.0.1:${state.port}`;
      env.PUBLIC_ORIGIN = state.publicOrigin;
      state.localOrigins = localOriginsFor(state.port);
      for (const origin of extraOrigins) state.localOrigins.add(origin);
      state.started = true;
      resolve();
    };
    server.once('error', onError);
    server.once('listening', onListening);
    try {
      server.listen(port, '127.0.0.1');
    } catch (error) {
      reject(error);
    }
  }).catch((error) => {
    try { state.releaseFetchGuard?.(); } catch { /* ignore */ }
    try { db.sqlite.close(); } catch { /* ignore */ }
    throw error;
  });

  let closed = false;
  const closedPromise = new Promise((resolve) => {
    server.on('close', resolve);
  });
  const close = async () => {
    if (closed) return closedPromise;
    closed = true;
    state.started = false;
    await new Promise((resolve) => {
      if (!server.listening) {
        resolve();
        return;
      }
      server.close(() => resolve());
      if (typeof server.closeAllConnections === 'function') server.closeAllConnections();
    });
    try { db.sqlite.close(); } catch { /* ignore */ }
    try { state.releaseFetchGuard?.(); } catch { /* ignore */ }
    return closedPromise;
  };

  const addressSummary = {
    bind: '127.0.0.1',
    port: state.port,
    url: `http://127.0.0.1:${state.port}/`,
    publicOrigin: state.publicOrigin,
    proxyOrigin: proxyTarget ? proxyTarget.origin : null,
    dbMode: db.mode,
    migrations: db.migrations,
    adminTokensPresent,
  };
  return {
    server,
    close,
    health,
    info: addressSummary,
    env,
    db: { mode: db.mode, migrations: db.migrations, sqlite: db.sqlite },
  };
}

// ---- CLI -------------------------------------------------------------------

export function parseArgs(argv) {
  const options = {
    port: DEFAULT_PORT,
    dist: null,
    baselinePublic: null,
    changesDir: null,
    changesIndexFile: null,
    regionEventsDir: null,
    searchHistoryDir: null,
    searchHistoryManifestSha256: null,
    nativeRegistrySha256: null,
    dataDir: null,
    dbPath: ':memory:',
    reuseDb: false,
    proxyOrigin: DEFAULT_PROXY_ORIGIN,
    noProxy: false,
    publicOrigin: null,
    allowOrigins: [],
    allowAdminTokenEnv: false,
    quiet: false,
    help: false,
  };
  const takesValue = new Set([
    '--dist', '--baseline-public', '--changes-dir', '--changes-index', '--region-events-dir',
    '--search-history-dir', '--search-history-manifest-sha256', '--native-registry-sha256',
    '--data-dir', '--db', '--port', '--proxy-origin', '--public-origin', '--allow-origin',
  ]);
  const flags = new Set(['--reuse-db', '--no-proxy', '--allow-admin-token-env', '--quiet', '--help', '-h']);
  for (let i = 0; i < argv.length; i += 1) {
    const raw = argv[i];
    let name = raw;
    let inlineValue = null;
    const eq = raw.indexOf('=');
    if (raw.startsWith('--') && eq > 0) {
      name = raw.slice(0, eq);
      inlineValue = raw.slice(eq + 1);
    }
    if (takesValue.has(name)) {
      const value = inlineValue !== null ? inlineValue : argv[i + 1];
      if (value === undefined || (inlineValue === null && value.startsWith('--'))) {
        throw new Error(`参数 ${name} 缺少取值`);
      }
      if (inlineValue === null) i += 1;
      switch (name) {
        case '--dist': options.dist = value; break;
        case '--baseline-public': options.baselinePublic = value; break;
        case '--changes-dir': options.changesDir = value; break;
        case '--changes-index': options.changesIndexFile = value; break;
        case '--region-events-dir': options.regionEventsDir = value; break;
        case '--search-history-dir': options.searchHistoryDir = value; break;
        case '--search-history-manifest-sha256': options.searchHistoryManifestSha256 = value; break;
        case '--native-registry-sha256': options.nativeRegistrySha256 = value; break;
        case '--data-dir': options.dataDir = value; break;
        case '--db': options.dbPath = value; break;
        case '--port': {
          if (!/^\d{1,5}$/.test(String(value))) throw new Error('--port 必须是 0 至 65535 的整数');
          options.port = Number(value);
          break;
        }
        case '--proxy-origin': options.proxyOrigin = value; break;
        case '--public-origin': options.publicOrigin = value; break;
        case '--allow-origin': options.allowOrigins.push(value); break;
        default: break;
      }
      continue;
    }
    if (flags.has(name)) {
      if (inlineValue !== null) throw new Error(`参数 ${name} 不接受取值`);
      switch (name) {
        case '--reuse-db': options.reuseDb = true; break;
        case '--no-proxy': options.noProxy = true; break;
        case '--allow-admin-token-env': options.allowAdminTokenEnv = true; break;
        case '--quiet': options.quiet = true; break;
        case '--help': case '-h': options.help = true; break;
        default: break;
      }
      continue;
    }
    throw new Error(`未知参数: ${raw}`);
  }
  return options;
}

function describeStartup(controller) {
  const info = controller.info;
  const lines = [];
  lines.push('CTAmap 本地预览 Worker（仅 127.0.0.1，回环）');
  lines.push(`  地址: ${info.url}`);
  lines.push(`  Worker PUBLIC_ORIGIN(虚拟): ${info.publicOrigin}`);
  lines.push(`  只读代理(8911 白名单 GET/HEAD): ${info.proxyOrigin || '已关闭 (--no-proxy)'}`);
  const migrations = info.migrations;
  if (migrations) {
    lines.push(`  D1: ${info.dbMode}（SQL 应用 ${migrations.applied}，跳过 ${migrations.skipped}，错误 ${migrations.errors.length}）`);
    for (const error of migrations.errors.slice(0, 8)) {
      lines.push(`    [迁移未完成] ${error.file}#${error.statement}: ${error.message}`);
    }
    if (migrations.errors.length > 8) lines.push(`    ... 另有 ${migrations.errors.length - 8} 条，见 /__ctamap/preview/health`);
    for (const warning of (migrations.warnings || []).slice(0, 4)) {
      lines.push(`    [迁移警告] ${warning.file}: ${warning.message}`);
    }
  } else {
    lines.push(`  D1: ${info.dbMode}（复用已有库，未执行迁移）`);
  }
  lines.push(`  管理员令牌环境: ${info.adminTokensPresent.length ? `已读取 [${info.adminTokensPresent.join(', ')}]` : '未启用/未设置'}`);
  lines.push('  外部网络: 已禁用（Worker 全局 fetch 仅允许回环）');
  return `${lines.join('\n')}\n`;
}

export async function main(argv = process.argv.slice(2)) {
  let options;
  try {
    options = parseArgs(argv);
  } catch (error) {
    process.stderr.write(`参数错误: ${error.message}\n\n${USAGE}`);
    return 2;
  }
  if (options.help) {
    process.stdout.write(USAGE);
    return 0;
  }
  let controller;
  try {
    controller = await startPreviewServer(options);
  } catch (error) {
    process.stderr.write(`启动失败: ${error.message}\n`);
    return 1;
  }
  if (!options.quiet) process.stdout.write(describeStartup(controller));
  let stopping = false;
  const stop = async () => {
    if (stopping) return;
    stopping = true;
    try { await controller.close(); } catch { /* ignore */ }
    process.exit(0);
  };
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
  // The HTTP server keeps the event loop alive; wait for it to close.
  await new Promise((resolve) => controller.server.once('close', resolve));
  return 0;
}

const invokedPath = process.argv[1] ? path.resolve(process.argv[1]) : '';
if (invokedPath && invokedPath.toLowerCase() === fileURLToPath(import.meta.url).toLowerCase()) {
  main().then((code) => {
    if (typeof code === 'number' && code !== 0) process.exitCode = code;
  }).catch((error) => {
    process.stderr.write(`启动失败: ${error?.stack || error}\n`);
    process.exitCode = 1;
  });
}

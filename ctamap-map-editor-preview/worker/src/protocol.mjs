export const BODY_LIMIT = 80 * 1024;
export const GEOMETRY_LIMIT = 64 * 1024;
export const PROPERTIES_LIMIT = 16 * 1024;
export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
export const PROVINCE = /^\d{2}(?:\d{4})?$/;
export const encoder = new TextEncoder();

export class ApiError extends Error {
  constructor(status, code, message, details, headers) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
    this.headers = headers;
  }
}

export function bad(message) {
  throw new ApiError(400, 'invalid_request', message);
}

export function record(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

export async function readBody(request, allowed) {
  if (request.headers.get('Content-Type')?.split(';')[0].trim().toLowerCase() !== 'application/json') {
    throw new ApiError(415, 'unsupported_content_type', 'Send application/json.');
  }
  const tooLarge = () => new ApiError(413, 'payload_too_large', `Request exceeds ${BODY_LIMIT} bytes.`);
  if (Number(request.headers.get('Content-Length')) > BODY_LIMIT) throw tooLarge();
  const reader = request.body?.getReader();
  if (!reader) bad('A JSON object is required.');
  const buffer = new Uint8Array(BODY_LIMIT);
  let size = 0;
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      if (value.length > BODY_LIMIT - size) {
        void reader.cancel().catch(() => {});
        throw tooLarge();
      }
      buffer.set(value, size);
      size += value.length;
    }
  } finally {
    reader.releaseLock();
  }
  let body;
  try {
    body = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(buffer.subarray(0, size)));
  } catch {
    bad('Invalid JSON object.');
  }
  if (!record(body) || Object.keys(body).some((key) => !allowed.includes(key))) bad('Unexpected JSON fields.');
  return body;
}

export function positive(value, label, max = Number.MAX_SAFE_INTEGER) {
  if (typeof value === 'string' && /^\d{1,16}$/.test(value)) value = Number(value);
  if (!Number.isSafeInteger(value) || value < 1 || value > max) bad(`Invalid ${label}.`);
  return value;
}

export function identifier(value, label) {
  if (typeof value !== 'string' || !UUID.test(value)) bad(`Invalid ${label}.`);
  return value;
}

export function text(value, label, max, required = false) {
  if (typeof value !== 'string') bad(`Invalid ${label}.`);
  const result = value.trim();
  if ([...result].length > max || (required && result.length === 0) || /[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/.test(result)) {
    bad(`Invalid ${label}.`);
  }
  return result;
}

function ring(points) {
  if (!Array.isArray(points) || points.length < 4) return false;
  const dimensions = points[0]?.length;
  if (dimensions !== 2 && dimensions !== 3) return false;
  if (!points.every((point) => Array.isArray(point) && point.length === dimensions &&
    point.every(Number.isFinite) && Math.abs(point[0]) <= 180 && Math.abs(point[1]) <= 90)) return false;
  const first = points[0];
  return points.at(-1).every((value, index) => value === first[index]) &&
    new Set(points.map(([x, y]) => `${x},${y}`)).size >= 3;
}

function polygon(value) {
  return Array.isArray(value) && value.length > 0 && value.every(ring);
}

export function geometryBody(geometry) {
  if (!record(geometry) || Object.keys(geometry).length !== 2 || !Object.hasOwn(geometry, 'type') ||
      !Object.hasOwn(geometry, 'coordinates')) bad('Geometry must be a WGS84 Polygon or MultiPolygon.');
  const { type, coordinates } = geometry;
  const valid = type === 'Polygon' ? polygon(coordinates) : type === 'MultiPolygon' &&
    Array.isArray(coordinates) && coordinates.length > 0 && coordinates.every(polygon);
  if (!valid) bad('Geometry must contain closed WGS84 polygon rings with at least three distinct positions.');
  const body = JSON.stringify({ type, coordinates });
  if (encoder.encode(body).length > GEOMETRY_LIMIT) {
    throw new ApiError(413, 'geometry_too_large', `Geometry exceeds ${GEOMETRY_LIMIT} bytes.`);
  }
  return body;
}

export async function sha256(value) {
  const bytes = typeof value === 'string' ? encoder.encode(value) : value;
  return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), (byte) =>
    byte.toString(16).padStart(2, '0')).join('');
}

export function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

export function constantEqual(first, second) {
  if (first.length !== second.length) return false;
  let differences = 0;
  for (let i = 0; i < first.length; i += 1) differences |= first.charCodeAt(i) ^ second.charCodeAt(i);
  return differences === 0;
}

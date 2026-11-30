// Structured text read as words: a role's last message or a step's output that is JSON, bare or in a ```json
// fence, becomes a one-line summary and the details under it. Pure, so the node tests drive it.

import { oneLine } from './feed.js';

const FENCE = /```json[^\S\n]*\n?([\s\S]*?)```/i;
const SHORT_LIST = 5;
const VALUE_MAX = 200;

const isObject = (value) => value !== null && typeof value === 'object' && !Array.isArray(value);
const count = (amount, noun) => `${amount} ${noun}${amount === 1 ? '' : 's'}`;

// "test_adequacy" and "testAdequacy" read "Test adequacy".
export function humanize(key) {
  const words = String(key ?? '').replace(/([a-z0-9])([A-Z])/g, '$1 $2').replace(/[_-]+/g, ' ').trim().toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : '';
}

// The object or array a text holds, bare or in a ```json fence, else null.
export function jsonIn(text) {
  if (typeof text !== 'string') return null;
  const fenced = FENCE.exec(text);
  const candidate = (fenced ? fenced[1] : text).trim();
  if (!/^[[{]/.test(candidate)) return null;
  try {
    const value = JSON.parse(candidate);
    return value !== null && typeof value === 'object' ? value : null;
  } catch {
    return null;
  }
}

function fieldValue(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (Array.isArray(value)) {
    if (!value.length) return 'None';
    if (value.length <= SHORT_LIST && value.every((item) => !item || typeof item !== 'object')) return oneLine(value.join(', '), VALUE_MAX);
    return count(value.length, 'item');
  }
  if (isObject(value)) return count(Object.keys(value).length, 'field');
  return oneLine(value, VALUE_MAX);
}

const fieldsOf = (value, skip = []) => Object.entries(value).filter(([key]) => !skip.includes(key)).map(([key, item]) => ({ label: humanize(key), value: fieldValue(item) }));

// A summary ``line`` plus what an expanded view shows: sentences, label and value ``fields``, ``findings``, or ``text``.
// A list of objects, such as a fan-out's branches, gives one sentence per item. Any other list reads as itself.
export function readable(value) {
  const shape = { line: '', lines: [], fields: [], findings: null, text: null };
  if (Array.isArray(value)) {
    if (!value.length) return { ...shape, line: 'None' };
    if (!value.every(isObject)) return null;
    const items = value.map(readable);
    const findings = items.flatMap((item) => item.findings || []);
    return { ...shape, line: count(value.length, 'item'), lines: items.map((item) => item.line), findings: findings.length ? findings : null };
  }
  if (!isObject(value)) return null;
  const keys = Object.keys(value);
  if (keys.length === 1 && typeof value.content === 'string') return { ...shape, line: oneLine(value.content, 120), text: value.content };
  if (Array.isArray(value.findings)) {
    const findings = value.findings.filter(isObject);
    return { ...shape, line: findings.length ? count(findings.length, 'finding') : 'None', findings, fields: fieldsOf(value, ['findings']) };
  }
  if (value.level !== undefined && Array.isArray(value.reasons)) {
    return { ...shape, line: `Level: ${humanize(value.level)}`, lines: value.reasons.map((reason) => oneLine(reason, 600)).filter(Boolean),
      fields: fieldsOf(value, ['level', 'reasons']) };
  }
  if (typeof value.verdict === 'string' && ('decisions' in value || 'comments' in value || 'summary' in value)) {
    const decisions = Array.isArray(value.decisions) ? value.decisions.length : 0;
    const comments = Array.isArray(value.comments) ? value.comments.length : 0;
    return { ...shape, line: `Verdict: ${humanize(value.verdict)}`,
      lines: [oneLine(value.summary, 600), `${count(decisions, 'decision')} · ${count(comments, 'comment')}`].filter(Boolean),
      fields: fieldsOf(value, ['verdict', 'summary', 'decisions', 'comments']) };
  }
  const fields = fieldsOf(value);
  return { ...shape, line: fields.length ? fields.slice(0, 2).map((field) => `${field.label}: ${field.value}`).join(' · ') : 'Nothing', fields };
}

// ``readable`` of the JSON a text holds, or null when it holds none.
export function readableText(text) {
  const value = jsonIn(text);
  return value === null ? null : readable(value);
}

import assert from 'node:assert/strict';
import { test } from 'node:test';

const STATIC = new URL('../../../armature/server/static/', import.meta.url);
const { jsonIn, readableText } = await import(new URL('readable.js', STATIC));
const { rosterLine, RunActivity } = await import(new URL('activity.js', STATIC));

test('JSON is found bare or in a json fence, and plain text passes through', () => {
  assert.deepEqual(jsonIn('{"findings": []}'), { findings: [] });
  assert.deepEqual(jsonIn('Here it is:\n```json\n{"level": "high", "reasons": []}\n```'), { level: 'high', reasons: [] });
  assert.equal(jsonIn('Reading PersonCard.swift for the lifespan text'), null);
  assert.equal(jsonIn('{"cut short": '), null);
  assert.equal(readableText('Reading PersonCard.swift'), null);
});

test('known shapes read as a summary line and their details', () => {
  assert.equal(readableText('{"findings": [], "unread": []}').line, 'None');
  const found = readableText('{"findings": [{"severity": "high", "path": "a.swift", "line": 3, "title": "Race"}, {"title": "Leak"}]}');
  assert.deepEqual([found.line, found.findings.length], ['2 findings', 2]);
  const rate = readableText('```json\n{"level": "high", "reasons": ["The only file changed is .github/CODEOWNERS."]}\n```');
  assert.deepEqual([rate.line, rate.lines], ['Level: High', ['The only file changed is .github/CODEOWNERS.']]);
  const lead = readableText('{"verdict":"request_changes","summary":"One race to fix.","decisions":[{}, {}],"comments":[{}]}');
  assert.deepEqual([lead.line, lead.lines], ['Verdict: Request changes', ['One race to fix.', '2 decisions · 1 comment']]);
  assert.deepEqual(readableText('{"verdict":"approve","summary":"","decisions":[],"comments":[]}').lines, ['0 decisions · 0 comments']);
  const branches = readableText('[{"findings": [{"title": "Race"}]}, {"content": "Looks fine."}]');
  assert.deepEqual([branches.line, branches.lines, branches.findings.length], ['2 items', ['1 finding', 'Looks fine.'], 1]);
  assert.equal(readableText('["a.swift", "b.swift"]'), null);
});

test('any other object reads as labels and values, never as JSON', () => {
  const other = readableText('{"exit_code": 0, "changedFiles": ["a.swift", "b.swift"], "plan": {"steps": [1, 2]}, "notes": null}');
  assert.equal(other.line, 'Exit code: 0 · Changed files: a.swift, b.swift');
  assert.deepEqual(other.fields, [{ label: 'Exit code', value: '0' }, { label: 'Changed files', value: 'a.swift, b.swift' },
    { label: 'Plan', value: '1 field' }, { label: 'Notes', value: '—' }]);
});

test('a role still running thinks, and a finished one shows its result', () => {
  const activity = new RunActivity();
  const at = (minute) => `2026-11-30T12:0${minute}:00Z`;
  activity.apply([
    { seq: 1, ts: at(0), kind: 'log', step_id: 'reviews', payload: { role: 'security', state: 'started' } },
    { seq: 2, ts: at(1), kind: 'text', step_id: 'reviews', payload: { role: 'security', text: 'Reading the diff' } },
    { seq: 3, ts: at(0), kind: 'log', step_id: 'reviews', payload: { role: 'beauty', state: 'started' } },
    { seq: 4, ts: at(2), kind: 'text', step_id: 'reviews', payload: { role: 'beauty', text: '{"findings": []}' } },
    { seq: 5, ts: at(3), kind: 'log', step_id: 'reviews', payload: { role: 'beauty', state: 'finished' } },
    { seq: 6, ts: at(0), kind: 'log', step_id: 'reviews', payload: { role: 'lead', state: 'started' } },
    { seq: 7, ts: at(2), kind: 'text', step_id: 'reviews', payload: { role: 'lead', text: '{"findings": []}' } },
  ]);
  const [security, beauty, lead] = activity.rolesOf('reviews');
  const now = new Date(at(4)).getTime();
  assert.equal(rosterLine(security, now).detail, '4m 0s · thinking: Reading the diff');
  assert.equal(rosterLine(beauty, now).detail, '3m 0s · None');
  assert.equal(rosterLine(lead, now).detail, '4m 0s · None');
  assert.equal(rosterLine(security, now, { ended: true, endedAt: at(4) }).detail, '4m 0s');
});

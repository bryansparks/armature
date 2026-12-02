import assert from 'node:assert/strict';
import { test } from 'node:test';

const STATIC = new URL('../../../armature/server/static/', import.meta.url);
const { graphNodes, graphRanks } = await import(new URL('rungraph.js', STATIC));
const { rosterLine, RunActivity, stageTrack } = await import(new URL('activity.js', STATIC));
const { failureText } = await import(new URL('runpage.js', STATIC));

const step = (id, after = []) => ({ id, after });
const at = (minute) => `2026-11-30T12:${String(minute).padStart(2, '0')}:00Z`;
const NOW = new Date(at(10)).getTime();

test('a stage ranks one below the deepest stage it waits for, ignoring ids no stage has', () => {
  const diamond = { steps: [step('a'), step('b', ['a']), step('c', ['a', 'ghost']), step('d', ['b', 'c'])], post_run: [] };
  assert.deepEqual(Object.fromEntries(graphRanks(diamond)), { a: 0, b: 1, c: 1, d: 2 });
  const fanOut = { steps: [step('plan'), step('search', ['plan']), step('write', ['plan', 'search'])],
    post_run: [step('analyst'), step('audit')] };
  assert.deepEqual(Object.fromEntries(graphRanks(fanOut)), { plan: 0, search: 1, write: 2, analyst: 3, audit: 3 });
  assert.deepEqual(Object.fromEntries(graphRanks({ steps: [], post_run: [step('only')] })), { only: 0 });
  const tangled = graphRanks({ steps: [step('a', ['b']), step('b', ['a']), step('c', ['c'])], post_run: [] });
  assert.ok([...tangled.values()].every(Number.isFinite));
});

test('each node takes its state from stageTrack, and a stage not started waits', () => {
  const graph = { steps: [step('build'), step('reviews', ['build']), step('verify', ['reviews'])], post_run: [] };
  const steps = [
    { step_id: 'build', status: 'succeeded', started_at: at(0), finished_at: at(2) },
    { step_id: 'reviews', status: 'running', started_at: at(2), finished_at: null, branch_total: 9, branches_done: ['0', '1', '2', '3', '4', '5'] },
  ];
  const nodes = graphNodes(graph, stageTrack(steps, new RunActivity(), NOW));
  assert.deepEqual(nodes.map((node) => [node.id, node.rank, node.state, node.icon, node.time]), [
    ['build', 0, 'done', '✓', '2m 0s'], ['reviews', 1, 'running', '⟳', '8m 0s'], ['verify', 2, 'waiting', '…', '']]);
  assert.equal(nodes[1].branches, '6/9');
  assert.equal(nodes[1].name, 'reviews, running, 8 min 0 s, 6 of 9 branches done, after build');
  assert.equal(nodes[2].name, 'verify, waiting, after reviews');
});

test('once the run ends, a stage still running stops at the end and a stage never reached reads not run', () => {
  const graph = { steps: [step('review'), step('post', ['review'])], post_run: [] };
  const activity = new RunActivity();
  activity.apply([{ seq: 1, ts: at(1), kind: 'log', step_id: 'review', payload: { role: 'security', state: 'started' } }]);
  const steps = [{ step_id: 'review', status: 'running', started_at: at(1), finished_at: null, branch_total: 9 }];
  const track = stageTrack(steps, activity, NOW, { ended: true, endedAt: at(5) });
  assert.deepEqual([track[0].state, track[0].seconds, track[0].current, track[0].waiting], ['stopped', 240, false, 0]);
  const { state, label, detail } = rosterLine(track[0].roles[0], NOW, { ended: true, endedAt: at(5) });
  assert.deepEqual([state, label, detail], ['stopped', 'stopped', '4m 0s']);
  assert.deepEqual(graphNodes(graph, track, { ended: true }).map((node) => node.word), ['stopped', 'not run']);
});

test('a role ends with its step or session, and only a role left open when the run ends reads stopped', () => {
  const activity = new RunActivity();
  activity.apply([
    { seq: 1, ts: at(0), kind: 'session_start', step_id: 'assess', payload: { role: 'assess' } },
    { seq: 2, ts: at(1), kind: 'step_end', step_id: 'assess', payload: {} },
    { seq: 3, ts: at(1), kind: 'session_start', step_id: 'review', payload: { role: 'security' } },
    { seq: 4, ts: at(3), kind: 'session_end', step_id: 'review', payload: { role: 'security', status: 'success', is_error: false } },
    { seq: 5, ts: at(1), kind: 'session_start', step_id: 'review', payload: { role: 'style' } },
    { seq: 6, ts: at(2), kind: 'session_end', step_id: 'review', payload: { role: 'style', status: 'error_max_turns', is_error: true } },
    { seq: 7, ts: at(1), kind: 'session_start', step_id: 'review', payload: { role: 'beauty' } },
  ]);
  const ending = { ended: true, endedAt: at(5) };
  const line = (key, role) => rosterLine(activity.rolesOf(key).find((entry) => entry.role === role), NOW, ending);
  assert.deepEqual([line('assess', 'assess').state, line('assess', 'assess').detail], ['done', '1m 0s']);
  assert.deepEqual([line('review', 'security').state, line('review', 'security').detail], ['done', '2m 0s']);
  assert.equal(line('review', 'style').state, 'failed');
  assert.deepEqual([line('review', 'beauty').state, line('review', 'beauty').detail], ['stopped', '4m 0s']);
});

test('a failed run names its innermost failed step before the error', () => {
  const steps = [{ step_id: 'review', status: 'failed' }, { step_id: 'post', parent_step: 'review', status: 'failed', error: 'HTTP 500' }];
  assert.equal(failureText({ error: 'GitHub answered HTTP 500' }, steps), 'review/post failed: GitHub answered HTTP 500');
  assert.equal(failureText({ error: null }, steps), 'review/post failed: HTTP 500');
  assert.equal(failureText({ error: 'runner lost' }, []), 'runner lost');
  assert.equal(failureText({ error: 'review/post failed: HTTP 500' }, steps), 'review/post failed: HTTP 500');
  const leaves = [{ step_id: 'a', status: 'failed' }, { step_id: 'b', status: 'failed' }];
  assert.equal(failureText({ error: 'two broke' }, leaves), 'a, b failed: two broke');
});

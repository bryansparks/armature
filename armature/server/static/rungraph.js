// A run's stages as a graph: one button per stage, ranked top to bottom by what it waits for, with the edges drawn
// behind them from the buttons' measured boxes. The buttons are built once and updated in place, so focus survives.
import { capitalize, ICONS, stageLabel } from './activity.js';
import { svgNode } from './charts.js';
import { append, clear, duration, element, errorBox, loading, setText, when } from './dom.js';
import { readableText } from './readable.js';
import { readableView } from './result.js';
import { outputText } from './runpage.js';

const spoken = (seconds) => duration(seconds).replace(/(\d)h/, '$1 h').replace(/(\d)m\b/, '$1 min').replace(/(\d)s$/, '$1 s');

// Each stage's rank: 0 when it waits for nothing, else one below the deepest stage it waits for. Ids no stage has are
// ignored, and the post-run stages share the rank after all the others.
export function graphRanks(graph) {
  const steps = new Map();
  for (const step of graph?.steps || []) if (!steps.has(step.id)) steps.set(step.id, step);
  const ranks = new Map();
  const open = new Set();
  const rankOf = (id) => {
    if (ranks.has(id)) return ranks.get(id);
    if (open.has(id)) return -1;
    open.add(id);
    const after = (steps.get(id).after || []).filter((other) => steps.has(other));
    const rank = 1 + Math.max(-1, ...after.map(rankOf));
    open.delete(id);
    ranks.set(id, rank);
    return rank;
  };
  for (const id of steps.keys()) rankOf(id);
  const last = ranks.size ? Math.max(...ranks.values()) + 1 : 0;
  for (const step of graph?.post_run || []) if (!ranks.has(step.id)) ranks.set(step.id, last);
  return ranks;
}

// What each stage's node shows, in declaration order, from the graph and stageTrack. A stage the run never reached
// waits, or reads "not run" once the run has ended.
export function graphNodes(graph, track, { ended = false } = {}) {
  const ranks = graphRanks(graph);
  const stages = new Map((track || []).map((stage) => [stage.step_id, stage]));
  const nodes = [];
  for (const [list, postRun] of [[graph?.steps, false], [graph?.post_run, true]]) {
    for (const step of list || []) {
      if (nodes.some((node) => node.id === step.id)) continue;
      const stage = stages.get(step.id);
      const state = stage?.state || 'waiting';
      const word = state === 'waiting' && ended ? 'not run' : state;
      const seconds = state === 'waiting' ? null : stage.seconds || null;
      const branchWords = stage?.branch_total ? `${stage.branches_done} of ${stage.branch_total} branches done` : '';
      const afterText = step.after?.length ? `After ${step.after.join(', ')}` : '';
      const label = stageLabel(step.id);
      nodes.push({
        id: step.id, label, rank: ranks.get(step.id), postRun, state, word, icon: ICONS[state],
        after: (step.after || []).filter((id) => id !== step.id && ranks.has(id)),
        time: seconds ? duration(seconds) : '',
        branches: branchWords ? `${stage.branches_done}/${stage.branch_total}` : '',
        branchWords, afterText,
        name: [label, word, seconds ? spoken(seconds) : null, branchWords, afterText.replace(/^After/, 'after'), postRun ? 'after the run' : null]
          .filter(Boolean).join(', '),
        error: stage?.error || null,
      });
    }
  }
  return nodes;
}

// A step's error, then its stored output with a note when it was cut short. ``readable`` shows JSON as words.
export function stepOutput(error, outputs, key, { readable = false } = {}) {
  const { text, truncated } = outputText(outputs[key]);
  const shown = readable ? readableText(text) : null;
  return element('div', { class: 'output-body' },
    error ? element('div', { class: 'banner bad', role: 'alert' }, String(error)) : null,
    Object.hasOwn(outputs, key) ? [shown ? readableView(shown) : element('pre', { class: 'output-text' }, text),
      truncated ? element('p', { class: 'note' }, 'This output was cut short before it was stored.') : null]
      : element('p', { class: 'muted' }, 'No output recorded.'));
}

const field = (name, value) => element('div', {}, element('dt', {}, name), element('dd', {}, value));

const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const FINISHED = new Set(['done', 'failed']);
const PHONE = '(max-width: 760px)';

// The graph and, under it, the selected stage's panel. ``loadOutputs`` resolves to the run's `{outputs}` by step key.
// A stage's output is stored a moment after it finishes, so a fetch for a stage that just finished waits ``outputDelay``.
export function runGraph({ graph, loadOutputs, outputDelay = 0, signal }) {
  const svg = svgNode('svg', { class: 'graph-edges', 'aria-hidden': 'true' });
  const list = element('div', { class: 'graph-ranks', role: 'list', 'aria-label': 'Stages' });
  const canvas = element('div', { class: 'graph-canvas' }, svg, list);
  const panel = element('section', { class: 'graph-panel', 'aria-labelledby': 'graph-panel-title', hidden: true });
  const node = element('div', { class: 'run-graph' }, element('h2', { class: 'visually-hidden' }, 'Stages'), canvas, panel);
  const parts = new Map();
  const shown = new Map();
  const edges = [];
  let steps = [];
  let selected = null;
  let panelKey = null;
  let request = 0;
  let fetched = null;

  const rows = new Map();
  const initial = graphNodes(graph, []);
  for (const rank of [...new Set(initial.map((item) => item.rank))].sort((left, right) => left - right)) {
    rows.set(rank, list.appendChild(element('div', { class: 'graph-rank' })));
  }
  for (const item of initial) {
    const icon = element('span', { class: 'graph-icon', 'aria-hidden': 'true' });
    const word = element('span', { class: 'visually-hidden' });
    const time = element('span', { class: 'graph-time' });
    const count = element('span', { 'aria-hidden': 'true' });
    const countWords = element('span', { class: 'visually-hidden' });
    const branches = element('span', { class: 'graph-branches' }, count, countWords);
    const button = element('button', { type: 'button', class: 'graph-node', 'aria-pressed': 'false' },
      element('span', { class: 'graph-head' }, icon, element('span', { class: 'graph-name' }, item.label), word),
      element('span', { class: 'graph-meta' }, time, branches),
      item.afterText ? element('span', { class: 'graph-after' }, item.afterText) : null);
    button.addEventListener('click', () => select(item.id));
    const entry = rows.get(item.rank).appendChild(element('div', { class: 'graph-item', role: 'listitem' }, button));
    parts.set(item.id, { entry, button, icon, word, time, count, countWords, branches });
    for (const from of item.after) edges.push([from, item.id]);
  }

  const paint = (item) => {
    const part = parts.get(item.id);
    const className = `graph-node graph-${item.state}${item.postRun ? ' graph-post' : ''}`;
    if (part.button.className !== className) part.button.className = className;
    if (part.button.getAttribute('aria-label') !== item.name) part.button.setAttribute('aria-label', item.name);
    setText(part.icon, item.icon);
    setText(part.word, ` ${item.word}`);
    setText(part.time, item.time);
    setText(part.count, item.branches);
    setText(part.countWords, item.branchWords ? ` ${item.branchWords}` : '');
    part.branches.hidden = !item.branches;
  };

  for (const item of initial) {
    shown.set(item.id, item);
    paint(item);
  }

  // One outputs map serves every stage whose state is the same as when it was fetched.
  const outputsFor = (id, state, wait) => {
    if (fetched && fetched.states.get(id) === state) return fetched.outputs;
    const states = new Map([...shown].map(([key, item]) => [key, item.state]));
    const outputs = pause(wait).then(loadOutputs).then((payload) => payload?.outputs || {});
    const entry = { states, outputs };
    fetched = entry;
    outputs.catch(() => {
      if (fetched === entry) fetched = null;
    });
    return outputs;
  };
  const stageOutputs = async (id, state, wait, mine) => {
    const outputs = await outputsFor(id, state, wait);
    if (mine !== request || !FINISHED.has(state) || Object.hasOwn(outputs, id)) return outputs;
    fetched = null;
    return outputsFor(id, state, outputDelay);
  };

  const fillPanel = ({ wait = 0 } = {}) => {
    const item = shown.get(selected);
    const key = `${selected}|${item.state}`;
    if (key === panelKey) return;
    panelKey = key;
    const id = selected;
    const step = steps.find((candidate) => !candidate.parent_step && candidate.step_id === id) || null;
    const output = element('div', { class: 'graph-output' });
    append(clear(panel), [element('h3', { id: 'graph-panel-title' }, item.label),
      element('dl', { class: 'fields' },
        field('Status', capitalize(item.word)),
        step?.started_at ? field('Started', when(step.started_at)) : null,
        item.time && item.state !== 'running' ? field('Took', item.time) : null,
        item.branchWords ? field('Branches', item.branchWords) : null,
        step?.model ? field('Model', step.model) : null),
      item.error ? element('div', { class: 'banner bad' }, item.error) : null,
      output]);
    panel.hidden = false;
    const mine = ++request;
    if (item.state === 'waiting') {
      output.append(element('p', { class: 'muted' }, 'No output.'));
      return;
    }
    output.append(loading());
    stageOutputs(id, item.state, wait, mine).then((outputs) => {
      if (mine === request && !signal?.aborted) output.replaceChildren(stepOutput(null, outputs, id, { readable: true }));
    }).catch((err) => {
      if (mine === request && !signal?.aborted) output.replaceChildren(errorBox(err));
    });
  };

  // On a phone the ranks stack into one long column, so the panel goes right under its stage to keep both in view.
  const phone = typeof matchMedia === 'function' ? matchMedia(PHONE) : null;
  const place = () => {
    const home = selected && phone?.matches ? parts.get(selected).entry : node;
    if (panel.parentElement !== home) home.append(panel);
  };
  if (phone) {
    phone.addEventListener('change', place);
    signal?.addEventListener('abort', () => phone.removeEventListener('change', place));
  }

  const select = (id) => {
    if (selected) parts.get(selected).button.setAttribute('aria-pressed', 'false');
    selected = selected === id ? null : id;
    panelKey = null;
    request += 1;
    if (!selected) {
      panel.hidden = true;
      panel.replaceChildren();
      place();
      return;
    }
    parts.get(selected).button.setAttribute('aria-pressed', 'true');
    fillPanel();
    place();
    (panel.parentElement === node ? panel : parts.get(selected).entry).scrollIntoView({ block: 'nearest' });
  };

  let frame = 0;
  const drawEdges = () => {
    frame = 0;
    const box = canvas.getBoundingClientRect();
    const paths = [];
    for (const [from, to] of edges) {
      const start = parts.get(from).button.getBoundingClientRect();
      const end = parts.get(to).button.getBoundingClientRect();
      if (!start.width || !end.width) continue;
      const x1 = start.left + start.width / 2 - box.left;
      const y1 = start.bottom - box.top;
      const x2 = end.left + end.width / 2 - box.left;
      const y2 = end.top - box.top;
      const middle = (y1 + y2) / 2;
      paths.push(svgNode('path', { d: `M${x1.toFixed(1)},${y1.toFixed(1)} C${x1.toFixed(1)},${middle.toFixed(1)} ${x2.toFixed(1)},${middle.toFixed(1)} ${x2.toFixed(1)},${y2.toFixed(1)}` }));
    }
    svg.replaceChildren(...paths);
  };
  const edgesSoon = () => {
    if (!frame) frame = requestAnimationFrame(drawEdges);
  };
  edgesSoon();
  if (typeof ResizeObserver === 'function') {
    const observer = new ResizeObserver(edgesSoon);
    observer.observe(canvas);
    for (const part of parts.values()) observer.observe(part.button);
    signal?.addEventListener('abort', () => observer.disconnect());
  }
  signal?.addEventListener('abort', () => cancelAnimationFrame(frame));

  // ``track`` comes from stageTrack, and ``freshSteps`` are the run's steps, for the panel's times and model.
  const draw = (track, freshSteps, { ended = false } = {}) => {
    steps = freshSteps || [];
    for (const item of graphNodes(graph, track, { ended })) {
      shown.set(item.id, item);
      paint(item);
    }
    if (selected) fillPanel({ wait: outputDelay });
  };
  return { node, draw };
}

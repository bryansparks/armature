// The run page's tabs, progress strip, and output text, kept free of the DOM so the node tests can drive them.
import { stepKey } from './feed.js';

export const OUTPUT_TAB = 'output';
export const LOG_TAB = 'log';
const RESERVED = new Set([OUTPUT_TAB, LOG_TAB]);
const FIRST_ARTIFACT = 'review.md';
const DONE = new Set(['succeeded', 'skipped', 'failed', 'canceled', 'lost']);
const TRUNCATED = '_truncated';

// An artifact may be named like a built-in tab, so its tab id then takes a prefix no artifact name can start with.
export const tabIdFor = (name) => (RESERVED.has(name) ? `~${name}` : name);

export function artifactForTab(tabId, names) {
  const name = String(tabId ?? '').replace(/^~/, '');
  return names.includes(name) && tabIdFor(name) === tabId ? name : null;
}

export function orderArtifacts(names) {
  const unique = [...new Set(names.filter((name) => typeof name === 'string' && name))];
  return unique.sort((left, right) => (left === FIRST_ARTIFACT ? -1 : right === FIRST_ARTIFACT ? 1 : left.localeCompare(right)));
}

export function runTabs(names) {
  return [...names.map((name) => ({ id: tabIdFor(name), label: name })), { id: OUTPUT_TAB, label: 'Output' }, { id: LOG_TAB, label: 'Log' }];
}

// The first artifact when the run has any, else the log.
export function activeTab(requested, names) {
  if (requested === OUTPUT_TAB || requested === LOG_TAB || artifactForTab(requested, names)) return requested;
  return names.length ? tabIdFor(names[0]) : LOG_TAB;
}

const STAGE_WORDS = { resolve: 'Reading the pull request', reviews: 'Reviewing', team_lead: 'Team lead deciding', post: 'Posting the review',
  implement: 'Writing the change', apply: 'Applying the fixes', verify: 'Checking the change' };
const BRANCH_NOUNS = { reviews: 'specialists' };

const stageWords = (stepId) => STAGE_WORDS[stepId] || String(stepId || 'step').replace(/[_-]+/g, ' ').replace(/^./, (first) => first.toUpperCase());

// What the run is doing now in plain words: "Reviewing: 1 of 4 specialists done".
export function progress(steps) {
  const top = (steps || []).filter((step) => !step.parent_step);
  const done = top.filter((step) => DONE.has(step.status)).length;
  const failed = (steps || []).filter((step) => step.status === 'failed').length;
  const running = top.filter((step) => step.status === 'running').map((step) => {
    const finished = step.branches_done?.length || 0;
    if (step.branch_total) return `${stageWords(step.step_id)}: ${finished} of ${step.branch_total} ${BRANCH_NOUNS[step.step_id] || 'parts'} done`;
    return finished ? `${stageWords(step.step_id)}: ${finished} done` : stageWords(step.step_id);
  });
  const parts = running.length ? [...running] : [top.length ? `${done} of ${top.length} steps done` : 'Starting'];
  if (failed) parts.push(`${failed} failed`);
  return { done, total: top.length, failed, running, text: parts.join(' · ') };
}

// "review/post failed: GitHub answered HTTP 500": the error, led by the failed steps with no failed step under them.
export function failureText(run, steps) {
  const failed = (steps || []).filter((step) => step.status === 'failed');
  const keys = failed.map(stepKey);
  const innermost = failed.filter((step) => !keys.some((other) => other.startsWith(`${stepKey(step)}/`)));
  const error = String(run?.error || innermost.find((step) => step.error)?.error || '').trim();
  const names = innermost.map(stepKey).join(', ');
  if (!names) return error;
  if (!error) return `${names} failed`;
  return error.startsWith(names) ? error : `${names} failed: ${error}`;
}

// A stored output as readable text: strings as they are, anything else as indented JSON.
export function outputText(output) {
  if (output === null || output === undefined) return { text: '', truncated: false };
  let value = output;
  let truncated = false;
  if (value && typeof value === 'object' && !Array.isArray(value) && Object.hasOwn(value, TRUNCATED)) {
    truncated = true;
    const { [TRUNCATED]: _, ...rest } = value;
    value = Object.keys(rest).length === 1 && Object.hasOwn(rest, 'value') ? rest.value : rest;
  }
  return { text: typeof value === 'string' ? value : JSON.stringify(value, null, 2), truncated };
}

export function prettyJson(text) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return String(text ?? '');
  }
}

// https links, or paths on this server. Anything else from a run's summary is left out.
export function safeLinkUrl(value) {
  if (typeof value !== 'string' || !value || /[\s\u0000-\u001f\u007f\\]/.test(value)) return null;
  if (value.startsWith('/')) return value.startsWith('//') ? null : value;
  try {
    const parsed = new URL(value);
    return parsed.protocol === 'https:' && parsed.hostname ? parsed.href : null;
  } catch {
    return null;
  }
}

export function summaryLinks(summary) {
  const links = Array.isArray(summary?.links) ? summary.links : [];
  const shown = [];
  const seen = new Set();
  for (const candidate of [...links, summary?.post_url ? { label: 'Posted result', url: summary.post_url } : null]) {
    const href = safeLinkUrl(candidate?.url);
    if (!href || seen.has(href) || typeof candidate.label !== 'string' || !candidate.label) continue;
    seen.add(href);
    shown.push({ label: candidate.label, url: href });
  }
  return shown;
}

export function byteSize(bytes) {
  const count = Number(bytes);
  if (!Number.isFinite(count) || count < 0) return '—';
  if (count < 1024) return `${count} B`;
  if (count < 1024 * 1024) return `${(count / 1024).toFixed(1)} KB`;
  return `${(count / 1024 / 1024).toFixed(2)} MB`;
}

export function downloadType(mediaType) {
  return `${mediaType || 'text/plain'};charset=utf-8`;
}

const CANCELABLE = new Set(['queued', 'provisioning', 'claimed', 'running', 'suspended']);
const CANCEL_ROLES = new Set(['team_lead', 'project_lead', 'contributor']);

// Whether to offer Cancel on a run the job queue started. The server checks the role again.
export function canCancel(job, run, session) {
  return Boolean(job) && !job.cancel_requested_at && CANCELABLE.has(job.status) && mayCancel(run, session);
}

export function mayCancel(run, session) {
  if (!session?.user) return false;
  if (session.user.is_admin) return true;
  return (session.memberships ?? []).some((membership) => CANCEL_ROLES.has(membership.role)
    && ((membership.scope_kind === 'team' && membership.scope_id === run?.team_id)
      || (membership.scope_kind === 'project' && membership.scope_id === run?.project_id)));
}

const RUN_FINISHED = new Set(['succeeded', 'failed', 'canceled', 'lost']);
const RERUN_STARTING = new Set(['provisioning', 'claimed', 'running']);

// Whether to offer Rerun. The server says whether this user may rerun this run now, and checks again on the POST.
export function canRerun(run) {
  return run?.can_rerun === true && RUN_FINISHED.has(run.status);
}

// Where the run's newest rerun stands: its run once it has one, else a note on its job.
export function rerunNote(rerun) {
  if (!rerun || typeof rerun !== 'object') return null;
  if (rerun.run_id) return { text: 'Open the rerun', runId: String(rerun.run_id) };
  if (rerun.status === 'queued') return { text: 'Rerun queued. It starts when a runner picks it up.' };
  if (RERUN_STARTING.has(rerun.status)) return { text: 'Rerun starting.' };
  return { text: `The rerun ended ${rerun.status || 'early'} before it started.` };
}

// Whether the newest rerun is still waiting for a runner to open its run.
export function rerunPending(rerun) {
  return Boolean(rerun && !rerun.run_id && (rerun.status === 'queued' || RERUN_STARTING.has(rerun.status)));
}

const HELD_JOB = new Set(['queued', 'provisioning', 'claimed', 'running']);

// Whether the run's job is done with, so the server's answer on rerunning it won't change by waiting.
export function settledJob(job) {
  return !job || !HELD_JOB.has(job.status);
}

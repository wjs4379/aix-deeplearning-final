import http from 'k6/http';
import exec from 'k6/execution';
import { check } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';

// One local run, one offered rate, no retries or setup predictions.
function integer(name, fallback, minimum, maximum) {
  const raw = __ENV[name] === undefined ? String(fallback) : __ENV[name];
  if (!/^\d+$/.test(raw)) throw new Error(`${name} must be an integer`);
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value < minimum || value > maximum) {
    throw new Error(`${name} must be between ${minimum} and ${maximum}`);
  }
  return value;
}

function loopbackOrigin(raw) {
  const match = /^(https?):\/\/(127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?\/?$/.exec(raw);
  if (!match || (match[3] && (Number(match[3]) < 1 || Number(match[3]) > 65535))) {
    throw new Error('BASE_URL must be a loopback origin such as http://127.0.0.1:8080 (no path, credentials, or query)');
  }
  return raw.replace(/\/$/, '');
}

const BASE_URL = loopbackOrigin(__ENV.BASE_URL || 'http://127.0.0.1:8080');
const RUN_ID = __ENV.RUN_ID || '';
if (!/^[A-Za-z0-9._:-]{1,64}$/.test(RUN_ID)) {
  throw new Error('A unique RUN_ID of 1-64 ASCII letters, digits, or ._:- is required');
}
const RATE = integer('RATE', 10, 1, 10000);
const DURATION = integer('DURATION', 15, 1, 3600);
const MAX_VUS = integer('MAX_VUS', 256, 1, 512);
const PRE_ALLOCATED_VUS = integer('PRE_ALLOCATED_VUS', Math.min(MAX_VUS, Math.max(16, RATE)), 1, MAX_VUS);
const REPO_COUNT = integer('REPO_COUNT', 128, 1, 10000);
const SUMMARY_META_PATH = __ENV.SUMMARY_META_PATH || '';
if (SUMMARY_META_PATH && (!/^[A-Za-z0-9._/-]+\.json$/.test(SUMMARY_META_PATH)
    || SUMMARY_META_PATH.startsWith('/')
    || SUMMARY_META_PATH.split('/').some((part) => part === '' || part === '.' || part === '..'))) {
  throw new Error('SUMMARY_META_PATH must be a relative repository .json path without parent traversal');
}
const ITERATION_LIMIT = 1000000;
if (RATE * DURATION >= ITERATION_LIMIT) throw new Error('RATE * DURATION must be less than 1000000');
// Allocate disjoint million-number ranges for separate phases. Run-specific
// repository names and keys also prevent durable identity/replay overlap.
const PR_OFFSET = integer('PR_OFFSET', 0, 0, Number.MAX_SAFE_INTEGER - ITERATION_LIMIT);

export const options = {
  scenarios: {
    predict: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: `${DURATION}s`,
      preAllocatedVUs: PRE_ALLOCATED_VUS,
      maxVUs: MAX_VUS,
      gracefulStop: '15s',
    },
  },
  // Do not place RUN_ID, PR numbers, or request IDs in per-request metric tags.
  tags: { workload: 'new-predictions' },
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
  // Expected 429s remain failures in the standard HTTP metrics. There are no
  // thresholds: exploratory overload is interpreted from separate counters.
  maxRedirects: 0,
};

const requests = new Counter('prediction_requests');
const startedRequests = new Counter('prediction_started');
const statuses = {
  200: new Counter('prediction_http_200'),
  429: new Counter('prediction_http_429'),
  503: new Counter('prediction_http_503'),
  504: new Counter('prediction_http_504'),
};
const otherHttp = new Counter('prediction_http_other');
const transportErrors = new Counter('prediction_transport_errors');
const unexpectedErrors = new Counter('prediction_unexpected_errors');
const invalid200 = new Counter('prediction_invalid_200');
const valid200 = new Counter('prediction_valid_200');
const contractErrors = new Counter('prediction_contract_errors');
const status200Rate = new Rate('prediction_status_200_rate');
const valid200Rate = new Rate('prediction_valid_200_rate');
const wall200 = new Trend('prediction_wall_200_ms', true);
const wall429 = new Trend('prediction_wall_429_ms', true);
const processing200 = new Trend('prediction_processing_200_ms', true);
const model200 = new Trend('prediction_model_200_ms', true);
const cacheCounters = {
  HIT: new Counter('prediction_cache_hit'),
  MISS: new Counter('prediction_cache_miss'),
  BYPASS: new Counter('prediction_cache_bypass'),
  UNKNOWN: new Counter('prediction_cache_unknown'),
};
const errorResponses = new Counter('prediction_error_responses');
// Explicit counters survive --summary-export without tag-specific thresholds.
const errorCounters = {
  model_busy: new Counter('prediction_error_model_busy'),
  storage_unavailable: new Counter('prediction_error_storage_unavailable'),
  dependency_unavailable: new Counter('prediction_error_dependency_unavailable'),
  model_error: new Counter('prediction_error_model_error'),
  request_timeout: new Counter('prediction_error_request_timeout'),
  other: new Counter('prediction_error_other'),
};

function header(response, name) {
  if (!response) return '';
  for (const key of Object.keys(response.headers)) {
    if (key.toLowerCase() === name.toLowerCase()) return String(response.headers[key]);
  }
  return '';
}

function finiteNonnegative(value) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

function errorCode(body) {
  const value = body && body.error && body.error.code;
  const allowed = ['bad_request', 'idempotency_conflict', 'payload_too_large', 'invalid_pr',
    'too_many_requests', 'model_error', 'storage_unavailable', 'dependency_unavailable',
    'model_busy', 'shutting_down', 'request_timeout'];
  return allowed.indexOf(value) >= 0 ? value : 'unknown';
}

export default function () {
  const iteration = exec.scenario.iterationInTest;
  if (!Number.isSafeInteger(iteration) || iteration < 0 || iteration >= ITERATION_LIMIT) {
    exec.test.abort('Iteration identity exceeded the exact integer range');
    return;
  }
  const key = `load:${RUN_ID}:${exec.scenario.name}:${iteration}:${exec.vu.idInTest}`;
  const payload = {
    agent: 'Claude_Code',
    title: 'fix: handle empty config file',
    body: '빈 설정 파일을 읽을 때 생기는 오류를 고쳤습니다. 테스트를 추가했습니다.',
    repo: {
      full_name: `load-${RUN_ID}/repo-${iteration % REPO_COUNT}`,
      stars: 350,
      forks: 40,
      language: 'Python',
    },
    pr_number: PR_OFFSET + iteration + 1,
    repo_prior_prs: 5,
    commits: [{ sha: 'a1b2c3d', files: [
      { filename: 'src/config.py', additions: 12, deletions: 3 },
      { filename: 'tests/test_config.py', additions: 25, deletions: 0 },
    ] }],
  };

  let response;
  startedRequests.add(1);
  const started = Date.now();
  try {
    response = http.post(`${BASE_URL}/predict`, JSON.stringify(payload), {
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
      tags: { name: 'POST /predict' },
      timeout: '11s',
      redirects: 0,
      responseType: 'text',
    });
  } catch (_) {
    // Count transport/runtime request failures; never retry this logical request.
  }
  const wallMs = Date.now() - started;
  const status = response ? response.status : 0;
  let body = null;
  if (response) {
    try { body = response.json(); } catch (_) { /* Recorded as a contract error. */ }
  }
  const cache = header(response, 'X-Cache');
  const processingRaw = header(response, 'X-Processing-Time-Ms');
  const processing = processingRaw === '' ? NaN : Number(processingRaw);
  const requestId = header(response, 'X-Request-ID');
  const validSuccess = status === 200 && body !== null && typeof body === 'object'
    && !Array.isArray(body)
    && Object.keys(body).sort().join(',') === 'elapsed_ms,merge_probability,model_version'
    && typeof body.merge_probability === 'number'
    && Math.abs(body.merge_probability - 0.9165) <= 0.00005
    && body.model_version === 'r1-xgb-20260331'
    && finiteNonnegative(body.elapsed_ms)
    && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(requestId)
    && ['HIT', 'MISS', 'BYPASS'].indexOf(cache) >= 0
    && finiteNonnegative(processing);
  const validError = body !== null && typeof body === 'object' && !Array.isArray(body)
    && Object.keys(body).join(',') === 'error' && body.error !== null
    && typeof body.error === 'object' && !Array.isArray(body.error)
    && Object.keys(body.error).sort().join(',') === 'code,message'
    && typeof body.error.code === 'string' && body.error.code.length > 0
    && typeof body.error.message === 'string' && body.error.message.length > 0;
  const valid429 = status === 429 && validError
    && body.error.code === 'too_many_requests' && header(response, 'Retry-After') === '1';
  const valid503 = status === 503 && validError && header(response, 'Retry-After') === '1';
  const valid504 = status === 504 && validError && body.error.code === 'request_timeout';
  const contractBroken = (status === 200 && !validSuccess)
    || (status === 429 && !valid429) || (status === 503 && !valid503)
    || (status === 504 && !valid504);

  requests.add(1);
  for (const code of Object.keys(statuses)) statuses[code].add(status === Number(code) ? 1 : 0);
  transportErrors.add(status === 0 ? 1 : 0);
  otherHttp.add(status !== 0 && !statuses[status] ? 1 : 0);
  invalid200.add(status === 200 && !validSuccess ? 1 : 0);
  valid200.add(validSuccess ? 1 : 0);
  contractErrors.add(contractBroken ? 1 : 0);
  // 503/504 remain explicitly unexpected; only a valid 429 is an anticipated
  // overload rejection. Neither a rejection nor an invalid 200 is goodput.
  unexpectedErrors.add(validSuccess || valid429 ? 0 : 1);
  status200Rate.add(status === 200);
  valid200Rate.add(validSuccess);
  check(response, { 'valid new prediction (HTTP 200)': () => validSuccess });

  if (status === 200) {
    wall200.add(wallMs);
    if (finiteNonnegative(processing)) processing200.add(processing);
    if (body && finiteNonnegative(body.elapsed_ms)) model200.add(body.elapsed_ms);
    const cacheStatus = cacheCounters[cache] ? cache : 'UNKNOWN';
    for (const name of Object.keys(cacheCounters)) cacheCounters[name].add(cacheStatus === name ? 1 : 0);
  } else if (status === 429) {
    wall429.add(wallMs);
  }
  const code = errorCode(body);
  const errorBucket = errorCounters[code] ? code : 'other';
  for (const name of Object.keys(errorCounters)) {
    errorCounters[name].add(status >= 400 && name === errorBucket ? 1 : 0);
  }
  if (status >= 400) errorResponses.add(1, { error_code: code, status: String(status) });
}

// This hook adds no requests and does not alter the built-in --summary-export
// file. Its presence replaces k6's default console summary with the short line
// below; no remote summary-formatting library is loaded during a local test.
export function handleSummary(data) {
  const outputs = {
    stdout: `[load-summary] run=${RUN_ID}; metrics remain in --summary-export; metadata=${SUMMARY_META_PATH || 'disabled'}\n`,
  };
  if (!SUMMARY_META_PATH) return outputs;

  // Preserve all non-metric context as supplied by this k6 version. In the
  // legacy summary, state contains testRunDurationMs and options can contain
  // only summary formatting options, not the full effective scenario config.
  // New-format/optional interrupted-iteration fields must not be guessed as 0.
  const context = {};
  for (const name of Object.keys(data)) {
    if (name !== 'metrics' && name !== 'root_group') context[name] = data[name];
  }
  const metadata = {
    run_id: RUN_ID,
    base_url: BASE_URL,
    requested_configuration: {
      rate: RATE,
      duration_seconds: DURATION,
      pre_allocated_vus: PRE_ALLOCATED_VUS,
      max_vus: MAX_VUS,
      repo_count: REPO_COUNT,
      pr_offset: PR_OFFSET,
      request_timeout_seconds: 11,
      graceful_stop_seconds: 15,
    },
    state: data.state === undefined ? null : data.state,
    options: data.options === undefined ? null : data.options,
    summary_context: context,
    summary_top_level_keys: Object.keys(data),
  };
  if (data.state && data.state.testRunDurationMs !== undefined) {
    metadata.testRunDurationMs = data.state.testRunDurationMs;
  }
  if (data.state && data.state.iterationsInterrupted !== undefined) {
    metadata.iterationsInterrupted = data.state.iterationsInterrupted;
  } else if (data.iterationsInterrupted !== undefined) {
    metadata.iterationsInterrupted = data.iterationsInterrupted;
  }
  outputs[SUMMARY_META_PATH] = JSON.stringify(metadata, null, 2) + '\n';
  return outputs;
}

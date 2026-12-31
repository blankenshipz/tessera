/** Main-process connection boundary. Never export this object to the renderer. */
import { randomUUID } from 'node:crypto';
import { validControlToken } from './control-credential.mjs';

export const OWNER_AUTOMATION_LABEL = 'desktop-owner';

export class ConnectionError extends Error {}
/** Internal to this module: carries a failed Trading request to its result envelope. */
class TradingFailure extends Error {
  constructor(status, code, sent) {
    super('Trading request failed.');
    this.result = { ok: false, status, code, sent };
  }
}

// Fixed next steps by HTTP status. Never include a response body in an error.
const STATUS_ACTIONS = Object.freeze({
  401: 'Reconnect with a current control-plane credential; the session may have expired or been revoked.',
  403: 'Reconnect with an authorized identity and check project/action scope. No approval was inferred.',
  404: 'Refresh the selected project; the record may be unavailable to this identity.',
  409: 'Refresh and inspect the current revision and history before retrying. No stale approval was applied.',
  422: 'Check the form fields and required execution specification, then submit again.',
  429: 'Wait before retrying; inspect command history first if a command was submitted.',
});
function requestFailure(status) {
  return `Control request failed (${status}). ${STATUS_ACTIONS[status] ?? 'Inspect service status and command history before retrying.'}`;
}

export function normalizeEndpoint(value) {
  let url;
  try { url = new URL(value); } catch { throw new ConnectionError('Invalid control-plane URL.'); }
  const loopback = ['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname);
  if (!(url.protocol === 'https:' || (url.protocol === 'http:' && loopback)) ||
      url.username || url.password || url.search || url.hash || url.pathname !== '/') {
    throw new ConnectionError('Use HTTPS, or HTTP on loopback, without credentials or a path.');
  }
  return url.origin;
}

function moduleResourceId(value) {
  if (typeof value !== 'string' || value.length > 200
      || !/^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$/.test(value)) {
    throw new ConnectionError('Invalid module identifier.');
  }
  return encodeURIComponent(value);
}
function moduleProposalId(value) {
  if (typeof value !== 'string' || !/^modprop_[0-9a-f]{32}$/.test(value)) {
    throw new ConnectionError('Invalid module proposal identifier.');
  }
  return encodeURIComponent(value);
}
function moduleDecisionBody(body) {
  const digest = body?.expected_proposal_digest;
  if (typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)) {
    throw new ConnectionError('Invalid module proposal digest.');
  }
  const payload = { expected_proposal_digest: digest };
  if (body?.accept_impact != null) {
    if (typeof body.accept_impact !== 'boolean') throw new ConnectionError('Invalid impact confirmation.');
    payload.accept_impact = body.accept_impact;
  }
  if (body?.rationale != null) {
    if (typeof body.rationale !== 'string' || !body.rationale.trim() || body.rationale.length > 500) {
      throw new ConnectionError('Invalid module decision rationale.');
    }
    payload.rationale = body.rationale;
  }
  return payload;
}
function experimentDefinitionId(value) {
  if (typeof value !== 'string' || !/^rexp_[0-9a-f]{32}$/.test(value)) {
    throw new ConnectionError('Invalid experiment identifier.');
  }
  return encodeURIComponent(value);
}
function experimentVersionId(value) {
  if (typeof value !== 'string' || !/^rexver_[0-9a-f]{32}$/.test(value)) {
    throw new ConnectionError('Invalid experiment version identifier.');
  }
  return encodeURIComponent(value);
}
function experimentDecisionBody(body) {
  const digest = body?.expected_content_digest;
  if (typeof digest !== 'string' || !/^[a-f0-9]{64}$/.test(digest)) {
    throw new ConnectionError('Invalid experiment content digest.');
  }
  const payload = { expected_content_digest: digest };
  if (body?.accept_impact != null) {
    if (typeof body.accept_impact !== 'boolean') throw new ConnectionError('Invalid impact confirmation.');
    payload.accept_impact = body.accept_impact;
  }
  if (body?.rationale != null) {
    if (typeof body.rationale !== 'string' || !body.rationale.trim() || body.rationale.length > 500) {
      throw new ConnectionError('Invalid experiment decision rationale.');
    }
    payload.rationale = body.rationale;
  }
  return payload;
}
function moduleConfig(value) {
  if (value == null) return undefined;
  if (typeof value !== 'object' || Array.isArray(value)) {
    throw new ConnectionError('Invalid module config.');
  }
  if (JSON.stringify(value).length > 16 * 1024) {
    throw new ConnectionError('Module config is too large.');
  }
  return value;
}
function resourceId(value) {
  if (typeof value !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(value)) {
    throw new ConnectionError('Invalid resource identifier.');
  }
  return encodeURIComponent(value);
}
function operationId(value) {
  if (typeof value !== 'string' || !/^[0-9a-f]{32}$/.test(value)) {
    throw new ConnectionError('Invalid operation identifier.');
  }
  return value;
}

function pageQuery({ offset = 0, limit = 100 } = {}) {
  if (!Number.isSafeInteger(offset) || offset < 0 || !Number.isSafeInteger(limit) || limit < 1 || limit > 200) {
    throw new ConnectionError('Invalid page bounds.');
  }
  return `offset=${offset}&limit=${limit}`;
}
function interactionPageQuery(page) {
  const query = pageQuery(page);
  const params = new URLSearchParams(query);
  if (Number(params.get('offset')) > 100000 || Number(params.get('limit')) > 100) {
    throw new ConnectionError('Invalid page bounds.');
  }
  return query;
}

// Campaigns, approval delegations and hosted agents. Request bodies are rebuilt from a
// closed key list, so nothing else the renderer supplies can reach the control plane.
function closedBody(value, keys, message) {
  if (!value || typeof value !== 'object' || Array.isArray(value) ||
      Object.keys(value).some(key => !keys.includes(key))) throw new ConnectionError(message);
  return value;
}
function boundedText(value, max, message) {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!text || text.length > max) throw new ConnectionError(message);
  return text;
}
function boundedInteger(value, min, max, message) {
  if (!Number.isSafeInteger(value) || value < min || value > max) throw new ConnectionError(message);
  return value;
}
function expectedRevision(value) {
  return boundedInteger(value, 1, Number.MAX_SAFE_INTEGER, 'Invalid expected revision.');
}
function agentName(value) {
  if (typeof value !== 'string' || !/^[a-z][a-z0-9_-]{0,63}$/.test(value)) throw new ConnectionError('Invalid agent name.');
  return value;
}
// Run and question identifiers may contain dots, but a bare dot segment would be
// normalized out of the URL and address a different route.
function agentRunId(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_.:-]{1,128}$/.test(value) || value === '.' || value === '..') {
    throw new ConnectionError('Invalid agent run or question identifier.');
  }
  return encodeURIComponent(value);
}
function waveLabel(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(value)) throw new ConnectionError('Invalid wave label.');
  return encodeURIComponent(value);
}
function campaignApprovalBody(body) {
  const message = 'Invalid campaign approval.';
  closedBody(body, ['expected_revision', 'expected_spec_digest', 'review_delegation_id', 'no_review_delegation'], message);
  if (typeof body.expected_spec_digest !== 'string' || !/^[0-9a-f]{64}$/.test(body.expected_spec_digest)) {
    throw new ConnectionError('Invalid campaign spec digest.');
  }
  const payload = { expected_revision: expectedRevision(body.expected_revision), expected_spec_digest: body.expected_spec_digest };
  if (body.review_delegation_id !== undefined) payload.review_delegation_id = resourceId(body.review_delegation_id);
  if (body.no_review_delegation !== undefined) {
    if (body.no_review_delegation !== true || payload.review_delegation_id) throw new ConnectionError(message);
    payload.no_review_delegation = true;
  }
  return payload;
}
function campaignCancelBody(body, prefix = '') {
  closedBody(body, ['expected_revision', 'reason'], 'Invalid campaign cancellation.');
  return { expected_revision: expectedRevision(body.expected_revision),
    reason: prefix + boundedText(body.reason, 1000 - prefix.length, 'A bounded reason is required.') };
}
function delegationBody(body) {
  const message = 'Invalid approval delegation.';
  closedBody(body, ['terms', 'expires_at'], message);
  const terms = closedBody(body.terms, ['budget_ceiling_cents', 'per_run_cap_cents', 'allowed_providers', 'max_approvals', 'program_id'], message);
  const ceiling = boundedInteger(terms.budget_ceiling_cents, 1, 10000000, message);
  const payload = { budget_ceiling_cents: ceiling,
    per_run_cap_cents: boundedInteger(terms.per_run_cap_cents, 1, ceiling, message) };
  const providers = terms.allowed_providers;
  if (!Array.isArray(providers) || providers.length < 1 || providers.length > 16 || new Set(providers).size !== providers.length ||
      providers.some(name => typeof name !== 'string' || !name.trim() || name.length > 200)) throw new ConnectionError(message);
  payload.allowed_providers = [...providers];
  if (terms.max_approvals !== undefined) payload.max_approvals = boundedInteger(terms.max_approvals, 1, 1000, message);
  if (terms.program_id !== undefined) payload.program_id = boundedText(terms.program_id, 200, message);
  const expires = body.expires_at;
  if (typeof expires !== 'string' || expires.length > 64 ||
      !/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d+)?)?(Z|[+-]\d\d:\d\d)$/.test(expires) || !Number.isFinite(Date.parse(expires))) {
    throw new ConnectionError('Invalid approval delegation expiry.');
  }
  return { terms: payload, expires_at: expires };
}
function agentReasonBody(body) {
  closedBody(body, ['reason'], 'Invalid agent control request.');
  return { reason: boundedText(body.reason, 200, 'A reason of at most 200 characters is required.') };
}

// Trading identifiers, queries and decisions, with the control plane's own patterns.
const SLOW_TRADING_TIMEOUT_MS = 120000;
const MAX_REFUSAL_BYTES = 64 * 1024;
function matching(pattern, message) {
  return value => {
    if (typeof value !== 'string' || !pattern.test(value)) throw new ConnectionError(message);
    return encodeURIComponent(value);
  };
}
const tradingSeasonId = matching(/^[a-z0-9][a-z0-9_-]{0,63}$/, 'Invalid season identifier.');
const tradingProposalId = matching(/^smp_[0-9a-f]{32}$/, 'Invalid Trading proposal identifier.');
const tradingItemId = matching(/^rv_[0-9a-f]{16}$/, 'Invalid review item identifier.');
const tradingSecurityId = matching(/^sm_[0-9a-f]{16}$/, 'Invalid security identifier.');
const tradingScenario = matching(/^[a-z0-9_]{1,64}$/, 'Invalid preview scenario.');
const tradingTicker = matching(/^[A-Za-z0-9][A-Za-z0-9.-]{0,31}$/, 'Invalid ticker.');
const tradingPolicyRef = matching(/^[a-z][a-z0-9_-]{0,63}@[a-f0-9]{64}$/, 'Invalid policy reference.');
const tradingPinDigest = matching(/^[a-f0-9]{64}$/, 'Invalid plan pin digest.');
const tradingKind = matching(/^(?:build|resolution|policy)$/, 'Invalid Trading proposal kind.');
const dayText = matching(/^\d{4}-\d\d-\d\d$/, 'Enter a date as YYYY-MM-DD.');
const instantText = matching(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/, 'Enter a time as YYYY-MM-DDTHH:MM:SSZ.');
function tradingDay(value) {
  const text = dayText(value);
  // Date rolls 30 February over to March, so compare what comes back.
  const date = new Date(`${value}T00:00:00Z`);
  if (!Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== value) throw new ConnectionError('Enter a date as YYYY-MM-DD.');
  return text;
}
function tradingInstant(value) {
  const text = instantText(value);
  tradingDay(value.slice(0, 10));
  if (!Number.isFinite(Date.parse(value))) throw new ConnectionError('Enter a time as YYYY-MM-DDTHH:MM:SSZ.');
  return text;
}
const given = (value, check) => (value == null ? undefined : check(value));
/** Values are already validated and encoded; an absent optional one is left out. */
function tradingQuery(values) {
  const parts = Object.entries(values).filter(([, value]) => value !== undefined).map(([name, value]) => `${name}=${value}`);
  return parts.length ? `?${parts.join('&')}` : '';
}
function tradingPage(page = {}) {
  const { offset = 0, limit = 50 } = closedBody(page, ['offset', 'limit'], 'Invalid page bounds.');
  return { offset: boundedInteger(offset, 0, Number.MAX_SAFE_INTEGER, 'Invalid page bounds.'),
    limit: boundedInteger(limit, 1, 100, 'Invalid page bounds.') };
}
function tradingPreviewQuery(query = {}) {
  const { scenario, ...page } = closedBody(query, ['scenario', 'offset', 'limit'], 'Invalid preview query.');
  return { scenario: given(scenario, tradingScenario), ...tradingPage(page) };
}
function tradingFinalReturnQuery(query = {}) {
  const { asOf, policyRef, planPinDigest } = closedBody(query, ['asOf', 'policyRef', 'planPinDigest'], 'Invalid final-return query.');
  return { as_of: given(asOf, tradingInstant), policy_ref: given(policyRef, tradingPolicyRef),
    plan_pin_digest: given(planPinDigest, tradingPinDigest) };
}
function tradingRationale(value) {
  if (typeof value !== 'string' || !value.trim() || value.length > 500) throw new ConnectionError('A rationale of at most 500 characters is required.');
  return value;
}
/** The owner decides one exact proposal, named by the digest that was on screen. */
function tradingDecisionBody(body) {
  closedBody(body, ['expected_digest', 'rationale'], 'Invalid Trading decision.');
  if (typeof body.expected_digest !== 'string' || !/^[a-f0-9]{64}$/.test(body.expected_digest)) {
    throw new ConnectionError('Invalid Trading proposal digest.');
  }
  return { expected_digest: body.expected_digest, ...(body.rationale == null ? {} : { rationale: tradingRationale(body.rationale) }) };
}
const amount = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;
const ratio = value => amount(value) && value > 0;
const RESOLUTION_VALUES = Object.freeze({
  reason: value => ['acquired', 'bankruptcy_or_for_cause', 'voluntary', 'exchange_move', 'unknown'].includes(value),
  consideration: value => ['cash', 'stock', 'mixed', 'unknown'].includes(value),
  cash_per_share: amount, exchange_ratio: ratio, final_price: amount, distribution_ratio: ratio,
  acquirer_security: value => typeof value === 'string' && /^sm_[0-9a-f]{16}$/.test(value),
  accepted: value => typeof value === 'boolean',
});
function tradingResolutionBody(body) {
  const message = 'Invalid review resolution.';
  closedBody(body, ['values', 'rationale'], message);
  const values = Object.entries(closedBody(body.values, Object.keys(RESOLUTION_VALUES), message)).filter(([, value]) => value != null);
  if (!values.length || values.some(([key, value]) => !RESOLUTION_VALUES[key](value))) throw new ConnectionError(message);
  return { values: Object.fromEntries(values), rationale: tradingRationale(body.rationale) };
}
/** For the argument policy in ipc-policy.mjs, so both layers apply one set of rules. */
export const tradingValidators = Object.freeze({
  seasonId: tradingSeasonId, proposalId: tradingProposalId, itemId: tradingItemId, securityId: tradingSecurityId,
  ticker: tradingTicker, kind: tradingKind, day: tradingDay, instant: tradingInstant, page: tradingPage,
  previewQuery: tradingPreviewQuery, finalReturnQuery: tradingFinalReturnQuery,
  decisionBody: tradingDecisionBody, resolutionBody: tradingResolutionBody,
});

/** The bounded machine code of a refusal, or null. Nothing else in the body is ever returned. */
async function refusalCode(response) {
  try {
    if (Number(response.headers.get('content-length') ?? 0) > MAX_REFUSAL_BYTES) return null;
    const reader = response.body.getReader();
    const chunks = [];
    let size = 0;
    try {
      while (true) {
        const part = await reader.read();
        if (part.done) break;
        size += part.value.byteLength;
        if (size > MAX_REFUSAL_BYTES) return null;
        chunks.push(part.value);
      }
    } finally { await reader.cancel(); }
    const code = JSON.parse(Buffer.concat(chunks).toString('utf8'))?.code;
    return typeof code === 'string' && /^[a-z0-9_]{1,64}$/.test(code) ? code : null;
  } catch { return null; }
}

// Defense in depth before network serialization. There is intentionally no
// renderer plaintext input, generic JSON blob or locator. Protected native
// enrollment below has a separate closed metadata-only handoff.
function adminObject(value, keys) {
  if (!value || typeof value !== 'object' || Array.isArray(value) ||
      Object.keys(value).some(key => !keys.includes(key))) throw new ConnectionError('Invalid administration metadata.');
}
function adminChoice(value, choices) {
  if (!choices.includes(value)) throw new ConnectionError('Invalid administration metadata.');
}
function adminSpec(spec) {
  const providers = ['none', 'kubernetes', 'local_fixture', 'salad', 'ai_gateway', 'artifact_store'];
  const optional = ['endpoint', 'namespace', 'salad_organization', 'salad_project', 'country', 'cluster_identity', 'ca_digest', 'kubeconfig_secret_id', 'management_secret_id', 'gateway_secret_id', 'artifact_secret_id', 'image_digest', 'artifact_profile_digest', 'monitor_profile_digest'];
  if (spec?.kind === 'configuration') {
    adminObject(spec, ['kind', 'component', 'provider', 'deployment', ...optional, 'network_policy', 'custody_policy', 'data_policy', 'max_cpu', 'max_gpu', 'max_memory_mib', 'max_seconds', 'max_output_bytes']);
    adminChoice(spec.component, ['control_plane', 'execution_target', 'artifact_store', 'monitor', 'model_gateway']);
    if (spec.deployment !== undefined) adminChoice(spec.deployment, ['existing_local', 'remote_https', 'kubernetes_metadata']);
    if (spec.network_policy !== undefined) adminChoice(spec.network_policy, ['networkless', 'restricted_unverified', 'public_egress_unverified']);
    if (spec.custody_policy !== undefined) adminChoice(spec.custody_policy, ['quarantine_only']);
    if (spec.data_policy !== undefined) adminChoice(spec.data_policy, ['public_released_only']);
    for (const key of optional) {
      const value = spec[key];
      if (value === undefined || value === null) continue;
      if (key === 'endpoint') {
        normalizeEndpoint(value);
        if (spec.component !== 'control_plane') throw new ConnectionError('Invalid administration metadata.');
      } else if (typeof value !== 'string' || !(key.endsWith('_secret_id') ? /^admin_[a-f0-9]{32}$/ : ['namespace', 'salad_organization', 'salad_project'].includes(key) ? /^[a-z0-9][a-z0-9-]{0,62}$/ : key === 'country' ? /^[A-Z]{2}$/ : /^[a-f0-9]{64}$/).test(value)) {
        throw new ConnectionError('Invalid administration metadata.');
      }
    }
    for (const [key, min, max] of [['max_cpu', 1, 64], ['max_gpu', 0, 8], ['max_memory_mib', 128, 262144], ['max_seconds', 1, 86400], ['max_output_bytes', 0, 1073741824]]) {
      if (spec[key] !== undefined && (!Number.isSafeInteger(spec[key]) || spec[key] < min || spec[key] > max)) throw new ConnectionError('Invalid administration metadata.');
    }
  } else if (spec?.kind === 'secret') {
    adminObject(spec, ['kind', 'backend', 'purpose', 'provider', 'audience', 'expires_at']);
    adminChoice(spec.backend, ['fake', 'production_unavailable', 'os_keychain']);
    adminChoice(spec.purpose, ['salad_management', 'ai_gateway', 'kubeconfig', 'artifact_store', 'monitor']);
    adminChoice(spec.audience, ['server_proxy', 'gateway', 'operator', 'artifact_service', 'monitor']);
    adminExpiry(spec.expires_at);
  } else if (spec?.kind === 'delegation') {
    adminObject(spec, ['kind', 'subject_id', 'subject_role', 'target_id', 'provider', 'resource', 'actions', 'expires_at']);
    resourceId(spec.subject_id);
    if (typeof spec.target_id !== 'string' || !/^admin_[a-f0-9]{32}$/.test(spec.target_id)) throw new ConnectionError('Invalid administration metadata.');
    adminChoice(spec.subject_role, ['human', 'operator', 'agent', 'worker', 'proxy', 'monitor']);
    if (spec.resource !== undefined) adminChoice(spec.resource, ['configuration']);
    if (!Array.isArray(spec.actions) || spec.actions.length < 1 || spec.actions.length > 3 || new Set(spec.actions).size !== spec.actions.length) throw new ConnectionError('Invalid administration metadata.');
    for (const action of spec.actions) adminChoice(action, ['configuration.read', 'configuration.propose', 'readiness.read']);
    adminExpiry(spec.expires_at);
  } else throw new ConnectionError('Invalid administration metadata.');
  if (spec.provider !== undefined) adminChoice(spec.provider, providers);
}
function adminExpiry(value) {
  if (typeof value !== 'string' || value.length > 40 || !/^\d{4}-\d\d-\d\dT/.test(value) || !Number.isFinite(Date.parse(value))) throw new ConnectionError('Invalid administration metadata.');
}
function validateAdminCreate(body) {
  adminObject(body, ['expected_revision', 'spec']);
  if (body.expected_revision !== undefined && body.expected_revision !== 0) throw new ConnectionError('Invalid administration revision.');
  adminSpec(body.spec);
}
function validateAdminCommand(body) {
  adminObject(body, ['expected_revision', 'action', 'configuration', 'expires_at']);
  if (!Number.isSafeInteger(body.expected_revision) || body.expected_revision < 1) throw new ConnectionError('Invalid administration revision.');
  adminChoice(body.action, ['approve', 'reject', 'revoke', 'expire', 'delete', 'rotate', 'verify', 'enable', 'revise']);
  if (body.action === 'revise') {
    adminSpec(body.configuration);
    if (body.configuration.kind !== 'configuration') throw new ConnectionError('Invalid administration metadata.');
  } else if (body.configuration != null) throw new ConnectionError('Invalid administration metadata.');
  if (body.action === 'rotate') adminExpiry(body.expires_at);
  else if (body.expires_at != null) throw new ConnectionError('Invalid administration metadata.');
}

export class ControlConnection {
  #fetch;
  #active = null;
  #generation = 0;
  // Requests on one connection can settle out of order.  Only the newest
  // request may change the displayed health for that connection generation.
  #healthFreshness = 0;
  #pending = new Set();
  #secretController = null;
  #timeout;

  constructor(fetchImpl = globalThis.fetch, timeoutMs = 15000) {
    this.#fetch = fetchImpl;
    this.#timeout = timeoutMs;
  }

  disconnect() {
    this.#generation++;
    this.#healthFreshness = 0;
    for (const controller of this.#pending) controller.abort();
    this.#pending.clear();
    this.#active = null;
  }

  async connect({ id, name, endpoint, token }) {
    if (typeof id !== 'string' || !id || typeof name !== 'string' || !name.trim() || name.length > 200 ||
        !validControlToken(token)) {
      throw new ConnectionError('Invalid connection credentials.');
    }
    const origin = normalizeEndpoint(endpoint);
    this.disconnect();
    const generation = this.#generation;
    // Candidate credentials can authenticate only this endpoint. Failed connection
    // switches leave no active connection and cannot revive previous context.
    const candidate = { id, name, origin, token, generation };
    const identity = await this.#send(candidate, '/me');
    if (generation !== this.#generation) throw new ConnectionError('Connection changed.');
    if (typeof identity.principal_id !== 'string' || typeof identity.org_id !== 'string') {
      throw new ConnectionError('The endpoint did not return an authenticated identity.');
    }
    this.#active = { ...candidate, identity };
    return this.status();
  }

  captureOperationContext() {
    const active = this.#active;
    const generation = this.#generation;
    // Opaque guard: never return credentials or mutable connection internals.
    return () => active !== null && this.#active === active && this.#generation === generation;
  }

  status() {
    if (!this.#active) return null;
    const { id, name, origin, identity, health = 'online' } = this.#active;
    return { id, name, endpoint: origin, principalId: identity.principal_id, organizationId: identity.org_id,
      role: identity.role, kind: identity.kind ?? null, projectId: identity.project_id ?? null, expiresAt: identity.expires_at ?? null, health };
  }

  #setHealth(connection, freshness, health) {
    if (freshness !== null && this.#active === connection &&
        connection.generation === this.#generation && freshness === this.#healthFreshness) {
      connection.health = health;
    }
  }

  assertActive(expectedId) {
    if (!this.#active || typeof expectedId !== 'string' || this.#active.id !== expectedId) {
      throw new ConnectionError('Connection changed; this command belongs to another context.');
    }
  }

  // `trading` is set for Trading routes only. They answer 403, 404 and 409 as ordinary states
  // (no permission, not installed, not enabled), so they fail with a TradingFailure instead.
  async #send(connection, path, body, key, method = body === undefined ? 'GET' : 'POST', trading = null) {
    // `/me` authenticates a candidate before it becomes active, so it must not
    // affect the health of the currently selected connection.
    const healthFreshness = this.#active === connection ? ++this.#healthFreshness : null;
    const controller = new AbortController();
    this.#pending.add(controller);
    let timedOut = false;
    const timeoutMs = trading?.timeoutMs ?? this.#timeout;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
    try {
      const response = await this.#fetch(connection.origin + path, {
        method,
        headers: { Authorization: `Bearer ${connection.token}`,
          ...(body === undefined ? {} : { 'Content-Type': 'application/json', 'Idempotency-Key': key }),
          // The control plane refuses bare root-owner decisions; a desktop connected
          // with the owner credential labels them as owner-operated. A label only:
          // it grants nothing and is recorded on the decision. Other identities never send it.
          ...(body !== undefined && connection.identity?.kind === 'local_owner'
            ? { 'X-Tessera-Automation': OWNER_AUTOMATION_LABEL } : {}) },
        body: body === undefined ? undefined : JSON.stringify(body),
        redirect: 'error', signal: controller.signal,
      });
      if (connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      if (!response.ok) {
        // The web bridge marks a refusal by its own server: the control plane never saw the request.
        const sent = response.unsent !== true;
        const failure = trading ? new TradingFailure(response.status, await refusalCode(response), sent) : null;
        if (connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
        if (response.status === 401 || (response.status === 403 && !(failure && sent))) this.disconnect();
        // The control plane uses 503 while its store is not ready (including a
        // schema incompatibility).  A responding process is not consequently a
        // usable backend, so do not leave a prior "online" indication in place.
        if (response.status === 503) this.#setHealth(connection, healthFreshness, 'offline');
        if (failure) throw failure;
        // No response bodies in errors: servers may include sensitive source data.
        throw new ConnectionError(response.status === 503 ?
          'Control plane is unavailable or not ready (503). Check service readiness and schema compatibility, then reconnect.' :
          requestFailure(response.status));
      }
      const declaredSize = Number(response.headers.get('content-length') ?? 0);
      if (declaredSize > 4 * 1024 * 1024) throw new ConnectionError('Control response is too large.');
      const reader = response.body.getReader();
      const chunks = [];
      let size = 0;
      try {
        while (true) {
          const part = await reader.read();
          if (part.done) break;
          size += part.value.byteLength;
          if (size > 4 * 1024 * 1024) throw new ConnectionError('Control response is too large.');
          chunks.push(part.value);
        }
      } finally {
        await reader.cancel();
      }
      if (connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
      this.#setHealth(connection, healthFreshness, 'online');
      return payload;
    } catch (error) {
      if (error instanceof ConnectionError || error instanceof TradingFailure) throw error;
      this.#setHealth(connection, healthFreshness, 'offline');
      // No usable reply. A decision may still have been recorded, so it counts as sent.
      if (trading && connection.generation === this.#generation) throw new TradingFailure(null, null, true);
      if (body !== undefined) {
        throw new ConnectionError('Command outcome is unknown. Reconnect to this connection and inspect its history before retrying.');
      }
      throw new ConnectionError(timedOut ?
        `Control plane unavailable: no response within ${timeoutMs / 1000} seconds. Check that the service is running and reachable, then retry.` :
        'Control plane unavailable. Check that the service is running and the endpoint is reachable, then retry.');
    } finally {
      clearTimeout(timer);
      this.#pending.delete(controller);
    }
  }

  #request(path, body, key) {
    if (!this.#active) throw new ConnectionError('Select an authenticated connection first.');
    if (body !== undefined && (typeof key !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(key))) {
      throw new ConnectionError('An explicit command identifier is required.');
    }
    return this.#send(this.#active, path, body, key);
  }
  #put(path, body, key) {
    if (!this.#active) throw new ConnectionError('Select an authenticated connection first.');
    if (typeof key !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(key)) {
      throw new ConnectionError('An explicit command identifier is required.');
    }
    return this.#send(this.#active, path, body, key, 'PUT');
  }

  /** Resolves to { ok: true, value } or { ok: false, status, code, sent }; `status` is null when
   * no usable reply arrived. Invalid input and a changed connection still throw. */
  async #trading(path, body, key, timeoutMs) {
    if (!this.#active) throw new ConnectionError('Select an authenticated connection first.');
    if (body !== undefined && (typeof key !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(key))) {
      throw new ConnectionError('An explicit command identifier is required.');
    }
    try {
      return { ok: true, value: await this.#send(this.#active, path, body, key, undefined, { timeoutMs }) };
    } catch (error) {
      if (error instanceof TradingFailure) return error.result;
      throw error;
    }
  }
  #tradingRead(path, timeoutMs) { return this.#trading(path, undefined, undefined, timeoutMs); }
  #tradingDecide(path, body, key, timeoutMs) { return this.#trading(path, body, key, timeoutMs); }

  projects(page) { return this.#request(`/projects?${pageQuery(page)}`); }
  // Main-process capability only. Never expose this object or its issue method via IPC.
  async prepareControlIssuance(projectId, contextCurrent = () => {}) {
    resourceId(projectId);
    const connection = this.#active;
    if (!connection) throw new ConnectionError('Select an authenticated root connection first.');
    const current = () => {
      if (this.#active !== connection || connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      contextCurrent();
    };
    const refresh = async () => {
      current();
      const identity = await this.#send(connection, '/me');
      current();
      if (identity.role !== 'human' || identity.kind !== 'local_owner' || identity.parent_id !== null ||
          identity.audience !== 'control' || identity.revoked_at !== null ||
          identity.principal_id !== connection.identity.principal_id ||
          identity.credential_id !== connection.identity.credential_id ||
          identity.org_id !== connection.identity.org_id ||
          typeof identity.credential_id !== 'string' || typeof identity.org_id !== 'string') {
        throw new ConnectionError('Credential issuance requires the current root local-owner identity.');
      }
      return identity;
    };
    const identity = await refresh();
    return Object.freeze({
      binding: Object.freeze({ origin: connection.origin, principal_id: identity.principal_id,
        credential_id: identity.credential_id, org_id: identity.org_id, project_id: projectId }),
      current,
      issue: async ({ token, expires_at, key }) => {
        await refresh();
        const expiry = Date.parse(expires_at);
        if (!validControlToken(token) || !Number.isFinite(expiry) || expiry <= Date.now() ||
            expiry > Date.now() + 24 * 60 * 60 * 1000 || typeof key !== 'string' || !/^[a-zA-Z0-9_-]{1,128}$/.test(key)) {
          throw new ConnectionError('Invalid bounded credential issuance request.');
        }
        current();
        const response = await this.#send(connection, '/credentials',
          { token, kind: 'agent', audience: 'control', project_id: projectId, expires_at }, key);
        current();
        if (response.kind !== 'agent' || response.role !== 'agent' || response.audience !== 'control' || response.project_id !== projectId ||
            response.org_id !== identity.org_id || response.revoked_at !== null || Date.parse(response.expires_at) !== expiry ||
            response.parent_id !== identity.credential_id || typeof response.credential_id !== 'string' ||
            typeof response.principal_id !== 'string') throw new ConnectionError('Issued credential metadata mismatch; retain the private intent.');
        return { credential_id: response.credential_id, principal_id: response.principal_id,
          project_id: projectId, expires_at: response.expires_at, kind: 'agent', audience: 'control' };
      },
    });
  }
  recovery() { return this.#request('/recovery'); }
  adminWorkspace(projectId, page) { return this.#request(`/admin/projects/${resourceId(projectId)}/records?${interactionPageQuery(page)}`); }
  cancelProtectedSecrets() { this.#secretController?.abort(); }
  async protectedSecret(request, helper, contextCurrent) {
    const connection = this.#active;
    if (!connection || !['127.0.0.1', 'localhost', '[::1]'].includes(new URL(connection.origin).hostname)) throw new ConnectionError('Protected enrollment requires a same-host native control database; remote handoff is unavailable.');
    const controller = new AbortController();
    this.#secretController = controller;
    this.#pending.add(controller);
    const current = () => {
      if (controller.signal.aborted || this.#active !== connection || connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      contextCurrent();
    };
    try {
      current();
      // The server-minted one-use approval ID must also exist in the helper's
      // database. Loopback alone is insufficient proof (including SSH tunnels).
      const metadata = await this.#request(`/admin/projects/${resourceId(request.project_id)}/records/${resourceId(request.record_id)}/enrollment`);
      current();
      if (metadata.revision !== request.expected_revision || metadata.enrollment_id !== request.enrollment_id || metadata.spec?.backend !== 'os_keychain') throw new ConnectionError('Stale protected enrollment metadata.');
      const result = await helper({ token: connection.token, request, signal: controller.signal, current });
      current();
      return result;
    } finally { controller.abort(); this.#pending.delete(controller); if (this.#secretController === controller) this.#secretController = null; }
  }
  adminCreate(projectId, body, key) { validateAdminCreate(body); return this.#request(`/admin/projects/${resourceId(projectId)}/records`, body, key); }
  adminCommand(projectId, recordId, body, key) { validateAdminCommand(body); return this.#request(`/admin/projects/${resourceId(projectId)}/records/${resourceId(recordId)}/commands`, body, key); }
  listModules() { return this.#request('/modules'); }
  moduleStatus(moduleId) { return this.#request(`/modules/${moduleResourceId(moduleId)}`); }
  listModuleProposals(status) {
    if (status != null && !['proposed', 'approved', 'rejected'].includes(status)) {
      throw new ConnectionError('Invalid module proposal status.');
    }
    const query = status ? `?status=${encodeURIComponent(status)}` : '';
    return this.#request(`/modules/proposals${query}`);
  }
  proposeModuleEnable(moduleId, body, key) {
    return this.#request(`/modules/${moduleResourceId(moduleId)}/enable`, {
      config: moduleConfig(body?.config), expected_revision: body?.expected_revision ?? null,
    }, key);
  }
  proposeModuleConfigure(moduleId, body, key) {
    if (!body || body.config == null) throw new ConnectionError('Module config is required.');
    return this.#request(`/modules/${moduleResourceId(moduleId)}/configure`, {
      config: moduleConfig(body.config), expected_revision: body?.expected_revision ?? null,
    }, key);
  }
  proposeModuleDisable(moduleId, body, key) {
    return this.#request(`/modules/${moduleResourceId(moduleId)}/disable`, {
      expected_revision: body?.expected_revision ?? null,
    }, key);
  }
  approveModuleProposal(proposalId, body, key) {
    return this.#request(`/modules/proposals/${moduleProposalId(proposalId)}/approve`, moduleDecisionBody(body), key);
  }
  rejectModuleProposal(proposalId, body, key) {
    return this.#request(`/modules/proposals/${moduleProposalId(proposalId)}/reject`, moduleDecisionBody(body), key);
  }
  // Governed plan and gate experiments (ADR 0194); run experiments keep experiments().
  listExperimentDefinitions(kind) {
    if (kind != null && !['plan', 'gate'].includes(kind)) {
      throw new ConnectionError('Invalid experiment kind.');
    }
    return this.#request(`/experiment-definitions${kind ? `?kind=${kind}` : ''}`);
  }
  experimentDefinition(experimentId) {
    return this.#request(`/experiment-definitions/${experimentDefinitionId(experimentId)}`);
  }
  lockExperimentVersion(versionId, body, key) {
    return this.#request(`/experiment-definitions/versions/${experimentVersionId(versionId)}/lock`, experimentDecisionBody(body), key);
  }
  rejectExperimentVersion(versionId, body, key) {
    const payload = experimentDecisionBody(body);
    delete payload.accept_impact;
    return this.#request(`/experiment-definitions/versions/${experimentVersionId(versionId)}/reject`, payload, key);
  }
  adminAudit(projectId, after = 0) {
    if (!Number.isSafeInteger(after) || after < 0) throw new ConnectionError('Invalid audit cursor.');
    return this.#request(`/admin/projects/${resourceId(projectId)}/audit?after=${after}&limit=100`);
  }
  autonomySessions(taskId) { return this.#request(`/tasks/${resourceId(taskId)}/autonomy-sessions`); }
  remoteExecutions(taskId) { return this.#request(`/tasks/${resourceId(taskId)}/remote-executions`); }
  remoteExecution(routeId) { return this.#request(`/remote-executions/${resourceId(routeId)}`); }
  remoteExecutionCommand(routeId, body, key) { return this.#request(`/remote-executions/${resourceId(routeId)}/commands`, body, key); }
  tasks(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/tasks?${pageQuery(page)}`); }
  workers(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/workers?${pageQuery(page)}`); }
  threads(projectId, page) { return this.#request(`/interaction/projects/${resourceId(projectId)}/threads?${interactionPageQuery(page)}`); }
  messages(threadId, page) { return this.#request(`/interaction/threads/${resourceId(threadId)}/messages?${interactionPageQuery(page)}`); }
  decisions(projectId, page) {
    return this.#request(`/interaction/projects/${resourceId(projectId)}/decisions?${interactionPageQuery(page)}&status=pending`);
  }
  programContext(studyId) { return this.#request(`/interaction/studies/${resourceId(studyId)}/program-context`); }
  astraConversation(projectId, page) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/conversation?${interactionPageQuery(page)}`);
  }
  astraProposals(projectId, page) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/proposals?${interactionPageQuery(page)}`);
  }
  coordinatorConsumerStatus(projectId) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/consumer-status`);
  }
  requestCoordinatorTurn(projectId, body, key) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/turns`, body, key);
  }
  explainStatusTurns(projectId, page) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/explain-status-turns?${interactionPageQuery(page)}`);
  }
  requestExplainStatusTurn(projectId, body, key) {
    return this.#request(`/astra/projects/${resourceId(projectId)}/explain-status-turns`, body, key);
  }
  registerProposalDesign(proposalId, body, key) {
    return this.#request(`/astra/proposals/${resourceId(proposalId)}/register-design`, body, key);
  }
  experiments(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/experiments?${pageQuery(page)}`); }
  remoteWorkflows(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/remote-workflows?${pageQuery(page)}`); }
  remoteWorkflow(operationIdValue) { return this.#request(`/remote-workflows/${operationId(operationIdValue)}`); }
  executionGrant(grantId) { return this.#request(`/execution-grants/${resourceId(grantId)}`); }
  revokeExecutionGrant(grantId, body, key) { return this.#request(`/execution-grants/${resourceId(grantId)}/revoke`, body, key); }
  experiment(experimentId) { return this.#request(`/experiments/${resourceId(experimentId)}`); }
  experimentExport(experimentId) { return this.#request(`/experiments/${resourceId(experimentId)}/export`); }
  createExperiment(projectId, body, key) { return this.#request(`/projects/${resourceId(projectId)}/experiments`, body, key); }
  reviseExperiment(experimentId, body, key) { return this.#request(`/experiments/${resourceId(experimentId)}/designs`, body, key); }
  admitExperimentAttempt(variantId, body, key) { return this.#request(`/experiment-variants/${resourceId(variantId)}/admitted-attempts`, body, key); }
  dispatchAdmittedAttempt(attemptId, body, key) { return this.#request(`/experiment-admitted-attempts/${resourceId(attemptId)}/dispatch`, body, key); }
  resolveAdmittedAttempt(attemptId, body, key) { return this.#request(`/experiment-admitted-attempts/${resourceId(attemptId)}/resolve`, body, key); }
  linkAttemptArtifacts(attemptId, body, key) { return this.#request(`/experiment-attempts/${resourceId(attemptId)}/artifacts`, body, key); }
  recordMeasurement(attemptId, body, key) { return this.#request(`/experiment-attempts/${resourceId(attemptId)}/measurements`, body, key); }
  createConclusion(experimentId, body, key) { return this.#request(`/experiments/${resourceId(experimentId)}/conclusions`, body, key); }
  updateConclusion(conclusionId, body, key) { return this.#put(`/conclusions/${resourceId(conclusionId)}`, body, key); }
  reviewConclusion(conclusionId, body, key) { return this.#request(`/conclusions/${resourceId(conclusionId)}/review`, body, key); }
  amendConclusion(conclusionId, body, key) { return this.#request(`/conclusions/${resourceId(conclusionId)}/amendments`, body, key); }
  artifacts(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/artifacts?${pageQuery(page)}`); }
  artifactManifests(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/artifact-manifests?${pageQuery(page)}`); }
  artifactDispositions(manifestId, page) { return this.#request(`/artifact-manifests/${resourceId(manifestId)}/dispositions?${pageQuery(page)}`); }
  recordArtifactDisposition(manifestId, body, key) {
    if (!this.#active) throw new ConnectionError('Select an authenticated connection first.');
    if (this.#active.identity.role !== 'human') throw new ConnectionError('Human artifact disposition is required.');
    if (!body || typeof body !== 'object' || Array.isArray(body) ||
        Object.keys(body).length !== 4 || !['expected_manifest_digest', 'expected_revision', 'disposition', 'rationale'].every(field => Object.hasOwn(body, field)) ||
        typeof body.expected_manifest_digest !== 'string' || !/^[0-9a-f]{64}$/.test(body.expected_manifest_digest) || !Number.isSafeInteger(body.expected_revision) || body.expected_revision < 0 ||
        body.disposition !== 'retain_quarantined' || typeof body.rationale !== 'string' || !body.rationale.trim() || body.rationale.length > 8000) {
      throw new ConnectionError('Invalid human quarantine-retention review.');
    }
    return this.#request(`/artifact-manifests/${resourceId(manifestId)}/dispositions`, body, key);
  }
  recordArtifactCustodyRelease(manifestId, body, key) {
    return this.#request(`/artifact-manifests/${resourceId(manifestId)}/custody-releases`, body, key);
  }
  releasedArtifactManifest(manifestId) { return this.#request(`/artifact-manifests/${resourceId(manifestId)}/released`); }
  artifactPreview(manifestId, artifactId, maxBytes = 4096) {
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 1 || maxBytes > 64 * 1024) throw new ConnectionError('Invalid artifact preview byte limit.');
    return this.#request(`/artifact-manifests/${resourceId(manifestId)}/artifacts/${resourceId(artifactId)}/preview?max_bytes=${maxBytes}`);
  }
  async retrieveReleasedArtifact(manifestId, artifactId) {
    const connection = this.#active;
    if (!connection) throw new ConnectionError('Select an authenticated connection first.');
    const path = `/artifact-manifests/${resourceId(manifestId)}/artifacts/${resourceId(artifactId)}/content`;
    const freshness = ++this.#healthFreshness;
    const controller = new AbortController();
    this.#pending.add(controller);
    const timer = setTimeout(() => controller.abort(), this.#timeout);
    try {
      const response = await this.#fetch(connection.origin + path, { method: 'GET',
        headers: { Authorization: `Bearer ${connection.token}` }, redirect: 'error', signal: controller.signal });
      if (connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) this.disconnect();
        throw new ConnectionError(requestFailure(response.status));
      }
      const declaredSize = Number(response.headers.get('content-length') ?? 0);
      if (declaredSize > 64 * 1024 * 1024) throw new ConnectionError('Artifact retrieval is too large.');
      const reader = response.body.getReader(); const chunks = []; let size = 0;
      try {
        while (true) {
          const part = await reader.read(); if (part.done) break;
          size += part.value.byteLength;
          if (size > 64 * 1024 * 1024) throw new ConnectionError('Artifact retrieval is too large.');
          chunks.push(part.value);
        }
      } finally { await reader.cancel(); }
      const bytes = Buffer.concat(chunks);
      if (connection.generation !== this.#generation) throw new ConnectionError('Connection changed.');
      this.#setHealth(connection, freshness, 'online');
      return { content: bytes, sha256: response.headers.get('x-tessera-artifact-sha256') };
    } catch (error) {
      if (error instanceof ConnectionError) throw error;
      this.#setHealth(connection, freshness, 'offline');
      throw new ConnectionError('Artifact retrieval is unavailable. Reconnect and inspect its released manifest before retrying.');
    } finally {
      clearTimeout(timer); this.#pending.delete(controller);
    }
  }
  exportReproductionBundle(manifestId, body, key) {
    return this.#request(`/artifact-manifests/${resourceId(manifestId)}/reproduction-bundles`, body, key);
  }
  reproductionBundle(bundleId) { return this.#request(`/reproduction-bundles/${resourceId(bundleId)}`); }
  recoveryReconciliations(grantId) {
    return this.#request(`/execution-grants/${resourceId(grantId)}/recovery-reconciliations`);
  }
  reconcileLostWorkerOperation(grantId, body, key) {
    return this.#request(`/execution-grants/${resourceId(grantId)}/recovery-reconciliations`, body, key);
  }
  studies(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/studies?${pageQuery(page)}`); }
  study(studyId) { return this.#request(`/studies/${resourceId(studyId)}`); }
  studyExport(studyId) { return this.#request(`/studies/${resourceId(studyId)}/export`); }
  createStudy(projectId, body, key) { return this.#request(`/projects/${resourceId(projectId)}/studies`, body, key); }
  registerVariant(studyId, body, key) { return this.#request(`/studies/${resourceId(studyId)}/variants`, body, key); }
  recordVariant(variantId, body, key) { return this.#request(`/variants/${resourceId(variantId)}/record`, body, key); }
  closeStudy(studyId, body, key) { return this.#request(`/studies/${resourceId(studyId)}/close`, body, key); }
  createSource(studyId, body, key) { return this.#request(`/studies/${resourceId(studyId)}/sources`, body, key); }
  assessSource(sourceId, body, key) { return this.#request(`/sources/${resourceId(sourceId)}/assess`, body, key); }
  correctSource(sourceId, body, key) { return this.#request(`/sources/${resourceId(sourceId)}/correct`, body, key); }
  createFinding(studyId, body, key) { return this.#request(`/studies/${resourceId(studyId)}/findings`, body, key); }
  acceptFinding(findingId, body, key) { return this.#request(`/findings/${resourceId(findingId)}/accept`, body, key); }
  reaffirmFinding(findingId, body, key) { return this.#request(`/findings/${resourceId(findingId)}/reaffirm`, body, key); }
  retractFinding(findingId, body, key) { return this.#request(`/findings/${resourceId(findingId)}/retract`, body, key); }
  reviseFinding(findingId, body, key) { return this.#request(`/findings/${resourceId(findingId)}/revise`, body, key); }
  revisions(taskId, page) { return this.#request(`/tasks/${resourceId(taskId)}/revisions?${pageQuery(page)}`); }
  taskPlan(taskId, planDigest) {
    if (typeof planDigest !== 'string' || !/^[0-9a-f]{64}$/.test(planDigest)) {
      throw new ConnectionError('Invalid plan digest.');
    }
    return this.#request(`/tasks/${resourceId(taskId)}/plans/${planDigest}`);
  }
  reviseTaskPlan(taskId, body, key) { return this.#put(`/tasks/${resourceId(taskId)}/plan`, body, key); }
  labbook(projectId, after = 0) {
    if (!Number.isSafeInteger(after) || after < 0) throw new ConnectionError('Invalid event cursor.');
    return this.#request(`/projects/${resourceId(projectId)}/labbook?after=${after}&limit=200`);
  }
  createProject(body, key) { return this.#request('/projects', body, key); }
  createTask(projectId, body, key) { return this.#request(`/projects/${resourceId(projectId)}/tasks`, body, key); }
  createThread(body, key) { return this.#request('/interaction/threads', body, key); }
  sendMessage(body, key) { return this.#request('/interaction/messages', body, key); }
  harnessSessionBinding(bindingId) {
    return this.#request(`/interaction/harness-session-bindings/${resourceId(bindingId)}`);
  }
  enqueueHarnessDelivery(body, key) { return this.#request('/interaction/deliveries', body, key); }
  cancelHarnessDelivery(deliveryId, body, key) {
    return this.#request(`/interaction/deliveries/${resourceId(deliveryId)}/cancel`, body, key);
  }
  resolveDecision(body, key) { return this.#request('/interaction/decisions/resolve', body, key); }
  createDecision(body, key) { return this.#request('/interaction/decisions', body, key); }
  approve(taskId, body, key) { return this.#request(`/tasks/${resourceId(taskId)}/approve`, body, key); }
  campaigns(projectId, page) { return this.#request(`/projects/${resourceId(projectId)}/campaigns?${pageQuery(page)}`); }
  campaign(campaignId) { return this.#request(`/campaigns/${resourceId(campaignId)}`); }
  campaignResultsDigest(campaignId) { return this.#request(`/campaigns/${resourceId(campaignId)}/results-digest`); }
  campaignWaveDigest(projectId, label, { offset = 0, limit = 64 } = {}) {
    // The server's wave page is bounded at 64 campaigns.
    if (limit > 64) throw new ConnectionError('Invalid page bounds.');
    return this.#request(`/projects/${resourceId(projectId)}/campaign-waves/${waveLabel(label)}/results-digest?${pageQuery({ offset, limit })}`);
  }
  approveCampaign(campaignId, body, key) { return this.#request(`/campaigns/${resourceId(campaignId)}/approve`, campaignApprovalBody(body), key); }
  // The control plane has no separate reject route: rejecting a campaign that was never
  // approved is its cancel command. The revision fences it, because an approval advances the
  // revision; the recorded reason says it was a rejection.
  rejectCampaign(campaignId, body, key) { return this.#request(`/campaigns/${resourceId(campaignId)}/cancel`, campaignCancelBody(body, 'Rejected: '), key); }
  cancelCampaign(campaignId, body, key) { return this.#request(`/campaigns/${resourceId(campaignId)}/cancel`, campaignCancelBody(body), key); }
  approvalDelegations(projectId, { status = null, offset, limit } = {}) {
    if (status !== null && !['active', 'revoked'].includes(status)) throw new ConnectionError('Invalid delegation status.');
    return this.#request(`/projects/${resourceId(projectId)}/approval-delegations?${pageQuery({ offset, limit })}${status ? `&status=${status}` : ''}`);
  }
  createApprovalDelegation(projectId, body, key) { return this.#request(`/projects/${resourceId(projectId)}/approval-delegations`, delegationBody(body), key); }
  revokeApprovalDelegation(delegationId, body, key) {
    closedBody(body, ['expected_revision'], 'Invalid delegation revocation.');
    return this.#request(`/approval-delegations/${resourceId(delegationId)}/revoke`, { expected_revision: expectedRevision(body.expected_revision) }, key);
  }
  unattendedAuthority(projectId) { return this.#request(`/projects/${resourceId(projectId)}/unattended-authority`); }
  pendingCampaigns(delegationId, page) { return this.#request(`/approval-delegations/${resourceId(delegationId)}/pending-campaigns?${pageQuery(page)}`); }
  hostedAgents(projectId) { return this.#request(`/projects/${resourceId(projectId)}/agents`); }
  hostedAgent(projectId, agent) { return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}`); }
  agentQuestions(projectId) { return this.#request(`/projects/${resourceId(projectId)}/agent-questions`); }
  answerAgentQuestion(projectId, runId, questionId, body, key) {
    closedBody(body, ['answer'], 'Invalid agent answer.');
    return this.#request(`/projects/${resourceId(projectId)}/agent-runs/${agentRunId(runId)}/questions/${agentRunId(questionId)}/answer`,
      { answer: boundedText(body.answer, 8000, 'An answer of at most 8000 characters is required.') }, key);
  }
  sayToAgent(projectId, agent, body, key) {
    closedBody(body, ['text'], 'Invalid agent message.');
    return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}/messages`,
      { text: boundedText(body.text, 8000, 'A message of at most 8000 characters is required.') }, key);
  }
  pauseAgent(projectId, agent, body, key) { return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}/pause`, agentReasonBody(body), key); }
  resumeAgent(projectId, agent, body, key) { return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}/resume`, agentReasonBody(body), key); }
  stopAgent(projectId, agent, body, key) { return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}/stop`, agentReasonBody(body), key); }
  agentLog(projectId, agent, { after = 0, runId = null, limit = 200 } = {}) {
    boundedInteger(after, 0, Number.MAX_SAFE_INTEGER, 'Invalid log cursor.');
    boundedInteger(limit, 1, 200, 'Invalid page bounds.');
    return this.#request(`/projects/${resourceId(projectId)}/agents/${agentName(agent)}/log?after=${after}&limit=${limit}${runId === null ? '' : `&run_id=${agentRunId(runId)}`}`);
  }
  // Trading: research and paper only. Overview, preview and inspection reads.
  tradingSummary() { return this.#tradingRead('/trading/summary'); }
  tradingPreview(query) { return this.#tradingRead(`/trading/preview${tradingQuery(tradingPreviewQuery(query))}`); }
  tradingInspectDiagnosticsPrereg(page) { return this.#tradingRead(`/trading/inspect/diagnostics/prereg${tradingQuery(tradingPage(page))}`); }
  tradingInspectDiagnosticsTimingIc(page) { return this.#tradingRead(`/trading/inspect/diagnostics/timing-ic${tradingQuery(tradingPage(page))}`); }
  tradingInspectDiagnosticsPersistence(page) { return this.#tradingRead(`/trading/inspect/diagnostics/persistence${tradingQuery(tradingPage(page))}`); }
  tradingInspectEvaluation(page) { return this.#tradingRead(`/trading/inspect/evaluation${tradingQuery(tradingPage(page))}`); }
  tradingInspectStress(page) { return this.#tradingRead(`/trading/inspect/stress${tradingQuery(tradingPage(page))}`); }
  tradingInspectParity(page) { return this.#tradingRead(`/trading/inspect/parity${tradingQuery(tradingPage(page))}`); }
  tradingInspectShiftbench(page) { return this.#tradingRead(`/trading/inspect/shiftbench${tradingQuery(tradingPage(page))}`); }
  tradingInspectTournamentSeasons(page) { return this.#tradingRead(`/trading/inspect/tournament/seasons${tradingQuery(tradingPage(page))}`); }
  tradingInspectTournamentRankings(seasonId, page) {
    return this.#tradingRead(`/trading/inspect/tournament/seasons/${tradingSeasonId(seasonId)}${tradingQuery(tradingPage(page))}`);
  }
  // Trading data reads. Status, policies and proposals take no `as_of`: the control plane has no
  // dated view of them and would silently answer with the current one.
  tradingSecmasterStatus() { return this.#tradingRead('/trading/data/secmaster/status'); }
  tradingSecmasterAudit(asOf) { return this.#tradingRead(`/trading/data/secmaster/audit${tradingQuery({ as_of: given(asOf, tradingInstant) })}`); }
  tradingSecmasterReview(asOf) { return this.#tradingRead(`/trading/data/secmaster/review${tradingQuery({ as_of: given(asOf, tradingInstant) })}`); }
  tradingSecmasterPolicies() { return this.#tradingRead('/trading/data/secmaster/policies'); }
  tradingSecmasterProposals(kind) { return this.#tradingRead(`/trading/data/secmaster/proposals${tradingQuery({ kind: given(kind, tradingKind) })}`); }
  tradingSecmasterProposal(proposalId) { return this.#tradingRead(`/trading/data/secmaster/proposals/${tradingProposalId(proposalId)}`); }
  tradingSecmasterUniverse(on, asOf) {
    return this.#tradingRead(`/trading/data/secmaster/universe${tradingQuery({ on: tradingDay(on), as_of: given(asOf, tradingInstant) })}`);
  }
  tradingSecmasterResolve(ticker, on, asOf) {
    return this.#tradingRead(`/trading/data/secmaster/resolve${tradingQuery({ ticker: tradingTicker(ticker), on: tradingDay(on), as_of: given(asOf, tradingInstant) })}`);
  }
  tradingSecmasterSecurity(securityId, asOf) {
    return this.#tradingRead(`/trading/data/secmaster/securities/${tradingSecurityId(securityId)}${tradingQuery({ as_of: given(asOf, tradingInstant) })}`);
  }
  tradingSecmasterFinalReturn(securityId, query) {
    return this.#tradingRead(`/trading/data/secmaster/securities/${tradingSecurityId(securityId)}/final-return${tradingQuery(tradingFinalReturnQuery(query))}`);
  }
  // Hashes the whole archive on the server.
  tradingArchiveStatus() { return this.#tradingRead('/trading/data/historicaldata/archive-status', SLOW_TRADING_TIMEOUT_MS); }
  // Trading data decisions. The control plane accepts them from the instance owner only.
  tradingRunBuild(proposalId, body, key) {
    return this.#tradingDecide(`/trading/data/secmaster/builds/${tradingProposalId(proposalId)}/run`, tradingDecisionBody(body), key, SLOW_TRADING_TIMEOUT_MS);
  }
  tradingApprovePolicy(proposalId, body, key) {
    return this.#tradingDecide(`/trading/data/secmaster/policies/${tradingProposalId(proposalId)}/approve`, tradingDecisionBody(body), key);
  }
  tradingResolveReviewItem(itemId, body, key) {
    return this.#tradingDecide(`/trading/data/secmaster/review/${tradingItemId(itemId)}/resolve`, tradingResolutionBody(body), key);
  }
  tradingApproveResolution(proposalId, body, key) {
    return this.#tradingDecide(`/trading/data/secmaster/resolutions/${tradingProposalId(proposalId)}/approve`, tradingDecisionBody(body), key);
  }
  tradingRejectProposal(proposalId, body, key) {
    return this.#tradingDecide(`/trading/data/secmaster/proposals/${tradingProposalId(proposalId)}/reject`, tradingDecisionBody(body), key);
  }
  operatorHealth() { return this.#request('/operator/health'); }
  commandId() { return randomUUID(); }
}

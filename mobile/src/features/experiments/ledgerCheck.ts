import { isDigest, isIdentifier, isText } from '../../core/format';

/** Port of completeExperimentLedger in desktop/renderer.mjs. A ledger that is partial or
 * inconsistent is refused as a whole rather than shown as if it were complete. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Loose = any;
function isOperationId(value: Loose): boolean { return typeof value === 'string' && /^[0-9a-f]{32}$/.test(value); }
function isPositiveInteger(value: Loose): boolean { return Number.isSafeInteger(value) && value >= 1; }
function isRecordedText(value: Loose): boolean { return value === null || isText(value); }
const artifactCustodyStates = new Set<Loose>([
  'active', 'tombstoned', 'delete_intent', 'degraded', 'deleted',
  'retention_metadata_missing', 'legacy_unplaced',
]);
function sameValue(left: Loose, right: Loose): boolean {
  if (left === right) return true;
  if (!left || !right || typeof left !== 'object' || typeof right !== 'object') return false;
  const leftKeys = Object.keys(left).sort(); const rightKeys = Object.keys(right).sort();
  return leftKeys.length === rightKeys.length && leftKeys.every((key: Loose, index: Loose) => key === rightKeys[index] && sameValue(left[key], right[key]));
}
function uniqueRecords(records: Loose, field: Loose = 'id', valid: Loose = isIdentifier): boolean {
  const values = records.map((record: Loose) => record?.[field]);
  return values.every(valid) && new Set(values).size === values.length;
}
function sameRecordSets(left: Loose, right: Loose, field: Loose = 'id'): boolean {
  if (left.length !== right.length || !uniqueRecords(left, field) || !uniqueRecords(right, field)) return false;
  const byId = new Map<Loose, Loose>(right.map((record: Loose) => [record[field], record]));
  return left.every((record: Loose) => sameValue(record, byId.get(record[field])));
}
function validRegisteredVariant(variant: Loose, experimentId: Loose, designRevision: Loose): boolean {
  return variant && isIdentifier(variant.id) && variant.experiment_id === experimentId &&
    variant.design_revision === designRevision && ['baseline', 'intervention'].includes(variant.kind) &&
    isText(variant.name) && isDigest(variant.method_digest) && isDigest(variant.input_digest) &&
    variant.metadata && typeof variant.metadata === 'object' && !Array.isArray(variant.metadata) &&
    ((variant.execution_task_id === null && variant.execution_plan_digest === null) ||
      (isIdentifier(variant.execution_task_id) && isDigest(variant.execution_plan_digest)));
}
function validDesign(design: Loose, experimentId: Loose): boolean {
  return design && design.experiment_id === experimentId && isPositiveInteger(design.revision) &&
    isRecordedText(design.goal) && isRecordedText(design.success_criterion) && isText(design.protocol) &&
    Array.isArray(design.variants) && design.variants.length === 2 && uniqueRecords(design.variants) &&
    new Set(design.variants.map((variant: Loose) => variant.kind)).size === 2 &&
    design.variants.every((variant: Loose) => validRegisteredVariant(variant, experimentId, design.revision));
}
const admittedAttemptStates = new Set<Loose>([
  'admitted', 'preparing', 'running', 'unknown', 'interrupted', 'restart_pending',
  'succeeded', 'failed', 'cancelled',
]);
const admittedAttemptOutcomes = new Set<Loose>(['succeeded', 'failed', 'cancelled', 'unknown']);
const admittedOperationalStates = new Set<Loose>([
  'admitted', 'preparing', 'running', 'unknown', 'interrupted', 'restart_pending', 'legacy_unverified',
]);
const operationObservedStates = new Set<Loose>(['unknown', 'running', 'exited']);
function validAdmittedAttemptHistory(history: Loose, attempt: Loose, operationalState: Loose): boolean {
  if (!Array.isArray(history) || !history.length || history.length > 1000) return false;
  if (!history.every((entry: Loose, index: Loose) => entry && entry.attempt_id === attempt.id &&
    entry.sequence === index + 1 && admittedAttemptStates.has(entry.state) &&
    (entry.observed_state === null || operationObservedStates.has(entry.observed_state)) &&
    (entry.reason === null || isText(entry.reason)) &&
    (entry.operation_id === null || entry.operation_id === attempt.operation_id) &&
    isText(entry.recorded_at) && isIdentifier(entry.actor_principal_id)) || history[0].state !== 'admitted') return false;
  // Human resolutions share the append-only history, but do not advance the v33
  // operational projection. Migration deliberately leaves that projection unknown.
  if (operationalState === 'legacy_unverified') return true;
  const operationalHistory = attempt.operational_state === undefined ? history : history.filter((entry: Loose) =>
    !(attempt.outcome !== null && entry.observed_state === null && entry.state === attempt.outcome &&
      entry.actor_principal_id === attempt.resolved_by_principal_id && entry.reason === attempt.reason));
  return operationalHistory.length > 0 && operationalHistory[operationalHistory.length - 1].state === operationalState;
}
function validAdmittedAttempt(attempt: Loose, experimentId: Loose, variants: Loose, operations: Loose): boolean {
  if (!attempt || !isIdentifier(attempt.id) || attempt.experiment_id !== experimentId ||
      !isPositiveInteger(attempt.design_revision) || !isIdentifier(attempt.variant_id) ||
      !isIdentifier(attempt.task_id) || !isDigest(attempt.plan_digest) || !isIdentifier(attempt.grant_id) ||
      !admittedAttemptStates.has(attempt.state) || !isPositiveInteger(attempt.revision) ||
      !isText(attempt.created_at) || !isText(attempt.updated_at) || !isIdentifier(attempt.created_by_principal_id) ||
      (attempt.resolved_by_principal_id !== null && !isIdentifier(attempt.resolved_by_principal_id)) ||
      (attempt.operation_id !== null && !isOperationId(attempt.operation_id)) ||
      (attempt.package_digest !== null && !isDigest(attempt.package_digest)) ||
      (attempt.outcome !== null && !admittedAttemptOutcomes.has(attempt.outcome)) ||
      (attempt.reason !== null && !isText(attempt.reason))) return false;
  const operationalState = attempt.operational_state ?? attempt.state;
  if (!(attempt.operational_state === undefined ? admittedAttemptStates : admittedOperationalStates).has(operationalState) ||
      (attempt.operational_observed_state !== undefined &&
        !['not_observed', 'legacy_unverified', ...operationObservedStates].includes(attempt.operational_observed_state)) ||
      (attempt.operational_termination_confirmed !== undefined &&
        attempt.operational_termination_confirmed !== null && typeof attempt.operational_termination_confirmed !== 'boolean') ||
      (attempt.operational_observation_cursor !== undefined &&
        attempt.operational_observation_cursor !== null && !isText(attempt.operational_observation_cursor)) ||
      (attempt.operational_observed_at !== undefined &&
        attempt.operational_observed_at !== null && !isText(attempt.operational_observed_at))) return false;
  const variant = variants.get(attempt.variant_id);
  if (!variant || variant.design_revision !== attempt.design_revision ||
      variant.execution_task_id !== attempt.task_id || variant.execution_plan_digest !== attempt.plan_digest ||
      !validAdmittedAttemptHistory(attempt.state_history, attempt, operationalState)) return false;
  if (attempt.outcome === null ? attempt.resolved_by_principal_id !== null || attempt.reason !== null :
    attempt.state !== attempt.outcome || attempt.resolved_by_principal_id === null ||
    (attempt.outcome !== 'succeeded' && !isText(attempt.reason))) return false;
  if (attempt.human_outcome !== undefined) {
    const decision = attempt.human_outcome;
    if (attempt.outcome === null ? decision !== null : !decision || decision.outcome !== attempt.outcome ||
      decision.reason !== attempt.reason || !isPositiveInteger(decision.expected_revision) ||
      !isText(decision.decided_at) || !isIdentifier(decision.decided_by_principal_id) ||
      decision.decided_by_principal_id !== attempt.resolved_by_principal_id) return false;
  }
  if (attempt.operation_id === null) return attempt.package_digest === null;
  const operation = operations.get(attempt.operation_id);
  return !!operation && operation.experiment_attempt_id === attempt.id &&
    operation.experiment_id === experimentId && operation.experiment_design_revision === attempt.design_revision &&
    operation.experiment_variant_id === attempt.variant_id && operation.task_id === attempt.task_id &&
    operation.grant_id === attempt.grant_id && operation.package_digest === attempt.package_digest;
}
function validConclusionAmendment(amendment: Loose, conclusion: Loose, experimentId: Loose): boolean {
  return amendment && isIdentifier(amendment.id) && amendment.conclusion_id === conclusion.id &&
    amendment.experiment_id === experimentId && ['supersedes', 'retracts'].includes(amendment.relation) &&
    isText(amendment.reason) && isPositiveInteger(amendment.expected_revision) &&
    amendment.expected_design_revision === conclusion.design_revision &&
    isPositiveInteger(amendment.prior_lineage_revision) && isPositiveInteger(amendment.lineage_revision) &&
    amendment.lineage_revision === amendment.prior_lineage_revision + 1 && isText(amendment.created_at) &&
    isIdentifier(amendment.actor_principal_id) && amendment.scientific_validity === 'not_assessed';
}
export function completeExperimentLedger(ledger: Loose, experiment: Loose, project: Loose): boolean {
  if (!ledger || ledger.completeness !== 'complete_in_scope_goal_to_decision_chain' ||
      !ledger.experiment || ledger.experiment.id !== experiment.id ||
      ledger.experiment.project_id !== project.id || !ledger.experiment.design ||
      ledger.experiment.current_design_revision !== experiment.current_design_revision ||
      !isPositiveInteger(ledger.experiment.current_design_revision) ||
      !['designs', 'variants', 'attempts', 'admitted_attempts', 'operations', 'artifact_links', 'artifacts', 'measurements', 'conclusions', 'conclusion_amendments'].every((name: Loose) => Array.isArray(ledger[name]))) return false;
  const experimentId = ledger.experiment.id;
  if (!isIdentifier(experimentId) || !isText(ledger.experiment.goal) || !isText(ledger.experiment.success_criterion) ||
      !ledger.designs.length || !uniqueRecords(ledger.designs, 'revision', isPositiveInteger) ||
      !ledger.designs.every((design: Loose) => validDesign(design, experimentId))) return false;
  const designs = new Map<Loose, Loose>(ledger.designs.map((design: Loose) => [design.revision, design]));
  const current = designs.get(ledger.experiment.current_design_revision);
  if (!current || !isText(current.goal) || !isText(current.success_criterion) ||
      !sameValue(ledger.experiment.design, current)) return false;
  const registeredVariants = ledger.designs.flatMap((design: Loose) => design.variants);
  if (!sameRecordSets(ledger.variants, registeredVariants) || !ledger.variants.every((variant: Loose) =>
    validRegisteredVariant(variant, experimentId, variant.design_revision) && designs.has(variant.design_revision))) return false;
  const variants = new Map<Loose, Loose>(ledger.variants.map((variant: Loose) => [variant.id, variant]));
  if (!uniqueRecords(ledger.attempts) || !uniqueRecords(ledger.admitted_attempts) ||
      !uniqueRecords([...ledger.attempts, ...ledger.admitted_attempts]) ||
      !uniqueRecords(ledger.operations, 'operation_id', isOperationId) || !uniqueRecords(ledger.artifacts) ||
      !uniqueRecords(ledger.measurements) || !uniqueRecords(ledger.conclusions) ||
      !uniqueRecords(ledger.conclusion_amendments)) return false;
  const operations = new Map<Loose, Loose>(ledger.operations.map((operation: Loose) => [operation.operation_id, operation]));
  const attempts = new Map<Loose, Loose>([...ledger.attempts, ...ledger.admitted_attempts].map((attempt: Loose) => [attempt.id, attempt]));
  for (const attempt of ledger.attempts) {
    const variant = variants.get(attempt.variant_id);
    if (!variant || attempt.design_revision !== variant.design_revision ||
        !['succeeded', 'failed', 'cancelled', 'inconclusive'].includes(attempt.outcome) ||
        attempt.scientific_validity !== 'not_assessed' ||
        !['admitted_operation', 'human_reported_observation', 'legacy_operation_unverified'].includes(attempt.provenance_kind)) return false;
    if (attempt.provenance_kind === 'human_reported_observation') {
      if (attempt.operation_id !== null || attempt.execution_plan_digest !== null || attempt.package_digest !== null ||
          attempt.operation_desired_state !== null || attempt.operation_observed_state !== 'not_observed' ||
          attempt.termination_status !== 'not_applicable' || !isText(attempt.human_observation)) return false;
    } else {
      const operation = operations.get(attempt.operation_id);
      if (!isOperationId(attempt.operation_id) || !operation || operation.operation_id !== attempt.operation_id ||
          operation.project_id !== project.id || attempt.human_observation !== null) return false;
      if (attempt.provenance_kind === 'admitted_operation' &&
          (!['admitted', 'cancel_requested'].includes(attempt.operation_desired_state) || !isDigest(attempt.package_digest) ||
            !isDigest(attempt.execution_plan_digest) || attempt.execution_plan_digest !== variant.execution_plan_digest ||
            attempt.operation_observed_state !== 'exited' ||
            !['confirmed', 'observed_exited_unconfirmed'].includes(attempt.termination_status))) return false;
      if (attempt.provenance_kind === 'legacy_operation_unverified' &&
          (attempt.operation_observed_state !== 'legacy_unverified' || attempt.termination_status !== 'legacy_unknown' ||
           ![null, 'admitted', 'cancel_requested'].includes(attempt.operation_desired_state) ||
           !(attempt.execution_plan_digest === null || isDigest(attempt.execution_plan_digest)) ||
           !(attempt.package_digest === null || isDigest(attempt.package_digest)))) return false;
    }
  }
  if (!ledger.operations.every((operation: Loose) => isOperationId(operation.operation_id) && operation.project_id === project.id &&
      ['admitted', 'cancel_requested'].includes(operation.desired_state) &&
      ['unknown', 'running', 'exited'].includes(operation.observed_state) &&
      [...ledger.attempts, ...ledger.admitted_attempts].some((attempt: Loose) => attempt.operation_id === operation.operation_id))) return false;
  if (!ledger.admitted_attempts.every((attempt: Loose) =>
    validAdmittedAttempt(attempt, experimentId, variants, operations) && attempt.scientific_validity === 'not_assessed')) return false;
  const artifacts = new Map<Loose, Loose>(ledger.artifacts.map((artifact: Loose) => [artifact.id, artifact]));
  if (!ledger.artifacts.every((artifact: Loose) => artifact.project_id === project.id && isText(artifact.relative_path) &&
      isDigest(artifact.sha256) && artifact.status === 'quarantined' && artifact.classification === 'unclassified' &&
      artifactCustodyStates.has(artifact.retention_state) && artifactCustodyStates.has(artifact.custody_state))) return false;
  const links = new Set();
  for (const link of ledger.artifact_links) {
    const key = `${link?.attempt_id}:${link?.artifact_id}`;
    if (!attempts.has(link?.attempt_id) || !artifacts.has(link?.artifact_id) || links.has(key)) return false;
    links.add(key);
  }
  if (!ledger.artifacts.every((artifact: Loose) => [...links].some((link: Loose) => link.endsWith(`:${artifact.id}`)))) return false;
  const measurements = new Map<Loose, Loose>(ledger.measurements.map((measurement: Loose) => [measurement.id, measurement]));
  if (!ledger.measurements.every((measurement: Loose) => attempts.has(measurement.attempt_id) &&
      measurement.value && typeof measurement.value === 'object' && !Array.isArray(measurement.value) &&
      (measurement.artifact_id === null || (artifacts.has(measurement.artifact_id) && links.has(`${measurement.attempt_id}:${measurement.artifact_id}`))))) return false;
  const amendmentsByConclusion = new Map<Loose, Loose>(ledger.conclusions.map((conclusion: Loose) => [conclusion.id, []]));
  for (const amendment of ledger.conclusion_amendments) {
    if (!amendmentsByConclusion.has(amendment?.conclusion_id)) return false;
    amendmentsByConclusion.get(amendment.conclusion_id).push(amendment);
  }
  for (const conclusion of ledger.conclusions) {
    const boundSnapshot = conclusion.design_revision !== null || conclusion.design_snapshot !== null;
    const snapshot = boundSnapshot ? designs.get(conclusion.design_revision) : null;
    if (conclusion.experiment_id !== experimentId ||
        (boundSnapshot && (!isPositiveInteger(conclusion.design_revision) || !snapshot || !sameValue(conclusion.design_snapshot, snapshot))) ||
        (!boundSnapshot && (conclusion.design_revision !== null || conclusion.design_snapshot !== null)) ||
        !isIdentifier(conclusion.id) || !isText(conclusion.statement) || !['draft', 'reviewed'].includes(conclusion.status) || conclusion.scientific_validity !== 'not_assessed' ||
        !Array.isArray(conclusion.evidence) || !conclusion.evidence.length) return false;
    const evidence = new Set();
    for (const item of conclusion.evidence) {
      const key = `${item?.attempt_id}:${item?.artifact_id ?? item?.measurement_id}`;
      if (!attempts.has(item?.attempt_id) || evidence.has(key) ||
          ((item?.artifact_id === null) === (item?.measurement_id === null)) ||
          (item.artifact_id !== null && !links.has(`${item.attempt_id}:${item.artifact_id}`)) ||
          (item.measurement_id !== null && measurements.get(item.measurement_id)?.attempt_id !== item.attempt_id)) return false;
      evidence.add(key);
    }
    const amendments = amendmentsByConclusion.get(conclusion.id);
    if (!Array.isArray(conclusion.lineage) || !sameRecordSets(conclusion.lineage, amendments) ||
        !amendments.every((amendment: Loose) => validConclusionAmendment(amendment, conclusion, experimentId)) ||
        !isPositiveInteger(conclusion.lineage_revision) ||
        conclusion.lineage_revision !== (amendments.length ? amendments[amendments.length - 1].lineage_revision : conclusion.revision)) return false;
  }
  return true;
}

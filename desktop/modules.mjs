/** Pure helpers for the Administration Modules page (ADR 0192).
 * desktop/renderer.mjs carries an identical copy of each helper (it is evaluated as a
 * script and cannot import); test/modules.test.mjs fails if the copies drift.
 */
export function fieldsFromSchema(schema) {
  const properties = schema?.properties && typeof schema.properties === 'object'
    ? schema.properties : {};
  const defs = schema?.$defs && typeof schema.$defs === 'object' ? schema.$defs : {};
  const required = new Set(Array.isArray(schema?.required) ? schema.required : []);
  const resolve = field => {
    const ref = typeof field?.$ref === 'string' ? field.$ref.split('/').pop() : null;
    return ref && defs[ref] ? { ...defs[ref], ...field, $ref: undefined } : field;
  };
  return Object.entries(properties).map(([name, raw]) => {
    const field = resolve(raw);
    const members = Array.isArray(field?.anyOf) ? field.anyOf.map(resolve) : [];
    const options = Array.isArray(field?.enum) ? field.enum
      : members.find(member => Array.isArray(member?.enum))?.enum ?? null;
    const kind = field?.type ?? members.find(member => member?.type && member.type !== 'null')?.type;
    const type = options ? 'select'
      : kind === 'boolean' ? 'checkbox'
        : kind === 'number' || kind === 'integer' ? 'number'
          : kind === 'object' || kind === 'array' || field?.properties ? 'json'
            : 'text';
    return {
      name,
      type,
      options: options ?? [],
      default: field?.default ?? (type === 'checkbox' ? false : type === 'json' ? null : ''),
      required: required.has(name),
      description: typeof field?.description === 'string' ? field.description : '',
      secretRef: Boolean(
        field?.format === 'secret-ref'
        || /secret|token|password|passwd|passphrase|api_?key|credential|private_?key/i.test(name),
      ),
    };
  });
}

export function valuesFromForm(fields, form) {
  const config = {};
  for (const field of fields) {
    const raw = form.get(field.name);
    if (field.type === 'checkbox') {
      config[field.name] = raw === 'on' || raw === 'true' || raw === true;
    } else if (field.type === 'number') {
      if (raw === '' || raw == null) continue;
      const value = Number(raw);
      if (!Number.isFinite(value)) throw new Error(`Invalid number for ${field.name}.`);
      config[field.name] = value;
    } else if (field.type === 'json') {
      if (raw === '' || raw == null) continue;
      try { config[field.name] = JSON.parse(String(raw)); } catch {
        throw new Error(`Invalid JSON for ${field.name}.`);
      }
    } else if (field.type === 'select') {
      if (raw === '' || raw == null) continue;
      const match = field.options.find(option => String(option) === String(raw));
      if (match === undefined) throw new Error(`Invalid choice for ${field.name}.`);
      config[field.name] = match;
    } else if (raw != null && raw !== '') {
      config[field.name] = String(raw);
    }
  }
  return config;
}

export function moduleStatusLabel(item) {
  if (!item?.installed) return item?.enabled ? 'not installed (still enabled)' : 'not installed';
  if (item.enabled && item.active) return 'enabled';
  if (item.enabled && !item.active) {
    return item.activation_problem ? `enabled, not active (${item.activation_problem})` : 'enabled, not active';
  }
  return 'installed, disabled';
}

/** The config of a module state or proposal. The server marks a record whose config it reduced
 * for this reader, so a withheld config is never shown as an empty one. */
export function moduleConfigText(record) {
  const config = record?.config ?? {};
  if (record?.config_withheld !== true) return JSON.stringify(config);
  return Object.keys(config).length
    ? `${JSON.stringify(config)} (other settings are visible to the owner only)` : 'visible to the owner only';
}

export function proposalPreview(proposal, item, viewerPrincipalId) {
  const current = item?.state ?? null;
  const currentRevision = current?.revision ?? 0;
  const stale = proposal.expected_revision !== currentRevision;
  const ownProposal = Boolean(viewerPrincipalId) && proposal.created_by === viewerPrincipalId;
  const lines = [
    `Action: ${proposal.action} ${proposal.module_id}`,
    `Proposed by: ${proposal.created_by}${ownProposal ? ' (you)' : ''}`,
    `Revision: proposal expects ${proposal.expected_revision}, current is ${currentRevision}`,
    `Current config: ${current ? moduleConfigText(current) : 'none (never enabled)'}`,
    `Proposed config: ${moduleConfigText(proposal)}`,
    `Module digest: ${proposal.module_digest}`,
  ];
  if (stale) lines.push('This proposal is stale: the module changed since it was made.');
  if (ownProposal) lines.push('You proposed this change; approving it is your own decision as instance owner.');
  lines.push(...impactLines(proposal.impact));
  const stopsCampaigns = Number(proposal.impact?.stops_campaigns ?? 0) + Number(proposal.impact?.stops_standing_approvals ?? 0);
  return { lines, canApprove: !stale, stale, ownProposal, stopsCampaigns };
}

export function impactLines(impact) {
  if (!impact) return [];
  const campaigns = Number(impact.stops_campaigns ?? 0);
  const standing = Number(impact.stops_standing_approvals ?? 0);
  if (!campaigns && !standing) return ['Impact: stops no running campaigns or standing approvals.'];
  const lines = [`Impact: stops ${campaigns} running campaign(s) and ${standing} standing approval(s).`];
  const ids = Array.isArray(impact.campaigns)
    ? impact.campaigns.filter(entry => entry.stops).map(entry => `${entry.campaign_id} (${entry.status})`) : [];
  if (ids.length) lines.push(`Campaigns stopped: ${ids.join(', ')}`);
  return lines;
}

export function experimentVersionPreview(experiment, version) {
  const refs = Array.isArray(experiment?.module_refs) ? experiment.module_refs : [];
  const lines = [
    `${experiment.type} ${experiment.id} · state ${experiment.state} · current version ${experiment.current_version ?? 'none'}`,
    `Version ${version.version} proposed by ${version.created_by} · status ${version.status}`,
    `Content digest: ${version.content_digest}`,
  ];
  let stopsCampaigns = 0;
  for (const ref of refs) {
    const stale = version.status === 'proposed' && ref.content_digest === experiment.current_content_digest
      && ref.content_digest !== version.content_digest;
    lines.push(`Module ${ref.module_id} runs on version digest ${ref.content_digest}${ref.enabled ? '' : ' (disabled)'}`);
    if (stale && ref.enabled) {
      stopsCampaigns += Number(ref.impact?.stops_campaigns ?? 0) + Number(ref.impact?.stops_standing_approvals ?? 0);
      lines.push(...impactLines(ref.impact).map(line => `  Locking supersedes its plan. ${line}`));
    }
  }
  if (!refs.length) lines.push('No enabled module names this experiment.');
  return { lines, stopsCampaigns, canDecide: version.status === 'proposed' };
}

export function categoryLabels(item) {
  const categories = Array.isArray(item?.metric_categories) ? item.metric_categories : [];
  return categories.map(entry => (entry.unit
    ? `${entry.display_name} (${entry.name}, ${entry.unit})`
    : `${entry.display_name} (${entry.name})`));
}

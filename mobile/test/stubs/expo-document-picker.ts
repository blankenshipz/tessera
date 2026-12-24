type Result = { canceled: true; assets: null } | { canceled: false; assets: { uri: string }[] };
export const next: { result: Result } = { result: { canceled: true, assets: null } };
export const getDocumentAsync = async () => next.result;

/** Policy for renderer IPC: sender authentication and errors safe to return. */
export function validateSender(event, window) {
  if (!window || event.sender !== window.webContents ||
      event.senderFrame !== window.webContents.mainFrame ||
      event.senderFrame.url !== 'tessera://app/index.html') {
    throw new Error('Untrusted desktop message.');
  }
}

/** Node system errors (EACCES, ENOENT, ELOOP...) quote local paths. Keep only the
 * code; errors this application words itself have no such code and pass through. */
export function safeIpcError(error) {
  if (typeof error?.code !== 'string' || !/^E[A-Z0-9]+$/.test(error.code)) return error;
  return new Error(`The file could not be read or written (${error.code}). Check its permissions and location, then try again.`);
}

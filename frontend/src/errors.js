export class ApiError extends Error {
  /** status: HTTP status, or 'unreachable' / 'timeout' when no response arrived. */
  constructor(status, message) {
    super(message || `Request failed (${status})`);
    this.status = status;
    this.serverMessage = message || '';
  }
}

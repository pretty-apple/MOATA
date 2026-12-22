export const BASE = (__ENV.BASE_URL || 'http://localhost:8000').replace(/\/$/, '');
export const WS_URL = __ENV.WS_URL || `${BASE.replace(/^http/, 'ws')}/ws`;

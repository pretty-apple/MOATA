const [FRESH_MS, SURE_METERS] = [10_000, 100];

type Fix = { coords: { latitude: number; longitude: number; accuracy: number | null }; timestamp: number };

export const placeOf = (fix: Fix | null, now: number) =>
  fix && now - fix.timestamp <= FRESH_MS && fix.coords.accuracy !== null && fix.coords.accuracy <= SURE_METERS
    ? { lat: fix.coords.latitude, lng: fix.coords.longitude }
    : null;

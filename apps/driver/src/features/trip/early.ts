import { closedMeter, currentStop, dropoffs, isAlighted, isBoarded, parties, screenOf, type Party, type Stop, type Trip } from './rules.ts';

export type Exit = { stop: Stop; isPast: boolean; meter: number | null; parties: Party[] };
export type Choice = { sequence: number | null; ids: string[] };

export function exitsOf(trip: Trip): Exit[] {
  const now = currentStop(trip);
  if (!now || screenOf(trip) !== 'DROP') return [];
  const last = dropoffs(trip).filter((stop) => stop.passengers.some(isAlighted)).at(-1);
  const past = last && last.sequence < now.sequence ? [{ stop: last, isPast: true, meter: trip.meter_total_krw }] : [];
  return [...past, { stop: now, isPast: false, meter: closedMeter(trip) }].map((one) => ({ ...one, parties: ridersPast(trip, one.stop) })).filter((one) => one.parties.length);
}

const ridersPast = (trip: Trip, stop: Stop) => parties(trip)
  .map((party) => ({ ...party, members: party.members.filter((p) => isBoarded(p) && !stop.passengers.some((one) => one.participant_id === p.participant_id)) }))
  .filter((party) => party.members.length);

const exitAt = (trip: Trip, sequence: number | null) => exitsOf(trip).find((one) => one.stop.sequence === sequence);
const partyWith = (exit: Exit | undefined, id: string) => exit?.parties.find((party) => party.members.some((p) => p.participant_id === id));

export function keep(trip: Trip, { sequence, ids }: Choice): Choice {
  const exits = exitsOf(trip);
  const chosen = exitAt(trip, sequence);
  if (!chosen) return { sequence: exits.length === 1 ? exits[0].stop.sequence : null, ids: [] };
  return { sequence, ids: ids.filter((id) => partyWith(chosen, id)) };
}

export const choose = (choice: Choice, sequence: number): Choice => (choice.sequence === sequence ? choice : { sequence, ids: [] });

export function toggle(trip: Trip, { sequence, ids }: Choice, id: string): Choice {
  if (ids.includes(id)) return { sequence, ids: ids.filter((one) => one !== id) };
  const party = partyWith(exitAt(trip, sequence), id);
  return { sequence, ids: [...ids.filter((one) => party?.members.some((p) => p.participant_id === one)), id] };
}

export function pickedOf(trip: Trip, { sequence, ids }: Choice) {
  const exit = exitAt(trip, sequence);
  const party = ids.length ? partyWith(exit, ids[0]) : undefined;
  return exit && party ? { exit, party: { ...party, members: party.members.filter((p) => ids.includes(p.participant_id)) } } : null;
}

export const signOf = (trip: Trip, { sequence, ids }: Choice) =>
  JSON.stringify([exitsOf(trip).map(({ stop, isPast, meter }) => [stop.sequence, isPast, meter]), sequence, [...ids].sort()]);

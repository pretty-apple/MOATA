type Summary = {
  call_status?: string; status?: string; passenger_count?: number | null; headcount?: number | null
  trip_id?: string | null; trip?: { trip_id: string } | null
}

export function summaryOf(row: Summary) {
  return {
    status: row.status ?? row.call_status ?? null,
    people: row.headcount ?? row.passenger_count ?? null,
    tripId: row.trip_id !== undefined ? row.trip_id : row.trip?.trip_id ?? null,
  }
}

export function proposalOf(row: {
  proposals?: { proposal_id: string; proposal_status: string }[] | null
  proposal?: { proposal_id: string; status: string } | null
}) {
  const confirmed = row.proposals?.filter(p => p.proposal_status === 'CONFIRMED')
  if (confirmed) return confirmed.length === 1 ? confirmed[0].proposal_id : null
  return row.proposal?.status === 'CONFIRMED' ? row.proposal.proposal_id : null
}

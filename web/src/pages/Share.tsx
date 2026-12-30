import { useEffect, useState } from 'react'
import Brand from '../Brand.tsx'
import { Facts, Icon } from '../components.tsx'
import { time } from '../labels.ts'

type Shared = {
  passenger_location: { lat: number; lng: number; recorded_at: string } | null
  vehicle: { plate_number: string; model: string | null; color: string | null } | null
  started_at: string
  expires_at: string
}
const REFRESH_MS = 30_000

export default function Share({ token }: { token: string }) {
  const [shared, setShared] = useState<Shared | null>(null)
  const [ended, setEnded] = useState(token ? '' : '링크가 올바르지 않아요. 받은 링크를 다시 열어 주세요.')
  const [failed, setFailed] = useState(false)

  useEffect(() => {
    if (ended) return
    let current = true
    const fail = () => {
      setFailed(true)
      setShared((old) => (old && new Date(old.expires_at) <= new Date() ? null : old))
    }
    const load = async () => {
      try {
        const response = await fetch(`/api/v1/public/share-links/${encodeURIComponent(token)}`, { signal: AbortSignal.timeout(15_000) })
        const envelope = await response.json()
        if (!current) return
        if (response.status === 404 || response.status === 410) {
          setShared(null)
          setEnded(envelope.message)
        } else if (response.ok) {
          setShared(envelope.data)
          setFailed(false)
        } else fail()
      } catch {
        if (current) fail()
      }
    }
    void load()
    const timer = setInterval(load, REFRESH_MS)
    return () => {
      current = false
      clearInterval(timer)
    }
  }, [token, ended])

  const { passenger_location: place, vehicle } = shared ?? {}
  return (
    <main className="login">
      <div className="card">
        <Brand />
        <h1>안심 귀가 공유</h1>
        {ended ? <p role="status">{ended}</p> : (
          <>
            {failed && <p role="alert" className="error">새 정보를 불러오지 못했어요. 잠시 후 다시 시도할게요.</p>}
            {!shared ? !failed && <p aria-busy="true">불러오고 있어요</p> : (
              <>
                <Facts items={{
                  ...(vehicle && { '차량 번호': <strong>{vehicle.plate_number}</strong>, 차량: [vehicle.color, vehicle.model].filter(Boolean).join(' ') || '-' }),
                  '공유 시작': time(shared.started_at),
                  '공유 끝': `늦어도 ${time(shared.expires_at)}`,
                }} />
                {place
                  ? <a href={`https://map.kakao.com/link/map/${encodeURIComponent('승객이 탄 택시')},${place.lat},${place.lng}`} target="_blank" rel="noreferrer"><Icon name="pin" />지도에서 택시 위치 보기 ({time(place.recorded_at)} 위치)</a>
                  : <p className="sub">승객이 탄 택시 위치는 아직 볼 수 없어요.</p>}
                <p className="sub">승객이 내리면 공유가 바로 끝나요.</p>
              </>
            )}
          </>
        )}
      </div>
    </main>
  )
}

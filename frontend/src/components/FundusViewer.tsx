import { useEffect, useRef, useState } from 'react'

interface Lesion {
  id?: string
  type: string
  x: number
  y: number
  w: number
  h: number
  confidence: number
  quadrant?: string
  near_macula?: boolean
}

const COLORS: Record<string, string> = {
  MA: '#facc15',
  HE: '#ef4444',
  EX: '#f97316',
  SE: '#a78bfa',
  IRMA: '#22d3ee',
  NV: '#ec4899',
}

interface Props {
  imageUrl?: string
  lesions: Lesion[]
  onSelectLesion?: (l: Lesion) => void
  selectedLesionId?: string
  showHeatmap?: boolean
}

/** 眼底图 + 病灶框叠加。支持点击定位（FR-3-04）。 */
export default function FundusViewer({
  imageUrl,
  lesions,
  onSelectLesion,
  selectedLesionId,
  showHeatmap = true,
}: Props) {
  const wrapRef = useRef<HTMLDivElement>(null)
  const [natural, setNatural] = useState({ w: 1024, h: 1024 })
  const [hover, setHover] = useState<Lesion | null>(null)

  useEffect(() => {
    if (!imageUrl) return
    const img = new Image()
    img.onload = () => setNatural({ w: img.naturalWidth, h: img.naturalHeight })
    img.src = imageUrl
  }, [imageUrl])

  function locate(l: Lesion) {
    onSelectLesion?.(l)
    const el = wrapRef.current?.querySelector(`[data-lesion="${l.id ?? l.type}-${l.x}"]`)
    el?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
  }

  return (
    <div>
      <div
        ref={wrapRef}
        style={{
          position: 'relative',
          width: '100%',
          aspectRatio: '1 / 1',
          background: '#0b0b0b',
          borderRadius: 8,
          overflow: 'hidden',
          cursor: lesions.length ? 'crosshair' : 'default',
        }}
        onClick={(e) => {
          const rect = e.currentTarget.getBoundingClientRect()
          const px = ((e.clientX - rect.left) / rect.width) * natural.w
          const py = ((e.clientY - rect.top) / rect.height) * natural.h
          let best: Lesion | null = null
          let bestD = Infinity
          for (const l of lesions) {
            const cx = l.x + l.w / 2
            const cy = l.y + l.h / 2
            const d = Math.hypot(cx - px, cy - py)
            if (d < bestD && d < Math.max(l.w, l.h) * 1.2) {
              bestD = d
              best = l
            }
          }
          if (best) locate(best)
        }}
      >
        {imageUrl ? (
          <img
            src={imageUrl}
            alt="fundus"
            style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block' }}
          />
        ) : (
          <div
            style={{
              color: '#666',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              height: '100%',
              fontSize: 13,
            }}
          >
            暂无影像预览
          </div>
        )}

        {showHeatmap &&
          lesions.map((l, i) => {
            const id = l.id ?? `${l.type}-${l.x}`
            const active = Boolean(selectedLesionId) && selectedLesionId === l.id
            const color = COLORS[l.type] || '#22c55e'
            return (
              <div
                key={id + i}
                data-lesion={id}
                onMouseEnter={() => setHover(l)}
                onMouseLeave={() => setHover(null)}
                style={{
                  position: 'absolute',
                  left: `${(l.x / natural.w) * 100}%`,
                  top: `${(l.y / natural.h) * 100}%`,
                  width: `${(l.w / natural.w) * 100}%`,
                  height: `${(l.h / natural.h) * 100}%`,
                  border: `2px solid ${active ? '#fff' : color}`,
                  background: active ? `${color}55` : 'transparent',
                  boxShadow: active ? `0 0 0 2px ${color}` : 'none',
                  borderRadius: 2,
                  pointerEvents: 'none',
                }}
              />
            )
          })}

        {hover && (
          <div
            style={{
              position: 'absolute',
              left: 8,
              bottom: 8,
              background: 'rgba(0,0,0,.72)',
              color: '#fff',
              fontSize: 12,
              padding: '4px 8px',
              borderRadius: 4,
            }}
          >
            {hover.type} · {hover.quadrant ?? '-'} · conf {Number(hover.confidence).toFixed(2)}
            {hover.near_macula ? ' · 近黄斑' : ''}
          </div>
        )}
      </div>
    </div>
  )
}
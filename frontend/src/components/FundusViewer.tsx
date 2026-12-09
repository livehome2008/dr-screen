import { useEffect, useRef, useState } from 'react'
import { api } from '../api'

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
  /** 相对 `/api/v1` 的取图路径，或 http(s) URL。不要传 storage_uri。 */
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
  const [displayUrl, setDisplayUrl] = useState<string>('')

  useEffect(() => {
    if (!imageUrl) {
      setDisplayUrl('')
      return
    }

    let cancelled = false
    let objectUrl: string | undefined

    async function load() {
      try {
        // 鉴权 API 路径：必须带 Bearer，不能直接塞进 <img src>
        const needsAuth =
          imageUrl!.startsWith('/orders/') ||
          imageUrl!.startsWith('/api/') ||
          (imageUrl!.includes('/images/') && imageUrl!.includes('/content'))

        if (needsAuth) {
          const path = imageUrl!.startsWith('/api/v1/')
            ? imageUrl!.slice('/api/v1'.length)
            : imageUrl!
          const { data } = await api.get(path, { responseType: 'blob' })
          if (cancelled) return
          objectUrl = URL.createObjectURL(data)
          const img = new Image()
          img.onload = () => {
            if (!cancelled) setNatural({ w: img.naturalWidth, h: img.naturalHeight })
          }
          img.src = objectUrl
          setDisplayUrl(objectUrl)
          return
        }

        const img = new Image()
        img.onload = () => {
          if (!cancelled) setNatural({ w: img.naturalWidth, h: img.naturalHeight })
        }
        img.src = imageUrl!
        setDisplayUrl(imageUrl!)
      } catch {
        if (!cancelled) setDisplayUrl('')
      }
    }

    void load()
    return () => {
      cancelled = true
      if (objectUrl) URL.revokeObjectURL(objectUrl)
    }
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
        {displayUrl ? (
          <img
            src={displayUrl}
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
          lesions.map((l) => {
            const id = `${l.id ?? l.type}-${l.x}`
            const selected = selectedLesionId === l.id || hover === l
            return (
              <div
                key={id}
                data-lesion={id}
                title={`${l.type} ${Math.round(l.confidence * 100)}%`}
                onMouseEnter={() => setHover(l)}
                onMouseLeave={() => setHover(null)}
                onClick={(e) => {
                  e.stopPropagation()
                  locate(l)
                }}
                style={{
                  position: 'absolute',
                  left: `${(l.x / natural.w) * 100}%`,
                  top: `${(l.y / natural.h) * 100}%`,
                  width: `${(l.w / natural.w) * 100}%`,
                  height: `${(l.h / natural.h) * 100}%`,
                  border: `2px solid ${COLORS[l.type] || '#fff'}`,
                  boxShadow: selected ? `0 0 0 2px ${COLORS[l.type] || '#fff'}` : undefined,
                  background: selected ? 'rgba(255,255,255,0.08)' : 'transparent',
                  pointerEvents: 'auto',
                }}
              />
            )
          })}
      </div>
    </div>
  )
}

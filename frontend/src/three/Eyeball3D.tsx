import { useMemo, useRef, useState } from 'react'
import { Canvas, useFrame } from '@react-three/fiber'
import { OrbitControls, Html } from '@react-three/drei'
import * as THREE from 'three'

export interface SphereLesion {
  lesion_id?: string
  type: string
  position: [number, number, number]
  uv: [number, number]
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

/** 参数化眼球基座模型（PRD §18.3 路线 A：程序化生成，零外部资产）。 */
function Eyeball({
  lesions,
  selectedId,
  onSelect,
  showLesions,
  showQuadrants,
}: {
  lesions: SphereLesion[]
  selectedId?: string
  onSelect?: (l: SphereLesion) => void
  showLesions: boolean
  showQuadrants: boolean
}) {
  const group = useRef<THREE.Group>(null)
  const [hovered, setHovered] = useState<SphereLesion | null>(null)

  useFrame((_s, d) => {
    if (group.current) group.current.rotation.y += d * 0.05
  })

  const retinaGeo = useMemo(
    () => new THREE.SphereGeometry(1, 64, 64, Math.PI * 0.5, Math.PI, 0, Math.PI * 0.75),
    [],
  )

  const opticNerve = useMemo(() => {
    const g = new THREE.CylinderGeometry(0.07, 0.11, 0.55, 24)
    g.rotateX(Math.PI / 2)
    g.translate(-1.05, 0, 0)
    return g
  }, [])

  return (
    <group ref={group}>
      <mesh>
        <sphereGeometry args={[1, 64, 64]} />
        <meshStandardMaterial color="#f3e9e2" roughness={0.85} metalness={0.02} />
      </mesh>
      <mesh geometry={retinaGeo} scale={1.002}>
        <meshStandardMaterial color="#d98d84" roughness={0.9} side={THREE.DoubleSide} />
      </mesh>
      <mesh geometry={opticNerve}>
        <meshStandardMaterial color="#e8d5c8" roughness={0.9} />
      </mesh>
      {showQuadrants && (
        <>
          <mesh position={[0, 0, 0.02]}>
            <ringGeometry args={[0.98, 1.0, 64]} />
            <meshBasicMaterial color="#ffffff" side={THREE.DoubleSide} transparent opacity={0.35} />
          </mesh>
          <mesh position={[0, 0, 0.02]}>
            <planeGeometry args={[0.012, 1.96]} />
            <meshBasicMaterial color="#ffffff" transparent opacity={0.3} />
          </mesh>
          <mesh position={[0, 0, 0.02]} rotation={[0, 0, Math.PI / 2]}>
            <planeGeometry args={[0.012, 1.96]} />
            <meshBasicMaterial color="#ffffff" transparent opacity={0.3} />
          </mesh>
        </>
      )}
      {showLesions &&
        lesions.map((l, i) => {
          const color = COLORS[l.type] || '#22c55e'
          const active = selectedId === l.lesion_id
          const dir = new THREE.Vector3(...l.position).normalize()
          const pos = dir.multiplyScalar(1.035)
          return (
            <mesh
              key={l.lesion_id ?? i}
              position={pos.toArray()}
              onClick={(e) => {
                e.stopPropagation()
                onSelect?.(l)
              }}
              onPointerOver={(e) => {
                e.stopPropagation()
                setHovered(l)
              }}
              onPointerOut={() => setHovered(null)}
            >
              <sphereGeometry args={[active ? 0.055 : 0.04, 16, 16]} />
              <meshStandardMaterial color={color} emissive={color} emissiveIntensity={0.5} />
            </mesh>
          )
        })}
      {hovered && (
        <Html
          position={new THREE.Vector3(...hovered.position).multiplyScalar(1.18).toArray()}
        >
          <div
            style={{
              background: 'rgba(0,0,0,.8)',
              color: '#fff',
              padding: '4px 8px',
              borderRadius: 4,
              fontSize: 12,
              whiteSpace: 'nowrap',
            }}
          >
            {hovered.type} {hovered.quadrant ? `· ${hovered.quadrant}` : ''}
            {hovered.near_macula ? ' · 近黄斑' : ''}
          </div>
        </Html>
      )}
    </group>
  )
}

/** 3D 眼球视图。合规：全场景标注"示意可视化，不用于诊断与测量"。 */
export default function Eyeball3D({
  lesions,
  selectedId,
  onSelect,
  showLesions = true,
  showQuadrants = true,
  watermark = '示意可视化，不用于诊断与测量',
  height = 420,
}: {
  lesions: SphereLesion[]
  selectedId?: string
  onSelect?: (l: SphereLesion) => void
  showLesions?: boolean
  showQuadrants?: boolean
  watermark?: string
  height?: number
}) {
  const supported = typeof window !== 'undefined' && canvasSupported()

  if (!supported) {
    return (
      <div
        style={{
          height,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          background: '#fafafa',
          border: '1px dashed #ccc',
          borderRadius: 8,
          color: '#888',
        }}
      >
        当前设备不支持 WebGL，已降级为 2D 视图（功能不缺失，FR-12-07）
      </div>
    )
  }

  return (
    <div style={{ position: 'relative' }}>
      <Canvas camera={{ position: [0, 0, 3.2], fov: 45 }} style={{ height, borderRadius: 8 }}>
        <ambientLight intensity={0.7} />
        <directionalLight position={[2, 2, 3]} intensity={1.1} />
        <directionalLight position={[-2, -1, 2]} intensity={0.5} />
        <Eyeball
          lesions={lesions}
          selectedId={selectedId}
          onSelect={onSelect}
          showLesions={showLesions}
          showQuadrants={showQuadrants}
        />
        <OrbitControls enablePan={false} minDistance={1.6} maxDistance={6} />
      </Canvas>
      <div
        style={{
          position: 'absolute',
          left: 0,
          right: 0,
          bottom: 6,
          textAlign: 'center',
          fontSize: 11,
          color: 'rgba(255,255,255,.85)',
          textShadow: '0 1px 3px rgba(0,0,0,.8)',
          pointerEvents: 'none',
        }}
      >
        {watermark}
      </div>
    </div>
  )
}

function canvasSupported(): boolean {
  try {
    const c = document.createElement('canvas')
    return !!(c.getContext('webgl2') || c.getContext('webgl'))
  } catch {
    return false
  }
}
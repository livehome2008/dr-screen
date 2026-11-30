import axios from 'axios'

export const api = axios.create({ baseURL: '/api/v1', timeout: 120000 })

api.interceptors.request.use((config) => {
  const token = localStorage.getItem('dr_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

api.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err.response?.status === 401) {
      localStorage.removeItem('dr_token')
      window.location.reload()
    }
    return Promise.reject(err)
  },
)

export interface Lesion {
  type: string
  label: string
  x: number
  y: number
  w: number
  h: number
  area_px: number
  confidence: number
  quadrant?: string
  near_macula?: boolean
}

export interface Order {
  id: string
  order_no: string
  patient_id: string
  status: string
  risk_score: number
  low_confidence: boolean
  reject_reason?: string
  created_at: string
}

export interface Citation {
  entry_id: string
  title: string
  clause_no?: string
  source_doc: string
  version: string
  effective_date?: string
  publisher?: string
  domain: string
  score: number
}

export const GRADE_LABELS: Record<number, string> = {
  0: '无 DR',
  1: '轻度 NPDR',
  2: '中度 NPDR',
  3: '重度 NPDR',
  4: 'PDR',
}

export const GRADE_COLORS: Record<number, string> = {
  0: '#16a34a',
  1: '#65a30d',
  2: '#d97706',
  3: '#dc2626',
  4: '#7f1d1d',
}

export const STATUS_LABELS: Record<string, string> = {
  Created: '已创建',
  Uploaded: '已上传',
  Rejected: '已退图',
  Inferring: '推理中',
  Draft: '待复核',
  Failed: '推理异常',
  InReview: '复核中',
  Signed: '已签发',
  Escalated: '人工判读',
  Expired: '超时预警',
  FollowUp: '随访中',
}
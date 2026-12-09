import { Routes, Route, Navigate, useLocation, useNavigate } from 'react-router-dom'
import { Layout, Menu } from 'antd'
import {
  FileSearchOutlined,
  InboxOutlined,
  DashboardOutlined,
  BookOutlined,
  EyeOutlined,
} from '@ant-design/icons'
import LoginPage from './pages/LoginPage'
import WorklistPage from './pages/WorklistPage'
import ReviewPage from './pages/ReviewPage'
import CapturePage from './pages/CapturePage'
import KnowledgePage from './pages/KnowledgePage'
import QualityPage from './pages/QualityPage'
import Patient3DPage from './pages/Patient3DPage'
import PatientReportPage from './pages/PatientReportPage'

const NAV = [
  { key: '/worklist', icon: <FileSearchOutlined />, label: '阅片工作台' },
  { key: '/capture', icon: <InboxOutlined />, label: '影像采集' },
  { key: '/quality', icon: <DashboardOutlined />, label: '质控看板' },
  { key: '/knowledge', icon: <BookOutlined />, label: '知识中枢' },
  { key: '/three', icon: <EyeOutlined />, label: '3D 患教' },
]

function ClinicianApp() {
  const token = localStorage.getItem('dr_token')
  const nav = useNavigate()
  const loc = useLocation()
  if (!token) return <LoginPage />

  return (
    <Layout style={{ minHeight: '100vh' }}>
      <div className="disclaimer-bar">
        本系统输出为 AI 辅助意见，不构成诊断依据；报告须由具备执业资质的医师复核签名后方可生效。
      </div>
      <Layout.Header style={{ display: 'flex', alignItems: 'center', gap: 24, background: '#001f1c' }}>
        <div style={{ color: '#fff', fontSize: 18, fontWeight: 600 }}>
          糖网智筛 DR-Screen
        </div>
        <Menu
          theme="dark"
          mode="horizontal"
          style={{ flex: 1, background: 'transparent' }}
          items={NAV}
          // 用 react-router 的 nav 而不是改 location.hash ——
          // BrowserRouter 认的是 pathname，改 hash 不会触发路由匹配，
          // 表现就是「点了顶栏没反应、内容永远停在首页」。
          selectedKeys={[loc.pathname]}
          onClick={(e) => nav(e.key)}
        />
        <a
          style={{ color: '#fff', fontSize: 13 }}
          onClick={() => {
            localStorage.removeItem('dr_token')
            window.location.reload()
          }}
        >
          退出
        </a>
      </Layout.Header>
      <Layout.Content style={{ padding: 16 }}>
        <Routes>
          <Route path="/" element={<Navigate to="/worklist" replace />} />
          <Route path="/worklist" element={<WorklistPage />} />
          <Route path="/capture" element={<CapturePage />} />
          <Route path="/review/:orderId" element={<ReviewPage />} />
          <Route path="/quality" element={<QualityPage />} />
          <Route path="/knowledge" element={<KnowledgePage />} />
          <Route path="/three" element={<Patient3DPage />} />
        </Routes>
      </Layout.Content>
    </Layout>
  )
}

export default function App() {
  const loc = useLocation()
  // 患者端 H5：扫码落地，**不要求**医师 JWT。
  // 必须放在 ClinicianApp 之前 —— 否则会被 LoginPage 拦住。
  if (loc.pathname.startsWith('/patient')) {
    return (
      <Routes>
        <Route path="/patient/report" element={<PatientReportPage />} />
        <Route path="/patient/*" element={<Navigate to="/patient/report" replace />} />
      </Routes>
    )
  }
  return <ClinicianApp />
}

import { useState } from 'react'
import { Form, Input, Button, Card, Alert, Typography, Select, Space, QRCode } from 'antd'
import { api } from '../api'

const ACCOUNTS = [
  { value: 'ophth', label: '眼科复核医师 (ophth / ophth123)' },
  { value: 'reader', label: '阅片中心医师 (reader / reader123)' },
  { value: 'doc', label: '基层全科医师 (doc / doc123)' },
  { value: 'tech', label: '采集技师 (tech / tech123)' },
  { value: 'qc', label: '质控员 (qc / qc123)' },
  { value: 'keeper', label: '知识管理员 (keeper / keeper123)' },
  { value: 'admin', label: '系统管理员 (admin / admin123)' },
]

/**
 * 两步登录的状态机。
 *
 * - `password`  —— 第一步（用户名 + 密码）
 * - `setup`     —— 需要 2FA 但**还没绑定**密钥：先扫码绑定
 * - `code`      —— 需要 2FA 且已绑定：输入 6 位码
 *
 * 后端在需要二次验证时**不会**返回 access_token，
 * 所以必须走完这两步才拿得到令牌 —— 前端没有"后门"。
 */
type Step = 'password' | 'setup' | 'code'

export default function LoginPage() {
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [step, setStep] = useState<Step>('password')
  const [challenge, setChallenge] = useState<string>('')
  const [secret, setSecret] = useState<string>('')
  const [qr, setQr] = useState<string>('')

  function saveSession(data: any) {
    localStorage.setItem('dr_token', data.access_token)
    localStorage.setItem('dr_role', data.role)
    localStorage.setItem('dr_name', data.full_name)
    window.location.reload()
  }

  async function onFinish(values: { username: string; password: string }) {
    setLoading(true)
    setError(null)
    try {
      const { data } = await api.post('/auth/login', values)
      if (data.status === '2fa_required') {
        // 需要二次验证 —— 还没有令牌，进入下一步
        setChallenge(data.challenge_token)
        if (data.needs_setup) {
          const s = await api.post('/auth/2fa/setup', {
            challenge_token: data.challenge_token,
          })
          setSecret(s.data.secret)
          setQr(s.data.qr_payload)
          setStep('setup')
        } else {
          setStep('code')
        }
        return
      }
      saveSession(data)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '登录失败')
    } finally {
      setLoading(false)
    }
  }

  async function onVerify(values: { code: string }) {
    setLoading(true)
    setError(null)
    try {
      const { data } = await api.post('/auth/2fa/verify', {
        challenge_token: challenge,
        code: values.code,
      })
      saveSession(data)
    } catch (e: any) {
      setError(e?.response?.data?.detail || '验证码校验失败')
    } finally {
      setLoading(false)
    }
  }

  function backToPassword() {
    setStep('password')
    setChallenge('')
    setSecret('')
    setQr('')
    setError(null)
  }

  return (
    <div
      style={{
        minHeight: '100vh',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        background: 'linear-gradient(160deg,#001f1c,#0f766e)',
      }}
    >
      <Card style={{ width: 420, boxShadow: '0 12px 40px rgba(0,0,0,.25)' }}>
        <Typography.Title level={3} style={{ marginBottom: 4 }}>
          糖网智筛 DR-Screen
        </Typography.Title>
        <Typography.Paragraph type="secondary">
          糖尿病视网膜病变 AI 筛查分级系统
        </Typography.Paragraph>
        {error && <Alert type="error" message={error} showIcon style={{ marginBottom: 16 }} />}

        {step === 'password' && (
          <Form
            layout="vertical"
            onFinish={onFinish}
            initialValues={{ username: 'ophth', password: 'ophth123' }}
          >
            <Form.Item name="username" label="账号">
              <Select options={ACCOUNTS} showSearch />
            </Form.Item>
            <Form.Item name="password" label="密码" rules={[{ required: true }]}>
              <Input.Password autoComplete="current-password" />
            </Form.Item>
            <Space>
              <Button type="primary" htmlType="submit" loading={loading} block>
                登录
              </Button>
            </Space>
          </Form>
        )}

        {step === 'setup' && (
          <>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message="本账号已启用二次验证，请先完成绑定"
              description="用 Google Authenticator / Microsoft Authenticator 等验证器 App 扫描二维码，然后输入 App 显示的 6 位验证码完成绑定。"
            />
            {qr && (
              <div style={{ textAlign: 'center', marginBottom: 16 }}>
                <QRCode value={qr} size={180} />
                <Typography.Paragraph
                  copyable={{ text: secret }}
                  type="secondary"
                  style={{ marginTop: 8, fontSize: 12 }}
                >
                  无法扫码？手动输入密钥：{secret}
                </Typography.Paragraph>
              </div>
            )}
            <Form layout="vertical" onFinish={onVerify}>
              <Form.Item
                name="code"
                label="6 位验证码"
                rules={[{ required: true, len: 6, message: '请输入 6 位验证码' }]}
              >
                <Input
                  maxLength={6}
                  placeholder="000000"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                />
              </Form.Item>
              <Space>
                <Button type="primary" htmlType="submit" loading={loading} block>
                  验证并登录
                </Button>
                <Button onClick={backToPassword}>返回</Button>
              </Space>
            </Form>
          </>
        )}

        {step === 'code' && (
          <Form layout="vertical" onFinish={onVerify}>
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message="请输入验证器 App 显示的 6 位验证码"
              description="验证码每 30 秒更新一次。"
            />
            <Form.Item
              name="code"
              label="6 位验证码"
              rules={[{ required: true, len: 6, message: '请输入 6 位验证码' }]}
            >
              <Input
                maxLength={6}
                placeholder="000000"
                inputMode="numeric"
                autoComplete="one-time-code"
              />
            </Form.Item>
            <Space>
              <Button type="primary" htmlType="submit" loading={loading} block>
                验证并登录
              </Button>
              <Button onClick={backToPassword}>返回</Button>
            </Space>
          </Form>
        )}

        <Alert
          style={{ marginTop: 20 }}
          type="info"
          showIcon
          message="本系统输出为 AI 辅助意见，不构成诊断依据。"
          description="最终报告须由具备执业资质的眼科医师复核签名后方可签发。"
        />
      </Card>
    </div>
  )
}

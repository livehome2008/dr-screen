/**
 * 患者端 H5（扫码落地页）。
 *
 * 路由：`/patient/report?token=...`
 * 鉴权：URL 里的限时令牌，**不走**医师端 JWT。
 *
 * 只展示通俗版字段（patient_text / advice / 随访），
 * 不展示 findings / evidence / citations / 病灶坐标。
 */

import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Alert, Button, Card, Input, Space, Spin, Tag, Typography, message } from 'antd'
import axios from 'axios'

const patientApi = axios.create({ baseURL: '/api/v1', timeout: 60000 })

interface PatientReport {
  order_id: string
  report_no: string
  patient_name: string
  patient_text: string
  summary_line: string
  advice_text: string
  signed_at: string | null
  verified: boolean
  content_hash: string | null
  signature_hash: string | null
  model_version: string | null
  follow_up_action: string | null
  follow_up_due: string | null
}

interface VerifyResult {
  verified: boolean
  checks: Array<{ name: string; passed: boolean; detail: string }>
}

interface AskResult {
  answer: string
  refused: boolean
  refusal_reason: string | null
  confidence: number
  generator: string
}

export default function PatientReportPage() {
  const [params] = useSearchParams()
  const token = params.get('token') || ''

  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [report, setReport] = useState<PatientReport | null>(null)
  const [verify, setVerify] = useState<VerifyResult | null>(null)

  const [question, setQuestion] = useState('')
  const [asking, setAsking] = useState(false)
  const [askResult, setAskResult] = useState<AskResult | null>(null)

  const load = useCallback(async () => {
    if (!token) {
      setError('链接缺少令牌，请重新扫描报告上的二维码。')
      setLoading(false)
      return
    }
    setLoading(true)
    setError('')
    try {
      const [r, v] = await Promise.all([
        patientApi.get(`/patient/reports/${encodeURIComponent(token)}`),
        patientApi.get(`/patient/reports/${encodeURIComponent(token)}/verify`),
      ])
      setReport(r.data)
      setVerify(v.data)
    } catch (e: any) {
      const detail = e?.response?.data?.detail
      setError(typeof detail === 'string' ? detail : '链接无效或已过期，请联系医院重新获取')
      setReport(null)
      setVerify(null)
    } finally {
      setLoading(false)
    }
  }, [token])

  useEffect(() => {
    void load()
  }, [load])

  async function ask() {
    const q = question.trim()
    if (!q) {
      message.warning('请输入问题')
      return
    }
    setAsking(true)
    setAskResult(null)
    try {
      const { data } = await patientApi.post(`/patient/reports/${encodeURIComponent(token)}/ask`, {
        question: q,
      })
      setAskResult(data)
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '提问失败，请稍后再试')
    } finally {
      setAsking(false)
    }
  }

  if (loading) {
    return (
      <div className="patient-h5">
        <div className="patient-h5-inner" style={{ textAlign: 'center', paddingTop: 80 }}>
          <Spin size="large" />
          <div style={{ marginTop: 16, color: '#64748b' }}>正在加载您的报告…</div>
        </div>
      </div>
    )
  }

  if (error || !report) {
    return (
      <div className="patient-h5">
        <div className="patient-h5-inner">
          <div className="patient-brand">糖网智筛</div>
          <Alert type="error" showIcon message="无法打开报告" description={error} />
        </div>
      </div>
    )
  }

  return (
    <div className="patient-h5">
      <div className="patient-h5-inner">
        <header className="patient-hero">
          <div className="patient-brand">糖网智筛</div>
          <Typography.Paragraph className="patient-hero-sub">
            您的筛查报告（通俗版）· 本页不含专业判读细节
          </Typography.Paragraph>
        </header>

        <Card className="patient-card" bordered={false}>
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <div className="patient-meta">
              <span>{report.patient_name}</span>
              <span>报告号 {report.report_no}</span>
            </div>

            {report.summary_line && (
              <Alert type="info" showIcon message={report.summary_line} />
            )}

            <section>
              <Typography.Title level={5}>筛查说明</Typography.Title>
              <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
                {report.patient_text || '暂无通俗说明'}
              </Typography.Paragraph>
            </section>

            {report.advice_text && (
              <section>
                <Typography.Title level={5}>建议</Typography.Title>
                <Typography.Paragraph style={{ whiteSpace: 'pre-wrap', marginBottom: 0 }}>
                  {report.advice_text}
                </Typography.Paragraph>
              </section>
            )}

            {(report.follow_up_action || report.follow_up_due) && (
              <section>
                <Typography.Title level={5}>随访</Typography.Title>
                <Space wrap>
                  {report.follow_up_action && <Tag color="blue">{report.follow_up_action}</Tag>}
                  {report.follow_up_due && <Tag>到期 {report.follow_up_due.slice(0, 10)}</Tag>}
                </Space>
              </section>
            )}

            <section>
              <Typography.Title level={5}>报告校验</Typography.Title>
              <Space wrap>
                <Tag color={report.verified ? 'success' : 'error'}>
                  {report.verified ? '内容完整' : '完整性异常'}
                </Tag>
                {verify?.checks?.map((c) => (
                  <Tag key={c.name} color={c.passed ? 'success' : 'error'}>
                    {c.name}
                  </Tag>
                ))}
              </Space>
              {report.signed_at && (
                <Typography.Text type="secondary" style={{ display: 'block', marginTop: 8 }}>
                  签发时间 {new Date(report.signed_at).toLocaleString()}
                </Typography.Text>
              )}
            </section>
          </Space>
        </Card>

        <Card className="patient-card" bordered={false} title="有疑问？问问患教助手">
          <Space direction="vertical" style={{ width: '100%' }} size={10}>
            <Typography.Text type="secondary">
              仅回答生活方式与复查相关的通俗问题；不提供诊断结论。
            </Typography.Text>
            <Input.TextArea
              rows={3}
              maxLength={1000}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="例如：复查前需要注意什么？"
            />
            <Button type="primary" block loading={asking} onClick={ask}>
              提问
            </Button>
            {askResult && (
              <Alert
                type={askResult.refused ? 'warning' : 'success'}
                showIcon
                message={askResult.refused ? '无法回答该问题' : '助手回答'}
                description={
                  <div style={{ whiteSpace: 'pre-wrap' }}>
                    {askResult.refused
                      ? askResult.refusal_reason || askResult.answer
                      : askResult.answer}
                  </div>
                }
              />
            )}
          </Space>
        </Card>

        <footer className="patient-footer">
          本系统输出为 AI 辅助意见，不构成诊断依据；如有不适请尽快就医。
        </footer>
      </div>
    </div>
  )
}

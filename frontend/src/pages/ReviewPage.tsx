import { useCallback, useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import {
  Row,
  Col,
  Card,
  Alert,
  Tag,
  Button,
  Space,
  Descriptions,
  Progress,
  Typography,
  Select,
  Input,
  message,
  Spin,
  List,
} from 'antd'
import { api, GRADE_COLORS, GRADE_LABELS } from '../api'
import FundusViewer from '../components/FundusViewer'
import PatientQrCard from '../components/PatientQrCard'

const REASON_CODES = [
  { value: 'ai_overcall', label: 'AI 分级偏重' },
  { value: 'ai_undercall', label: 'AI 分级偏轻' },
  { value: 'lesion_missed', label: '遗漏病灶' },
  { value: 'lesion_false_positive', label: '病灶误报' },
  { value: 'quality_issue', label: '图像质量影响判读' },
  { value: 'clinical_context', label: '结合临床情况调整' },
  { value: 'other', label: '其他' },
]

export default function ReviewPage() {
  const { orderId } = useParams()
  const [data, setData] = useState<any>(null)
  const [loading, setLoading] = useState(true)
  const [finalGrade, setFinalGrade] = useState<number | null>(null)
  const [reasonCode, setReasonCode] = useState<string | null>(null)
  const [reasonText, setReasonText] = useState('')
  const [opinion, setOpinion] = useState('')
  const [selectedLesion, setSelectedLesion] = useState<any>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const { data: d } = await api.get(`/orders/${orderId}`)
      setData(d)
      const f = d.findings?.[0]
      if (f) setFinalGrade(f.dr_grade)
    } finally {
      setLoading(false)
    }
  }, [orderId])

  useEffect(() => {
    load()
  }, [load])

  async function submit(action: 'adopt' | 'modify' | 'reject') {
    if (action !== 'adopt' && !reasonCode && !reasonText.trim()) {
      message.error('修改或驳回必须填写理由')
      return
    }
    try {
      await api.post(`/orders/${orderId}/review`, {
        action,
        reason_code: reasonCode,
        reason_text: reasonText || null,
        final_grade: action === 'reject' ? null : finalGrade,
        doctor_opinion: opinion || null,
        signature: action === 'reject' ? null : 'SIGN',
      })
      message.success('提交成功')
      load()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '提交失败')
    }
  }

  if (loading) return <Spin />

  const finding = data?.findings?.[0]
  const report = data?.report
  const lesions = finding?.lesions || []
  const probs = finding?.grade_probabilities || []

  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      {finding?.rule_conflict && (
        <Alert
          type="error"
          showIcon
          message="模型与规则引擎结论冲突（相差 ≥2 级），本例已降级为「建议人工判读」"
          description="请结合下方 4:2:1 证据与病灶叠加图独立判读。"
        />
      )}
      {data?.order?.low_confidence && (
        <Alert type="warning" showIcon message="低置信度，请重点复核" />
      )}

      <Row gutter={12}>
        <Col span={8}>
          <Card title="眼底图像与病灶叠加">
            <FundusViewer
              imageUrl={data?.images?.[0]?.content_url}
              lesions={lesions}
              onSelectLesion={setSelectedLesion}
              selectedLesionId={selectedLesion?.id}
            />
            <List
              size="small"
              header={`检出病灶 ${lesions.length} 处`}
              dataSource={lesions.slice(0, 50)}
              style={{ marginTop: 12, maxHeight: 220, overflow: 'auto' }}
              renderItem={(l: any) => (
                <List.Item style={{ cursor: 'pointer' }} onClick={() => setSelectedLesion(l)}>
                  <Space>
                    <Tag>{l.type}</Tag>
                    <span style={{ fontSize: 12 }}>{l.quadrant}</span>
                    <span style={{ fontSize: 12, color: '#888' }}>
                      conf {Number(l.confidence).toFixed(2)}
                    </span>
                    {l.near_macula && <Tag color="orange">近黄斑</Tag>}
                  </Space>
                </List.Item>
              )}
            />
          </Card>
        </Col>

        <Col span={7}>
          <Card title="AI 分级与依据">
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label="AI 分级">
                <Tag color={GRADE_COLORS[finding?.dr_grade ?? 0]}>
                  {GRADE_LABELS[finding?.dr_grade ?? 0]}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="置信度">
                <Progress
                  percent={Math.round((finding?.confidence ?? 0) * 100)}
                  status={(finding?.confidence ?? 0) < 0.6 ? 'exception' : 'success'}
                />
              </Descriptions.Item>
              <Descriptions.Item label="DME 提示">{finding?.dme_level}</Descriptions.Item>
              <Descriptions.Item label="模型 / 知识库">
                {finding?.model_version} / {finding?.kb_version}
              </Descriptions.Item>
            </Descriptions>

            <Typography.Title level={5} style={{ marginTop: 16 }}>
              各级概率
            </Typography.Title>
            {probs.map((p: number, i: number) => (
              <div key={i} style={{ marginBottom: 4 }}>
                <span style={{ display: 'inline-block', width: 92, fontSize: 12 }}>
                  {GRADE_LABELS[i]}
                </span>
                <Progress
                  percent={Math.round(p * 100)}
                  size="small"
                  strokeColor={GRADE_COLORS[i]}
                />
              </div>
            ))}

            <Typography.Title level={5} style={{ marginTop: 16 }}>
              判定依据（可解释）
            </Typography.Title>
            <ul style={{ fontSize: 12, paddingLeft: 18 }}>
              {(finding?.evidence || []).map((e: string, i: number) => (
                <li key={i}>{e}</li>
              ))}
            </ul>

            <Typography.Title level={5}>象限计数</Typography.Title>
            <QuadrantGrid counts={finding?.quadrant_counts} />
          </Card>
        </Col>

        <Col span={9}>
          <Card title="报告草稿与依据引用" style={{ marginBottom: 12 }}>
            {report ? (
              <>
                <Alert type="info" message={report.summary_line} style={{ marginBottom: 12 }} />
                <Typography.Paragraph style={{ fontSize: 13 }}>
                  <b>病灶所见：</b>
                  {report.findings_text}
                </Typography.Paragraph>
                <Typography.Paragraph style={{ fontSize: 13 }}>
                  <b>随访建议：</b>
                  {report.advice_text}
                </Typography.Paragraph>
                <Typography.Paragraph style={{ fontSize: 13 }}>
                  <b>患者版：</b>
                  {report.patient_text}
                </Typography.Paragraph>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  生成方式：{report.generator}
                  {report.degraded ? '（已降级为模板输出）' : ''}
                </Typography.Text>

                <Typography.Title level={5}>依据引用（FR-5-02 强制）</Typography.Title>
                {(report.citations || []).map((c: any, i: number) => (
                  <div key={i} style={{ marginBottom: 6, fontSize: 12 }}>
                    <Tag color="cyan">[{i + 1}]</Tag>
                    <b>{c.title}</b>
                    <div style={{ color: '#666', marginLeft: 24 }}>
                      {c.source_doc} · {c.version}
                      {c.effective_date ? ` · 生效 ${c.effective_date}` : ''}
                      {c.publisher ? ` · ${c.publisher}` : ''}
                    </div>
                  </div>
                ))}
                {!report.citations?.length && (
                  <Alert type="warning" message="无引用，报告不可签发（FR-5-02）" />
                )}
              </>
            ) : (
              <Alert type="warning" message="报告尚未生成" />
            )}
          </Card>

          <Card title="复核与签名">
            <Space direction="vertical" style={{ width: '100%' }}>
              <Space>
                <span>最终分级</span>
                <Select
                  value={finalGrade ?? undefined}
                  style={{ width: 180 }}
                  onChange={setFinalGrade}
                  options={[0, 1, 2, 3, 4].map((g) => ({ value: g, label: GRADE_LABELS[g] }))}
                />
              </Space>
              <Space>
                <span style={{ width: 60 }}>修改理由</span>
                <Select
                  allowClear
                  placeholder="选择理由代码"
                  style={{ width: 180 }}
                  value={reasonCode ?? undefined}
                  onChange={setReasonCode}
                  options={REASON_CODES}
                />
              </Space>
              <Input.TextArea
                rows={2}
                placeholder="理由说明（修改/驳回必填，FR-7-03）"
                value={reasonText}
                onChange={(e) => setReasonText(e.target.value)}
              />
              <Input.TextArea
                rows={3}
                placeholder="医师意见（将写入报告）"
                value={opinion}
                onChange={(e) => setOpinion(e.target.value)}
              />
              <Space>
                <Button type="primary" onClick={() => submit('adopt')}>
                  采纳并签名
                </Button>
                <Button onClick={() => submit('modify')}>修改后签名</Button>
                <Button danger onClick={() => submit('reject')}>
                  驳回转人工
                </Button>
              </Space>
            </Space>
          </Card>

          <PatientQrCard orderId={orderId!} signed={!!report?.signed_at} />
        </Col>
      </Row>
    </Space>
  )
}

function QuadrantGrid({ counts }: { counts?: any }) {
  const q = counts?.quadrant_total || {}
  const he = counts?.quadrant_he || {}
  const labels = ['SI', 'ST', 'NI', 'NT']
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2,1fr)', gap: 6 }}>
      {labels.map((k) => (
        <div key={k} style={{ border: '1px solid #eee', padding: 6, borderRadius: 4 }}>
          <div style={{ fontSize: 11, color: '#888' }}>{k}</div>
          <div style={{ fontSize: 15, fontWeight: 600 }}>{q[k] ?? 0} 处</div>
          <div style={{ fontSize: 11, color: '#b45309' }}>出血 {he[k] ?? 0}</div>
        </div>
      ))}
    </div>
  )
}
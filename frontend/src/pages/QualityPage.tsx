import { useEffect, useState } from 'react'
import { Card, Space, Table, Tag, Alert, Row, Col, Statistic, Progress, Button } from 'antd'
import { api } from '../api'

export default function QualityPage() {
  const [consistency, setConsistency] = useState<any>(null)
  const [drift, setDrift] = useState<any[]>([])
  const [ops, setOps] = useState<any>(null)
  const [deviations, setDeviations] = useState<any[]>([])
  const [audit, setAudit] = useState<any>(null)

  async function load() {
    const [c, d, o, dv] = await Promise.all([
      api.get('/qc/consistency'),
      api.get('/qc/drift'),
      api.get('/qc/operational'),
      api.get('/qc/deviations?limit=50'),
    ])
    setConsistency(c.data)
    setDrift(d.data)
    setOps(o.data)
    setDeviations(dv.data)
    const a = await api.get('/audit/verify')
    setAudit(a.data)
  }

  useEffect(() => {
    load()
  }, [])

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      {drift.some((x) => x.triggered) && (
        <Alert
          type="warning"
          showIcon
          message="检测到漂移告警"
          description="请检查输入分布（亮度、设备、人群）与医师修改率变化。"
        />
      )}

      <Row gutter={16}>
        <Col span={6}>
          <Card title="医师采纳率">
            <Progress
              type="circle"
              percent={Math.round((consistency?.adoption_rate ?? 0) * 100)}
              strokeColor="#16a34a"
            />
          </Card>
        </Col>
        <Col span={6}>
          <Card title="修改率">
            <Progress
              type="circle"
              percent={Math.round((consistency?.modify_rate ?? 0) * 100)}
              strokeColor="#d97706"
            />
          </Card>
        </Col>
        <Col span={6}>
          <Card title="加权 Kappa">
            <Statistic
              value={consistency?.kappa ?? '—'}
              precision={consistency?.kappa != null ? 4 : undefined}
            />
          </Card>
        </Col>
        <Col span={6}>
          <Card title="退图率 / P95 推理">
            <Statistic
              value={ops ? `${(ops.reject_rate * 100).toFixed(1)}%` : '—'}
              suffix={ops ? ` / ${ops.p95_latency_ms}ms` : ''}
            />
          </Card>
        </Col>
      </Row>

      <Row gutter={16}>
        <Col span={12}>
          <Card title="漂移告警（FR-9-02）">
            <Table
              rowKey={(r) => r.metric}
              dataSource={drift}
              pagination={false}
              columns={[
                { title: '指标', dataIndex: 'metric' },
                {
                  title: '当前值',
                  dataIndex: 'value',
                  render: (v: number) => v.toFixed(4),
                },
                {
                  title: '阈值',
                  dataIndex: 'threshold',
                  render: (v: number) => v.toFixed(4),
                },
                {
                  title: '状态',
                  dataIndex: 'triggered',
                  render: (v: boolean) => (
                    <Tag color={v ? 'red' : 'green'}>{v ? '告警' : '正常'}</Tag>
                  ),
                },
              ]}
            />
          </Card>
        </Col>
        <Col span={12}>
          <Card title="漏诊复盘样本（AI 判轻、医师判重，FR-9-03）">
            <Table
              rowKey="id"
              dataSource={deviations}
              pagination={{ pageSize: 6 }}
              columns={[
                { title: 'AI', dataIndex: 'ai_grade', width: 60 },
                { title: '医师', dataIndex: 'final_grade', width: 60 },
                { title: '偏移', dataIndex: 'delta', width: 60 },
                { title: '理由', dataIndex: 'reason_text' },
              ]}
            />
          </Card>
        </Col>
      </Row>

      <Card
        title="审计链完整性（FR-10-02）"
        extra={
          <Button size="small" onClick={load}>
            刷新
          </Button>
        }
      >
        {audit ? (
          <Space>
            <Tag color={audit.ok ? 'green' : 'red'}>{audit.ok ? '哈希链完整' : '哈希链断裂'}</Tag>
            <span>已校验 {audit.checked} 条</span>
            {audit.head && <span>链头 {String(audit.head).slice(0, 16)}…</span>}
          </Space>
        ) : (
          <span>校验中…</span>
        )}
      </Card>
    </Space>
  )
}
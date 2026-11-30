import { useEffect, useState } from 'react'
import { Table, Tag, Button, Card, Space, Typography, Statistic, Row, Col, Alert } from 'antd'
import { useNavigate } from 'react-router-dom'
import { api, STATUS_LABELS, type Order } from '../api'

export default function WorklistPage() {
  const [rows, setRows] = useState<Order[]>([])
  const [loading, setLoading] = useState(false)
  const nav = useNavigate()

  async function load() {
    setLoading(true)
    try {
      const { data } = await api.get('/orders')
      setRows(data)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  const pending = rows.filter((r) => r.status === 'Draft' || r.status === 'InReview')
  const signed = rows.filter((r) => r.status === 'Signed')
  const rejected = rows.filter((r) => r.status === 'Rejected')
  const highRisk = rows.filter((r) => r.low_confidence)

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Row gutter={16}>
        <Col span={6}>
          <Card>
            <Statistic title="待复核" value={pending.length} valueStyle={{ color: '#d97706' }} />
          </Card>
        </Col>
        <Col span={6}>
          <Card>
            <Statistic title="已签发" value={signed.length} valueStyle={{ color: '#16a34a' }} />
          </Card>
        </Col>
        <Col span={6}>
          <Card>
            <Statistic title="已退图" value={rejected.length} valueStyle={{ color: '#dc2626' }} />
          </Card>
        </Col>
        <Col span={6}>
          <Card>
            <Statistic
              title="低置信优先复核"
              value={highRisk.length}
              valueStyle={{ color: '#7f1d1d' }}
            />
          </Card>
        </Col>
      </Row>

      {highRisk.length > 0 && (
        <Alert
          type="warning"
          showIcon
          message={`存在 ${highRisk.length} 例低置信度报告，已强制置顶优先复核`}
        />
      )}

      <Card title="待复核队列（按风险分排序，FR-7-01）">
        <Table
          rowKey="id"
          loading={loading}
          dataSource={rows}
          pagination={{ pageSize: 20 }}
          columns={[
            { title: '检查号', dataIndex: 'order_no', width: 220 },
            {
              title: '状态',
              dataIndex: 'status',
              width: 110,
              render: (s: string) => <Tag>{STATUS_LABELS[s] || s}</Tag>,
            },
            {
              title: '风险分',
              dataIndex: 'risk_score',
              width: 140,
              sorter: (a: Order, b: Order) => a.risk_score - b.risk_score,
              render: (v: number, r: Order) => (
                <Space>
                  <span>{v.toFixed(1)}</span>
                  {r.low_confidence && <Tag color="red">低置信</Tag>}
                </Space>
              ),
            },
            {
              title: '创建时间',
              dataIndex: 'created_at',
              width: 190,
              render: (v: string) => new Date(v).toLocaleString(),
            },
            {
              title: '操作',
              width: 120,
              render: (_: any, r: Order) => (
                <Button type="link" onClick={() => nav(`/review/${r.id}`)}>
                  打开复核
                </Button>
              ),
            },
          ]}
        />
      </Card>

      <Typography.Text type="secondary">
        提示：排序与标记仅代表 AI 风险提示，不构成诊断结论。
      </Typography.Text>
    </Space>
  )
}
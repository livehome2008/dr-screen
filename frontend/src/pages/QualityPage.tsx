import { useEffect, useState } from 'react'
import { Card, Space, Table, Tag, Alert, Row, Col, Statistic, Progress, Button, message } from 'antd'
import { api, GRADE_LABELS } from '../api'

//: 随访建议动作（后端 app/followup/service.py 产出两种值）
const ACTION_LABELS: Record<string, string> = {
  referral: '转诊至眼科',
  recheck: '定期复查',
}

export default function QualityPage() {
  const [consistency, setConsistency] = useState<any>(null)
  const [drift, setDrift] = useState<any[]>([])
  const [ops, setOps] = useState<any>(null)
  const [deviations, setDeviations] = useState<any[]>([])
  const [audit, setAudit] = useState<any>(null)
  // 失访预警（FR-8-06）
  const [overdue, setOverdue] = useState<any>(null)
  const [scanning, setScanning] = useState(false)

  async function load() {
    // 逐个独立加载，互不影响。
    //
    // **为什么不用 Promise.all**：这些端点的角色要求不一样 ——
    // `/audit/verify` 要 ADMIN/AUDITOR，`/followups/overdue` 要质控/眼科。
    // 医师角色登录时，`Promise.all` 里任何一个 403 都会让**整组**失败，
    // 结果是看板上一片空白（连医师有权看的漂移告警也一起没了）。
    // 逐个 catch 之后，无权的部分静默跳过，有权的正常显示。
    const [c, d, o, dv] = await Promise.all([
      api.get('/qc/consistency').catch(() => null),
      api.get('/qc/drift').catch(() => null),
      api.get('/qc/operational').catch(() => null),
      api.get('/qc/deviations?limit=50').catch(() => null),
    ])
    if (c) setConsistency(c.data)
    setDrift(d?.data ?? [])
    if (o) setOps(o.data)
    setDeviations(dv?.data ?? [])
    const a = await api.get('/audit/verify').catch(() => null)
    setAudit(a?.data ?? null)
    // 失访预警是**只读**清单 —— 加载它不会产生副作用
    const f = await api.get('/followups/overdue').catch(() => null)
    setOverdue(f?.data ?? null)
  }

  /** 手动触发一次失访预警扫描（运维兜底，不依赖后台调度器）。 */
  async function runScan() {
    setScanning(true)
    try {
      const { data } = await api.post('/followups/scan')
      message.success(`扫描完成：${data.scanned} 条到期，已通知 ${data.notified} 条`)
      const f = await api.get('/followups/overdue')
      setOverdue(f.data)
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '扫描失败')
    } finally {
      setScanning(false)
    }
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

      {overdue && (
        <Card
          title="失访预警清单（FR-8-06）"
          extra={
            <Space>
              <Tag color={overdue.overdue_count > 0 ? 'red' : 'green'}>
                已超期 {overdue.overdue_count ?? 0} / 共 {overdue.count ?? 0}
              </Tag>
              <Button size="small" loading={scanning} onClick={runScan}>
                立即扫描并通知
              </Button>
            </Space>
          }
        >
          <Alert
            type="info"
            showIcon
            style={{ marginBottom: 12 }}
            message={`提前 ${overdue.days_before ?? 14} 天进入待联系清单`}
            description="清单为只读视图。实际外发短信与标记已提醒由「立即扫描并通知」或后台调度器执行。"
          />
          <Table
            rowKey="plan_id"
            size="small"
            dataSource={overdue.items || []}
            pagination={{ pageSize: 6 }}
            columns={[
              {
                title: '分级',
                dataIndex: 'grade',
                width: 90,
                render: (g: number) => GRADE_LABELS[g] ?? g,
              },
              { title: '检查单', dataIndex: 'order_no', width: 120 },
              { title: '到期日', dataIndex: 'due_date', width: 110 },
              {
                title: '距到期',
                dataIndex: 'days_until_due',
                width: 80,
                render: (d: number) => (d < 0 ? `超期 ${-d} 天` : `${d} 天`),
              },
              {
                title: '状态',
                dataIndex: 'overdue',
                width: 90,
                render: (v: boolean) => (
                  <Tag color={v ? 'red' : 'orange'}>{v ? '已超期' : '即将到期'}</Tag>
                ),
              },
              { title: '建议', dataIndex: 'action', render: (v: string) => ACTION_LABELS[v] ?? v },
            ]}
          />
        </Card>
      )}
    </Space>
  )
}
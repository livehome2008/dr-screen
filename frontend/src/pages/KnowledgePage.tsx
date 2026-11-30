import { useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Input,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd'
import { api } from '../api'

const STATUS_LABELS: Record<string, string> = {
  draft: '草稿',
  review: '待复核',
  active: '生效',
  deprecated: '已废弃',
}

const STATUS_COLORS: Record<string, string> = {
  draft: 'default',
  review: 'gold',
  active: 'green',
  deprecated: 'red',
}

export default function KnowledgePage() {
  const [stats, setStats] = useState<any>(null)
  const [entries, setEntries] = useState<any[]>([])
  const [q, setQ] = useState('')
  const [hits, setHits] = useState<any[]>([])
  const [answer, setAnswer] = useState<any>(null)
  const [question, setQuestion] = useState('')
  const [audience, setAudience] = useState<'doctor' | 'patient'>('doctor')
  const [governance, setGovernance] = useState<any>(null)
  const [due, setDue] = useState<any[]>([])

  useEffect(() => {
    api.get('/kb/stats').then(({ data }) => setStats(data))
    api.get('/kb/entries?limit=200').then(({ data }) => setEntries(data))
    loadGovernance()
  }, [])

  async function loadGovernance() {
    try {
      const { data } = await api.get('/kb/governance')
      setGovernance(data)
    } catch {
      // 无权限时静默 —— 治理面板对非管理员不可见
      setGovernance(null)
    }
    try {
      const { data } = await api.get('/kb/review-due')
      setDue(data.items || [])
    } catch {
      setDue([])
    }
  }

  async function doSearch() {
    const { data } = await api.get('/kb/search', { params: { q, top_k: 8 } })
    setHits(data.hits)
  }

  async function doAsk() {
    const { data } = await api.post('/ask', { question, audience })
    setAnswer(data)
  }

  async function publish(entryId: string) {
    try {
      await api.post(`/kb/entries/${entryId}/publish`)
      message.success('已发布')
      reload()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '发布失败')
    }
  }

  async function review(entryId: string, decision: 'approve' | 'reject') {
    try {
      await api.post(`/kb/entries/${entryId}/review`, { decision })
      message.success(decision === 'approve' ? '已通过' : '已驳回')
      reload()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '复核失败')
    }
  }

  async function submit(entryId: string) {
    try {
      await api.post(`/kb/entries/${entryId}/submit`)
      message.success('已提交复核')
      reload()
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '提交失败')
    }
  }

  function reload() {
    api.get('/kb/entries?limit=200').then(({ data }) => setEntries(data))
    api.get('/kb/stats').then(({ data }) => setStats(data))
    loadGovernance()
  }

  const g = governance?.governance

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message="知识中枢（RAG）"
        description="当前知识库为工程演示语料。正式注册版本须由医学部基于获授权指南原文逐条录入，并执行双人复核发布流程。"
      />

      {stats && (
        <Card size="small">
          <Space wrap>
            <Tag color="cyan">版本 {stats.kb_version}</Tag>
            <Tag>条目 {stats.index?.total ?? 0}</Tag>
            {Object.entries(stats.index?.by_domain || {}).map(([d, n]: any) => (
              <Tag key={d}>{d}: {n}</Tag>
            ))}
            <Tag color={stats.index?.embedder === 'tfidf-fallback' ? 'orange' : 'green'}>
              向量化：{stats.index?.embedder}
            </Tag>
          </Space>
        </Card>
      )}

      <Tabs
        items={[
          {
            key: 'ask',
            label: '问答（医生 / 患者）',
            children: (
              <Card>
                <Space direction="vertical" style={{ width: '100%' }}>
                  <Space>
                    <Input
                      style={{ width: 480 }}
                      placeholder="例如：重度 NPDR 合并妊娠该怎么处理"
                      value={question}
                      onChange={(e) => setQuestion(e.target.value)}
                    />
                    <Select
                      value={audience}
                      style={{ width: 120 }}
                      onChange={setAudience}
                      options={[
                        { value: 'doctor', label: '医生侧' },
                        { value: 'patient', label: '患者侧' },
                      ]}
                    />
                    <Button type="primary" onClick={doAsk}>
                      提问
                    </Button>
                  </Space>

                  {answer && (
                    <>
                      <Alert
                        type={answer.refused ? 'warning' : 'success'}
                        message={answer.refused ? '已拒答 / 低置信' : '回答'}
                        description={answer.answer}
                      />
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        生成方式：{answer.generator} · 置信度{' '}
                        {Number(answer.confidence).toFixed(3)}
                        {answer.refusal_reason ? ` · 原因 ${answer.refusal_reason}` : ''}
                      </Typography.Text>
                      <div>
                        {(answer.citations || []).map((c: any, i: number) => (
                          <div key={i} style={{ fontSize: 12, marginBottom: 4 }}>
                            <Tag color="cyan">[{i + 1}]</Tag>
                            <b>{c.title}</b>
                            <span style={{ color: '#888', marginLeft: 8 }}>
                              {c.source_doc} · {c.version}
                              {c.effective_date ? ` · 生效 ${c.effective_date}` : ''}
                            </span>
                          </div>
                        ))}
                      </div>
                    </>
                  )}
                </Space>
              </Card>
            ),
          },
          {
            key: 'search',
            label: '检索调试',
            children: (
              <Card>
                <Space style={{ marginBottom: 12 }}>
                  <Input
                    style={{ width: 400 }}
                    placeholder="检索关键词"
                    value={q}
                    onChange={(e) => setQ(e.target.value)}
                    onPressEnter={doSearch}
                  />
                  <Button type="primary" onClick={doSearch}>
                    检索
                  </Button>
                </Space>
                <Table
                  rowKey="entry_id"
                  dataSource={hits}
                  pagination={{ pageSize: 8 }}
                  columns={[
                    { title: '条目', dataIndex: 'title' },
                    { title: '域', dataIndex: 'domain', width: 70 },
                    { title: '来源', dataIndex: 'source_doc' },
                    { title: '版本', dataIndex: 'version', width: 90 },
                    { title: '生效', dataIndex: 'effective_date', width: 110 },
                    {
                      title: '分数',
                      dataIndex: 'score',
                      width: 80,
                      render: (v: number) => v.toFixed(3),
                    },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: 'entries',
            label: '条目清单',
            children: (
              <Card>
                <Table
                  rowKey="id"
                  dataSource={entries}
                  pagination={{ pageSize: 20 }}
                  columns={[
                    { title: 'ID', dataIndex: 'id', width: 150 },
                    { title: '域', dataIndex: 'domain', width: 60 },
                    { title: '标题', dataIndex: 'title' },
                    { title: '版本', dataIndex: 'version', width: 90 },
                    {
                      title: '状态',
                      dataIndex: 'status',
                      width: 90,
                      render: (v: string) => (
                        <Tag color={STATUS_COLORS[v]}>{STATUS_LABELS[v] || v}</Tag>
                      ),
                    },
                    {
                      title: '权限',
                      dataIndex: 'access_level',
                      width: 80,
                      render: (v: string) => <Tag>{v}</Tag>,
                    },
                    {
                      title: '录入人',
                      dataIndex: 'author_name',
                      width: 100,
                      render: (v?: string) => v || '-',
                    },
                    {
                      title: '下次复审',
                      dataIndex: 'next_review_date',
                      width: 110,
                      render: (v?: string) => v || '-',
                    },
                    {
                      title: '操作',
                      width: 180,
                      render: (_: any, row: any) => (
                        <Space size={4}>
                          {row.status === 'draft' && (
                            <Button size="small" onClick={() => submit(row.id)}>
                              提交复核
                            </Button>
                          )}
                          {row.status === 'review' && (
                            <>
                              <Button size="small" onClick={() => review(row.id, 'approve')}>
                                通过
                              </Button>
                              <Button
                                size="small"
                                danger
                                onClick={() => review(row.id, 'reject')}
                              >
                                驳回
                              </Button>
                              <Button size="small" type="primary" onClick={() => publish(row.id)}>
                                发布
                              </Button>
                            </>
                          )}
                        </Space>
                      ),
                    },
                  ]}
                />
              </Card>
            ),
          },
          {
            key: 'governance',
            label: '治理看板',
            children: (
              <Space direction="vertical" size={16} style={{ width: '100%' }}>
                {!governance && (
                  <Alert
                    type="info"
                    showIcon
                    message="无权限查看治理看板"
                    description="治理看板仅对知识管理员 / 系统管理员 / 审计员开放。"
                  />
                )}
                {g && (
                  <>
                    <Card size="small" title="治理现状">
                      <Descriptions size="small" column={3} bordered>
                        <Descriptions.Item label="条目总数">{g.total}</Descriptions.Item>
                        <Descriptions.Item label="需最少审批人">
                          {g.min_approvers}
                        </Descriptions.Item>
                        <Descriptions.Item label="复审到期">
                          <Tag color={g.review_due_count > 0 ? 'orange' : 'green'}>
                            {g.review_due_count}
                          </Tag>
                        </Descriptions.Item>
                        {Object.entries(g.by_status || {}).map(([k, v]: any) => (
                          <Descriptions.Item key={k} label={STATUS_LABELS[k] || k}>
                            {v}
                          </Descriptions.Item>
                        ))}
                      </Descriptions>
                    </Card>

                    {(g.entries_missing_metadata?.length > 0 ||
                      g.entries_missing_source?.length > 0) && (
                      <Alert
                        type="warning"
                        showIcon
                        message="存在元数据缺失的条目"
                        description={
                          <div>
                            {g.entries_missing_metadata?.length > 0 && (
                              <div>
                                元数据不完整：
                                {g.entries_missing_metadata.join('、')}
                              </div>
                            )}
                            {g.entries_missing_source?.length > 0 && (
                              <div>
                                缺来源：{g.entries_missing_source.join('、')}
                              </div>
                            )}
                          </div>
                        }
                      />
                    )}

                    <Card size="small" title="到期需复审（逾期者已从检索中排除）">
                      <Table
                        rowKey="entry_id"
                        dataSource={due}
                        pagination={{ pageSize: 10 }}
                        locale={{ emptyText: '无到期条目' }}
                        columns={[
                          { title: 'ID', dataIndex: 'entry_id', width: 160 },
                          { title: '域', dataIndex: 'domain', width: 60 },
                          { title: '标题', dataIndex: 'title' },
                          {
                            title: '下次复审',
                            dataIndex: 'next_review_date',
                            width: 110,
                            render: (v?: string) => v || '-',
                          },
                          {
                            title: '逾期天数',
                            dataIndex: 'days_overdue',
                            width: 90,
                            render: (v: number) => (v > 0 ? `${v} 天` : '-'),
                          },
                          {
                            title: '状态',
                            dataIndex: 'expired',
                            width: 90,
                            render: (v: boolean) =>
                              v ? <Tag color="red">已过期</Tag> : <Tag color="orange">待复审</Tag>,
                          },
                        ]}
                      />
                    </Card>

                    <Card size="small" title="来源授权登记">
                      <Table
                        rowKey="key"
                        dataSource={Object.entries(
                          governance.manifest?.sources || {}
                        ).map(([k, v]: any) => ({ key: k, ...v }))}
                        pagination={{ pageSize: 10 }}
                        columns={[
                          { title: '来源标识', dataIndex: 'key' },
                          { title: '发布机构', dataIndex: 'publisher' },
                          { title: '版本', dataIndex: 'version', width: 90 },
                          {
                            title: '授权状态',
                            dataIndex: 'authorized',
                            width: 100,
                            render: (v: boolean) =>
                              v ? <Tag color="green">已登记</Tag> : <Tag color="red">未授权</Tag>,
                          },
                        ]}
                      />
                    </Card>
                  </>
                )}
              </Space>
            ),
          },
        ]}
      />
    </Space>
  )
}

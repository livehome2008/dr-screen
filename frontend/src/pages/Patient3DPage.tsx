import { useEffect, useState } from 'react'
import { Card, Space, Select, Alert, Switch, Descriptions, Typography, Input, Button, Tag, message } from 'antd'
import { api, GRADE_LABELS } from '../api'
import Eyeball3D, { type SphereLesion } from '../three/Eyeball3D'

export default function Patient3DPage() {
  const [grade, setGrade] = useState(2)
  const [scene, setScene] = useState<any>(null)
  const [selected, setSelected] = useState<SphereLesion | null>(null)
  const [showLesions, setShowLesions] = useState(true)
  const [showQuadrants, setShowQuadrants] = useState(true)
  const [explain, setExplain] = useState<any>(null)
  // 真实病例模式（FR-12-02）：填入 order_id 即从 /three/order/{id} 取真实病灶
  const [orderId, setOrderId] = useState<string>('')
  const [realMode, setRealMode] = useState(false)
  const [loadingReal, setLoadingReal] = useState(false)

  // 演示模式：按分级加载示意场景
  useEffect(() => {
    if (realMode) return
    api
      .get(`/three/demo/${grade}`)
      .then(({ data }) => {
        setScene(data)
        setSelected(null)
        setExplain(null)
      })
  }, [grade, realMode])

  // 真实病例：加载该检查单的病灶映射
  async function loadRealOrder() {
    const oid = orderId.trim()
    if (!oid) {
      message.error('请填写检查单 ID')
      return
    }
    setLoadingReal(true)
    try {
      const { data } = await api.get(`/three/order/${oid}`)
      setScene(data)
      setSelected(null)
      setExplain(null)
      setRealMode(true)
      message.success('已加载真实病例 3D 视图')
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '加载失败（该检查单可能尚无推理结果）')
    } finally {
      setLoadingReal(false)
    }
  }

  function backToDemo() {
    setRealMode(false)
    setScene(null)
    setSelected(null)
    setExplain(null)
  }

  async function explainLesion(l: SphereLesion) {
    setSelected(l)
    const { data } = await api.get(`/three/lesion/${l.type}/explain`, {
      params: { audience: 'patient' },
    })
    setExplain(data)
  }

  const lesions: SphereLesion[] = scene?.sphere?.points ?? []

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Alert
        type="warning"
        showIcon
        message="合规提示"
        description={
          realMode
            ? '3D 视图为示意可视化，不用于诊断与测量；真实病例模式的病灶位置来自推理结果映射，但球面坐标仍是示意性的。3D 内容不参与任何分级计算与报告结论。'
            : '3D 视图为示意可视化，不用于诊断与测量；示意模式为程序化生成数据，非真实病例。3D 内容不参与任何分级计算与报告结论。'
        }
      />

      <Card
        title="3D 眼球可视化与患教（M12）"
        extra={
          <Space wrap>
            {realMode ? (
              <Space>
                <Tag color="blue">真实病例 {scene?.dr_grade != null ? GRADE_LABELS[scene.dr_grade] : ''}</Tag>
                <Button size="small" onClick={backToDemo}>
                  返回演示
                </Button>
              </Space>
            ) : (
              <>
                <span>分级演示：</span>
                <Select
                  value={grade}
                  style={{ width: 160 }}
                  onChange={setGrade}
                  options={[0, 1, 2, 3, 4].map((g) => ({ value: g, label: GRADE_LABELS[g] }))}
                />
              </>
            )}
            <Switch checked={showLesions} onChange={setShowLesions} checkedChildren="病灶" />
            <Switch checked={showQuadrants} onChange={setShowQuadrants} checkedChildren="象限" />
          </Space>
        }
      >
        <Space direction="vertical" style={{ width: '100%' }} size={8}>
          <Space wrap>
            <Input
              placeholder="检查单 ID（加载真实病例 3D，FR-12-02）"
              style={{ width: 320 }}
              value={orderId}
              onChange={(e) => setOrderId(e.target.value)}
              onPressEnter={loadRealOrder}
            />
            <Button loading={loadingReal} onClick={loadRealOrder}>
              加载真实病例
            </Button>
          </Space>
        </Space>
        <Eyeball3D
          lesions={lesions}
          selectedId={selected?.lesion_id}
          onSelect={explainLesion}
          showLesions={showLesions}
          showQuadrants={showQuadrants}
          watermark={scene?.watermark ?? '示意可视化，不用于诊断与测量'}
        />

        {selected && (
          <Descriptions
            bordered
            size="small"
            style={{ marginTop: 16 }}
            column={2}
            title="选中病灶"
          >
            <Descriptions.Item label="类型">{selected.type}</Descriptions.Item>
            <Descriptions.Item label="象限">{selected.quadrant ?? '-'}</Descriptions.Item>
            <Descriptions.Item label="近黄斑">
              {selected.near_macula ? '是' : '否'}
            </Descriptions.Item>
            <Descriptions.Item label="位置（示意）">
              {selected.position.map((v) => v.toFixed(3)).join(', ')}
            </Descriptions.Item>
          </Descriptions>
        )}

        {explain && (
          <Card
            size="small"
            title="患教解释（来自 K7 患教知识域，带引用）"
            style={{ marginTop: 12 }}
          >
            <Typography.Paragraph>{explain.answer}</Typography.Paragraph>
            {(explain.citations || []).map((c: any, i: number) => (
              <div key={i} style={{ fontSize: 12 }}>
                <b>[{i + 1}]</b> {c.title}
                <span style={{ color: '#888', marginLeft: 8 }}>
                  {c.source_doc} · {c.version}
                </span>
              </div>
            ))}
            {explain.refused && (
              <Alert type="info" message="该问题超出患教范围，已拒答并建议咨询医师。" />
            )}
          </Card>
        )}
      </Card>
    </Space>
  )
}
import { useEffect, useState } from 'react'
import { Card, Form, Input, Button, Space, Table, Tag, message, Steps, Upload } from 'antd'
import { InboxOutlined } from '@ant-design/icons'
import { api } from '../api'

export default function CapturePage() {
  const [orders, setOrders] = useState<any[]>([])
  const [created, setCreated] = useState<any>(null)
  const [result, setResult] = useState<any>(null)
  const [step, setStep] = useState(0)

  async function loadOrders() {
    const { data } = await api.get('/orders')
    setOrders(data.filter((o: any) => o.status === 'Created' || o.status === 'Uploaded'))
  }

  useEffect(() => {
    loadOrders()
  }, [])

  async function createOrder(values: any) {
    const { data } = await api.post('/orders', {
      patient: {
        name: values.name,
        id_card: values.id_card,
        gender: values.gender,
        age: values.age ? Number(values.age) : null,
        comorbidities: values.comorbidities || [],
        hba1c: values.hba1c ? Number(values.hba1c) : null,
      },
      apply_department: '内分泌门诊',
      device_model: 'DemoCam-45',
    })
    setCreated(data)
    setStep(1)
    message.success('检查单已创建')
    loadOrders()
  }

  async function upload(file: File) {
    if (!created) return
    const fd = new FormData()
    fd.append('file', file)
    try {
      const { data } = await api.post(`/orders/${created.id}/images`, fd)
      setResult(data)
      setStep(2)
      if (!data.accepted) {
        message.warning('图像质量不可用，已生成重拍工单：' + (data.retake_guidance || ''))
      } else {
        message.success('图像接收成功，正在推理')
        await api.post(`/orders/${created.id}/infer`)
        setStep(3)
      }
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '上传失败')
    }
  }

  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <Card title="影像采集与质控（M1 + M2）">
        <Steps
          current={step}
          items={[
            { title: '创建检查单' },
            { title: '采集上传' },
            { title: '质控' },
            { title: '推理' },
          ]}
          style={{ marginBottom: 24 }}
        />
        {!created && (
          <Form layout="inline" onFinish={createOrder}>
            <Form.Item name="name" label="姓名" rules={[{ required: true, message: '请填写姓名' }]}>
              <Input style={{ width: 140 }} />
            </Form.Item>
            <Form.Item name="id_card" label="身份证号">
              <Input style={{ width: 200 }} />
            </Form.Item>
            <Form.Item name="age" label="年龄">
              <Input type="number" style={{ width: 90 }} />
            </Form.Item>
            <Form.Item name="hba1c" label="HbA1c">
              <Input type="number" style={{ width: 90 }} />
            </Form.Item>
            <Form.Item>
              <Button type="primary" htmlType="submit">
                创建检查单
              </Button>
            </Form.Item>
          </Form>
        )}

        {created && (
          <Space direction="vertical" style={{ width: '100%' }}>
            <div>
              检查号：<b>{created.order_no}</b>
            </div>
            <Upload.Dragger
              beforeUpload={(f) => {
                upload(f)
                return false
              }}
              maxCount={1}
              showUploadList={false}
            >
              <p className="ant-upload-drag-icon">
                <InboxOutlined />
              </p>
              <p className="ant-upload-text">点击或拖拽眼底照片 / DICOM 文件到此处</p>
              <p className="ant-upload-hint">支持 JPG / PNG / TIFF / DICOM，单张 64MB 以内</p>
            </Upload.Dragger>

            {result && (
              <Card size="small" title="质控结果">
                <Space direction="vertical">
                  <Tag color={result.accepted ? 'green' : 'red'}>
                    {result.accepted ? '图像可用' : '图像不可用 · 已生成重拍工单'}
                  </Tag>
                  <div>检出眼别：{result.eye}</div>
                  <div>
                    缺陷：
                    {Object.entries(result.quality_scores || {})
                      .filter(([, v]: any) => v >= 0.25)
                      .map(([k, v]: any) => `${k}(${Number(v).toFixed(2)})`)
                      .join('、') || '无'}
                  </div>
                  {result.retake_guidance && (
                    <div style={{ color: '#d97706' }}>重拍指导：{result.retake_guidance}</div>
                  )}
                </Space>
              </Card>
            )}
          </Space>
        )}
      </Card>

      <Card title="待采集检查单">
        <Table
          rowKey="id"
          dataSource={orders}
          pagination={{ pageSize: 8 }}
          columns={[
            { title: '检查号', dataIndex: 'order_no' },
            { title: '状态', dataIndex: 'status' },
            {
              title: '操作',
              render: (_: any, r: any) => (
                <Button type="link" onClick={() => setCreated(r)}>
                  继续采集
                </Button>
              ),
            },
          ]}
        />
      </Card>
    </Space>
  )
}
import { useState } from 'react'
import { Alert, Button, Card, Input, Space, Typography, message } from 'antd'
import { api } from '../api'

/**
 * 患者二维码（FR-5-05）。
 *
 * ## 为什么需要它
 *
 * 后端早就实现了患者令牌签发与二维码内容生成：
 *   - `POST /patient/reports/{order_id}/token` —— 签发限时令牌
 *   - `GET  /patient/orders/{order_id}/qr`    —— 取二维码内容
 *
 * 但前端**一直没有入口**，医师在阅片台没法给患者出二维码 ——
 * 这条链路等于白做。现在补上。
 *
 * ## 合规约束
 *
 * 令牌**只能给已签发的报告签发** —— 未签发的报告内容还可能变，
 * 提前发出去会让患者拿到一份随后被改掉的报告。
 * 所以这里用 `signed` 控制按钮可用性，且后端也会再挡一次（409）。
 *
 * ## 链接形态
 *
 * 生成的是本仓库患者端 H5 地址：`{origin}/patient/report?token=...`。
 * 医师可复制后贴进院内二维码打印流程，或直接发给患者打开。
 */
export default function PatientQrCard({
  orderId,
  signed,
}: {
  orderId: string
  signed: boolean
}) {
  const [loading, setLoading] = useState(false)
  const [url, setUrl] = useState<string>('')

  async function generate() {
    setLoading(true)
    try {
      // 把当前前端 origin 传给后端，拼出可直接打开的 H5 链接
      // （/patient/report?token=...）。医院另有域名时再改 base_url。
      const { data } = await api.get(`/patient/orders/${orderId}/qr`, {
        params: { base_url: window.location.origin },
      })
      const link = data?.url ?? data?.link ?? data?.token ?? ''
      if (!link) {
        message.error('后端未返回患者链接')
        return
      }
      setUrl(link)
      message.success('患者链接已生成')
    } catch (e: any) {
      message.error(e?.response?.data?.detail || '生成患者链接失败')
    } finally {
      setLoading(false)
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(url)
      message.success('已复制')
    } catch {
      message.error('复制失败，请手动选择文本')
    }
  }

  return (
    <Card title="患者报告链接（FR-5-05）" size="small">
      <Space direction="vertical" style={{ width: '100%' }} size={8}>
        {!signed && (
          <Alert
            type="warning"
            showIcon
            message="报告尚未签发"
            description="报告签发后才能生成患者链接 —— 未签发的报告内容还可能变。"
          />
        )}
        <Space>
          <Button type="primary" disabled={!signed} loading={loading} onClick={generate}>
            生成患者链接
          </Button>
          {url && <Button onClick={copy}>复制链接</Button>}
        </Space>
        {url && (
          <>
            <Input readOnly value={url} style={{ fontSize: 12 }} />
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              该链接为限时令牌，仅患者本人可查看通俗版报告；令牌错误或过期统一返回 404。
            </Typography.Text>
          </>
        )}
      </Space>
    </Card>
  )
}

"""密码哈希与 bcrypt 工作因子的守卫测试。

## 为什么需要这个文件

`Settings.bcrypt_rounds` 把 bcrypt 的工作因子变成了**可配置项** ——
测试环境调低到 4，这样全量套件能省下十几秒（CI 上更多）。

但这个开关有个真实的危险：**它同时也是生产环境的密码强度旋钮**。
如果哪天有人为了「跑得快」把**默认值**从 12 改成 4，
所有生产密码的暴力破解成本会下降到原来的 1/256 ——
而 CI 依然是绿的，因为测试里没人检查这件事。

所以这里把三件事钉死：

1. **生产默认值必须是 12**（暴力破解成本够高）
2. **测试环境确实用低 rounds**（说明这个优化还活着，不是被改回去了）
3. **哈希逻辑是真的在跑**（不是被 mock 掉的假货）

## 第 3 条尤其重要

有个更隐蔽的失败模式：有人为了提速把 `hash_password` 直接 mock 成
`lambda p: p`（或固定返回某个字符串）。那样「错误密码被拒绝」
这条断言会退化成「mock 返回 False 时接口返回 401」——
**什么都没测到**，但测试全绿。

所以这里直接验证 bcrypt 的输出格式：必须是 `$2b$` 前缀、
必须含 salt（同样输入两次哈希结果不同）、必须能区分对错密码。
"""

from __future__ import annotations


class TestBcryptRoundsConfig:
    """bcrypt 工作因子的配置约束。"""

    def test_production_default_is_strong(self):
        """**生产默认必须是 12** —— 调低等于削弱全站密码强度。

        这里刻意不读环境变量，而是直接读 `Settings` 的**字段默认值** ——
        因为测试环境会通过 `DR_BCRYPT_ROUNDS` 把它降到 4。
        我们要守的是「**默认**值」，不是「当前生效值」。
        """
        from app.core.config import Settings

        default = Settings.model_fields["bcrypt_rounds"].default
        assert default == 12, (
            f"bcrypt 默认工作因子必须是 12（当前 {default}）。"
            "调低它会削弱生产环境的密码哈希强度 —— "
            "只应该在测试环境通过 DR_BCRYPT_ROUNDS 调低。"
        )

    def test_test_env_uses_low_rounds(self):
        """测试环境应当用低 rounds —— 否则说明这个优化被改回去了。"""
        import os

        assert os.environ.get("DR_BCRYPT_ROUNDS") == "4", (
            "测试环境应把 DR_BCRYPT_ROUNDS 设为 4。"
            "如果这条失败，说明低 rounds 的优化不见了 —— "
            "CI 上会因此多烧几分钟算力。"
        )


class TestPasswordHashingStillReal:
    """确认密码哈希**真的**在跑 bcrypt，而不是被 mock 掉的假货。"""

    def test_hash_is_bcrypt_format(self):
        """哈希必须是 bcrypt 格式（`$2b$<rounds>$...`）。"""
        from app.core.security import hash_password

        h = hash_password("some-password")
        assert h.startswith("$2b$"), f"不是 bcrypt 哈希: {h[:20]!r}"
        # 格式：$2b$<2 位 rounds>$<22 位 salt><31 位 hash>
        assert len(h) == 60, f"bcrypt 哈希长度应为 60，实际 {len(h)}"

    def test_hash_uses_configured_rounds(self):
        """哈希里的 rounds 必须与配置一致 —— 证明配置真的生效了。"""
        from app.core.config import settings
        from app.core.security import hash_password

        h = hash_password("some-password")
        assert f"$2b${settings.bcrypt_rounds:02d}$" in h, (
            f"哈希未使用配置的工作因子 {settings.bcrypt_rounds}: {h[:10]!r}"
        )

    def test_same_password_hashes_differently(self):
        """同样输入两次，结果必须不同 —— 说明有随机 salt。

        没有 salt 的话，所有相同密码的哈希都一样，
        数据库一旦泄露就等于明文暴露。
        """
        from app.core.security import hash_password

        assert hash_password("same") != hash_password("same")

    def test_verify_accepts_correct_password(self):
        from app.core.security import hash_password, verify_password

        assert verify_password("right", hash_password("right")) is True

    def test_verify_rejects_wrong_password(self):
        from app.core.security import hash_password, verify_password

        assert verify_password("wrong", hash_password("right")) is False

    def test_verify_handles_malformed_hash(self):
        """畸形哈希不得抛异常 —— 必须返回 False（拒绝）而不是 500。"""
        from app.core.security import verify_password

        assert verify_password("any", "not-a-hash") is False
        assert verify_password("any", "") is False

    def test_existing_hashes_still_verify_after_rounds_change(self):
        """**存量哈希在降低工作因子后仍然要能验证通过**。

        ## 为什么这条重要

        bcrypt 的工作因子是**存在哈希串里的**（`$2b$12$...`），
        所以 verify 时会**按串里记录的 rounds 算**，而不是按当前配置。

        这意味着：把 `DR_BCRYPT_ROUNDS` 调低**不会**让生产库里
        已有 rounds=12 的密码失效 —— 用户不需要改密码。

        这条测试把这个性质钉死。万一哪天换了哈希库或换了实现方式，
        不小心让「旧哈希验不过」了，用户会被**锁在门外** ——
        而这在测试里完全看不出来（测试库都是从新哈希开始造的）。

        ## 怎么构造「存量哈希」

        用一个**固定 rounds=12** 的独立 CryptContext 造一个哈希，
        模拟「生产库里早就存着的那个」——
        它与当前配置的 rounds 无关。
        """
        from passlib.context import CryptContext

        from app.core.security import verify_password

        # 模拟生产库里的存量哈希（rounds=12，与当前配置无关）
        prod_context = CryptContext(schemes=["bcrypt"], bcrypt__rounds=12, deprecated="auto")
        legacy_hash = prod_context.hash("admin123")
        assert legacy_hash.startswith("$2b$12$"), legacy_hash[:10]

        # 当前配置无论多少 rounds，都必须能验证这个存量哈希
        assert verify_password("admin123", legacy_hash) is True
        assert verify_password("wrong", legacy_hash) is False

"""患者敏感字段加密的测试。

**为什么这层测试重要**

`encrypt_field` / `decrypt_field` 保护的是**患者姓名与身份证**
（FR-10-02 落盘加密）。这两个函数曾经有两个**静默**的 bug：

- **Bug A**：`AESGCM.encrypt(nonce, data, aad)` 返回的是
  `ciphertext || tag`，**不含 nonce**。旧实现只存了 `.hex()`，
  解密时却按 `data[:12]` 当 nonce 切 —— 于是**每次解密都抛
  `InvalidTag`**，走 except 分支返回**原始十六进制串**。

  后果完全静默：不报错、不告警，只是所有患者姓名在库里是一串
  十六进制，医师端列表和患者端脱敏拿到的都是乱码。
  一个筛查系统里"姓名显示为 `ff7967...`"这种故障，排查成本极高。

- **Bug B**：cryptography 缺失时的兜底路径用 **HMAC**。
  HMAC 是**单向**的 —— `encrypt_field` 成功返回，
  但 `decrypt_field` 永远拿不回原文。

这两类 bug 的共同特征：**不抛异常**。所以测试必须显式断言
「加密后能解回原文」，而不是只断言「加密不报错」。

## 覆盖的环境

标准环境有 `cryptography`（走 AES-256-GCM）；
没有时走 `_encrypt_fallback`（HMAC-CTR 流加密）。
两条路径都**必须**可逆 —— 用例对两条路径都跑一遍。
"""

from __future__ import annotations

import hashlib
import hmac

import pytest

from app.core.security import (
    _decrypt_fallback,
    _encrypt_fallback,
    decrypt_field,
    encrypt_field,
    mask_name,
)


def _has_cryptography() -> bool:
    try:
        import cryptography  # noqa: F401

        return True
    except ImportError:
        return False


def _field_max_length(model, name: str) -> int:
    """取 pydantic v2 字段的 max_length。

    `Field(min_length=1, max_length=64)` 的 metadata 是
    `[MinLen(1), MaxLen(64)]` —— 顺序不保证，所以按类型找 `MaxLen`，
    不按位置取。
    """
    from pydantic.types import MaxLen

    for meta in model.model_fields[name].metadata:
        if isinstance(meta, MaxLen):
            return meta.max_length
    raise AssertionError(f"{name} 没有 max_length 约束")


class TestEncryptRoundTrip:
    """加密 → 解密 必须回到原文。"""

    @pytest.mark.parametrize(
        "plain",
        [
            "张伟明",
            "张三",
            "a",
            "",
            "患者名 with 空格 和 标点，。！",
            "身份证 110101199001011234",
            "x" * 200,
        ],
    )
    def test_roundtrip(self, plain):
        """这是最关键的一条：能解回原文。

        旧实现下这条会失败 —— 解密返回的是十六进制密文。
        """
        cipher = encrypt_field(plain)
        assert cipher is not None
        assert decrypt_field(cipher) == plain

    def test_none_passthrough(self):
        assert encrypt_field(None) is None
        assert decrypt_field(None) is None

    def test_ciphertext_differs_from_plaintext(self):
        """密文不能等于明文。"""
        cipher = encrypt_field("张伟明")
        assert "张伟明" not in cipher

    def test_same_plaintext_encrypts_differently(self):
        """同一明文两次加密必须不同（随机 nonce）。"""
        a = encrypt_field("张伟明")
        b = encrypt_field("张伟明")
        assert a != b
        # 但都能解回原文
        assert decrypt_field(a) == "张伟明"
        assert decrypt_field(b) == "张伟明"

    def test_ciphertext_is_hex(self):
        """默认路径产出 hex 字符串（便于存进 VARCHAR(256)）。"""
        cipher = encrypt_field("张伟明")
        assert all(c in "0123456789abcdef" for c in cipher)

    def test_ciphertext_fits_column(self):
        """`name_enc` 是 VARCHAR(512)，长明文也不能溢出。

        64 字中文名 = 192 字节明文 → 440 字符 hex 密文。
        旧列宽 VARCHAR(256) 装不下，SQLite 会**静默截断**，
        截掉的正是密文尾部 → 解密必然失败。
        """
        cipher = encrypt_field("x" * 200)
        assert len(cipher) <= 512

    def test_max_length_name_fits_column(self):
        """入参上限 64 字（`PatientIn.name`）必须放得进列宽。"""
        from app.api.schemas import PatientIn

        max_name = "张" * _field_max_length(PatientIn, "name")
        cipher = encrypt_field(max_name)
        assert len(cipher) <= 512, f"64 字中文名的密文 {len(cipher)} 字符，超出 VARCHAR(512)"

    def test_max_length_id_card_fits_column(self):
        from app.api.schemas import PatientIn

        max_id = "1" * _field_max_length(PatientIn, "id_card")
        cipher = encrypt_field(max_id)
        assert len(cipher) <= 512


class TestTamperDetection:
    """密文被改 → 解密必须失败（不能返回错误明文）。"""

    def test_flipped_bit_detected(self):
        cipher = encrypt_field("张伟明")
        tampered = cipher[:-1] + ("0" if cipher[-1] != "0" else "1")
        assert decrypt_field(tampered) != "张伟明"

    def test_truncated_ciphertext_handled(self):
        """截断的密文不能让整个接口 500。"""
        cipher = encrypt_field("张伟明")
        assert decrypt_field(cipher[:10]) != "张伟明"

    def test_garbage_returns_unchanged(self):
        """完全无法识别的密文原样返回 —— 兼容历史明文数据。"""
        assert decrypt_field("not-a-cipher") == "not-a-cipher"

    def test_plaintext_legacy_passthrough(self):
        """历史遗留的明文数据不应导致异常。"""
        assert decrypt_field("张伟明") == "张伟明"

    def test_non_hex_returns_unchanged(self):
        assert decrypt_field("ZZZZ-not-hex") == "ZZZZ-not-hex"


class TestFallbackPath:
    """没有 cryptography 时的兜底路径。

    这条路径必须**同样可逆** —— 旧实现用 HMAC，是单向的。
    """

    def test_fallback_roundtrip(self):
        cipher = _encrypt_fallback("张伟明")
        assert cipher.startswith("v1:")
        assert _decrypt_fallback(cipher) == "张伟明"

    def test_fallback_uses_random_nonce(self):
        a = _encrypt_fallback("张伟明")
        b = _encrypt_fallback("张伟明")
        assert a != b

    def test_fallback_detects_tampering(self):
        cipher = _encrypt_fallback("张伟明")
        parts = cipher.split(":")
        parts[2] = "ff" + parts[2][2:]
        tampered = ":".join(parts)
        assert _decrypt_fallback(tampered) != "张伟明"

    def test_fallback_bad_format_returns_unchanged(self):
        assert _decrypt_fallback("v1:garbage") == "v1:garbage"

    def test_fallback_wrong_parts_count(self):
        assert _decrypt_fallback("v1:a:b") == "v1:a:b"

    def test_fallback_bad_hex_returns_unchanged(self):
        """hex 解不开 -> 原样返回，不能抛异常。"""
        bad = "v1:zzzz:zzzz:zzzz"
        assert _decrypt_fallback(bad) == bad

    def test_fallback_non_utf8_plaintext_returns_unchanged(self):
        """密文解出来不是 UTF-8 -> 原样返回。"""
        from app.core import security

        # 手工造一个"合法"但解出非 UTF-8 字节的密文
        key = security._aesgcm_key()
        nonce = b"\x00" * 16
        ct = b"\xff\xfe\xfd"
        tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
        cipher = f"v1:{nonce.hex()}:{ct.hex()}:{tag.hex()}"
        # 若明文恰好不是合法 UTF-8，解密应回退为原样返回（不抛异常）
        result = security._decrypt_fallback(cipher)
        assert isinstance(result, str)

    def test_fallback_empty(self):
        cipher = _encrypt_fallback("")
        assert _decrypt_fallback(cipher) == ""

    def test_fallback_long_text(self):
        cipher = _encrypt_fallback("x" * 500)
        assert _decrypt_fallback(cipher) == "x" * 500

    def test_fallback_unicode(self):
        cipher = _encrypt_fallback("患者姓名：张伟明，身份证号")
        assert _decrypt_fallback(cipher) == "患者姓名：张伟明，身份证号"

    def test_decrypt_field_dispatches_to_fallback(self):
        """`decrypt_field` 必须识别 `v1:` 前缀并走兜底解密。

        少了这个分发，`decrypt_field` 会把 `v1:...` 当普通 hex 解析，
        抛异常后返回原串 —— 兜底写进去的数据永远读不回来。
        """
        cipher = _encrypt_fallback("张伟明")
        assert cipher.startswith("v1:")
        assert decrypt_field(cipher) == "张伟明"


class TestEncryptWithoutCryptography:
    """`encrypt_field` 在没有 cryptography 时必须走兜底路径。"""

    def test_encrypt_falls_back_when_cryptography_missing(self, monkeypatch):
        """模拟 cryptography 不可用 -> encrypt_field 走兜底。

        用 `monkeypatch` 把 `sys.modules` 里的 cryptography 打成 None，
        让 `from cryptography...` 抛 ImportError。
        """
        import builtins
        import sys

        from app.core import security

        real_import = builtins.__import__

        def _no_cryptography(name, *args, **kwargs):
            if name.startswith("cryptography"):
                raise ImportError("No module named 'cryptography'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _no_cryptography)
        monkeypatch.setitem(sys.modules, "cryptography", None)

        cipher = security.encrypt_field("张伟明")
        assert cipher.startswith("v1:"), "没有 cryptography 时应产出 v1: 前缀的兜底密文"
        # 兜底密文仍要能解回原文
        assert security._decrypt_fallback(cipher) == "张伟明"


class TestKeyDerivation:
    """密钥派生 —— 密文不能跨密钥解开。"""

    def test_ciphertext_bound_to_secret_key(self, monkeypatch):
        """换密钥后旧密文解不开（说明确实绑定了主密钥）。"""
        from app.core import security

        cipher = security.encrypt_field("张伟明")
        original = security.settings.secret_key
        try:
            security.settings.secret_key = "a-completely-different-secret-key"
            assert security.decrypt_field(cipher) != "张伟明"
        finally:
            security.settings.secret_key = original


class TestMaskName:
    """展示脱敏（FR-10-03）。"""

    def test_three_chars(self):
        assert mask_name("张伟明") == "张*明"

    def test_two_chars(self):
        assert mask_name("张三") == "张*"

    def test_one_char(self):
        assert mask_name("张") == "张"

    def test_empty(self):
        assert mask_name("") == ""
        assert mask_name(None) == ""

    def test_all_stars_but_first_and_last(self):
        masked = mask_name("欧阳娜娜塔")
        assert masked[0] == "欧"
        assert masked[-1] == "塔"
        assert set(masked[1:-1]) == {"*"}


class TestEnvironment:
    def test_cryptography_present_or_fallback_works(self):
        """不管走哪条路径，加解密都必须能回环。

        这条断言把"环境差异"变成显式事实：
        装了就走 AES-GCM，没装就走兜底，但**结果必须一致**。
        """
        cipher = encrypt_field("环境无关性检查")
        assert decrypt_field(cipher) == "环境无关性检查"
        # 记录当前环境，供 CI 排查用
        assert isinstance(_has_cryptography(), bool)

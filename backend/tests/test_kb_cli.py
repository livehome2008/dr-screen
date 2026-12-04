"""知识库治理 CLI 测试（`app/kb/cli.py`）。

## 为什么这个 CLI 值得认真测

`app/kb/cli.py` 是**知识库正式化流程的执行入口** ——
医学部用它自查、运维用它导入与快照。

它的价值不在业务逻辑（那在 `app/kb/service.py`，已 94%），
而在**几个具体的契约**：

### 契约 1：`validate` 的退出码

`validate` 通过返回 0、失败返回 1。
这是**给 CI 用的** —— 有人会把它挂到 pre-commit 或定时任务上。

如果失败时也返回 0，那这条检查就是个摆设：
它永远「通过」，而语料里可能全是未授权来源。

### 契约 2：`import` 一律导入为 draft

导出的条目**必须**是 `draft` 状态 —— 未经双人复核不得发布。

如果哪天有人「优化」成直接导入为 `active`，
就等于**绕过了整套双人复核机制**（PRD FR-6-02）。
这个断言是**机制性**的，不是功能性的。

### 契约 3：`import` 不覆盖已存在的条目

库内状态是权威。重复导入不能把已发布的条目打回草稿，
更不能覆盖内容。

### 契约 4：语料文件不存在时明确失败

返回 1 并在 stderr 说明路径 —— 不能静默返回 0。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.kb.cli import (
    build_parser,
    cmd_due,
    cmd_export,
    cmd_governance,
    cmd_import,
    cmd_manifest,
    cmd_snapshot,
    cmd_validate,
    main,
)

# ------------------------------------------------------------------
# 夹具
# ------------------------------------------------------------------


@pytest.fixture()
def corpus_file(tmp_path: Path) -> Path:
    """一份最小的语料文件。

    ## 为什么字段这么全

    `validate_entry_metadata` 要求 8 个必需元数据字段
    （domain / title / content / source_doc / version /
    effective_date / access_level / status）。

    少任何一个 -> 校验失败 -> `validate` 返回 1。
    这正是它该有的行为（缺失元数据的条目不得发布）。

    所以夹具里的条目必须**字段齐全**，
    否则测的就不是「校验逻辑」而是「夹具缺字段」。
    """
    p = tmp_path / "entries.jsonl"
    rows = [
        {
            "id": "KB-0001",
            "domain": "K1",
            "title": "条目一",
            "content": "内容一",
            "source_doc": "DOC-A",
            "version": "v1",
            "effective_date": "2026-01-01",
            "access_level": "staff",
            "status": "active",
            "next_review_date": "2027-01-01",
        },
        {
            "id": "KB-0002",
            "domain": "K2",
            "title": "条目二",
            "content": "内容二",
            "source_doc": "DOC-B",
            "version": "v1",
            "effective_date": "2026-01-01",
            "access_level": "doctor",
            "status": "active",
            "next_review_date": "2027-01-01",
        },
    ]
    p.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    return p


@pytest.fixture()
def stub_manifest(monkeypatch, tmp_path: Path, corpus_file: Path):
    """把 `load_manifest` 换成返回指向临时语料的清单。"""
    from app.kb.manifest import KBManifest, SourceDoc

    mf = KBManifest(
        kb_version="kb-test",
        manifest_path=tmp_path / "manifest.json",
        corpus_path=str(corpus_file),
        sources={
            "DOC-A": SourceDoc(
                key="DOC-A", title="A", publisher="p", version="v1", authorized=True
            ),
            "DOC-B": SourceDoc(
                key="DOC-B", title="B", publisher="p", version="v1", authorized=True
            ),
        },
    )
    monkeypatch.setattr("app.kb.manifest.load_manifest", lambda *a, **k: mf)
    return mf


@pytest.fixture()
def db_session(monkeypatch, tmp_path: Path, _migrated_db_template: Path):
    """给 CLI 用一个临时 SQLite 会话。

    ## 为什么用「迁移模板」而不是 `create_all`

    原来是 `Base.metadata.create_all(engine)` —— 每建一次库就要
    **建 20 张表 + 全部索引**。这个文件有 25 个用例各要一个库，
    于是同样的建表工作做了 25 遍。

    改成复制「已迁移到 head 的模板库」：
    - 建表成本摊到整个 session 一次
    - 每个用例仍然拿到**自己独立**的一份库文件（隔离性不变）

    模板是用**真实的迁移链**建的（不是 `create_all`），
    所以库的 schema 与生产一致 —— 这一点比 `create_all` 更严格。
    """
    import shutil

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    dbfile = tmp_path / "kb.db"
    shutil.copyfile(_migrated_db_template, dbfile)

    engine = create_engine(f"sqlite:///{dbfile}", future=True)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    class _Ctx:
        def __enter__(self):
            self.session = Session()
            return self.session

        def __exit__(self, *exc):
            self.session.close()
            return False

    monkeypatch.setattr("app.core.db.SessionLocal", lambda: _Ctx())
    return Session


# ------------------------------------------------------------------
# 参数解析
# ------------------------------------------------------------------


class TestParser:
    def test_all_commands(self):
        p = build_parser()
        assert p.parse_args(["manifest"]).func is cmd_manifest
        assert p.parse_args(["validate"]).func is cmd_validate
        assert p.parse_args(["governance"]).func is cmd_governance
        assert p.parse_args(["due"]).func is cmd_due
        assert p.parse_args(["snapshot"]).func is cmd_snapshot
        assert p.parse_args(["import"]).func is cmd_import
        assert p.parse_args(["export"]).func is cmd_export

    def test_no_command_exits(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args([])

    def test_unknown_command_exits(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["publish"])


# ------------------------------------------------------------------
# manifest / validate
# ------------------------------------------------------------------


class TestManifest:
    def test_manifest_prints_manifest(self, stub_manifest, capsys):
        assert cmd_manifest(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["kb_version"] == "kb-test"


class TestValidate:
    def test_validate_ok_returns_zero(self, stub_manifest, capsys):
        """语料合规 -> 退出码 0。"""
        assert cmd_validate(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["total"] == 2

    def test_validate_failure_returns_one(self, monkeypatch, capsys):
        """**校验失败必须返回 1**。

        返回 0 会让这条检查变成摆设 ——
        它会永远「通过」，而语料里可能全是未授权来源。
        """
        monkeypatch.setattr(
            "app.kb.manifest.validate_corpus",
            lambda *a, **k: {"ok": False, "unregistered_source": ["KB-0001"]},
        )
        assert cmd_validate(None) == 1

    def test_validate_detects_unregistered_source(self, stub_manifest, capsys):
        """未登记来源必须被检出。

        **未登记 = 未授权** —— 默认拒绝，而不是默认放行。
        """
        path = Path(stub_manifest.corpus_path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "id": "KB-9999",
                        "domain": "K1",
                        "title": "未登记",
                        "content": "x",
                        "source_doc": "DOC-UNKNOWN",
                        "version": "v1",
                        "effective_date": "2026-01-01",
                        "access_level": "staff",
                        "status": "active",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        assert cmd_validate(None) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        # `unregistered_source` 是**对象列表**（含 id 与来源），不是字符串列表
        assert any(r["id"] == "KB-9999" for r in out["unregistered_source"])

    def test_validate_detects_missing_metadata(self, stub_manifest, capsys):
        """**缺必需元数据必须被检出**（缺元数据的条目不得发布）。"""
        path = Path(stub_manifest.corpus_path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "id": "KB-8888",
                        "domain": "K1",
                        "title": "缺字段",
                        # 故意缺 source_doc / version / effective_date / access_level / status
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        assert cmd_validate(None) == 1
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is False
        assert any(r["id"] == "KB-8888" for r in out["missing_metadata"])


# ------------------------------------------------------------------
# governance / due
# ------------------------------------------------------------------


class TestGovernanceAndDue:
    def test_governance_prints_report(self, db_session, capsys):
        assert cmd_governance(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert "by_status" in out

    def test_due_prints_count_and_items(self, db_session, capsys):
        assert cmd_due(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["count"] == 0
        assert out["items"] == []

    def test_due_lists_expired_items(self, db_session, capsys):
        """到期条目必须出现在列表里。"""
        from app.models.entities import KnowledgeEntry

        with db_session() as db:
            db.add(
                KnowledgeEntry(
                    id="KB-EXP",
                    domain="K1",
                    title="过期条目",
                    content="x",
                    source_doc="DOC-A",
                    status="active",
                    version="v1",
                    effective_date="2020-01-01",
                    expiry_date="2020-12-31",
                    next_review_date="2020-06-01",
                )
            )
            db.commit()

        assert cmd_due(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["count"] == 1
        assert out["items"][0]["entry_id"] == "KB-EXP"


# ------------------------------------------------------------------
# snapshot
# ------------------------------------------------------------------


class TestSnapshot:
    def test_snapshot_creates_and_prints(self, db_session, capsys):
        """快照要落库并打印关键字段。"""
        from app.models.entities import KnowledgeEntry

        with db_session() as db:
            db.add(
                KnowledgeEntry(
                    id="KB-A",
                    domain="K1",
                    title="A",
                    content="x",
                    source_doc="DOC-A",
                    status="active",
                    version="v1",
                    effective_date="2026-01-01",
                )
            )
            db.commit()

        assert cmd_snapshot(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["entry_count"] == 1
        assert out["kb_version"]
        assert out["index_hash"] is not None


# ------------------------------------------------------------------
# import
# ------------------------------------------------------------------


class TestImport:
    def test_import_creates_entries(self, db_session, stub_manifest, capsys):
        """导入的条目**必须是 draft 状态**。

        这是**机制性**断言 ——
        未经双人复核不得发布（PRD FR-6-02）。
        如果哪天有人「优化」成直接导入为 active，
        就等于绕过了整套复核机制。
        """
        assert cmd_import(None) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["created"] == 2
        assert out["unchanged"] == 0

        from app.models.entities import KnowledgeEntry

        with db_session() as db:
            rows = db.query(KnowledgeEntry).all()
            assert len(rows) == 2
            assert all(r.status == "draft" for r in rows)

    def test_import_sets_content_hash(self, db_session, stub_manifest, capsys):
        """导入时要算内容哈希 —— 复核记录靠它绑定。"""
        from app.kb.service import entry_content_hash
        from app.models.entities import KnowledgeEntry

        cmd_import(None)
        with db_session() as db:
            entry = db.query(KnowledgeEntry).filter_by(id="KB-0001").one()
            assert entry.content_hash == entry_content_hash(entry)
            assert entry.content_hash

    def test_import_is_idempotent(self, db_session, stub_manifest, capsys):
        """重复导入不产生重复条目。"""
        cmd_import(None)
        capsys.readouterr()
        cmd_import(None)
        out = json.loads(capsys.readouterr().out)
        assert out["created"] == 0
        assert out["unchanged"] == 2

    def test_import_does_not_overwrite_existing(self, db_session, stub_manifest, capsys):
        """**库内状态是权威** —— 重复导入不能把已发布条目打回草稿。

        这是最危险的一种覆盖：条目从 `active` 退回 `draft`，
        检索层会把它排除 -> 报告依据凭空少一条。
        """
        from app.models.entities import KnowledgeEntry

        with db_session() as db:
            db.add(
                KnowledgeEntry(
                    id="KB-0001",
                    domain="K1",
                    title="库内标题",
                    content="库内内容",
                    source_doc="DOC-A",
                    status="active",
                    version="v9",
                    effective_date="2026-01-01",
                )
            )
            db.commit()

        cmd_import(None)
        with db_session() as db:
            entry = db.query(KnowledgeEntry).filter_by(id="KB-0001").one()
            assert entry.status == "active"
            assert entry.title == "库内标题"

    def test_import_skips_rows_without_id(self, db_session, stub_manifest, capsys):
        """没有 id 的行必须跳过（不能崩，也不能建出空 id）。"""
        path = Path(stub_manifest.corpus_path)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"domain": "K1", "title": "无 id"}, ensure_ascii=False) + "\n")

        cmd_import(None)
        out = json.loads(capsys.readouterr().out)
        assert out["created"] == 2
        assert out["unchanged"] == 1

    def test_import_missing_corpus_returns_one(self, db_session, monkeypatch, capsys):
        """语料文件不存在 -> **返回 1 并说明路径**。

        不能静默返回 0 —— 那会让人以为「导入成功、库里没数据」。
        """
        from app.kb.manifest import KBManifest

        mf = KBManifest(
            kb_version="kb-test",
            manifest_path=None,
            corpus_path="/nonexistent/entries.jsonl",
            sources=[],
        )
        monkeypatch.setattr("app.kb.manifest.load_manifest", lambda *a, **k: mf)

        assert cmd_import(None) == 1
        assert "不存在" in capsys.readouterr().err

    def test_import_reports_draft_notice(self, db_session, stub_manifest, capsys):
        """输出里要明确提示「需复核后方可发布」。"""
        cmd_import(None)
        out = json.loads(capsys.readouterr().out)
        assert "复核" in out["note"]


# ------------------------------------------------------------------
# export
# ------------------------------------------------------------------


class TestExport:
    """导出语料（`import` 的逆操作）。

    ## 关键契约：导出**不含** `status`

    语料文件是**基线**，条目状态由数据库决定。
    如果把 `status` 一起导出，下次 `import` 时这些条目会被当成
    "已存在的条目"而**跳过** ——
    于是"这条到底复核过没有"这个问题被掩盖了。
    """

    def test_export_writes_jsonl(self, tmp_path, capsys, corpus_file):
        from app.rag.store import knowledge_index

        knowledge_index.build([])
        out = tmp_path / "out.jsonl"

        assert cmd_export(_Args(out=out)) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["exported"] == 0
        assert out.exists()

    def test_export_omits_status_field(self, tmp_path, capsys, corpus_file):
        """导出结果里**不能有** status 字段。"""
        from app.rag.store import load_entries_jsonl

        load_entries_jsonl(corpus_file)
        out = tmp_path / "out.jsonl"

        cmd_export(_Args(out=out))
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines() if line]
        assert rows, "应有导出内容"
        for row in rows:
            assert "status" not in row
            # 内容字段必须在
            assert row["id"]
            assert row["content"]

    def test_export_output_can_be_reimported(self, tmp_path, capsys, corpus_file):
        """导出的文件**能被 import 读回来** —— 往返必须闭合。

        如果导出格式与 import 期望的格式不一致，
        这个往返会失败（比如多了字段导致校验不过）。
        """
        from app.rag.store import load_entries_jsonl

        load_entries_jsonl(corpus_file)
        out = tmp_path / "out.jsonl"
        cmd_export(_Args(out=out))

        # 换一个新索引，重新读入导出的文件
        from app.rag.store import knowledge_index

        knowledge_index.build([])
        count = load_entries_jsonl(out)
        assert count == 2


class _Args:
    """`cmd_export` 需要的最小参数对象。"""

    def __init__(self, out: Path) -> None:
        self.out = out


# ------------------------------------------------------------------
# main()
# ------------------------------------------------------------------


class TestMain:
    def test_main_dispatches(self, monkeypatch, capsys):
        """`main()` 走 `sys.argv` -> `SystemExit(0)`。"""
        monkeypatch.setattr("sys.argv", ["app.kb", "manifest"])
        monkeypatch.setattr(
            "app.kb.manifest.load_manifest",
            lambda *a, **k: _FakeManifest(),
        )
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 0

    def test_main_propagates_exit_code(self, monkeypatch):
        """**命令退出码原样传出** —— CI 靠它判断成败。"""
        monkeypatch.setattr("sys.argv", ["app.kb", "validate"])
        monkeypatch.setattr("app.kb.cli.cmd_validate", lambda _a: 1)
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == 1

    def test_stdout_is_pure_json(self, monkeypatch, capsys):
        """**stdout 必须是纯 JSON** —— 日志走 stderr。

        `python -m app.kb validate | jq` 依赖这一点。
        日志混进 stdout 会让 jq 解析失败，
        而报错还指向 jq —— 指不到真正的根因。
        """
        from app.core.logging import get_logger

        monkeypatch.setattr("sys.argv", ["app.kb", "manifest"])
        monkeypatch.setattr("app.kb.manifest.load_manifest", lambda *a, **k: _FakeManifest())
        with pytest.raises(SystemExit):
            main()
        get_logger("app.kb.cli.test").info("some_cli_event", x=1)
        captured = capsys.readouterr()
        json.loads(captured.out)
        assert "some_cli_event" in captured.err


class _FakeManifest:
    kb_version = "kb-test"
    manifest_path = None
    corpus_path = "/tmp/none.jsonl"
    sources: list = []
    loaded = False

    def to_dict(self):
        return {"kb_version": self.kb_version, "sources": []}

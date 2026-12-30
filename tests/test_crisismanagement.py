from pathlib import Path

from backend.core.config import MIN_SUBSTANTIVE_CHARS
from backend.core.extractor import (
    ExtractedArticle,
    _classify_link_kind,
    _strip_site_boilerplate,
    count_substantive_chars,
    normalize_article_url,
)
from backend.core.storage import ArticleStorage


def test_crisis_boilerplate_stripping_and_count():
    ep514_md = """歡迎收聽第514集的Podcast!

升官慶功是正常的，但在原生家庭的部份可要當心一些！

—

↓本集於本站直接收聽

↓或透過Apple Podcast，按下「最新單集」收聽

### 關於\\<危機百科> Podcast

危機處理是一門非常隱密及低調的工作。

＊歡迎透過以下平台訂閱與收聽：

[https://crisismanagement.com.tw/Apple](https://crisismanagement.com.tw/Apple)
"""
    stripped = _strip_site_boilerplate(ep514_md, "crisismanagement")
    assert "Apple Podcast" not in stripped
    assert count_substantive_chars(stripped) < MIN_SUBSTANTIVE_CHARS


def test_other_sources_not_stripped():
    sample = "這是一段談判與職場分析的長文，裡面提到了 Apple Podcast 與關於我們的討論。" * 10
    assert _strip_site_boilerplate(sample, "nego") == sample
    assert _strip_site_boilerplate(sample, "darencademy") == sample


def test_count_substantive_chars_ignores_urls_and_markup():
    md = "### [點我](https://example.com/very/long/url/that/should/not/count) **重點** ![圖](https://example.com/a.png)"
    assert count_substantive_chars(md) == len("點我重點")


def test_classify_link_kind_wordpress():
    assert _classify_link_kind("https://crisismanagement.com.tw/2026/12/21/") == "category"
    assert _classify_link_kind("https://crisismanagement.com.tw/2026/12/") == "category"
    assert _classify_link_kind("https://crisismanagement.com.tw/2026/12/page/2/") == "category"
    assert _classify_link_kind("https://crisismanagement.com.tw/category/casestudy/") == "category"
    assert _classify_link_kind("https://crisismanagement.com.tw/2026/ep514/") == "article"
    assert _classify_link_kind("https://crisismanagement.com.tw/2021/%e5%8d%b1%e6%a9%9f%e5%b0%8f%e5%ad%b8%e5%a0%82/") == "article"


def test_normalize_article_url():
    a = normalize_article_url("https://crisismanagement.com.tw/2026/ep514/#respond")
    b = normalize_article_url("https://crisismanagement.com.tw/2026/ep514")
    assert a == b == "https://crisismanagement.com.tw/2026/ep514"


def test_storage_skipped_urls_lifecycle(tmp_path: Path):
    storage = ArticleStorage(db_path=tmp_path / "test.db", kb_dir=tmp_path / "kb")
    url = "https://crisismanagement.com.tw/2026/ep514/"
    storage.record_skipped(url, "無實質正文重點")
    skipped = storage.list_skipped_urls()
    assert len(skipped) == 1
    assert skipped[0]["url"] == "https://crisismanagement.com.tw/2026/ep514"

    article = ExtractedArticle(
        title="更新後的內容",
        url=url,
        source="crisismanagement",
        author="Hans",
        published_at="2026-12-21",
        fetched_at="2026-12-21T16:00:00+08:00",
        markdown_body="實質內容" * 100,
    )
    saved = storage.save_article(article)
    assert saved is not None and saved.exists()
    assert storage.list_skipped_urls() == []


def test_sync_local_markdown_files(tmp_path: Path):
    kb_dir = tmp_path / "kb" / "crisismanagement"
    kb_dir.mkdir(parents=True, exist_ok=True)
    md_file = kb_dir / "2026-12-01_ep1_abc123.md"
    md_file.write_text(
        '---\n'
        'title: "ep1. 測試集數"\n'
        'url: "https://crisismanagement.com.tw/2026/ep1/"\n'
        'source: "crisismanagement"\n'
        'author: "Hans"\n'
        'published_at: "2026-12-01"\n'
        'fetched_at: "2026-12-21T16:30:00+08:00"\n'
        'content_hash: "deadbeef"\n'
        '---\n\n'
        '這是來自 Colab 的測試逐字稿內容。\n',
        encoding="utf-8",
    )
    storage = ArticleStorage(db_path=tmp_path / "sync.db", kb_dir=tmp_path / "kb")
    storage.record_skipped("https://crisismanagement.com.tw/2026/ep1/", "舊紀錄")

    res1 = storage.sync_local_markdown_files()
    assert res1 == {"imported": 1, "skipped": 0, "errors": 0}
    assert storage.list_skipped_urls() == []
    assert len(storage.list_articles()) == 1

    res2 = storage.sync_local_markdown_files()
    assert res2 == {"imported": 0, "skipped": 1, "errors": 0}

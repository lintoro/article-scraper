from pathlib import Path

from backend.core.extractor import ExtractedArticle, extract_article
from backend.core.storage import ArticleStorage


def test_extract_article_basic():
    html = """
    <html><head><title>測試教學文章</title></head>
    <body>
      <article>
        <h1>測試教學文章</h1>
        <p>這是一段足夠長的教學文章正文內容，用來測試 trafilatura 是否能正確抽取出 Markdown 格式的內容。</p>
        <pre><code>print("hello world")</code></pre>
      </article>
    </body></html>
    """
    article = extract_article(html, "https://www.bnext.com.tw/article/12345")
    assert article is not None
    assert article.source == "bnext"
    assert "測試教學文章" in article.title


def test_storage_dedup(tmp_path: Path):
    storage = ArticleStorage(db_path=tmp_path / "test.db", kb_dir=tmp_path / "kb")
    article = ExtractedArticle(
        title="談判技巧",
        url="https://www.nego.com.tw/post/1",
        source="nego",
        author="鄭志豪",
        published_at="2026-12-16",
        fetched_at="2026-12-16T16:20:00+08:00",
        markdown_body="# 談判技巧\n\n內容測試",
    )
    first = storage.save_article(article)
    second = storage.save_article(article)
    assert first is not None and first.exists()
    assert second is None

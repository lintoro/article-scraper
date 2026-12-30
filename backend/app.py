import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.core.config import (
    BASE_DIR,
    MAX_BATCH_URLS,
    MIN_CONTENT_CHARS,
    MIN_SUBSTANTIVE_CHARS,
)
from backend.core.extractor import (
    count_substantive_chars,
    discover_article_links,
    extract_article,
    extract_published_date,
    normalize_article_url,
)
from backend.core.fetcher import ArticleFetcher, has_spa_skeleton
from backend.core.storage import ArticleStorage

fetcher = ArticleFetcher()
storage = ArticleStorage()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await fetcher.close()


app = FastAPI(title="Article Scraper", version="0.1.0", lifespan=lifespan)
static_dir = BASE_DIR / "static"
app.mount("/static", StaticFiles(directory=static_dir), name="static")


class ScrapeRequest(BaseModel):
    urls: list[str]


class DiscoverRequest(BaseModel):
    url: str
    start_page: int = 1
    end_page: int = 1


class DeleteArticlesRequest(BaseModel):
    ids: list[int]


@app.get("/")
async def index():
    return FileResponse(static_dir / "index.html")


@app.get("/api/articles")
async def list_articles():
    items = await asyncio.to_thread(storage.list_articles)
    skipped = await asyncio.to_thread(storage.list_skipped_urls)
    return {"articles": items, "skipped_urls": skipped}


@app.get("/api/articles/{article_id}/content")
async def get_article_content(article_id: int):
    item = await asyncio.to_thread(storage.get_article, article_id)
    if item is None:
        raise HTTPException(status_code=404, detail="找不到該篇文章")
    file_path = Path(item["file_path"])
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Markdown 檔案不存在")
    content = await asyncio.to_thread(file_path.read_text, encoding="utf-8")
    return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")


@app.post("/api/articles/sync-local")
async def sync_local_articles():
    summary = await asyncio.to_thread(storage.sync_local_markdown_files)
    return summary


@app.post("/api/articles/delete")
async def delete_articles(req: DeleteArticlesRequest):
    if not req.ids:
        raise HTTPException(status_code=400, detail="請至少選擇一篇文章")
    deleted = await asyncio.to_thread(storage.delete_articles, req.ids)
    return {"deleted": deleted}


@app.post("/api/articles/{article_id}/fix-date")
async def fix_article_date(article_id: int):
    item = await asyncio.to_thread(storage.get_article, article_id)
    if item is None:
        raise HTTPException(status_code=404, detail="找不到該篇文章")
    rendered_html = await fetcher.fetch_with_playwright(item["url"])
    new_date = extract_published_date(rendered_html, None, item.get("published_at") or "")
    if new_date and new_date != item.get("published_at"):
        await asyncio.to_thread(storage.update_published_at, article_id, new_date)
    return {"id": article_id, "published_at": new_date}


@app.post("/api/scrape")
async def scrape_urls(req: ScrapeRequest):
    cleaned_urls = list(
        dict.fromkeys(normalize_article_url(u) for u in req.urls if u.strip())
    )
    if not cleaned_urls:
        raise HTTPException(status_code=400, detail="請至少提供一個有效 URL")
    if len(cleaned_urls) > MAX_BATCH_URLS:
        raise HTTPException(status_code=400, detail=f"單批上限為 {MAX_BATCH_URLS} 筆 URL")

    results = []
    for url in cleaned_urls:
        try:
            article = None
            status_code, html = await fetcher.fetch_with_httpx(url)
            if status_code not in (403, 429) and status_code < 500:
                article = extract_article(html, url)
                raw_len = article.raw_char_count if article is not None else 0
                need_fallback = article is None or raw_len < MIN_CONTENT_CHARS
            else:
                need_fallback = True

            if need_fallback:
                rendered_html = await fetcher.fetch_with_playwright(url)
                rendered_article = extract_article(rendered_html, url)
                if rendered_article is not None and (
                    article is None
                    or count_substantive_chars(rendered_article.markdown_body)
                    > count_substantive_chars(article.markdown_body)
                ):
                    article = rendered_article

            if article is None:
                results.append({"url": url, "status": "failed", "reason": "無法抽取正文"})
                continue

            sub_chars = count_substantive_chars(article.markdown_body)
            is_image_card = "本篇為圖卡／簡報型文章" in article.markdown_body
            if sub_chars < MIN_SUBSTANTIVE_CHARS and not is_image_card:
                reason = f"無實質正文重點（僅 {sub_chars} 字，已略過）"
                await asyncio.to_thread(storage.record_skipped, url, reason)
                results.append({"url": url, "status": "skipped", "reason": reason})
                continue

            saved_path = await asyncio.to_thread(storage.save_article, article)
            if saved_path is None:
                results.append({"url": url, "status": "skipped", "reason": "內容重複"})
            else:
                results.append(
                    {"url": url, "status": "success", "file_path": str(saved_path)}
                )
        except Exception as exc:
            results.append(
                {"url": url, "status": "failed", "reason": str(exc) or type(exc).__name__}
            )

    return {"results": results}


@app.post("/api/discover")
async def discover_urls(req: DiscoverRequest):
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="請提供有效的分類頁或列表頁 URL")

    start_page = max(1, req.start_page)
    end_page = max(start_page, min(req.end_page, start_page + 9))
    try:
        links: list[dict[str, str]] = []
        total_pages: int | None = None
        is_wp_category = "/category/" in url.lower()

        if is_wp_category:
            pages_html, total_pages = await fetcher.fetch_wp_pages_with_httpx(
                url, start_page=start_page, end_page=end_page
            )
            merged: dict[str, dict[str, str]] = {}
            for page_html in pages_html:
                for item in discover_article_links(page_html, url):
                    prev = merged.get(item["url"])
                    if prev is None or len(item["title"]) > len(prev["title"]):
                        merged[item["url"]] = item
            if merged:
                links = sorted(
                    merged.values(),
                    key=lambda x: 0 if x.get("kind") == "article" else 1,
                )
        elif start_page == 1 and end_page == 1:
            status_code, html = await fetcher.fetch_with_httpx(url)
            if status_code not in (403, 429) and status_code < 500:
                links = discover_article_links(html, url)

        if len(links) < 3 and not (is_wp_category and total_pages is not None):
            pages_html, pw_total = await fetcher.fetch_pages_with_playwright(
                url, start_page=start_page, end_page=end_page
            )
            if pw_total is not None:
                total_pages = pw_total
            merged = {}
            for page_html in pages_html:
                for item in discover_article_links(page_html, url):
                    prev = merged.get(item["url"])
                    if prev is None or len(item["title"]) > len(prev["title"]):
                        merged[item["url"]] = item
            if len(merged) > len(links):
                links = sorted(
                    merged.values(),
                    key=lambda x: 0 if x.get("kind") == "article" else 1,
                )

        if not is_wp_category and end_page > 1 and total_pages is None:
            pages_html, pw_total = await fetcher.fetch_pages_with_playwright(
                url, start_page=start_page, end_page=end_page
            )
            if pw_total is not None:
                total_pages = pw_total
            merged = {}
            for page_html in pages_html:
                for item in discover_article_links(page_html, url):
                    prev = merged.get(item["url"])
                    if prev is None or len(item["title"]) > len(prev["title"]):
                        merged[item["url"]] = item
            if len(merged) > len(links):
                links = sorted(
                    merged.values(),
                    key=lambda x: 0 if x.get("kind") == "article" else 1,
                )

        return {"url": url, "articles": links, "total_pages": total_pages}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc) or type(exc).__name__)

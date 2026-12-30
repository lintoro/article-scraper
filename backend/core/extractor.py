from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
import json
import re

from lxml import html as lxml_html
import trafilatura


@dataclass
class ExtractedArticle:
    title: str
    url: str
    source: str
    author: str
    published_at: str
    fetched_at: str
    markdown_body: str
    raw_char_count: int = 0


def _parse_source(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host.split(".")[0] if host else "unknown"


def _clean_title(raw_title: str) -> str:
    """清理複合標題中常見的網站後綴（如 '標題 | 網站名稱' 或 '標題 - 網站名稱'）。"""
    title = " ".join((raw_title or "").split()).strip()
    if not title:
        return "Untitled"
    for sep in (" | ", "｜", " — ", " – ", " - "):
        if sep in title:
            head, tail = title.rsplit(sep, 1)
            if len(head.strip()) >= 8 and len(tail.strip()) <= 25:
                return head.strip()
    return title


def _normalize_discovered_url(url: str) -> str:
    """移除空白 query 參數、fragment 與多餘尾斜線，避免同篇文章重複出現。"""
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=False)
    clean_query = urlencode(sorted((k, v[0]) for k, v in qs.items() if v))
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse(parsed._replace(path=clean_path, query=clean_query, fragment=""))


def normalize_article_url(url: str) -> str:
    """標準化文章網址（去除 fragment 與尾斜線），供去重與比對一致化。"""
    return _normalize_discovered_url(url.strip())


def _parse_date_text(text: str) -> str | None:
    """從文字中解析 YYYY-MM-DD 日期（支援中文年月日與斜線/連字號格式）。"""
    if not text:
        return None
    m = re.search(r"(20\d{2})\s*[年/\-\.]\s*(\d{1,2})\s*[月/\-\.]\s*(\d{1,2})\s*日?", text)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def extract_published_date(html: str, trafilatura_date: str | None, fallback_date: str) -> str:
    """優先從明確文章日期元素與中文日期格式抽取發表日，避免誤抓頁尾 COPYRIGHT 年份。"""
    try:
        doc = lxml_html.fromstring(html)
        for xpath in (
            "//meta[@property='article:published_time']/@content",
            "//meta[@name='pubdate']/@content",
            "//meta[@name='publishdate']/@content",
            "//time/@datetime",
        ):
            for val in doc.xpath(xpath):
                parsed = _parse_date_text(str(val))
                if parsed:
                    return parsed

        for el in doc.xpath(
            "//*[@id='articleDate' or contains(@class, 'article-date') or contains(@class, 'post-date') or self::time]"
        ):
            parsed = _parse_date_text(" ".join(el.text_content().split()))
            if parsed:
                return parsed
    except Exception:
        pass

    if trafilatura_date:
        return trafilatura_date.strip()
    return fallback_date


_AD_IMAGE_PATTERN = re.compile(
    r"(banner|sponsor|promo|qrcode|qr[_-]|pixel|1x1|line\.me|edm|subscribe|/ads?/|[_-]ads?\b)",
    re.IGNORECASE,
)


def _filter_ad_images(md_body: str) -> str:
    """過濾可疑廣告、橫幅連結圖與追蹤像素，保留正文圖片連結。"""
    # 移除包在外部跳轉連結中的橫幅圖片 [![alt](img)](link)
    cleaned = re.sub(r"\[!\[[^\]]*\]\([^\)]+\)\]\([^\)]+\)", "", md_body)

    def _replace_img(match: re.Match[str]) -> str:
        img_url = match.group(1).strip()
        if not img_url.startswith(("http://", "https://")):
            return ""
        if _AD_IMAGE_PATTERN.search(img_url):
            return ""
        return match.group(0)

    cleaned = re.sub(r"!\[[^\]]*\]\(([^\)\s]+)(?:\s+\"[^\"]*\")?\)", _replace_img, cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


_CRISIS_BOILERPLATE_MARKERS = (
    "↓本集於本站直接收聽",
    "↓或透過Apple Podcast",
    "### 關於\\<危機百科>",
    "### 關於<危機百科>",
    "＊歡迎透過以下平台訂閱與收聽",
    "### \n\n關於我們",
    "### 關於我們",
)


def _strip_site_boilerplate(md_body: str, source: str) -> str:
    """針對特定來源裁切固定的文末收聽引導與平台推廣樣板，避免誤殺其他網站長文。"""
    cleaned = md_body
    if source == "crisismanagement":
        cut_idx = len(cleaned)
        for marker in _CRISIS_BOILERPLATE_MARKERS:
            idx = cleaned.find(marker)
            if idx != -1 and idx < cut_idx:
                cut_idx = idx
        cleaned = cleaned[:cut_idx].rstrip()
        cleaned = re.sub(r"(\s*[—–-]\s*)+$", "", cleaned).strip()
    return cleaned


def count_substantive_chars(md_body: str) -> int:
    """計算扣除 Markdown 圖片、連結 URL、裸網址、標記符號與空白後的實質字元數。"""
    if not md_body:
        return 0
    text = re.sub(r"!\[[^\]]*\]\([^\)]*\)", "", md_body)
    text = re.sub(r"\[([^\]]+)\]\([^\)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[#*_>`~\-|\\]+", "", text)
    text = re.sub(r"\s+", "", text)
    return len(text)


def extract_content_images(html: str, base_url: str) -> list[str]:
    """從文章正文區塊抽取真實內容圖片連結（排除佔位圖、廣告圖與相關文章縮圖）。"""
    try:
        doc = lxml_html.fromstring(html)
    except Exception:
        return []

    containers = doc.xpath(
        "//div[contains(@class, 'entry-content') or contains(@class, 'post-content')]"
    )
    if not containers:
        containers = doc.xpath("//article")
    if not containers:
        return []

    imgs: list[str] = []
    seen: set[str] = set()
    for container in containers:
        for img in container.xpath(".//img"):
            # 排除位於相關文章／推薦／導覽區塊中的縮圖
            ancestors_cls = " ".join(
                (el.get("class") or "").lower() for el in img.xpath("ancestor::*[position()<=5]")
            )
            if any(k in ancestors_cls for k in ("related", "post-navigation", "nav-links", "author-bio", "share")):
                continue
            raw_src = (
                img.get("data-lazy-src")
                or img.get("data-src")
                or img.get("src")
                or ""
            ).strip()
            if not raw_src or raw_src.startswith("data:"):
                continue
            abs_src = urljoin(base_url, raw_src)
            if not abs_src.startswith(("http://", "https://")):
                continue
            if _AD_IMAGE_PATTERN.search(abs_src):
                continue
            if abs_src not in seen:
                seen.add(abs_src)
                imgs.append(abs_src)
    return imgs


def extract_article(html: str, url: str) -> ExtractedArticle | None:
    """使用 trafilatura 抽取正文與中繼資料，回傳結構化文章物件。"""
    raw_json = trafilatura.extract(
        html,
        url=url,
        output_format="json",
        with_metadata=True,
        include_links=True,
        include_tables=True,
        include_formatting=True,
    )
    if not raw_json:
        return None

    data = json.loads(raw_json)
    md_body = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_formatting=True,
        include_images=True,
    )
    if not md_body:
        return None

    md_body = _filter_ad_images(md_body)
    if not md_body:
        return None

    source = _parse_source(url)
    raw_char_count = len(md_body.strip())
    md_body = _strip_site_boilerplate(md_body, source)

    # 若扣除樣板後純文字不足，檢查是否為圖卡／簡報型文章（>= 3 張真實內容圖）
    if count_substantive_chars(md_body) < 300:
        content_imgs = extract_content_images(html, url)
        if len(content_imgs) >= 3:
            img_lines = [f"![圖卡 {i + 1}]({img_url})" for i, img_url in enumerate(content_imgs)]
            md_body = (
                f"> 本篇為圖卡／簡報型文章，共保留 {len(content_imgs)} 張圖片連結。\n\n"
                + "\n\n".join(img_lines)
            )

    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    published_at = extract_published_date(html, data.get("date"), now_iso[:10])
    return ExtractedArticle(
        title=_clean_title(data.get("title") or "Untitled"),
        url=url,
        source=source,
        author=(data.get("author") or "").strip(),
        published_at=published_at,
        fetched_at=now_iso,
        markdown_body=md_body.strip(),
        raw_char_count=raw_char_count,
    )


_SKIP_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg",
    ".pdf", ".zip", ".mp3", ".mp4", ".css", ".js",
)


def _classify_link_kind(url: str) -> str:
    """依 URL 結構與參數長度判斷為單篇文章 ('article') 或分類／其他頁面 ('category')。"""
    parsed = urlparse(url)
    path = parsed.path.lower().rstrip("/")
    qs = parse_qs(parsed.query)

    if path.endswith(("/latestarticles", "/category", "/categories", "/tag", "/tags", "/archive", "/archives", "/list")):
        return "category"
    if any(seg in path for seg in ("/category/", "/author/", "/tag/", "/tags/")):
        return "category"
    if re.search(r"/page/\d+$", path):
        return "category"
    # WordPress 純年／月／日歸檔頁（如 /2026、/2026/12、/2026/12/21）
    if re.match(r"^/20\d{2}(/\d{1,2}){0,2}$", path):
        return "category"

    if "_con" in path or "/article/view/" in path or re.search(r"/(article|articles|post|posts|blog|news|p)/", path):
        return "article"
    if re.match(r"^/20\d{2}/[^/]+$", path):
        return "article"
    if re.match(r"^/20\d{2}/\d{1,2}/\d{1,2}/[^/]+", path):
        return "article"

    id_vals = qs.get("id") or qs.get("article_id") or qs.get("post_id") or []
    for val in id_vals:
        if len(val) >= 12 or (val.isdigit() and len(val) >= 4):
            return "article"
        if val.isdigit() and len(val) <= 3:
            return "category"

    last_seg = path.rsplit("/", 1)[-1] if "/" in path else path
    if len(last_seg) >= 16 and ("-" in last_seg or "_" in last_seg):
        return "article"

    return "category"


def discover_article_links(html: str, base_url: str) -> list[dict[str, str]]:
    """從分類頁或列表頁 HTML 中抽取同網域的文章標題、連結與類型。"""
    if not html.strip():
        return []

    base_parsed = urlparse(base_url)
    base_host = base_parsed.netloc.lower()
    doc = lxml_html.fromstring(html)

    by_url: dict[str, str] = {}
    for anchor in doc.xpath("//a[@href]"):
        raw_href = (anchor.get("href") or "").strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue

        abs_url = urljoin(base_url, raw_href)
        parsed = urlparse(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if parsed.netloc.lower() != base_host:
            continue
        if parsed.path.lower().endswith(_SKIP_EXTENSIONS):
            continue

        clean_url = _normalize_discovered_url(abs_url)
        if clean_url == _normalize_discovered_url(base_url):
            continue

        title = _clean_title(anchor.text_content())
        if len(title) < 8:
            continue

        prev = by_url.get(clean_url)
        if prev is None or len(title) > len(prev):
            by_url[clean_url] = title

    items = [
        {"title": title, "url": url, "kind": _classify_link_kind(url)}
        for url, title in by_url.items()
    ]
    items.sort(key=lambda x: 0 if x["kind"] == "article" else 1)
    return items

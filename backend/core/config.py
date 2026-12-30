from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent.parent
KNOWLEDGE_BASE_DIR = BASE_DIR / "knowledge_base"
DB_PATH = BASE_DIR / "articles.db"

REQUEST_TIMEOUT_SEC = 15.0
DOMAIN_DELAY_SEC = 3.0
DOMAIN_DELAY_MIN_SEC = 2.5
DOMAIN_DELAY_MAX_SEC = 5.0
MAX_BATCH_URLS = 5
MIN_CONTENT_CHARS = 500
MIN_SUBSTANTIVE_CHARS = 300

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

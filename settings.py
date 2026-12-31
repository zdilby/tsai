from pydantic import BaseModel
from dotenv import load_dotenv
from pathlib import Path
from google import genai
from google.genai import types
import os
import logging

load_dotenv(override=True)
BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "process.log"

# 设置日志格式
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s - %(message)s"
logging.basicConfig(
    level=logging.INFO,                  # 默认日志等级
    format=LOG_FORMAT,
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),  # 写入文件
        logging.StreamHandler()                           # 同时输出到控制台
    ]
)


class Settings(BaseModel):
    database_url: str = os.getenv("DATABASE_URL")
    gemini_api_key: str | None = os.getenv("GEMINI_API_KEY")
    google_api_key: str | None = os.getenv("GOOGLE_SEARCH_KEY")
    google_cx: str | None = os.getenv("GOOGLE_CX")
    generation_model: str = os.getenv("GEMINI_TEXT_MODEL", "gemini-2.5-flash")
    embedding_model: str = os.getenv("GEMINI_EMBED_MODEL", "gemini-embedding-exp-03-07")
    embedding_dim: int = int(os.getenv("EMBEDDING_DIM", "768"))
    top_k: int = int(os.getenv("TOP_K", "4"))
    top_k_max: int = int(os.getenv("TOP_K_MAX", "20"))
    top_k_margin: float = float(os.getenv("TOP_K_MARGIN", "0.07"))  # 距最佳匹配的最大额外距离
    top_k_gap: float = float(os.getenv("TOP_K_GAP", "0.05"))        # 触发截断的最小跳变间隔
    rag_distance_threshold: float = float(os.getenv("RAG_DISTANCE_THRESHOLD", "0.40"))
    hnsw_ef_search: int = int(os.getenv("HNSW_EF_SEARCH", "100"))
    max_history_turns: int = int(os.getenv("MAX_HISTORY_TURNS", "12"))
    # session 总语料 token 数低于此阈值时，/chat 走全量上下文路径（跳过 RAG 检索）
    full_context_threshold: int = int(os.getenv("FULL_CONTEXT_THRESHOLD", "300000"))
    # Phase 2 Agent 循环开关
    agent_chat_enabled: bool = os.getenv("AGENT_CHAT_ENABLED", "true").lower() in ("1", "true", "yes")
    # Agent 单次对话最多调用的工具数（含 LLM 决策轮）
    agent_max_iterations: int = int(os.getenv("AGENT_MAX_ITERATIONS", "6"))
    # Phase 3b — 机器人配置
    bot_username: str = os.getenv("BOT_USERNAME", "机器人")
    bot_source_username: str = os.getenv("BOT_SOURCE_USERNAME", "天书")
    bot_run_hour: int = int(os.getenv("BOT_RUN_HOUR", "3"))
    # Phase 3a/3c — Redis & Agent B
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    agent_b_model: str = os.getenv("AGENT_B_MODEL", "gemini-2.5-pro")
    agent_b_run_hours: float = float(os.getenv("AGENT_B_RUN_HOURS", "12"))
    agent_b_batch_size: int = int(os.getenv("AGENT_B_BATCH_SIZE", "20"))
    agent_b_min_traces: int = int(os.getenv("AGENT_B_MIN_TRACES", "5"))
    # Phase 3d — Agent C 验证 + 回滚
    agent_c_run_hours: float = float(os.getenv("AGENT_C_RUN_HOURS", "4"))
    agent_c_min_traces: int = int(os.getenv("AGENT_C_MIN_TRACES", "5"))
    secret_key: str = os.getenv("SECRET_KEY")
    base_dir: Path = BASE_DIR
    # 作图模块 — 复用写作模块已在用的 Codex/OpenAI 兼容中转端点
    codex_api_key: str | None = os.getenv("CODEX_API_KEY")
    codex_base_url: str | None = os.getenv("CODEX_BASE_URL")
    codex_model: str = os.getenv("CODEX_MODEL", "gpt-6.1-sol").strip()
    writing_generation_provider: str = os.getenv("WRITING_GENERATION_PROVIDER", "codex")
    writing_chat_provider: str = os.getenv("WRITING_CHAT_PROVIDER", "codex")
    writing_style_provider: str = os.getenv("WRITING_STYLE_PROVIDER", "codex")
    writing_reasoning_effort: str = os.getenv("WRITING_REASONING_EFFORT", "high")
    writing_fallback_provider: str = os.getenv("WRITING_FALLBACK_PROVIDER", "gemini")
    codex_image_model: str = os.getenv("CODEX_IMAGE_MODEL", "gpt-image-1")
    # 图像生成/编辑的 read 超时（秒）。中转出图慢，默认给到 300s。
    codex_image_timeout: float = float(os.getenv("CODEX_IMAGE_TIMEOUT", "300"))


settings = Settings()
GEMINI_API_KEY = settings.gemini_api_key
client = genai.Client(api_key=GEMINI_API_KEY)
embed_client = client  # embedding 与 generation 共用同一客户端（v1beta）
logger = logging.getLogger("TSAI")

# ── 地图模块（/map/）瓦片端点 ───────────────────────────────────────────────
# 全部由用户浏览器直连，不经服务器代理、无 API key。按需求不做镜像源 / .env 配置，
# 作为常量集中在此。GET /map/tile-config 把它们下发给前端。
MAP_TILE_CONFIG = {
    "satellite": {
        # 注意模板顺序是 {z}/{y}/{x}
        "tiles": ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2020_3857/default/g/{z}/{y}/{x}.jpg"],
        "tileSize": 256,
        "maxzoom": 14,
        "attribution": "Sentinel-2 cloudless © <a href=\"https://s2maps.eu\">EOX</a> · modified Copernicus Sentinel data 2020",
    },
    "terrain": {
        "tiles": ["https://tiles.mapterhorn.com/{z}/{x}/{y}.webp"],
        "tileSize": 512,
        "maxzoom": 17,
        "encoding": "terrarium",
        "attribution": "<a href=\"https://mapterhorn.com/attribution\" target=\"_blank\" rel=\"noopener\">© Mapterhorn</a>",
    },
    "vector": {
        "tilejson": "https://tiles.openfreemap.org/planet",
        "glyphs": "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf",
        "attribution": "© <a href=\"https://www.openstreetmap.org/copyright\" target=\"_blank\" rel=\"noopener\">OpenStreetMap</a> contributors, OpenMapTiles",
    },
    "isolateAttribution": "Natural Earth (public domain) · © OpenStreetMap contributors (ODbL) — narrative silhouette, not an official boundary",
}

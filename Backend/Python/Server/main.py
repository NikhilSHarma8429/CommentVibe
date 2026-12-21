import asyncio
import heapq
import json
import logging
import math
import os
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Dict, List, Optional

import httpx
import torch
from dotenv import load_dotenv
from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from transformers import AutoModelForSequenceClassification, AutoTokenizer

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("commentvibe")


def env_int(name: str, default: int) -> int:
    return int(os.getenv(name, str(default)))


# ---------------------------------------------------------------------------
# Configuration (all overridable through environment variables / .env)
# ---------------------------------------------------------------------------
API_KEY = os.getenv("API_KEY")
YOUTUBE_API = "https://www.googleapis.com/youtube/v3"

# All routes live under this prefix, so several projects can share one API hostname
# (e.g. api.example.com/commentvibe/...). Set BASE_PATH="" to serve from the root.
_base = os.getenv("BASE_PATH", "/commentvibe").strip("/")
BASE_PATH = f"/{_base}" if _base else ""

# Model folder is resolved relative to this file, so the server can be started
# from any working directory.
MODEL_DIR = Path(os.getenv("MODEL_DIR", Path(__file__).resolve().parent.parent / "final_model"))

ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "http://localhost:5173").split(",") if o.strip()]

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
# "gemini-flash-latest" is Google's alias for the current Flash model; pin a specific model ID here if you prefer.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")
GEMINI_API = "https://generativelanguage.googleapis.com/v1beta"

MAX_COMMENTS = env_int("MAX_COMMENTS", 1000)   # most relevant comments analyzed per video (~2-4 min on 1 CPU core)
BATCH_SIZE = env_int("BATCH_SIZE", 16)         # raise on a GPU
TORCH_THREADS = env_int("TORCH_THREADS", 1)    # CPU threads for the model; keeps it inside its CPU budget
MAX_QUEUE = env_int("MAX_QUEUE", 20)           # analyses allowed to wait in line
CACHE_TTL = env_int("CACHE_TTL", 6 * 3600)     # seconds a finished analysis is reused for the same video
CACHE_MAX = env_int("CACHE_MAX", 200)          # finished analyses kept in memory
ANALYZE_LIMIT = env_int("ANALYZE_LIMIT", 5)    # new analyses per visitor per RATE_WINDOW
STATS_LIMIT = env_int("STATS_LIMIT", 30)       # video-stats lookups per visitor per RATE_WINDOW
RATE_WINDOW = env_int("RATE_WINDOW", 600)      # seconds

MAX_TOKENS = 128            # same max_length the model was fine-tuned with
TOP_PER_SENTIMENT = 50      # most-liked comments per sentiment sent to the LLM
TOP_OVERALL = 10            # most-liked comments shown in the UI
MAX_COMMENT_CHARS = 500     # long comments are clipped before going to the LLM

# Training labels: 0 = negative, 1 = neutral, 2 = positive (used when the model config has no label names)
DEFAULT_LABELS = ["negative", "neutral", "positive"]

# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------
if TORCH_THREADS > 0:
    torch.set_num_threads(TORCH_THREADS)

try:
    tokenizer = AutoTokenizer.from_pretrained(MODEL_DIR)
    model = AutoModelForSequenceClassification.from_pretrained(MODEL_DIR)
    model.eval()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)
except Exception as e:
    raise RuntimeError(
        f"Failed to load model from {MODEL_DIR}. If model.safetensors is only a few bytes, run `git lfs pull`. ({e})"
    )

# Label names come from the model's config (id2label); fall back to the training order if they are generic.
_config_labels = [str(model.config.id2label[i]).lower() for i in range(model.config.num_labels)]
LABELS = _config_labels if sorted(_config_labels) == sorted(DEFAULT_LABELS) else DEFAULT_LABELS


def classify(texts: List[str], on_progress: Optional[Callable[[int], None]] = None) -> List[int]:
    """Run the model over all texts in batches; returns a label index per text (same order as `texts`).

    Texts are batched in order of length so each batch needs little padding; without this,
    batching is slower than one-at-a-time on CPU because short comments get padded to the longest.
    """
    order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    predictions = [0] * len(texts)
    with torch.inference_mode():
        for start in range(0, len(order), BATCH_SIZE):
            idx = order[start:start + BATCH_SIZE]
            inputs = tokenizer([texts[i] for i in idx], return_tensors="pt", truncation=True, padding=True, max_length=MAX_TOKENS)
            inputs = {k: v.to(device) for k, v in inputs.items()}
            for i, label in zip(idx, model(**inputs).logits.argmax(dim=1).tolist()):
                predictions[i] = label
            if on_progress:
                on_progress(start + len(idx))
    return predictions


# ---------------------------------------------------------------------------
# YouTube
# ---------------------------------------------------------------------------
class HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: List[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def extract_text_from_html(html: str) -> str:
    stripper = HTMLStripper()
    stripper.feed(html)
    return "".join(stripper.parts).strip()


def youtube_error(response: httpx.Response) -> HTTPException:
    """Turn a YouTube API error response into a readable HTTPException."""
    try:
        error = response.json().get("error", {})
        reason = (error.get("errors") or [{}])[0].get("reason", "")
        message = error.get("message", response.text)
    except ValueError:
        reason, message = "", response.text

    if reason == "commentsDisabled":
        return HTTPException(403, "Comments are disabled for this video.")
    if reason in ("videoNotFound", "notFound"):
        return HTTPException(404, "Video not found.")
    if reason in ("quotaExceeded", "dailyLimitExceeded", "rateLimitExceeded"):
        return HTTPException(429, "YouTube API quota exceeded. Try again later.")
    if reason in ("keyInvalid", "accessNotConfigured", "forbidden") or response.status_code in (400, 403):
        return HTTPException(502, f"YouTube API rejected the request: {message}")
    return HTTPException(502, f"YouTube API error ({response.status_code}): {message}")


def require_api_key():
    if not API_KEY:
        raise HTTPException(500, "API_KEY (YouTube Data API key) is not set on the backend.")


async def fetch_comments(
    client: httpx.AsyncClient,
    video_id: str,
    max_comments: int,
    on_progress: Optional[Callable[[int], None]] = None,
) -> List[dict]:
    """Fetch up to `max_comments` top-level comments, most relevant first."""
    comments: List[dict] = []
    page_token = ""

    while len(comments) < max_comments:
        params = {
            "part": "snippet",
            "videoId": video_id,
            "maxResults": 100,
            "order": "relevance",
            "pageToken": page_token,
            "key": API_KEY,
        }
        try:
            response = await client.get(f"{YOUTUBE_API}/commentThreads", params=params)
        except httpx.HTTPError as e:
            if comments:
                logger.warning("Stopped fetching comments early after %d: %s", len(comments), e)
                break
            raise HTTPException(502, f"Could not reach the YouTube API: {e}")

        if response.status_code != 200:
            if comments:
                logger.warning("Stopped fetching comments early after %d: %s", len(comments), response.text)
                break
            raise youtube_error(response)

        data = response.json()
        for item in data.get("items", []):
            snippet = item["snippet"]["topLevelComment"]["snippet"]
            text = extract_text_from_html(snippet.get("textDisplay", ""))
            if text:
                comments.append({"comment": text, "likes": int(snippet.get("likeCount", 0))})

        if on_progress:
            on_progress(min(len(comments), max_comments))
        page_token = data.get("nextPageToken", "")
        if not page_token:
            break

    return comments[:max_comments]


# ---------------------------------------------------------------------------
# Gemini feedback
# ---------------------------------------------------------------------------
FEEDBACK_PROMPT = """You are helping a YouTube creator understand how viewers reacted to their video.
Below are the most-liked comments, grouped by the sentiment our classifier assigned them.

Write three pieces of feedback:
- "positive": what viewers liked about the video.
- "negative": constructive criticism the creator can act on, based on the negative comments.
- "overall": a short overall summary of the audience reaction and the top things to improve, using all the comments.

Use numbered points ("1. ...") inside each piece. Base everything only on the comments.
If a group has no comments, say so briefly in that piece instead of guessing.

POSITIVE COMMENTS:
{positive}

NEGATIVE COMMENTS:
{negative}

NEUTRAL COMMENTS:
{neutral}
"""

FEEDBACK_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "positive": {"type": "STRING"},
        "negative": {"type": "STRING"},
        "overall": {"type": "STRING"},
    },
    "required": ["positive", "negative", "overall"],
}


def format_comments(comments: List[str]) -> str:
    return "\n".join(f"- {c[:MAX_COMMENT_CHARS]}" for c in comments) or "(none)"


def gemini_error(response: httpx.Response) -> HTTPException:
    try:
        error = response.json().get("error", {})
        message, status = error.get("message", response.text), error.get("status", "")
    except ValueError:
        message, status = response.text, ""

    if response.status_code == 429 or status == "RESOURCE_EXHAUSTED":
        return HTTPException(429, "Gemini API rate limit or free-tier quota reached. Try again in a minute.")
    if response.status_code in (401, 403) or "API key" in message:
        return HTTPException(502, f"Gemini API rejected the API key: {message}")
    if response.status_code == 404:
        return HTTPException(502, f"Gemini model '{GEMINI_MODEL}' was not found. Set GEMINI_MODEL to a valid model ID.")
    return HTTPException(502, f"Gemini API error ({response.status_code}): {message}")


async def generate_feedback(samples: Dict[str, List[str]]) -> Dict[str, str]:
    """One Gemini call that returns positive, negative and overall feedback together."""
    if not GEMINI_API_KEY:
        raise HTTPException(500, "GEMINI_API_KEY is not set on the backend.")

    prompt = FEEDBACK_PROMPT.format(
        positive=format_comments(samples.get("positive", [])),
        negative=format_comments(samples.get("negative", [])),
        neutral=format_comments(samples.get("neutral", [])),
    )

    async with httpx.AsyncClient(timeout=120) as client:
        try:
            response = await client.post(
                f"{GEMINI_API}/models/{GEMINI_MODEL}:generateContent",
                headers={"x-goog-api-key": GEMINI_API_KEY},
                json={
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "responseSchema": FEEDBACK_SCHEMA,
                    },
                },
            )
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Could not reach the Gemini API: {e}")

    if response.status_code != 200:
        raise gemini_error(response)

    data = response.json()
    try:
        text = "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"])
        result = json.loads(text)
    except (KeyError, IndexError, ValueError):
        reason = (data.get("promptFeedback") or {}).get("blockReason") or (data.get("candidates") or [{}])[0].get("finishReason")
        raise HTTPException(502, f"Gemini returned no usable feedback{f' ({reason})' if reason else ''}.")

    return {kind: str(result.get(kind, "")) for kind in ("positive", "negative", "overall")}


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
def summarize(comments: List[dict], predictions: List[int]):
    """Counts per sentiment, the most-liked comments overall, and the most-liked comments per sentiment."""
    counts = {label: 0 for label in LABELS}
    top_by_sentiment = {label: [] for label in LABELS}  # min-heaps of (likes, index)
    for i, (comment, label_idx) in enumerate(zip(comments, predictions)):
        label = LABELS[label_idx]
        comment["sentiment"] = label
        counts[label] += 1
        heap = top_by_sentiment[label]
        heapq.heappush(heap, (comment["likes"], i))
        if len(heap) > TOP_PER_SENTIMENT:
            heapq.heappop(heap)

    samples = {
        label: [comments[i]["comment"] for _, i in sorted(heap, reverse=True)]
        for label, heap in top_by_sentiment.items()
    }
    top_comments = heapq.nlargest(TOP_OVERALL, comments, key=lambda c: c["likes"])
    return counts, top_comments, samples


# ---------------------------------------------------------------------------
# Jobs: analyses run one at a time in the background; the page polls for progress.
# This keeps every HTTP request short (Cloudflare cuts requests off after ~100 s)
# and stops parallel analyses from competing for the CPU.
# ---------------------------------------------------------------------------
jobs: Dict[str, dict] = {}
job_for_video: Dict[str, str] = {}   # videoId -> job reused for repeat requests (running or cached)
waiting: deque = deque()             # queued job ids, in order
job_queue: "asyncio.Queue[str]" = asyncio.Queue()

PUBLIC_FIELDS = ("id", "videoId", "status", "fetched", "classified", "total", "result", "feedback", "feedbackError", "error")


def job_view(job: dict) -> dict:
    view = {k: job.get(k) for k in PUBLIC_FIELDS}
    view["maxComments"] = MAX_COMMENTS
    if job["status"] == "queued":
        view["position"] = waiting.index(job["id"]) + 1 if job["id"] in waiting else 1
    return view


def forget_video(job: dict):
    """Stop reusing this job for its video (it failed, or feedback is missing)."""
    if job_for_video.get(job["videoId"]) == job["id"]:
        del job_for_video[job["videoId"]]


def prune_jobs():
    """Drop finished jobs older than CACHE_TTL, and the oldest ones beyond CACHE_MAX."""
    now = time.time()
    finished = sorted((j for j in jobs.values() if j["finished"]), key=lambda j: j["finished"])
    expired = [j for j in finished if now - j["finished"] > CACHE_TTL]
    kept = [j for j in finished if now - j["finished"] <= CACHE_TTL]
    expired += kept[:max(0, len(kept) - CACHE_MAX)]
    for job in expired:
        forget_video(job)
        jobs.pop(job["id"], None)


async def run_job(job: dict):
    job["status"] = "fetching"

    def on_fetched(n: int):
        job["fetched"] = n

    async with httpx.AsyncClient(timeout=30) as client:
        comments = await fetch_comments(client, job["videoId"], MAX_COMMENTS, on_fetched)
    if not comments:
        raise HTTPException(404, "No comments found for this video.")

    job["status"] = "classifying"
    job["total"] = len(comments)

    def on_classified(n: int):
        job["classified"] = n

    # BERT is CPU/GPU bound, so run it off the event loop.
    predictions = await run_in_threadpool(classify, [c["comment"] for c in comments], on_classified)
    counts, top_comments, samples = summarize(comments, predictions)
    job["result"] = {"videoId": job["videoId"], "total": len(comments), "counts": counts, "topComments": top_comments}

    job["status"] = "summarizing"
    try:
        job["feedback"] = await generate_feedback(samples)
    except HTTPException as e:
        job["feedbackError"] = e.detail
        forget_video(job)  # don't cache a result without feedback; the next request retries
    job["status"] = "done"


async def worker():
    while True:
        job_id = await job_queue.get()
        try:
            waiting.remove(job_id)
        except ValueError:
            pass
        job = jobs.get(job_id)
        if job is None:
            continue
        started = time.monotonic()
        try:
            await run_job(job)
        except HTTPException as e:
            job["status"], job["error"] = "error", e.detail
            forget_video(job)
        except Exception:
            logger.exception("Analysis of %s failed", job["videoId"])
            job["status"], job["error"] = "error", "Something went wrong while analyzing this video."
            forget_video(job)
        finally:
            job["finished"] = time.time()
            logger.info("Job %s (%s) %s in %.1fs", job_id, job["videoId"], job["status"], time.monotonic() - started)


# ---------------------------------------------------------------------------
# Rate limiting (per visitor, in memory)
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, limit: int, window: int):
        self.limit, self.window = limit, window
        self.hits: Dict[str, deque] = {}

    def check(self, key: str):
        now = time.monotonic()
        if len(self.hits) > 10_000:  # forget visitors with no recent requests
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < self.window}
        hits = self.hits.setdefault(key, deque())
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            minutes = max(1, math.ceil((self.window - (now - hits[0])) / 60))
            raise HTTPException(429, f"Too many requests. Try again in {minutes} minute{'s' if minutes > 1 else ''}.")
        hits.append(now)


analyze_limiter = RateLimiter(ANALYZE_LIMIT, RATE_WINDOW)
stats_limiter = RateLimiter(STATS_LIMIT, RATE_WINDOW)


def client_ip(request: Request) -> str:
    # The API is only reachable through Cloudflare (the container listens on 127.0.0.1 behind
    # a Cloudflare Tunnel), so CF-Connecting-IP is the real visitor address and can be trusted.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "unknown")


# ---------------------------------------------------------------------------
# App and routes
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(worker())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

router = APIRouter(prefix=BASE_PATH)
VIDEO_ID = Query(..., pattern=r"^[A-Za-z0-9_-]{11}$")


@router.get("/")
async def root():
    return {"message": "Backend is running."}


@router.get("/video-stats")
async def video_stats(request: Request, videoId: str = VIDEO_ID):
    require_api_key()
    stats_limiter.check(client_ip(request))
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            response = await client.get(
                f"{YOUTUBE_API}/videos", params={"part": "statistics", "id": videoId, "key": API_KEY}
            )
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Could not reach the YouTube API: {e}")

    if response.status_code != 200:
        raise youtube_error(response)

    items = response.json().get("items", [])
    if not items:
        raise HTTPException(404, "Video not found or stats unavailable.")
    stats = items[0]["statistics"]
    return {
        "likeCount": stats.get("likeCount", "N/A"),
        "commentCount": stats.get("commentCount", "N/A"),
    }


@router.post("/analyze", status_code=202)
async def start_analysis(request: Request, videoId: str = VIDEO_ID):
    """Start (or reuse) an analysis job. Poll GET /jobs/{id} for progress and the result."""
    require_api_key()
    prune_jobs()

    existing = jobs.get(job_for_video.get(videoId, ""))
    if existing:  # already running, queued, or finished recently: no extra work
        return job_view(existing)

    ip = client_ip(request)
    if any(j["ip"] == ip and not j["finished"] for j in jobs.values()):
        raise HTTPException(429, "You already have an analysis running. Wait for it to finish.")
    if len(waiting) >= MAX_QUEUE:
        raise HTTPException(503, "The server is busy right now. Try again in a few minutes.")
    analyze_limiter.check(ip)

    job = {"id": uuid.uuid4().hex, "videoId": videoId, "ip": ip, "status": "queued", "finished": None}
    jobs[job["id"]] = job
    job_for_video[videoId] = job["id"]
    waiting.append(job["id"])
    job_queue.put_nowait(job["id"])
    return job_view(job)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "This analysis has expired. Start it again.")
    return job_view(job)


app.include_router(router)

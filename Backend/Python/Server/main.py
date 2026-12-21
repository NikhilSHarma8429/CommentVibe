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

# AI feedback providers, tried in this order; a provider without its key/settings is skipped.
LLM_PROVIDERS = [p.strip().lower() for p in os.getenv("LLM_PROVIDERS", "groq,cloudflare,gemini").split(",") if p.strip()]
LLM_TIMEOUT = env_int("LLM_TIMEOUT", 45)   # seconds to wait for one provider before trying the next

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_API = "https://api.groq.com/openai/v1/chat/completions"

CF_ACCOUNT_ID = os.getenv("CF_ACCOUNT_ID")
CF_AI_TOKEN = os.getenv("CF_AI_TOKEN")
CF_AI_MODEL = os.getenv("CF_AI_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")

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
TOP_PER_SENTIMENT = 20      # most-liked comments per sentiment sent to the LLM (~3-4k tokens in total)
TOP_OVERALL = 10            # most-liked comments shown in the UI
MAX_COMMENT_CHARS = 300     # long comments are clipped before going to the LLM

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
# AI feedback: one request, tried on each configured provider in turn
# ---------------------------------------------------------------------------
FEEDBACK_KINDS = ("positive", "negative", "overall")

FEEDBACK_PROMPT = """You are helping a YouTube creator understand how viewers reacted to their video.
Below are the most-liked comments, grouped by the sentiment our classifier assigned them.

Write three pieces of feedback:
- "positive": what viewers liked about the video.
- "negative": constructive criticism the creator can act on, based on the negative comments.
- "overall": a short overall summary of the audience reaction and the top things to improve, using all the comments.

Use numbered points ("1. ...") inside each piece. Base everything only on the comments.
If a group has no comments, say so briefly in that piece instead of guessing.

Reply with only a JSON object with three string fields: "positive", "negative" and "overall".

POSITIVE COMMENTS:
{positive}

NEGATIVE COMMENTS:
{negative}

NEUTRAL COMMENTS:
{neutral}
"""

FEEDBACK_SCHEMA = {
    "type": "OBJECT",
    "properties": {kind: {"type": "STRING"} for kind in FEEDBACK_KINDS},
    "required": list(FEEDBACK_KINDS),
}


class LLMError(Exception):
    """A provider failed; the message is a short, readable reason."""


def format_comments(comments: List[str]) -> str:
    return "\n".join(f"- {c[:MAX_COMMENT_CHARS]}" for c in comments) or "(none)"


def parse_feedback(text: str) -> Dict[str, str]:
    """Read the JSON reply, tolerating code fences or text around it and lists instead of strings."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("reply was not JSON")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        raise LLMError("reply was not valid JSON")
    if not isinstance(data, dict):
        raise LLMError("reply was not a JSON object")

    result = {}
    for kind in FEEDBACK_KINDS:
        value = data.get(kind, "")
        if isinstance(value, list):
            value = "\n".join(f"{i}. {item}" for i, item in enumerate(value, 1))
        result[kind] = str(value).strip()
    if not any(result.values()):
        raise LLMError("reply had no feedback")
    return result


def describe_http_error(response: httpx.Response) -> str:
    message = ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = str(error.get("message", ""))
        elif isinstance(error, str):
            message = error
        elif body.get("errors"):
            message = str((body["errors"][0] or {}).get("message", ""))

    code = response.status_code
    if code == 429:
        return "rate limit or free quota reached"
    if code in (401, 403):
        return f"API key or token rejected{f' ({message[:150]})' if message else ''}"
    if code >= 500:
        return f"service overloaded or down ({code})"
    return f"error {code}{f': {message[:200]}' if message else ''}"


async def call_openai_compatible(client: httpx.AsyncClient, url: str, token: str, body: dict) -> Dict[str, str]:
    response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body)
    if response.status_code != 200:
        raise LLMError(describe_http_error(response))
    try:
        text = response.json()["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError, ValueError):
        raise LLMError("unexpected response format")
    return parse_feedback(text)


async def call_groq(client: httpx.AsyncClient, prompt: str) -> Dict[str, str]:
    body = {
        "model": GROQ_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_completion_tokens": 2000,
        "response_format": {"type": "json_object"},
    }
    if "gpt-oss" in GROQ_MODEL:
        body["reasoning_effort"] = "low"  # summarizing needs little reasoning; keeps replies fast
    return await call_openai_compatible(client, GROQ_API, GROQ_API_KEY, body)


async def call_cloudflare(client: httpx.AsyncClient, prompt: str) -> Dict[str, str]:
    url = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/v1/chat/completions"
    body = {
        "model": CF_AI_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 2000,
    }
    return await call_openai_compatible(client, url, CF_AI_TOKEN, body)


async def call_gemini(client: httpx.AsyncClient, prompt: str) -> Dict[str, str]:
    response = await client.post(
        f"{GEMINI_API}/models/{GEMINI_MODEL}:generateContent",
        headers={"x-goog-api-key": GEMINI_API_KEY},
        json={
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "responseSchema": FEEDBACK_SCHEMA},
        },
    )
    if response.status_code != 200:
        raise LLMError(describe_http_error(response))
    data = response.json()
    try:
        text = "".join(part.get("text", "") for part in data["candidates"][0]["content"]["parts"])
    except (KeyError, IndexError, TypeError):
        reason = (data.get("promptFeedback") or {}).get("blockReason") or (data.get("candidates") or [{}])[0].get("finishReason")
        raise LLMError(f"no usable reply{f' ({reason})' if reason else ''}")
    return parse_feedback(text)


PROVIDERS = {
    # name: (display name, is it configured?, call)
    "groq": ("Groq", lambda: bool(GROQ_API_KEY), call_groq),
    "cloudflare": ("Cloudflare AI", lambda: bool(CF_ACCOUNT_ID and CF_AI_TOKEN), call_cloudflare),
    "gemini": ("Gemini", lambda: bool(GEMINI_API_KEY), call_gemini),
}


def configured_providers() -> List[str]:
    return [name for name in LLM_PROVIDERS if name in PROVIDERS and PROVIDERS[name][1]()]


async def generate_feedback(samples: Dict[str, List[str]]) -> Dict[str, str]:
    """One request for positive, negative and overall feedback; falls back to the next provider on failure."""
    providers = configured_providers()
    if not providers:
        raise HTTPException(500, "No AI provider is configured on the backend (set GROQ_API_KEY, CF_ACCOUNT_ID + CF_AI_TOKEN, or GEMINI_API_KEY).")

    prompt = FEEDBACK_PROMPT.format(
        positive=format_comments(samples.get("positive", [])),
        negative=format_comments(samples.get("negative", [])),
        neutral=format_comments(samples.get("neutral", [])),
    )

    failures = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(LLM_TIMEOUT, connect=10)) as client:
        for name in providers:
            display, _, call = PROVIDERS[name]
            started = time.monotonic()
            try:
                result = await call(client, prompt)
                logger.info("Feedback from %s in %.1fs", display, time.monotonic() - started)
                return result
            except LLMError as e:
                reason = str(e)
            except httpx.TimeoutException:
                reason = f"no reply within {LLM_TIMEOUT}s"
            except httpx.HTTPError as e:
                reason = f"could not connect ({type(e).__name__})"
            logger.warning("Feedback from %s failed after %.1fs: %s", display, time.monotonic() - started, reason)
            failures.append(f"{display}: {reason}")

    raise HTTPException(502, f"AI feedback is unavailable right now ({'; '.join(failures)}). Try again in a minute.")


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

    started = time.monotonic()
    async with httpx.AsyncClient(timeout=30) as client:
        comments = await fetch_comments(client, job["videoId"], MAX_COMMENTS, on_fetched)
    if not comments:
        raise HTTPException(404, "No comments found for this video.")
    logger.info("Job %s: fetched %d comments in %.1fs", job["id"], len(comments), time.monotonic() - started)

    job["status"] = "classifying"
    job["total"] = len(comments)

    def on_classified(n: int):
        job["classified"] = n

    # BERT is CPU/GPU bound, so run it off the event loop.
    started = time.monotonic()
    predictions = await run_in_threadpool(classify, [c["comment"] for c in comments], on_classified)
    logger.info("Job %s: classified %d comments in %.1fs", job["id"], len(comments), time.monotonic() - started)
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

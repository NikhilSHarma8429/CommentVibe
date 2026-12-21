import { useEffect, useRef, useState } from "react";
import axios from "axios";
import { SentimentPie } from "../Components/UI/SentimentPie";
import "./Analyze.css";

const API_URL = (import.meta.env.VITE_API_URL || "http://localhost:8000/commentvibe").replace(/\/$/, "");
const POLL_MS = 2000;
const MAX_POLL_FAILURES = 3;

const FEEDBACK_SECTIONS = [
  { kind: "positive", title: "👍 Positive Feedback" },
  { kind: "negative", title: "👎 Negative Feedback" },
  { kind: "overall", title: "🧠 Overall Feedback" },
];

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Accepts watch, youtu.be, shorts, live, embed and /v/ links, or a bare 11-character video ID.
function extractVideoId(input) {
  const value = input.trim();
  if (/^[A-Za-z0-9_-]{11}$/.test(value)) return value;
  const match = value.match(/(?:youtu\.be\/|\/shorts\/|\/live\/|\/embed\/|\/v\/|[?&]v=)([A-Za-z0-9_-]{11})/);
  return match ? match[1] : null;
}

function errorMessage(error, fallback) {
  const detail = error?.response?.data?.detail;
  return typeof detail === "string" ? detail : fallback;
}

function progressText(job) {
  switch (job?.status) {
    case "queued":
      return `Waiting in line (position ${job.position ?? 1})...`;
    case "fetching":
      return `Fetching comments... ${job.fetched ?? 0} so far`;
    case "classifying":
      return `Analyzing sentiment... ${job.classified ?? 0} of ${job.total}`;
    default:
      return "Working...";
  }
}

function FeedbackText({ text }) {
  return (
    <div className="feedback-box">
      {text.split(/\n(?=\d+\.\s)|(?<=\.\s)(?=\d+\.\s)/g).map((line, index) => (
        <p key={index}>{line.trim()}</p>
      ))}
    </div>
  );
}

function Analyze() {
  const [inputValue, setInputValue] = useState("");
  const [inputError, setInputError] = useState("");
  const [videoId, setVideoId] = useState("");

  const [videoStats, setVideoStats] = useState(null);
  const [videoError, setVideoError] = useState("");

  const [job, setJob] = useState(null);
  const [analysisError, setAnalysisError] = useState("");

  // Each submit gets a new run number; an older polling loop stops when it no longer matches.
  const runRef = useRef(0);
  useEffect(() => () => { runRef.current += 1; }, []);

  const analyzing = !!videoId && !analysisError && (!job || (job.status !== "done" && job.status !== "error"));
  const analysis = job?.result;

  const handleSubmit = async (event) => {
    event.preventDefault();
    if (analyzing) return;

    const id = extractVideoId(inputValue);
    if (!id) {
      setInputError(inputValue.trim() ? "That doesn't look like a YouTube video link." : "Please enter a YouTube video link.");
      return;
    }

    const run = ++runRef.current;
    const isCurrent = () => runRef.current === run;

    setInputError("");
    setVideoId(id);
    setVideoStats(null);
    setVideoError("");
    setJob(null);
    setAnalysisError("");

    axios
      .get(`${API_URL}/video-stats`, { params: { videoId: id } })
      .then((res) => isCurrent() && setVideoStats(res.data))
      .catch((err) => isCurrent() && setVideoError(errorMessage(err, "Could not fetch video stats.")));

    // Start the analysis job, then poll it until it finishes.
    let current;
    try {
      current = (await axios.post(`${API_URL}/analyze`, null, { params: { videoId: id } })).data;
    } catch (err) {
      if (isCurrent()) setAnalysisError(errorMessage(err, "Could not start the analysis."));
      return;
    }

    let failures = 0;
    while (isCurrent()) {
      setJob(current);
      if (current.status === "error") {
        setAnalysisError(current.error || "Could not analyze this video's comments.");
        return;
      }
      if (current.status === "done") return;

      await sleep(POLL_MS);
      if (!isCurrent()) return;
      try {
        current = (await axios.get(`${API_URL}/jobs/${current.id}`)).data;
        failures = 0;
      } catch (err) {
        failures += 1;
        if (err?.response?.status === 404 || failures >= MAX_POLL_FAILURES) {
          if (isCurrent()) setAnalysisError(errorMessage(err, "Lost connection to the server. Please try again."));
          return;
        }
      }
    }
  };

  const commentCount = Number(videoStats?.commentCount);
  const showsSubset = analysis && Number.isFinite(commentCount) && commentCount > analysis.total;
  const feedbackLoading = job?.status === "summarizing";
  const classifyPercent = job?.status === "classifying" && job.total ? Math.round((100 * (job.classified ?? 0)) / job.total) : null;

  return (
    <section className="sentiment-section">
      <form className="analyze-container" onSubmit={handleSubmit}>
        <label className="sentiment-label" htmlFor="video-url">
          Enter a YouTube Video Link
        </label>
        <input
          id="video-url"
          type="text"
          value={inputValue}
          onChange={(e) => setInputValue(e.target.value)}
          className="sentiment-input"
          placeholder="https://www.youtube.com/watch?v=..."
        />
        {inputError && <p className="error-text">{inputError}</p>}
        <button type="submit" className="btn-submit" disabled={analyzing}>
          {analyzing ? "Analyzing..." : "Analyze Sentiment"}
        </button>

        {videoId && (
          <div className="video-container">
            <iframe
              src={`https://www.youtube.com/embed/${videoId}`}
              title="YouTube video player"
              allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
              allowFullScreen
            ></iframe>
            <div className="video-stats">
              {videoError ? (
                <span>{videoError}</span>
              ) : (
                <>
                  <span>👍 Likes: {videoStats?.likeCount ?? "Loading..."}</span>
                  <span>💬 Comments: {videoStats?.commentCount ?? "Loading..."}</span>
                </>
              )}
            </div>
          </div>
        )}

        {analyzing && !analysis && (
          <div className="status-block">
            <div className="spinner"></div>
            <p>{progressText(job)}</p>
            {classifyPercent !== null && (
              <div className="progress-bar" role="progressbar" aria-valuenow={classifyPercent} aria-valuemin={0} aria-valuemax={100}>
                <div className="progress-fill" style={{ width: `${classifyPercent}%` }}></div>
              </div>
            )}
          </div>
        )}

        {analysisError && <p className="error-text">⚠️ {analysisError}</p>}

        {analysis && (
          <>
            <div className="comments-section">
              <h3 className="section-heading">💬 Top 10 Comments</h3>
              <ul className="comments-list">
                {analysis.topComments.map((comment, index) => (
                  <li key={index} className="comment-item">
                    <p>{comment.comment}</p>
                    <span>👍 {comment.likes} Likes</span>
                  </li>
                ))}
              </ul>
            </div>

            <div className="chart-section">
              <h3>📊 Sentiment Distribution</h3>
              <p className="chart-total">
                {showsSubset
                  ? `Analyzed the ${analysis.total} most relevant comments out of ${commentCount}`
                  : `${analysis.total} comments analyzed`}
              </p>
              <SentimentPie counts={analysis.counts} />
            </div>

            {job.feedbackError && <p className="error-text">⚠️ {job.feedbackError}</p>}
            {!job.feedbackError &&
              FEEDBACK_SECTIONS.map(({ kind, title }) => (
                <div className="feedback-section" key={kind}>
                  <h3>{title}</h3>
                  {feedbackLoading && <div className="spinner"></div>}
                  {job.feedback?.[kind] && <FeedbackText text={job.feedback[kind]} />}
                </div>
              ))}
          </>
        )}
      </form>
    </section>
  );
}

export default Analyze;

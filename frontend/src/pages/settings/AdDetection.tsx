import { ActionButton, TextArea, SelectInput } from "../../components/ui";
import { MenuItem, Alert } from "@mui/material";
import { useEffect, useState } from "react";
import { api, type GeminiQuotaStatus, type TestResult } from "../../api/client";
import { CheckField, NumField, SaveBar, Section, TextField, testBadge, useSettingsForm } from "./shared";

const KEYS = [
  "ad_detection_mode",
  "whole_episode_llm_base_url",
  "whole_episode_llm_model",
  "whole_episode_llm_extra_params",
  "whole_episode_llm_timeout_s",
  "whole_episode_llm_max_response_tokens",
  "whole_episode_llm_api_key_file",
  "gemini_quota_enabled",
  "gemini_max_concurrent_requests",
  "gemini_requests_per_minute",
  "gemini_requests_per_day",
  "gemini_tokens_per_minute",
  "llm_base_url",
  "llm_api_key",
  "llm_model",
  "llm_temperature",
  "llm_context_budget_tokens",
  "llm_max_tokens",
  "llm_timeout_s",
  "llm_extra_params",
  "ad_verification_enabled",
  "ad_verification_min_confidence",
  "ad_verification_context_seconds",
  "detection_prompt",
  "global_learned_hints",
  "min_confidence",
  "min_duration_s",
  "merge_gap_s",
  "snap_tolerance_s",
  "refine_window_s",
  "refine_min_gap_s",
] as const;

export function AdDetectionPage() {
  const { draft, set, save, saving, saved, jsonError, overrides } = useSettingsForm(KEYS);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TestResult>();
  const [quota, setQuota] = useState<GeminiQuotaStatus>();

  useEffect(() => {
    let mounted = true;
    const refresh = () => { void api.geminiQuotaStatus().then((value) => { if (mounted) setQuota(value); }).catch(() => {}); };
    refresh();
    const timer = window.setInterval(refresh, 60_000);
    return () => { mounted = false; window.clearInterval(timer); };
  }, []);

  const runTest = async () => {
    setTesting(true);
    try {
      setTestResult(await api.testLlm(overrides()));
    } catch (err) {
      setTestResult({ ok: false, message: err instanceof Error ? err.message : String(err) });
    } finally {
      setTesting(false);
    }
  };

  return (
    <form onSubmit={save}>
      <Section title="Detection mode">
        <label className="field">
          <span className="field-label">Mode</span>
          <SelectInput aria-label="Detection mode" value={draft.ad_detection_mode as string} onChange={(e) => set("ad_detection_mode", e.target.value)}>
            <MenuItem value="legacy">Legacy local detection and verification</MenuItem>
            <MenuItem value="whole_episode">Whole episode inventory</MenuItem>
          </SelectInput>
          <span className="field-hint">Whole episode sends the complete saved transcript in one structured request. It does not use local candidates or audio cue boundaries.</span>
        </label>
      </Section>
      <Section title="Whole episode provider">
        <TextField draft={draft} set={set} k="whole_episode_llm_base_url" label="Base URL" />
        <TextField draft={draft} set={set} k="whole_episode_llm_model" label="Model" />
        <TextField draft={draft} set={set} k="whole_episode_llm_api_key_file" label="API key file path"
          hint="This file contains the secret. Only its path is stored here; mount the file into the container before enabling this mode." />
        <div className="form-row">
          <NumField draft={draft} set={set} k="whole_episode_llm_timeout_s" label="Timeout (s)" />
          <NumField draft={draft} set={set} k="whole_episode_llm_max_response_tokens" label="Max response tokens" />
        </div>
        <label className="field">
          <span className="field-label">Extra params (JSON object)</span>
          <TextArea className="mono" rows={3} value={draft.whole_episode_llm_extra_params as string}
            onChange={(e) => set("whole_episode_llm_extra_params", e.target.value)} />
          <span className="field-hint">Used only for whole episode requests. Do not put secrets here.</span>
        </label>
      </Section>
      <Section title="Gemini local quota safeguards">
        <CheckField draft={draft} set={set} k="gemini_quota_enabled" label="Enforce local Gemini limits"
          hint="Set these safety limits at or below your Gemini project's current API quotas. They do not change Google's limits." />
        <div className="form-row">
          <NumField draft={draft} set={set} k="gemini_max_concurrent_requests" label="Concurrent requests" />
          <NumField draft={draft} set={set} k="gemini_requests_per_minute" label="Requests per 60 seconds" />
          <NumField draft={draft} set={set} k="gemini_requests_per_day" label="Requests per Pacific day" />
          <NumField draft={draft} set={set} k="gemini_tokens_per_minute" label="Estimated tokens per minute" />
        </div>
        <p className="field-hint">Quota waits leave episodes pending and resume them automatically. Daily usage resets at midnight Pacific time.</p>
        {quota && <p className="field-hint">
          Gemini quota: {quota.day_used} / {quota.day_limit} requests today; {quota.minute_used} / {quota.minute_limit} in the last 60 seconds.
          {quota.waiting_episodes > 0 && ` ${quota.waiting_episodes} episode(s) waiting for quota.`}
          {quota.next_request_at && ` Next request after ${new Date(quota.next_request_at).toLocaleString()}.`}
          {` Next daily reset: ${new Date(quota.next_daily_reset).toLocaleString()}.`}
        </p>}
      </Section>
      <Section title="Ad detection (LLM)">
        <TextField draft={draft} set={set} k="llm_base_url" label="Base URL"
          placeholder="https://api.example.com/v1"
          hint="OpenAI-compatible chat-completions endpoint, including the version path, e.g. https://api.openai.com/v1, https://ollama.com/v1, https://openrouter.ai/api/v1, etc." />
        <div className="form-row">
          <TextField draft={draft} set={set} k="llm_api_key" label="API key" type="password" />
          <TextField draft={draft} set={set} k="llm_model" label="Model" hint="Exact model ID the provider expects." />
        </div>
        <div className="form-row">
          <NumField draft={draft} set={set} k="llm_temperature" label="Temperature" step="0.1"
            hint="How much randomness the LLM adds to its output. Lower is more deterministic. 0.5–0.8 recommended." />
          <NumField draft={draft} set={set} k="llm_context_budget_tokens" label="Context budget (tokens)"
            hint="Transcripts estimated to exceed this are split into overlapping chunks. Set comfortably below your model's context window." />
        </div>
        <div className="form-row">
          <NumField draft={draft} set={set} k="llm_max_tokens" label="Max response tokens"
            hint="Completion token cap per request." />
          <NumField draft={draft} set={set} k="llm_timeout_s" label="Timeout (s)" hint="Max wait for one chat completion." />
        </div>
        <label className="field">
          <span className="field-label">Extra params (JSON object)</span>
          <TextArea className="mono" rows={4} value={draft.llm_extra_params as string}
            onChange={(e) => set("llm_extra_params", e.target.value)} />
          <span className="field-hint">
            Merged into each chat completion request. Core fields (model, messages, temperature, max_tokens,
            response_format) cannot be overridden. Do not put secrets here because request parameters are recorded.
          </span>
        </label>
        {jsonError && <Alert severity="error">{jsonError}</Alert>}
        <label className="field">
          <span className="field-label">Detection prompt</span>
          <TextArea
            className="mono"
            rows={10}
            value={draft.detection_prompt as string}
            onChange={(e) => set("detection_prompt", e.target.value)}
          />
          <span className="field-hint">Clearing this field and saving resets the prompt to the server default.</span>
        </label>
        <label className="field">
          <span className="field-label">Global learned hints</span>
          <TextArea
            className="mono"
            rows={14}
            value={draft.global_learned_hints as string}
            onChange={(e) => set("global_learned_hints", e.target.value)}
          />
          <span className="field-hint">
            AI-distilled from your corrections via each podcast's "Distill hints" button. Applied to every feed. Edit
            or clear freely. Podcast-specific guidance wins on conflict.
          </span>
        </label>
        <div className="test-row">
          <ActionButton type="button" className="btn" disabled={testing} onClick={() => void runTest()}>
            {testing ? "Testing…" : "Test connection"}
          </ActionButton>
          {testBadge(testResult)}
        </div>
      </Section>

      <Section title="Commercial ad verification">
        <CheckField draft={draft} set={set} k="ad_verification_enabled" label="Verify candidate ads before cutting"
          hint="A second focused LLM call must confirm each proposed commercial ad. Uncertain or failed verification never creates a cut." />
        <div className="form-row">
          <NumField draft={draft} set={set} k="ad_verification_min_confidence" label="Verification confidence (0–1)" step="0.05"
            hint="Only confirmed commercial ads at or above this confidence are kept." />
          <NumField draft={draft} set={set} k="ad_verification_context_seconds" label="Surrounding context (s)"
            hint="Transcript included before and after each candidate, up to 120 seconds per side." />
        </div>
      </Section>

      <Section title="Detection tuning">
        <div className="form-row">
          <NumField draft={draft} set={set} k="min_confidence" label="Min confidence (0–1)" step="0.05"
            hint="Detected segments below this LLM confidence are ignored." />
          <NumField draft={draft} set={set} k="min_duration_s" label="Min segment duration (s)" step="0.5"
            hint="Segments shorter than this are ignored. Filters one-line false positives." />
        </div>
        <div className="form-row">
          <NumField draft={draft} set={set} k="merge_gap_s" label="Merge gap (s)" step="0.5"
            hint="Detected segments closer together than this merge into a single cut." />
          <NumField draft={draft} set={set} k="snap_tolerance_s" label="Snap tolerance (s)" step="0.1"
            hint="Segment edges snap to the nearest transcript boundary within this window. An edge with no boundary nearby is treated as hallucinated and dropped." />
        </div>
        <div className="form-row">
          <NumField draft={draft} set={set} k="refine_window_s" label="Refine window (s)" step="0.5"
            hint="Cuts move into a nearby pause between words within this window. Wider and closer pauses win, and moves that would clip surrounding content are penalized extra. Applies when “Word timestamps” is on in Transcription." />
          <NumField draft={draft} set={set} k="refine_min_gap_s" label="Min pause (s)" step="0.05"
            hint="Shortest inter-word silence that qualifies as a cut point." />
        </div>
      </Section>
      <SaveBar saving={saving} saved={saved} />
    </form>
  );
}

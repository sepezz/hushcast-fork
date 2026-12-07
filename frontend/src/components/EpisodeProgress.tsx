import { useId, useState } from "react";
import { Box, ButtonBase, CircularProgress, Collapse, Step, StepLabel, Stepper, Typography, useMediaQuery, useTheme } from "@mui/material";
import { CaretDownIcon, CheckIcon, XIcon } from "@phosphor-icons/react";
import type { EpisodeDetailOut, JobOut } from "../api/client";
import { formatElapsed } from "../format";

const STEPS = [
  { name: "download", label: "Download audio" },
  { name: "speech", label: "Detect speech" },
  { name: "transcribe", label: "Transcribe audio" },
  { name: "align", label: "Align word timestamps" },
  { name: "cues", label: "Find audio cues" },
  { name: "detect", label: "Detect ads" },
  { name: "cut", label: "Remove ads" },
  { name: "finalize", label: "Prepare episode" },
];

export function latestStepJobs(jobs: JobOut[]): JobOut[] {
  const latest = new Map<string, JobOut>();
  for (const job of jobs) {
    if (job.id > (latest.get(job.step)?.id ?? -1)) latest.set(job.step, job);
  }
  return [...latest.values()].sort((a, b) => {
    const order = STEPS.findIndex((step) => step.name === a.step) - STEPS.findIndex((step) => step.name === b.step);
    return order || a.id - b.id;
  });
}

type ProgressState = "pending" | "running" | "success" | "failed";

function ProgressIcon({ state, size = 28 }: { state: ProgressState; size?: number }) {
  if (state === "running") return <CircularProgress size={size} thickness={4} aria-label="In progress" />;
  return <Box component="span" aria-hidden="true" sx={{
    width: size, height: size, borderRadius: "50%", display: "inline-flex", alignItems: "center",
    justifyContent: "center", bgcolor: state === "success" ? "success.main" : state === "failed" ? "error.main" : "action.disabled",
    color: "#fff", flexShrink: 0,
  }}>
    {state === "success" && <CheckIcon size={size - 10} weight="bold" />}
    {state === "failed" && <XIcon size={size - 10} weight="bold" />}
  </Box>;
}

export function EpisodeProgress({ episode, whitelisted }: { episode: EpisodeDetailOut; whitelisted: boolean }) {
  const [hovered, setHovered] = useState<string | null>(null);
  const [pinned, setPinned] = useState<string | null>(null);
  const detailsId = useId();
  const expanded = hovered ?? pinned;
  const theme = useTheme();
  const horizontal = useMediaQuery(theme.breakpoints.up("lg"));
  // Each pipeline attempt starts with download, including retries and reprocessing.
  // Ignore older downstream successes until this attempt reaches those steps.
  const startId = Math.max(0, ...episode.jobs.filter((job) => job.step === "download").map((job) => job.id));
  const jobs = latestStepJobs(episode.jobs.filter((job) => job.id >= startId));
  const queued = episode.status === "queued";
  const steps = whitelisted ? STEPS.filter((step) => ["download", "cut", "finalize"].includes(step.name)) : STEPS;
  const transcriptionJob = queued ? undefined : jobs.find((job) => job.step === "transcribe");
  const states = steps.map((step) => {
    const transcriptionStep = ["speech", "transcribe", "align"].includes(step.name);
    const job = queued ? undefined : jobs.find((item) => item.step === (transcriptionStep ? "transcribe" : step.name));
    let state: ProgressState = job?.status === "success" ? "success" : job?.status === "failed" ? "failed" : "pending";
    if (job?.status === "running" && ["downloading", "transcribing", "detecting", "cutting"].includes(episode.status)) state = "running";
    const reportedProgress = transcriptionStep
      ? job?.metrics?.transcription_progress as { stage?: string; percent?: number | null; part?: number; parts?: number } | undefined
      : undefined;
    const stage = reportedProgress?.stage;
    const beforeTranscription = !!stage && ["connecting", "uploading", "queued", "loading_audio", "detecting_speech"].includes(stage);
    const afterSpeech = !!stage && ["transcribing", "aligning", "saving_result", "completed"].includes(stage);
    if (step.name === "speech" && job?.status !== "success") {
      if (afterSpeech) state = "success";
      else if (!beforeTranscription) state = "pending";
    }
    const alignmentStarted = !!stage && ["aligning", "saving_result", "completed"].includes(stage);
    if (step.name === "transcribe" && job?.status !== "success") {
      if (alignmentStarted) state = "success";
      else if (beforeTranscription) state = "pending";
    }
    if (step.name === "align" && !alignmentStarted && job?.status !== "success") state = "pending";
    const waitingQuota = step.name === "detect" && episode.status === "waiting_quota";
    if (waitingQuota) state = "pending";
    const unreportedSpeech = step.name === "speech" && !!job && !stage && job.status !== "success";
    const statusLabel = waitingQuota ? "Waiting for AI quota" : unreportedSpeech ? "Progress unavailable" : {
      pending: queued ? "Queued" : "Not started", running: "In progress", success: "Done", failed: "Failed",
    }[state];
    const progress = state === "running" ? reportedProgress : undefined;
    const stageLabels: Record<string, string> = {
      connecting: "Connecting to Whisper", uploading: "Uploading audio", queued: "Waiting for Whisper",
      loading_audio: "Loading audio", detecting_speech: "Detecting speech", transcribing: "Transcribing",
      aligning: "Aligning word timestamps", saving_result: "Saving transcript", completed: "Saving transcript",
      reconnecting: "Connection lost, reconnecting",
    };
    const progressLabel = progress?.stage ? stageLabels[progress.stage] ?? statusLabel : statusLabel;
    const percent = typeof progress?.percent === "number" && Number.isFinite(progress.percent)
      ? ` ${Math.round(Math.max(0, Math.min(100, progress.percent)))}%` : "";
    const part = progress?.parts && progress.parts > 1 ? ` · Part ${progress.part}/${progress.parts}` : "";
    const detection = step.name === "detect" && state === "running"
      ? job?.metrics?.detection_progress as { stage?: string; attempt?: number } | undefined : undefined;
    const detectionLabels: Record<string, string> = {
      preparing: "Preparing transcript", waiting_quota: "Waiting for Gemini quota",
      sending: "Sending transcript", waiting: "Waiting for Gemini",
      checking: "Checking results", retrying: "Retrying Gemini request",
    };
    const detectionLabel = detection?.stage ? detectionLabels[detection.stage] : undefined;
    return { ...step, job, state, statusLabel: detectionLabel
      ? detectionLabel + (detection?.attempt && detection.attempt > 1 ? ` · Attempt ${detection.attempt}` : "")
      : progressLabel + percent + part };
  });
  const transcriptionStates = states.filter((step) => ["speech", "transcribe", "align"].includes(step.name));
  const currentPhase = transcriptionStates.find((step) => step.state === "running");
  const groupState: ProgressState = transcriptionJob?.status === "success" ? "success"
    : transcriptionJob?.status === "failed" ? "failed" : currentPhase ? "running" : "pending";
  const mainStates = states.filter((step) => !["speech", "align"].includes(step.name)).map((step) => step.name === "transcribe"
    ? { ...step, state: groupState, statusLabel: currentPhase?.statusLabel ?? {
      pending: queued ? "Queued" : "Not started", running: "In progress", success: "Done", failed: "Failed",
    }[groupState] } : step);

  const detectionJob = queued ? undefined : jobs.find((job) => job.step === "detect");
  const detectionProgress = detectionJob?.metrics?.detection_progress as { stage?: string; attempt?: number } | undefined;
  const detectionStage = detectionProgress?.stage;
  const detectionIndex = detectionStage === "checking" ? 2 : detectionStage === "waiting" ? 1 : 0;
  const detectionStates = [
    { name: "send_gemini", label: "Send transcript" },
    { name: "wait_gemini", label: "Wait for Gemini" },
    { name: "check_gemini", label: "Check results" },
  ].map((step, index) => {
    let state: ProgressState = "pending";
    if (detectionJob?.status === "success") state = "success";
    else if (detectionStage) {
      if (index < detectionIndex) state = "success";
      else if (index === detectionIndex) state = detectionJob?.status === "failed" ? "failed"
        : detectionJob?.status === "running" && episode.status === "detecting" ? "running" : "pending";
    }
    return { ...step, job: undefined, state, statusLabel: state === "running"
      ? states.find((item) => item.name === "detect")!.statusLabel
      : { pending: queued ? "Queued" : "Not started", success: "Done", failed: "Failed" }[state] };
  });
  const detectionDetails = expanded === "detect";
  const panelTitle = detectionDetails ? "Ad detection details" : "Transcription details";
  const panelJob = detectionDetails ? detectionJob : transcriptionJob;

  const renderSteps = (items: typeof states, details = false) => <Stepper orientation={horizontal ? "horizontal" : "vertical"} alternativeLabel={horizontal}
    nonLinear activeStep={items.findIndex((step) => step.state === "running")}
    aria-label={details ? (detectionDetails ? "Ad detection phases" : "Transcription phases") : "Episode processing progress"} sx={{
      p: details ? 1.5 : 2.5, pt: 0,
      "& .MuiStepConnector-root": horizontal
        // 4px label padding + half the 28px icon, minus half the 2px line.
        ? { top: details ? 13 : 17, left: `calc(-50% + ${details ? 18 : 22}px)`, right: `calc(50% + ${details ? 18 : 22}px)` }
        : { ml: details ? "9px" : "13px" },
      "& .MuiStepConnector-line": horizontal
        ? { borderTopStyle: "dotted", borderTopWidth: 2 }
        : { borderLeftStyle: "dotted", borderLeftWidth: 2, minHeight: details ? 8 : 22 },
      "& .MuiStepLabel-root": { py: 0.5 },
      "& .MuiStepLabel-label.MuiStepLabel-alternativeLabel": { mt: details ? 0.5 : 1.5 },
      "& .MuiStepLabel-label": details ? { fontSize: 13 } : {},
    }}>
    {items.map((step) => {
      const expandable = !details && ["transcribe", "detect"].includes(step.name);
      return <Step key={step.name} completed={step.state === "success"} active={step.state === "running"}
        onPointerEnter={expandable ? (event) => { if (event.pointerType === "mouse") setHovered(step.name); } : undefined}>
        <StepLabel error={step.state === "failed"} icon={<ProgressIcon state={step.state} size={details ? 20 : 28} />}
          optional={<Typography variant="caption" color={step.state === "failed" ? "error.main" : "text.secondary"}
            sx={{ display: "block", minHeight: horizontal && !details ? 40 : undefined }}>
            {details ? step.statusLabel.replace("Aligning word timestamps", "Aligning") : step.statusLabel}{!["speech", "transcribe", "align"].includes(step.name) && step.job?.started_at && !queued ? ` · ${formatElapsed(step.job.started_at, step.job.finished_at)}` : ""}
          </Typography>}>
          {expandable ? <ButtonBase type="button" aria-expanded={expanded === step.name} aria-controls={`${detailsId}-${step.name}`}
            onClick={() => { setPinned(pinned === step.name ? null : step.name); setHovered(null); }} onFocus={() => setHovered(step.name)}
            sx={{ gap: 0.5, borderRadius: 0.5, font: "inherit", textAlign: "inherit",
              "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: 3 } }}>
            <span aria-current={step.state === "running" ? "step" : undefined}>{step.label}</span>
            <CaretDownIcon size={14} style={{ transform: expanded === step.name ? "rotate(180deg)" : undefined }} />
          </ButtonBase> : <span aria-current={step.state === "running" ? "step" : undefined}>{step.label}</span>}
        </StepLabel>
      </Step>;
    })}
  </Stepper>;

  return <Box onPointerLeave={() => setHovered(null)}
    onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setHovered(null); }}
    onKeyDown={(event) => { if (event.key === "Escape") { setPinned(null); setHovered(null); } }}>
    {renderSteps(mainStates)}
    {!whitelisted && <Collapse in={expanded !== null} unmountOnExit>
      <Box id={`${detailsId}-${expanded}`} role="region" aria-label={panelTitle}
        sx={{ mx: 2.5, mb: 1.5, pt: 1.25, maxWidth: 760, bgcolor: "action.hover", border: 1, borderColor: "divider", borderRadius: 2 }}>
        <Box sx={{ display: "flex", alignItems: "baseline", justifyContent: "space-between", gap: 1, flexWrap: "wrap", px: 1.5, mb: 1 }}>
          <Typography component="h3" variant="subtitle2" sx={{ fontSize: 13 }}>{panelTitle}</Typography>
          {panelJob?.started_at && <Typography variant="caption" color="text.secondary">
            Total: {formatElapsed(panelJob.started_at, panelJob.finished_at)}
          </Typography>}
        </Box>
        {renderSteps(detectionDetails ? detectionStates : transcriptionStates, true)}
      </Box>
    </Collapse>}
  </Box>;
}

import { Chip, CircularProgress } from "@mui/material";
import { ACTIVE_STATUSES, type EpisodeStatus } from "../api/client";

const COLORS = {
  processed: "success", failed: "error", queued: "warning", waiting_quota: "warning",
  downloading: "info", transcribing: "info", detecting: "info", cutting: "info",
  skipped: "default", discovered: "default", expired: "default",
} as const;

export function StatusChip({ status, excludedBy }: { status: EpisodeStatus; excludedBy?: string | null }) {
  if (excludedBy) return <Chip color="error" variant="outlined" label="excluded" title={`Title contains "${excludedBy}". Change exclusions in Feed settings.`} />;
  const active = ACTIVE_STATUSES.includes(status) && status !== "queued" && status !== "waiting_quota";
  return <Chip color={COLORS[status] ?? "default"} variant="outlined"
    label={status === "waiting_quota" ? "Waiting for Gemini quota" : status}
    sx={active ? {
      "& .MuiChip-icon": { ml: 1, mr: 0, display: "inline-flex", alignItems: "center" },
      "& .MuiChip-label": { pl: 0.75 },
    } : undefined}
    icon={active ? <span aria-hidden="true"><CircularProgress size={12} color="inherit" /></span> : undefined} />;
}

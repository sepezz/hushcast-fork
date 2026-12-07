import { Alert, Skeleton, Tabs, Tab } from "@mui/material";
import { useState } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { api, type Settings } from "../../api/client";
import { useAsyncData } from "../../hooks";
import { SettingsProvider } from "./context";
import { GeneralPage } from "./General";
import { TranscriptionPage } from "./Transcription";
import { AdDetectionPage } from "./AdDetection";
import { AudioCuesPage } from "./AudioCues";
import { NotificationsPage } from "./Notifications";
import { AccountPage } from "./Account";

const TABS = [
  { to: "general", label: "General" },
  { to: "transcription", label: "Transcription" },
  { to: "detection", label: "Ad detection" },
  { to: "cues", label: "Audio cues" },
  { to: "notifications", label: "Notifications" },
  { to: "account", label: "Account" },
];

export function SettingsLayout() {
  const location = useLocation();
  const selectedTab = TABS.find((tab) => location.pathname === `/settings/${tab.to}`)?.to ?? "general";
  const { data: settings, error, loading } = useAsyncData<Settings>(() => api.getSettings(), []);
  const [current, setCurrent] = useState<Settings | null>(null);
  const active = current ?? settings;

  if (error && !active) return <div className="page"><Alert severity="error">{error}</Alert></div>;
  if (loading || !active) return <div className="page"><Skeleton width={160} height={48} /><Skeleton height={300} variant="rounded" /></div>;

  return (
    <div className="page">
      <div className="page-header">
        <h1>Settings</h1>
      </div>
      <Tabs value={selectedTab} variant="scrollable" scrollButtons="auto" allowScrollButtonsMobile
        aria-label="Settings sections" sx={{ mb: 3, borderBottom: 1, borderColor: "divider" }}>
        {TABS.map((tab) => <Tab key={tab.to} value={tab.to} label={tab.label}
          component={Link} to={`/settings/${tab.to}`} />)}
      </Tabs>
      <SettingsProvider value={{ settings: active, update: setCurrent }}>
        <Routes>
          <Route index element={<Navigate to="/settings/general" replace />} />
          <Route path="general" element={<GeneralPage />} />
          <Route path="transcription" element={<TranscriptionPage />} />
          <Route path="detection" element={<AdDetectionPage />} />
          <Route path="cues" element={<AudioCuesPage />} />
          <Route path="notifications" element={<NotificationsPage />} />
          <Route path="account" element={<AccountPage />} />
        </Routes>
      </SettingsProvider>
    </div>
  );
}

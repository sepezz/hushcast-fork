import { ActionButton, Input, TextArea, SelectInput } from "../../components/ui";
import { MenuItem } from "@mui/material";
import { useState } from "react";
import { api, type TestResult } from "../../api/client";
import { useToasts } from "../../components/Toasts";
import { useSettingsContext } from "./context";
import { Section, testBadge } from "./shared";

function urlsFromText(text: string): string[] {
  return text.split("\n").map((s) => s.trim()).filter(Boolean);
}

export function NotificationsPage() {
  const { settings, update } = useSettingsContext();
  const { toastError, toastSuccess } = useToasts();
  const [urlsText, setUrlsText] = useState(settings.notification_urls.join("\n"));
  const [events, setEvents] = useState(settings.notification_events);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TestResult>();
  const [emailSettings, setEmailSettings] = useState({
    email_notifications_enabled: settings.email_notifications_enabled,
    smtp_host: settings.smtp_host, smtp_port: settings.smtp_port,
    smtp_security: settings.smtp_security, smtp_username: settings.smtp_username,
    smtp_from_address: settings.smtp_from_address, smtp_to_address: settings.smtp_to_address,
    email_alert_events: settings.email_alert_events,
  });
  const [emailTestResult, setEmailTestResult] = useState<TestResult>();

  const save = async () => {
    setSaving(true);
    try {
      const updated = await api.putSettings({
        notification_events: events,
        notification_urls: urlsFromText(urlsText),
        ...emailSettings,
      });
      update(updated);
      setUrlsText(updated.notification_urls.join("\n"));
      setEvents(updated.notification_events);
      setEmailSettings({email_notifications_enabled: updated.email_notifications_enabled,
        smtp_host: updated.smtp_host, smtp_port: updated.smtp_port, smtp_security: updated.smtp_security,
        smtp_username: updated.smtp_username, smtp_from_address: updated.smtp_from_address,
        smtp_to_address: updated.smtp_to_address, email_alert_events: updated.email_alert_events});
      toastSuccess("Notification settings saved");
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  const runTest = async () => {
    setTesting(true);
    try {
      setTestResult(await api.testNotifications({ notification_urls: urlsFromText(urlsText) }));
    } catch (err) {
      setTestResult({ ok: false, message: err instanceof Error ? err.message : String(err) });
    } finally {
      setTesting(false);
    }
  };

  return (
    <Section title="Notifications">
      <p className="field-hint">
        Get an alert when something needs your attention. Delivered via{" "}
        <a href="https://github.com/caronc/apprise#popular-notification-services" target="_blank" rel="noreferrer">
          Apprise
        </a>
        , which supports Discord, Slack, ntfy, email, Telegram, a generic webhook, and many others.
      </p>
      <label className="field">
        <span className="field-label">Apprise notification URLs</span>
        <TextArea
          className="mono"
          rows={3}
          placeholder="https://discord.com/api/webhooks/webhook_id/webhook_token"
          value={urlsText}
          onChange={(e) => setUrlsText(e.target.value)}
        />
        <span className="field-hint">
          One Apprise URL per line. See the{" "}
          <a href="https://appriseit.com/services/" target="_blank" rel="noreferrer">
            Apprise documentation
          </a>{" "}
          for the syntax each service expects. Leave empty to disable notifications entirely.
        </span>
      </label>
      <div className="form-row">
        <label className="field field-inline">
          <Input
            type="checkbox"
            checked={events.episode_retries_exhausted}
            onChange={(e) => setEvents((ev) => ({ ...ev, episode_retries_exhausted: e.target.checked }))}
          />
          <span>Episode failed</span>
        </label>
        <label className="field field-inline">
          <Input
            type="checkbox"
            checked={events.feed_poll_failing}
            onChange={(e) => setEvents((ev) => ({ ...ev, feed_poll_failing: e.target.checked }))}
          />
          <span>Feed polling failing repeatedly</span>
        </label>
      </div>
      <h3>Email notifications</h3>
      <p className="field-hint">SMTP password is configured with a read-only secret file outside Hushcast. Password status: {settings.smtp_password_configured ? "Configured" : "Not configured"}.</p>
      <label className="field field-inline"><Input type="checkbox" checked={emailSettings.email_notifications_enabled}
        onChange={(e) => setEmailSettings((v) => ({...v, email_notifications_enabled: e.target.checked}))} /> Enable email notifications</label>
      <div className="form-row">
        <label className="field"><span className="field-label">SMTP host</span><Input value={emailSettings.smtp_host}
          onChange={(e) => setEmailSettings((v) => ({...v, smtp_host: e.target.value}))} /></label>
        <label className="field"><span className="field-label">Port</span><Input type="number" min="1" max="65535" value={emailSettings.smtp_port}
          onChange={(e) => setEmailSettings((v) => ({...v, smtp_port: Number(e.target.value)}))} /></label>
        <label className="field"><span className="field-label">Security</span><SelectInput aria-label="SMTP security" value={emailSettings.smtp_security}
          onChange={(e) => setEmailSettings((v) => ({...v, smtp_security: e.target.value as "starttls" | "tls" | "none"}))}>
          <MenuItem value="starttls">STARTTLS</MenuItem><MenuItem value="tls">Implicit TLS</MenuItem><MenuItem value="none">None (trusted relay only)</MenuItem>
        </SelectInput></label>
      </div>
      <div className="form-row">
        {(["smtp_username", "smtp_from_address", "smtp_to_address"] as const).map((key) =>
          <label className="field" key={key}><span className="field-label">{{smtp_username: "Username", smtp_from_address: "From address", smtp_to_address: "To address"}[key]}</span>
            <Input value={emailSettings[key]} onChange={(e) => setEmailSettings((v) => ({...v, [key]: e.target.value}))} /></label>)}
      </div>
      <div className="form-row">
        {Object.entries({feed_failure: "Feed failures", processing_failed: "Episode failures", whisper_unavailable: "Whisper outage",
          gemini_failed: "Gemini terminal failures", delivery_cleanup_failed: "Cleanup failures", system_warning: "System warnings", recovery: "Recovery messages"}).map(([key, label]) =>
          <label className="field field-inline" key={key}><Input type="checkbox" checked={emailSettings.email_alert_events[key] ?? true}
            onChange={(e) => setEmailSettings((v) => ({...v, email_alert_events: {...v.email_alert_events, [key]: e.target.checked}}))} /> {label}</label>)}
      </div>
      <div className="test-row"><ActionButton type="button" className="btn" onClick={() => void api.testEmail().then(setEmailTestResult).catch(() => setEmailTestResult({ok: false, message: "test_email_failed"}))}>Send test email</ActionButton>{testBadge(emailTestResult)}</div>
      <div className="test-row">
        <ActionButton type="button" className="btn" disabled={testing} onClick={() => void runTest()}>
          {testing ? "Sending…" : "Send test notification"}
        </ActionButton>
        {testBadge(testResult)}
        <ActionButton type="button" className="btn btn-primary" disabled={saving} onClick={() => void save()}>
          {saving ? "Saving…" : "Save"}
        </ActionButton>
      </div>
    </Section>
  );
}

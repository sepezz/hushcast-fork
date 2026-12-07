import { ActionButton, Input } from "../../components/ui";
import { Alert } from "@mui/material";
import { useEffect, useState, type FormEvent } from "react";
import { QRCodeSVG } from "qrcode.react";
import { api, type TwoFactorSetup, type TwoFactorStatus } from "../../api/client";
import { Section } from "./shared";

export function TwoFactorSection() {
  const [status, setStatus] = useState<TwoFactorStatus | null>(null);
  const [setup, setSetup] = useState<TwoFactorSetup | null>(null);
  const [codes, setCodes] = useState<string[] | null>(null);
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [action, setAction] = useState<"enable" | "replace" | "regenerate" | "disable" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => { void api.auth2faStatus().then(setStatus).catch((err) => setError(String(err))); }, []);
  useEffect(() => {
    if (!codes) return;
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); };
    const guard = () => {
      if (window.confirm("Recovery codes are shown only once. Leave without saving them?")) {
        setCodes(null);
        window.removeEventListener("popstate", guard);
        window.history.back();
      } else {
        window.history.pushState({ hushcastRecoveryGuard: true }, "", window.location.href);
      }
    };
    window.history.pushState({ hushcastRecoveryGuard: true }, "", window.location.href);
    window.addEventListener("beforeunload", warn);
    window.addEventListener("popstate", guard);
    return () => {
      window.removeEventListener("beforeunload", warn);
      window.removeEventListener("popstate", guard);
    };
  }, [codes]);

  const reset = () => { setAction(null); setPassword(""); setCode(""); setSetup(null); setError(null); };
  const cancel = async () => {
    if (setup) await api.auth2faCancel();
    reset();
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError(null);
    setBusy(true);
    try {
      if (setup) {
        const result = await api.auth2faConfirm(code);
        setCodes(result.recovery_codes);
        setStatus(await api.auth2faStatus());
        reset();
      } else if (action === "enable" || action === "replace") {
        setSetup(await api.auth2faSetup(password, action === "replace" ? code : undefined));
        setCode("");
        setPassword("");
      } else if (action === "regenerate") {
        const result = await api.auth2faRegenerate(password, code);
        setCodes(result.recovery_codes);
        setStatus(await api.auth2faStatus());
        reset();
      } else if (action === "disable") {
        await api.auth2faDisable(password, code);
        setStatus(await api.auth2faStatus());
        reset();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally { setBusy(false); }
  };

  return <Section title="Security">
    <h3>Two-factor authentication</h3>
    <p className="field-hint">Status: {status ? (status.enabled ? "Enabled" : "Disabled") : "Loading…"}</p>
    {status?.enabled && <p className="field-hint">Recovery codes remaining: {status.recovery_codes_remaining}</p>}
    {!action && !setup && status && <div className="form-row">
      {status.enabled ? <>
        <ActionButton className="btn" onClick={() => setAction("regenerate")}>Regenerate recovery codes</ActionButton>
        <ActionButton className="btn" onClick={() => setAction("replace")}>Replace authenticator</ActionButton>
        <ActionButton className="btn btn-danger-outline" onClick={() => setAction("disable")}>Disable two-factor authentication</ActionButton>
      </> : <ActionButton className="btn" onClick={() => setAction("enable")}>Enable two-factor authentication</ActionButton>}
    </div>}
    {(action || setup) && <form className="form-stack" onSubmit={submit}>
      {setup ? <>
        <p>Scan this QR code with an authenticator, then enter its six-digit code.</p>
        <QRCodeSVG value={setup.provisioning_uri} size={192} includeMargin />
        <label className="field"><span className="field-label">Manual setup key</span><code>{setup.manual_key}</code></label>
        <label className="field"><span className="field-label">Authenticator code</span>
          <Input value={code} onChange={(e) => setCode(e.target.value)} inputMode="numeric" autoComplete="one-time-code" /></label>
      </> : <>
        <p className="field-hint">Confirm your password{action === "replace" || action === "disable" || action === "regenerate" ? " and current authenticator code" : ""}.</p>
        <label className="field"><span className="field-label">Current password</span>
          <Input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} /></label>
        {action !== "enable" && <label className="field"><span className="field-label">{action === "disable" ? "Authenticator or recovery code" : "Current authenticator code"}</span>
          <Input value={code} onChange={(e) => setCode(e.target.value)} autoComplete="one-time-code" /></label>}
      </>}
      {error && <Alert severity="error">{error}</Alert>}
      <div className="form-row"><ActionButton className="btn btn-primary" disabled={busy || (setup ? !code : !password)} type="submit">
        {setup ? "Confirm and enable" : "Continue"}</ActionButton>
        <ActionButton className="btn" type="button" disabled={busy} onClick={() => void cancel()}>Cancel</ActionButton></div>
    </form>}
    {codes && <div className="recovery-backdrop" role="dialog" aria-modal="true" aria-label="Save recovery codes">
      <div className="panel recovery-dialog"><div className="panel-body form-stack">
        <h2>Save your recovery codes</h2><p>These eight codes are shown once. Save them somewhere secure before continuing.</p>
        <div className="recovery-grid">{codes.map((item) => <code key={item}>{item}</code>)}</div>
        <ActionButton className="btn btn-primary" onClick={() => setCodes(null)}>I saved these codes</ActionButton>
      </div></div>
    </div>}
  </Section>;
}

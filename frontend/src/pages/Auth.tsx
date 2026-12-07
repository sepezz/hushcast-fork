import { ActionButton, Input } from "../components/ui";
import { Alert, Paper } from "@mui/material";
import { useState, type FormEvent } from "react";
import { api, type AuthStatus } from "../api/client";
import hushcastIcon from "../assets/hushcast-icon.svg";

/** Full-screen setup (first run) or login card, shown by AuthGate instead of the app. */
export function AuthScreen({
  mode,
  onAuthenticated,
}: {
  mode: "setup" | "login";
  onAuthenticated: (status: AuthStatus) => void;
}) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [needsFactor, setNeedsFactor] = useState(false);
  const [factorCode, setFactorCode] = useState("");
  const [useRecovery, setUseRecovery] = useState(false);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (needsFactor) {
      setBusy(true);
      try {
        onAuthenticated(await api.authVerify2fa(factorCode));
        setFactorCode("");
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
      return;
    }
    if (mode === "setup" && password !== confirm) {
      setError("Passwords do not match.");
      return;
    }
    setBusy(true);
    try {
      const status =
        mode === "setup"
          ? await api.authSetup({ username, password })
          : await api.authLogin({ username, password });
      if ("two_factor_required" in status) {
        setNeedsFactor(true);
        setPassword("");
      } else {
        onAuthenticated(status);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="auth-screen">
      <Paper className="auth-card" variant="outlined">
        <div className="auth-brand">
          <img src={hushcastIcon} alt="" className="brand-mark" width={26} height={26} />
          <span className="brand-name">Hushcast</span>
        </div>
        <div className="panel-body form-stack">
          {needsFactor ? (
            <form className="form-stack" onSubmit={submit}>
              <h1>Two-factor authentication</h1>
              <label className="field">
                <span className="field-label">{useRecovery ? "Recovery code" : "Authenticator code"}</span>
                <Input autoFocus value={factorCode} onChange={(e) => setFactorCode(e.target.value)}
                  inputMode={useRecovery ? "text" : "numeric"} autoComplete="one-time-code" />
              </label>
              {error && <Alert severity="error">{error}</Alert>}
              <ActionButton className="btn btn-primary" type="submit" disabled={busy || !factorCode}>Verify</ActionButton>
              <ActionButton className="btn" type="button" onClick={() => { setUseRecovery(!useRecovery); setFactorCode(""); setError(null); }}>
                {useRecovery ? "Use authenticator code" : "Use a recovery code"}
              </ActionButton>
              <ActionButton className="btn" type="button" onClick={() => { setNeedsFactor(false); setFactorCode(""); setError(null); void api.authLogout(); }}>Back</ActionButton>
            </form>
          ) : <>
          {mode === "setup" && (
            <p className="field-hint">
              First run: create the login for this Hushcast instance.
            </p>
          )}
          <form className="form-stack" onSubmit={submit}>
            <label className="field">
              <span className="field-label">Username</span>
              <Input
                autoFocus
                autoComplete="username"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">Password</span>
              <Input
                type="password"
                autoComplete={mode === "setup" ? "new-password" : "current-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              {mode === "setup" && <span className="field-hint">At least 8 characters.</span>}
            </label>
            {mode === "setup" && (
              <label className="field">
                <span className="field-label">Confirm password</span>
                <Input
                  type="password"
                  autoComplete="new-password"
                  value={confirm}
                  onChange={(e) => setConfirm(e.target.value)}
                />
              </label>
            )}
            {error && <Alert severity="error">{error}</Alert>}
            <ActionButton type="submit" className="btn btn-primary" disabled={busy || !username || !password}>
              {busy ? "…" : mode === "setup" ? "Create login" : "Sign in"}
            </ActionButton>
          </form>
          </>}
        </div>
      </Paper>
    </div>
  );
}

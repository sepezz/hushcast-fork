import { createContext, useCallback, useContext, useRef, useState, type ReactNode } from "react";
import { Alert, Snackbar } from "@mui/material";

interface Toast { id: number; kind: "error" | "success" | "info"; text: string }
interface ToastCtx {
  toastError: (text: string) => void;
  toastSuccess: (text: string) => void;
  toastInfo: (text: string) => void;
}
const Ctx = createContext<ToastCtx | null>(null);

export function useToasts(): ToastCtx {
  const ctx = useContext(Ctx);
  if (!ctx) throw new Error("useToasts outside ToastProvider");
  return ctx;
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([]);
  const nextId = useRef(1);
  const push = useCallback((kind: Toast["kind"], text: string) => {
    setToasts((current) => [...current, { id: nextId.current++, kind, text }]);
  }, []);
  const toastError = useCallback((text: string) => push("error", text), [push]);
  const toastSuccess = useCallback((text: string) => push("success", text), [push]);
  const toastInfo = useCallback((text: string) => push("info", text), [push]);
  const current = toasts[0];
  const dismiss = () => setToasts((items) => items.slice(1));
  return <Ctx.Provider value={{ toastError, toastSuccess, toastInfo }}>
    {children}
    {current && <Snackbar key={current.id} open anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      autoHideDuration={current.kind === "error" ? null : 4000}
      onClose={(_event, reason) => { if (reason !== "clickaway") dismiss(); }}>
      <Alert severity={current.kind} variant="filled" onClose={dismiss} sx={{ width: "100%", maxWidth: 520 }}>
        {current.text}
      </Alert>
    </Snackbar>}
  </Ctx.Provider>;
}

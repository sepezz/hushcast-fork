import { useId, type ReactNode } from "react";
import { Button, Dialog, DialogActions, DialogContent, DialogTitle, IconButton } from "@mui/material";
import { XIcon } from "@phosphor-icons/react";

export function Modal({ title, onClose, children, wide, busy = false, className }: {
  title: string; onClose: () => void; children: ReactNode; wide?: boolean; busy?: boolean; className?: string;
}) {
  const titleId = useId();
  return (
    <Dialog open className={className} onClose={() => { if (!busy) onClose(); }} fullWidth maxWidth={wide ? "md" : "sm"}
      aria-labelledby={titleId}>
      <DialogTitle id={titleId} sx={{ pr: 7 }}>{title}</DialogTitle>
      <IconButton onClick={onClose} disabled={busy} aria-label="Close" size="small" sx={{ position: "absolute", right: 16, top: 16 }}>
        <XIcon size={18} />
      </IconButton>
      <DialogContent>{children}</DialogContent>
    </Dialog>
  );
}

export function ConfirmDialog({ title, message, confirmLabel = "Confirm", danger, busy, onConfirm, onCancel }: {
  title: string; message: ReactNode; confirmLabel?: string; danger?: boolean; busy?: boolean;
  onConfirm: () => void; onCancel: () => void;
}) {
  return <Modal title={title} onClose={onCancel} busy={busy}>
    <div className="confirm-message">{message}</div>
    <DialogActions sx={{ px: 0, pt: 3 }}>
      <Button onClick={onCancel} disabled={busy}>Cancel</Button>
      <Button variant="contained" color={danger ? "error" : "primary"} onClick={onConfirm} loading={busy}>
        {confirmLabel}
      </Button>
    </DialogActions>
  </Modal>;
}

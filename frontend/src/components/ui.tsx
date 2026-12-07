import { useId, type AnchorHTMLAttributes, type ButtonHTMLAttributes, type InputHTMLAttributes, type SelectHTMLAttributes, type TextareaHTMLAttributes, type Ref, type ReactNode } from "react";
import { Box, Button, Checkbox, Chip, CircularProgress, IconButton, TextField, Tooltip } from "@mui/material";

/** Shared actions retain their existing handlers while MUI owns control styling. */
export function ActionButton({ className = "", title, type = "button", ...props }: ButtonHTMLAttributes<HTMLButtonElement>) {
  const classes = className.split(/\s+/);
  const icon = classes.includes("icon-btn") || classes.includes("update-banner-close");
  const color = classes.some((c) => c.startsWith("btn-danger")) ? "error" : "primary";
  const variant = classes.includes("btn-primary") || classes.includes("btn-danger") ? "contained"
    : classes.includes("btn") ? "outlined" : "text";
  const small = classes.includes("btn-small");
  const extraClass = classes.filter((c) => !c.startsWith("btn") && c !== "icon-btn").join(" ");
  const control = icon
    ? <IconButton {...props} type={type} className={extraClass} size="small" color={color} />
    : <Button {...props} type={type} className={extraClass} variant={variant} color={color} size={small ? "small" : "medium"} />;
  return title && !props.disabled ? <Tooltip title={title}>{control}</Tooltip> : control;
}

export function DownloadButton({ className = "", title, ...props }: Omit<AnchorHTMLAttributes<HTMLAnchorElement>, "type" | "color"> & { href: string }) {
  const control = <Button {...props} variant="outlined" size={className.includes("btn-small") ? "small" : "medium"} />;
  return title ? <Tooltip title={title}>{control}</Tooltip> : control;
}

/** HTML input attributes are forwarded to the real input, including refs and autocomplete. */
export function Input({ ref, type = "text", className, value, defaultValue, disabled, autoFocus, id, ...props }:
  InputHTMLAttributes<HTMLInputElement> & { ref?: Ref<HTMLInputElement> }) {
  const generatedId = useId();
  if (type === "checkbox") {
    return <Checkbox disabled={disabled} autoFocus={autoFocus} className={className}
      checked={props.checked} defaultChecked={props.defaultChecked} onChange={props.onChange}
      slotProps={{ input: { ...props, id: id ?? generatedId, ref } }} size="small" />;
  }
  return <TextField type={type} className={className} value={value} defaultValue={defaultValue}
    disabled={disabled} autoFocus={autoFocus} id={id ?? generatedId} inputRef={ref}
    slotProps={{ htmlInput: props }} />;
}

export function TextArea({ rows, minRows, maxRows, className, value, defaultValue, disabled, autoFocus, id, ...props }:
  TextareaHTMLAttributes<HTMLTextAreaElement> & { minRows?: number; maxRows?: number }) {
  const generatedId = useId();
  const sizing = minRows !== undefined || maxRows !== undefined ? { minRows, maxRows } : { rows: rows ?? 4 };
  return <TextField multiline {...sizing} className={className} value={value} defaultValue={defaultValue}
    disabled={disabled} autoFocus={autoFocus} id={id ?? generatedId} slotProps={{ htmlInput: props }}
    sx={className?.includes("mono") ? { "& textarea": { fontFamily: "var(--mono)", fontSize: 12 } } : undefined} />;
}

export function SelectInput({ children, value, defaultValue, onChange, className, disabled, id, ...props }: SelectHTMLAttributes<HTMLSelectElement>) {
  const generatedId = useId();
  return <TextField select value={value} defaultValue={defaultValue} disabled={disabled} id={id ?? generatedId}
    className={className} onChange={(event) => onChange?.(event as unknown as React.ChangeEvent<HTMLSelectElement>)}
    slotProps={{ select: { displayEmpty: true, "aria-label": props["aria-label"] }, htmlInput: props }}>
    {children}
  </TextField>;
}

export function StatusLabel({ children, className = "", title }: { children: ReactNode; className?: string; title?: string }) {
  const color = className.includes("chip-red") ? "error" : className.includes("chip-green") ? "success"
    : className.includes("chip-blue") ? "info" : className.includes("chip-orange") || className.includes("chip-yellow") ? "warning"
    : className.includes("chip-purple") ? "secondary" : "default";
  const chip = <Chip label={children} color={color} variant="outlined" />;
  return title ? <Tooltip title={title}>{chip}</Tooltip> : chip;
}

export function LoadingState({ children, className }: { children: ReactNode; className?: string }) {
  return <Box role="status" className={className} sx={{ display: "flex", alignItems: "center", gap: 1.5, p: 2, color: "text.secondary" }}>
    <CircularProgress size={18} /><span>{children}</span>
  </Box>;
}

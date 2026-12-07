import { useMemo, type ReactNode } from "react";
import { createTheme, CssBaseline, ThemeProvider, useMediaQuery } from "@mui/material";
import { useThemePreference } from "../theme";

export function MuiTheme({ children }: { children: ReactNode }) {
  const preference = useThemePreference();
  const systemDark = useMediaQuery("(prefers-color-scheme: dark)");
  const dark = preference === "dark" || (preference === "system" && systemDark);
  const theme = useMemo(() => createTheme({
    palette: {
      mode: dark ? "dark" : "light",
      primary: { main: dark ? "#2fbfae" : "#0c8175", contrastText: dark ? "#0e1a18" : "#ffffff" },
      secondary: { main: dark ? "#bd8ff0" : "#8440c4" },
      background: { default: dark ? "#12141b" : "#f4f5f9", paper: dark ? "#1a1d27" : "#ffffff" },
      text: { primary: dark ? "#e7eaf1" : "#1a2130", secondary: dark ? "#a7aebd" : "#545e6f" },
      divider: dark ? "#262b3a" : "#e3e6ee",
      success: { main: dark ? "#43cf9c" : "#15805a" },
      error: { main: dark ? "#f0787d" : "#cf3339" },
      warning: { main: dark ? "#dfb64e" : "#94700e" },
      info: { main: dark ? "#6cadf2" : "#1e6dc2" },
    },
    shape: { borderRadius: 10 },
    typography: {
      fontFamily: '"IBM Plex Sans Variable", sans-serif', fontSize: 14,
      h1: { fontFamily: '"Space Grotesk Variable", sans-serif', fontSize: "1.8rem", fontWeight: 600 },
      h2: { fontFamily: '"Space Grotesk Variable", sans-serif', fontSize: "1.2rem", fontWeight: 600 },
      h6: { fontFamily: '"Space Grotesk Variable", sans-serif', fontWeight: 600 },
      button: { textTransform: "none", fontWeight: 550 },
    },
    components: {
      MuiButton: { defaultProps: { disableElevation: true }, styleOverrides: { root: { gap: 6, minHeight: 36 } } },
      MuiTextField: { defaultProps: { size: "small", fullWidth: true, variant: "outlined" } },
      MuiFormHelperText: { styleOverrides: { root: { marginLeft: 0, marginRight: 0 } } },
      MuiPaper: { styleOverrides: { root: { backgroundImage: "none" } } },
      MuiDialog: { styleOverrides: { paper: { borderRadius: 16 } } },
      MuiTable: { defaultProps: { size: "small" } },
      MuiTableCell: { styleOverrides: {
        root: { fontSize: 13, padding: "12px 16px" },
        head: { fontWeight: 600, color: dark ? "#a7aebd" : "#545e6f", backgroundColor: dark ? "#14161e" : "#eef0f5" },
      } },
      MuiChip: { defaultProps: { size: "small" }, styleOverrides: { root: { fontWeight: 500 } } },
      MuiTab: { styleOverrides: { root: { textTransform: "none", minHeight: 48, minWidth: 90 } } },
      MuiListItemButton: { styleOverrides: { root: { borderRadius: 10 } } },
      MuiAlert: { styleOverrides: { root: { borderRadius: 10 }, message: { minWidth: 0, overflowWrap: "anywhere" } } },
    },
  }), [dark]);
  return <ThemeProvider theme={theme}><CssBaseline />{children}</ThemeProvider>;
}

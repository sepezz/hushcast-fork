import { useState } from "react";
import { Link, Outlet, Route, Routes, useLocation } from "react-router-dom";
import { AppBar, Badge, Box, Drawer, IconButton, List, ListItemButton, ListItemIcon, ListItemText, Toolbar, Typography, useMediaQuery, useTheme } from "@mui/material";
import { GearSixIcon, ListIcon, MicrophoneIcon, PulseIcon, SignOutIcon } from "@phosphor-icons/react";
import hushcastIcon from "./assets/hushcast-icon.svg";
import { ToastProvider } from "./components/Toasts";
import { AuthGate, useAuth } from "./components/AuthGate";
import { SystemStatusProvider, useSystemStatus } from "./components/SystemStatusContext";
import { StatusStrip } from "./components/StatusStrip";
import { UpdateBanner } from "./components/UpdateBanner";
import { PodcastsPage } from "./pages/Podcasts";
import { PodcastDetailPage } from "./pages/PodcastDetail";
import { EpisodeDetailPage } from "./pages/EpisodeDetail";
import { SettingsLayout } from "./pages/settings/SettingsLayout";
import { SystemPage } from "./pages/System";

function Layout() {
  const status = useSystemStatus();
  const auth = useAuth();
  const location = useLocation();
  const theme = useTheme();
  const compact = useMediaQuery(theme.breakpoints.down("md"));
  const [menuOpen, setMenuOpen] = useState(false);
  const navigation = [
    { to: "/", label: "Podcasts", Icon: MicrophoneIcon, selected: !location.pathname.startsWith("/settings") && !location.pathname.startsWith("/system") },
    { to: "/settings", label: "Settings", Icon: GearSixIcon, selected: location.pathname.startsWith("/settings") },
    { to: "/system", label: "System", Icon: PulseIcon, selected: location.pathname.startsWith("/system") },
  ];
  const drawer = <Box className="mui-navigation" sx={{ p: 2, minHeight: "100%", display: "flex", flexDirection: "column" }}>
    <Link to="/" className="brand" onClick={() => setMenuOpen(false)}>
      <img src={hushcastIcon} alt="" className="brand-mark" /><span>Hushcast</span>
    </Link>
    <List component="nav" aria-label="Main navigation">
      {navigation.map(({ to, label, Icon, selected }) => <ListItemButton key={to} component={Link} to={to}
        selected={selected} onClick={() => setMenuOpen(false)} aria-current={selected ? "page" : undefined} sx={{ mb: 0.5 }}>
        <ListItemIcon sx={{ minWidth: 34, color: selected ? "primary.main" : "text.secondary" }}><Icon size={20} weight="duotone" /></ListItemIcon>
        <ListItemText primary={label} />
        {to === "/system" && !!status?.alert_count && <Badge badgeContent={status.alert_count} color="error" sx={{ mr: 1 }} />}
      </ListItemButton>)}
    </List>
    {auth?.status.mode === "login" && <ListItemButton sx={{ mt: "auto", flexGrow: 0, flexShrink: 0 }} onClick={() => void auth.signOut()}>
      <ListItemIcon sx={{ minWidth: 34 }}><SignOutIcon size={20} /></ListItemIcon><ListItemText primary="Sign out" />
    </ListItemButton>}
  </Box>;
  return <Box className="app-shell" sx={{ flexDirection: compact ? "column" : "row" }}>
    {compact && <AppBar position="sticky" color="inherit" elevation={0} sx={{ borderBottom: 1, borderColor: "divider" }}>
      <Toolbar><IconButton edge="start" aria-label="Open navigation" onClick={() => setMenuOpen(true)} sx={{ mr: 2 }}><ListIcon /></IconButton>
        <img src={hushcastIcon} alt="" width={26} height={26} /><Typography variant="h6" sx={{ ml: 1.5 }}>Hushcast</Typography>
      </Toolbar>
    </AppBar>}
    <Drawer variant={compact ? "temporary" : "permanent"} open={!compact || menuOpen} onClose={() => setMenuOpen(false)}
      sx={{ width: compact ? 0 : 228, flexShrink: 0, "& .MuiDrawer-paper": { width: 228, boxSizing: "border-box" } }}>
      {drawer}
    </Drawer>
    <div className="main-col"><UpdateBanner /><StatusStrip /><main className="content"><Outlet /></main></div>
  </Box>;
}

export default function App() {
  return <ToastProvider><AuthGate><SystemStatusProvider>
    <Routes><Route element={<Layout />}>
      <Route path="/" element={<PodcastsPage />} />
      <Route path="/podcasts/:id" element={<PodcastDetailPage />} />
      <Route path="/episodes/:id" element={<EpisodeDetailPage />} />
      <Route path="/settings/*" element={<SettingsLayout />} />
      <Route path="/system" element={<SystemPage />} />
      <Route path="*" element={<div className="empty-hero"><h2>Not found</h2><p>That page does not exist.</p></div>} />
    </Route></Routes>
  </SystemStatusProvider></AuthGate></ToastProvider>;
}

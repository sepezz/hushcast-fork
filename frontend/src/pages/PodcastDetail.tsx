import { DownloadButton, StatusLabel, LoadingState, ActionButton, Input, TextArea, SelectInput } from "../components/ui";
import { Button, Paper, Table, TableHead, TableBody, TableRow, TableCell, TablePagination, MenuItem, Alert } from "@mui/material";
import { useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ArrowLeftIcon,
  CaretRightIcon,
  DownloadSimpleIcon,
  MicrophoneIcon,
} from "@phosphor-icons/react";
import {
  ALL_STATUSES,
  api,
  type DistillProposal,
  type EpisodeListOut,
  type EpisodeOut,
  type FeedOut,
} from "../api/client";
import { useAsyncData } from "../hooks";
import { useProcessingActive } from "../components/SystemStatusContext";
import { useToasts } from "../components/Toasts";
import { ConfirmDialog, Modal } from "../components/Modal";
import { CopyButton } from "../components/CopyButton";
import { StatusChip } from "../components/StatusChip";
import { formatDate, formatDateTime, formatDuration, stripHtml } from "../format";

function episodeAction(ep: EpisodeOut): { label: string; run: () => Promise<{ ok: boolean }> } | null {
  if (ep.excluded_by) return null;
  switch (ep.status) {
    case "skipped":
    case "discovered":
    case "expired":
      return { label: "Process", run: () => api.processEpisode(ep.id) };
    case "failed":
      return { label: "Retry", run: () => api.retryEpisode(ep.id) };
    case "processed":
      return { label: "Reprocess", run: () => api.reprocessEpisode(ep.id, "detect") };
    default:
      return null;
  }
}

function FeedSettingsPanel({ feed, onSaved }: { feed: FeedOut; onSaved: (f: FeedOut) => void }) {
  const [open, setOpen] = useState(false);
  const [enabled, setEnabled] = useState(feed.enabled);
  const [whitelisted, setWhitelisted] = useState(feed.whitelisted);
  const [exclusions, setExclusions] = useState(feed.excluded_title_phrases ?? "");
  const [hints, setHints] = useState(feed.detection_hints ?? "");
  const [busy, setBusy] = useState(false);
  const { toastError, toastSuccess } = useToasts();

  // Re-sync form when the feed object changes (e.g. after save or refresh).
  useEffect(() => {
    setEnabled(feed.enabled);
    setWhitelisted(feed.whitelisted);
    setExclusions(feed.excluded_title_phrases ?? "");
    setHints(feed.detection_hints ?? "");
  }, [feed]);

  const save = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      const updated = await api.patchFeed(feed.id, {
        enabled,
        whitelisted,
        excluded_title_phrases: exclusions,
        detection_hints: hints.trim() === "" ? null : hints,
      });
      onSaved(updated);
      toastSuccess("Feed settings saved");
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Paper component="section" variant="outlined" className="panel collapsible">
      <ActionButton className="panel-toggle" onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className={`caret${open ? " caret-open" : ""}`}><CaretRightIcon size={14} weight="bold" /></span> Feed settings
      </ActionButton>
      {open && (
        <form className="panel-body form-stack" onSubmit={save}>
          <div className="form-row">
            <label className="field field-inline">
              <Input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
              <span>Enabled (poll and process new episodes)</span>
            </label>
            <label className="field field-inline">
              <Input type="checkbox" checked={whitelisted} onChange={(e) => setWhitelisted(e.target.checked)} />
              <span>Whitelisted (no ad removal)</span>
            </label>
          </div>
          <label className="field">
            <span className="field-label">Exclude episode titles containing</span>
            <TextArea rows={4} value={exclusions} onChange={(e) => setExclusions(e.target.value)}
              placeholder={"The Sports Agents\nBonus episode\nTrailer"} />
            <span className="field-hint">
              One phrase per line. A match with any phrase excludes the episode, ignoring capitalisation.
              Applies to existing and future episodes in this podcast. Matches are not processed or included
              in your subscription feed. Remove a phrase to allow those episodes again.
            </span>
          </label>
          <label className="field">
            <span className="field-label">Detection hints</span>
            <TextArea
              rows={3}
              value={hints}
              onChange={(e) => setHints(e.target.value)}
              placeholder="Extra context for the ad-detection LLM specific to this show"
            />
            <span className="field-hint">Yours alone, the AI never edits this field.</span>
          </label>
          {feed.learned_hints && (
            <label className="field">
              <span className="field-label">Learned hints (from your corrections)</span>
              <TextArea className="mono" rows={4} value={feed.learned_hints} readOnly />
              <span className="field-hint">
                Distilled from corrections and applied alongside your hints. Update it via "Distill hints", or{" "}
                <ActionButton
                  type="button"
                  className="link-btn"
                  onClick={() => {
                    void (async () => {
                      try {
                        onSaved(await api.patchFeed(feed.id, { learned_hints: "" }));
                        toastSuccess("Learned hints cleared");
                      } catch (err) {
                        toastError(err instanceof Error ? err.message : String(err));
                      }
                    })();
                  }}
                >
                  clear it
                </ActionButton>
                .
              </span>
            </label>
          )}
          <div>
            <ActionButton type="submit" className="btn btn-primary" disabled={busy}>
              {busy ? "Saving…" : "Save"}
            </ActionButton>
          </div>
        </form>
      )}
    </Paper>
  );
}

function DistillModal({
  feed,
  onClose,
  onAccepted,
}: {
  feed: FeedOut;
  onClose: () => void;
  onAccepted: (f: FeedOut) => void;
}) {
  const [proposal, setProposal] = useState<DistillProposal | null>(null);
  const [feedHints, setFeedHints] = useState("");
  const [globalHints, setGlobalHints] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [accepting, setAccepting] = useState(false);
  const { toastError, toastSuccess } = useToasts();

  useEffect(() => {
    let cancelled = false;
    api
      .distillFeed(feed.id)
      .then((p) => {
        if (cancelled) return;
        setProposal(p);
        setFeedHints(p.feed_hints);
        setGlobalHints(p.global_hints);
      })
      .catch((err) => !cancelled && setError(err instanceof Error ? err.message : String(err)));
    return () => {
      cancelled = true;
    };
  }, [feed.id]);

  const accept = async () => {
    setAccepting(true);
    try {
      const updated = await api.patchFeed(feed.id, { learned_hints: feedHints });
      if (proposal && globalHints !== proposal.current_global_hints) {
        await api.putSettings({ global_learned_hints: globalHints });
      }
      toastSuccess("Learned hints applied");
      onAccepted(updated);
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
      setAccepting(false);
    }
  };

  return (
    <Modal title="Distill detection hints" onClose={onClose} wide>
      {error && <Alert severity="error">{error}</Alert>}
      {!proposal && !error && <LoadingState>Analyzing corrections with the LLM…</LoadingState>}
      {proposal && (
        <div className="form-stack">
          <p className="field-hint">
            Based on {proposal.corrections_used} correction{proposal.corrections_used === 1 ? "" : "s"}. Edit or move hints between scopes. Saved only when you accept.
          </p>
          <label className="field">
            <span className="field-label">This podcast only</span>
            <TextArea className="mono" minRows={2} maxRows={6} placeholder="No podcast-specific hints suggested."
              value={feedHints} onChange={(e) => setFeedHints(e.target.value)} />
            <span className="field-hint">Replaces this feed's current learned hints.</span>
          </label>
          <label className="field">
            <span className="field-label">All podcasts (global)</span>
            <TextArea className="mono" minRows={2} maxRows={6} placeholder="No global hints suggested."
              value={globalHints} onChange={(e) => setGlobalHints(e.target.value)} />
            <span className="field-hint">
              Applies to every podcast. Podcast-specific guidance takes priority.
            </span>
          </label>
          <div className="modal-actions">
            <ActionButton className="btn" onClick={onClose} disabled={accepting}>
              Discard
            </ActionButton>
            <ActionButton className="btn btn-primary" onClick={() => void accept()} disabled={accepting}>
              {accepting ? "Applying…" : "Accept"}
            </ActionButton>
          </div>
        </div>
      )}
    </Modal>
  );
}

export function PodcastDetailPage() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const { toastError, toastSuccess, toastInfo } = useToasts();
  const processing = useProcessingActive();

  // Status filter lives in the URL (?status=failed) so alerts can deep-link to it.
  const [searchParams, setSearchParams] = useSearchParams();
  const statusFilter = searchParams.get("status") ?? "";
  const setStatusFilter = (status: string) => {
    setSearchParams(status ? { status } : {}, { replace: true });
  };
  const [page, setPage] = useState(1);
  useEffect(() => {
    setPage(1);
  }, [statusFilter]);
  const pageSize = 25;
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [distillOpen, setDistillOpen] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [actionBusy, setActionBusy] = useState<number | null>(null);

  const feedState = useAsyncData<FeedOut>(() => api.getFeed(id!), [id], {
    intervalMs: processing ? 5000 : 0,
  });
  const episodesState = useAsyncData<EpisodeListOut>(
    () => api.listEpisodes(id!, { status: statusFilter || undefined, page, page_size: pageSize }),
    [id, statusFilter, page],
    { intervalMs: processing ? 5000 : 0 }
  );

  const feed = feedState.data;
  const episodes = episodesState.data;

  const pollNow = async () => {
    try {
      await api.pollFeed(id!);
      toastSuccess("Poll queued");
      feedState.reload();
      episodesState.reload();
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
    }
  };

  const doDelete = async () => {
    setDeleting(true);
    try {
      await api.deleteFeed(id!);
      toastSuccess("Podcast deleted");
      navigate("/");
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
      setDeleting(false);
      setConfirmDelete(false);
    }
  };

  const dismissRow = async (ep: EpisodeOut) => {
    setActionBusy(ep.id);
    try {
      await api.dismissEpisode(ep.id);
      toastSuccess(`Dismissed "${ep.title}" (moved to skipped)`);
      episodesState.reload();
      feedState.reload();
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  const runAction = async (ep: EpisodeOut) => {
    const action = episodeAction(ep);
    if (!action) return;
    setActionBusy(ep.id);
    try {
      await action.run();
      toastSuccess(`${action.label} queued for "${ep.title}"`);
      episodesState.reload();
    } catch (err) {
      toastError(err instanceof Error ? err.message : String(err));
    } finally {
      setActionBusy(null);
    }
  };

  if (feedState.error && !feed) {
    return (
      <div className="page">
        <Alert severity="error">{feedState.error}</Alert>
        <Button component={Link} to="/" variant="outlined">
          <ArrowLeftIcon size={15} /> Back to podcasts
        </Button>
      </div>
    );
  }

  return (
    <div className="page">
      <Link to="/" className="back-link">
        <ArrowLeftIcon size={14} /> Podcasts
      </Link>

      {!feed ? (
        <LoadingState>Loading podcast…</LoadingState>
      ) : (
        <>
          <header className="detail-header">
            <div className="detail-art">
              {feed.image_url ? <img src={feed.image_url} alt="" /> : <div className="feed-art-placeholder"><MicrophoneIcon size={44} weight="duotone" /></div>}
            </div>
            <div className="detail-info">
              <h1>{feed.title || feed.source_url}</h1>
              {feed.description && <p className="detail-desc">{stripHtml(feed.description)}</p>}
              <div className="detail-stats">
                <span>
                  {feed.processed_count}/{feed.episode_count} episodes processed
                </span>
                <span>Last polled: {formatDateTime(feed.last_polled_at)}</span>
                {feed.whitelisted && <StatusLabel className="chip chip-gray chip-tiny">whitelisted</StatusLabel>}
                {!feed.enabled && <StatusLabel className="chip chip-dim chip-tiny">disabled</StatusLabel>}
              </div>
              {feed.poll_error && <Alert severity="error">Poll error: {feed.poll_error}</Alert>}
              <div className="detail-actions">
                <CopyButton
                  text={feed.subscribe_url}
                  label="Copy subscribe URL"
                  onCopied={
                    feed.processed_count === 0
                      ? () =>
                          toastInfo(
                            "This feed has no processed episodes yet. Some podcast apps reject empty feeds. If subscribing fails, try again once an episode finishes.",
                          )
                      : undefined
                  }
                />
                <ActionButton className="btn" onClick={() => void pollNow()}>
                  Poll now
                </ActionButton>
                {feed.new_corrections > 0 && (
                  <ActionButton className="btn" onClick={() => setDistillOpen(true)}>
                    Distill hints ({feed.new_corrections})
                  </ActionButton>
                )}
                <ActionButton className="btn btn-danger-outline" onClick={() => setConfirmDelete(true)}>
                  Delete
                </ActionButton>
              </div>
            </div>
          </header>

          <FeedSettingsPanel feed={feed} onSaved={(f) => feedState.setData(f)} />

          {distillOpen && (
            <DistillModal
              feed={feed}
              onClose={() => setDistillOpen(false)}
              onAccepted={(f) => {
                feedState.setData(f);
                setDistillOpen(false);
              }}
            />
          )}

          <Paper component="section" variant="outlined" className="panel">
            <div className="table-toolbar">
              <h2>Episodes</h2>
              <label className="field field-inline">
                <span className="field-label">Status</span>
                <SelectInput
                  aria-label="Episode status" value={statusFilter}
                  onChange={(e) => setStatusFilter(e.target.value)}
                >
                  <MenuItem value="">All</MenuItem>
                  {ALL_STATUSES.map((s) => (
                    <MenuItem key={s} value={s}>
                      {s}
                    </MenuItem>
                  ))}
                </SelectInput>
              </label>
            </div>

            {episodesState.error && <Alert severity="error">{episodesState.error}</Alert>}
            {episodesState.loading && !episodes && <LoadingState>Loading episodes…</LoadingState>}

            {episodes && episodes.items.length === 0 && (
              <div className="empty-small">No episodes{statusFilter ? ` with status "${statusFilter}"` : ""}.</div>
            )}

            {episodes && episodes.items.length > 0 && (
              <div className="table-scroll">
                <Table className="data-table episode-table">
                  <TableHead>
                    <TableRow>
                      <TableCell>Title</TableCell>
                      <TableCell>Published</TableCell>
                      <TableCell>Status</TableCell>
                      <TableCell>Ads removed</TableCell>
                      <TableCell>Updated</TableCell>
                      <TableCell></TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {episodes.items.map((ep) => {
                      const action = episodeAction(ep);
                      return (
                        <TableRow key={ep.id}>
                          <TableCell className="cell-title">
                            <Link to={`/episodes/${ep.id}`}>{ep.title}</Link>
                          </TableCell>
                          <TableCell className="cell-nowrap">{formatDate(ep.published_at)}</TableCell>
                          <TableCell>
                            <StatusChip status={ep.status} excludedBy={ep.excluded_by} />
                          </TableCell>
                          <TableCell className="cell-nowrap">
                            {ep.ad_seconds_removed != null && ep.ad_seconds_removed > 0
                              ? formatDuration(ep.ad_seconds_removed)
                              : "-"}
                          </TableCell>
                          <TableCell className="cell-nowrap">{formatDateTime(ep.updated_at)}</TableCell>
                          <TableCell className="cell-action">
                            {ep.status === "processed" && !ep.excluded_by && (
                              <DownloadButton
                                className="btn btn-small"
                                href={`/api/episodes/${ep.id}/download`}
                                download
                                title="Download processed MP3"
                                aria-label="Download processed MP3"
                              >
                                <DownloadSimpleIcon size={14} />
                              </DownloadButton>
                            )}{" "}
                            {action && (
                              <ActionButton
                                className="btn btn-small"
                                disabled={actionBusy === ep.id}
                                onClick={() => void runAction(ep)}
                              >
                                {actionBusy === ep.id ? "…" : action.label}
                              </ActionButton>
                            )}{" "}
                            {ep.status === "failed" && (
                              <ActionButton
                                className="btn btn-small"
                                disabled={actionBusy === ep.id}
                                onClick={() => void dismissRow(ep)}
                                title="Give up on this episode: mark it skipped so it stops alerting"
                              >
                                Dismiss
                              </ActionButton>
                            )}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </div>
            )}

            {episodes && episodes.total > episodes.page_size && (
              <TablePagination component="div" count={episodes.total} page={page - 1}
                rowsPerPage={episodes.page_size} rowsPerPageOptions={[episodes.page_size]}
                onPageChange={(_event, nextPage) => setPage(nextPage + 1)} />
            )}
          </Paper>
        </>
      )}

      {confirmDelete && feed && (
        <ConfirmDialog
          title="Delete podcast"
          message={
            <>
              Delete <strong>{feed.title || feed.source_url}</strong> and all of its downloaded/processed
              episodes? This cannot be undone.
            </>
          }
          confirmLabel="Delete"
          danger
          busy={deleting}
          onConfirm={() => void doDelete()}
          onCancel={() => setConfirmDelete(false)}
        />
      )}
    </div>
  );
}

"use client";

import { useRef, useState } from "react";
import { useAuth } from "@clerk/nextjs";
import { Montserrat } from "next/font/google";
import {
  ApiError,
  MAX_UPLOAD_BYTES,
  completeUpload,
  formatBytes,
  getDeliverableDownload,
  isAllowedUploadType,
  openDownloadUrl,
  presignUpload,
  putToPresignedUrl,
  saveGalleryDeliverable,
  updateBookingStatus,
  type Deliverable,
} from "@/lib/api";
import { formatMoney } from "@/lib/pricing";

const mono = Montserrat({ subsets: ["latin"], weight: "400" });
const semibold = Montserrat({ subsets: ["latin"], weight: "600" });

// Mirrors the backend lifecycle. cancelled/archived are terminal.
const ALLOWED_TRANSITIONS: Record<string, string[]> = {
  pending_confirmation: ["confirmed", "cancelled", "archived"],
  confirmed: ["deposit_paid", "cancelled", "archived"],
  deposit_paid: ["completed", "cancelled", "archived"],
  completed: ["archived"],
  cancelled: [],
  archived: [],
};

const STATUS_COLOR: Record<string, string> = {
  pending_confirmation: "text-amber-400 bg-amber-400/10 border-amber-400/20",
  confirmed: "text-blue-400 bg-blue-400/10 border-blue-400/20",
  deposit_paid: "text-green-400 bg-green-400/10 border-green-400/20",
  completed: "text-white/60 bg-white/5 border-white/10",
  cancelled: "text-red-400 bg-red-400/10 border-red-400/20",
  archived: "text-white/30 bg-white/3 border-white/8",
};

export type BookingDetail = {
  id: string;
  shoot_type: string;
  start_time: string;
  end_time: string;
  location: string;
  group_size?: number | null;
  status: string;
  quote_total: number | string;
  deposit_amount: number | string;
  balance_paid: boolean;
  special_notes: string | null;
  client: { id: string; name: string; email: string; phone: string | null };
  addons: { name: string; price: number }[];
  messages: { id: string; sender_name: string; body: string; created_at: string; is_admin: boolean }[];
  events: { event_type: string; created_at: string; payload: Record<string, unknown> }[];
  deliverable: Deliverable | null;
};

function timeAgo(iso: string) {
  const diff = Date.now() - new Date(iso).getTime();
  const hours = Math.floor(diff / 3_600_000);
  const days = Math.floor(diff / 86_400_000);
  if (days > 0) return `${days}d ago`;
  if (hours > 0) return `${hours}h ago`;
  return "Just now";
}

export default function BookingDetailClient({ booking: initial }: { booking: BookingDetail }) {
  const [booking, setBooking] = useState(initial);
  const [statusLoading, setStatusLoading] = useState(false);
  const [newMessage, setNewMessage] = useState("");
  const [sendingMsg, setSendingMsg] = useState(false);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [galleryUrl, setGalleryUrl] = useState(initial.deliverable?.gallery_url ?? "");
  const [galleryNotes, setGalleryNotes] = useState(initial.deliverable?.notes ?? "");
  const [gallerySave, setGallerySave] = useState<
    { status: "idle" } | { status: "saving" } | { status: "saved" } | { status: "error"; message: string }
  >({ status: "idle" });
  const [upload, setUpload] = useState<
    | { status: "idle" }
    | { status: "working"; phase: "presigning" | "uploading" | "completing"; progress: number; filename: string }
    | { status: "done"; filename: string }
    | { status: "error"; message: string; notConfigured?: boolean }
  >({ status: "idle" });
  const [download, setDownload] = useState<{ loading: boolean; error: string | null }>({
    loading: false,
    error: null,
  });
  const fileInput = useRef<HTMLInputElement>(null);

  const { getToken } = useAuth();
  const API = (process.env.NEXT_PUBLIC_API_URL ?? "").replace(/\/$/, "");
  const deliverable = booking.deliverable;
  const nextStatuses = ALLOWED_TRANSITIONS[booking.status] ?? [];
  const statusOptions = [booking.status, ...nextStatuses];
  const isTerminal = nextStatuses.length === 0;

  const updateStatus = async (newStatus: string) => {
    if (newStatus === booking.status) return;
    setStatusLoading(true);
    setStatusError(null);
    try {
      const token = await getToken();
      await updateBookingStatus(token, booking.id, newStatus);
      setBooking((prev) => ({ ...prev, status: newStatus }));
    } catch (err) {
      setStatusError(err instanceof Error ? err.message : "Couldn't update the status.");
    }
    setStatusLoading(false);
  };

  const sendMessage = async () => {
    if (!newMessage.trim()) return;
    setSendingMsg(true);
    try {
      const token = await getToken();
      const res = await fetch(`${API}/api/v1/admin/bookings/${booking.id}/messages`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ body: newMessage }),
      });
      if (res.ok) {
        const msg = await res.json();
        setBooking((prev) => ({ ...prev, messages: [...prev.messages, msg] }));
        setNewMessage("");
      }
    } catch {}
    setSendingMsg(false);
  };

  const saveGallery = async () => {
    setGallerySave({ status: "saving" });
    try {
      const token = await getToken();
      const del = await saveGalleryDeliverable(token, booking.id, {
        gallery_url: galleryUrl.trim(),
        notes: galleryNotes.trim() || null,
      });
      setBooking((prev) => ({ ...prev, deliverable: del }));
      setGallerySave({ status: "saved" });
    } catch (err) {
      setGallerySave({
        status: "error",
        message: err instanceof Error ? err.message : "Couldn't save the gallery link.",
      });
    }
  };

  const handleFile = async (file: File) => {
    const contentType = file.type || (/\.zip$/i.test(file.name) ? "application/zip" : /\.pdf$/i.test(file.name) ? "application/pdf" : "");
    if (!contentType || !isAllowedUploadType(contentType)) {
      setUpload({ status: "error", message: "Unsupported file type. Upload an image, video, zip, or PDF." });
      return;
    }
    if (file.size <= 0) {
      setUpload({ status: "error", message: "That file is empty." });
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setUpload({ status: "error", message: `File is too large (${formatBytes(file.size)}). The maximum is 2 GB.` });
      return;
    }
    const filename = file.name;
    try {
      setUpload({ status: "working", phase: "presigning", progress: 0, filename });
      const presign = await presignUpload(await getToken(), {
        booking_id: booking.id,
        filename,
        content_type: contentType,
        size_bytes: file.size,
      });

      setUpload({ status: "working", phase: "uploading", progress: 0, filename });
      await putToPresignedUrl(file, presign, contentType, (progress) =>
        setUpload({ status: "working", phase: "uploading", progress, filename })
      );

      setUpload({ status: "working", phase: "completing", progress: 1, filename });
      const del = await completeUpload(await getToken(), booking.id, {
        key: presign.key,
        filename,
        content_type: contentType,
        size_bytes: file.size,
        notes: galleryNotes.trim() || undefined,
      });
      setBooking((prev) => ({ ...prev, deliverable: del }));
      setUpload({ status: "done", filename });
    } catch (err) {
      if (err instanceof ApiError && err.status === 503) {
        setUpload({
          status: "error",
          notConfigured: true,
          message: "S3 storage is not configured yet. File uploads are unavailable; you can still share a gallery link below.",
        });
      } else {
        setUpload({ status: "error", message: err instanceof Error ? err.message : "Upload failed." });
      }
    } finally {
      if (fileInput.current) fileInput.current.value = "";
    }
  };

  const downloadFile = async () => {
    setDownload({ loading: true, error: null });
    try {
      const res = await getDeliverableDownload(await getToken(), booking.id, "admin");
      openDownloadUrl(res.download_url);
      setDownload({ loading: false, error: null });
    } catch (err) {
      setDownload({ loading: false, error: err instanceof Error ? err.message : "Couldn't create a download link." });
    }
  };

  return (
    <div className={`flex flex-col gap-6 ${mono.className}`}>
      {/* Top row: client info + status */}
      <div className="grid md:grid-cols-2 gap-4">
        {/* Client */}
        <div className="border border-white/10 rounded-xl p-5">
          <p className="text-xs text-white/40 mb-3">CLIENT</p>
          <p className={`text-sm ${semibold.className}`}>{booking.client.name}</p>
          <p className="text-xs text-white/50 mt-0.5">{booking.client.email}</p>
          {booking.client.phone && (
            <p className="text-xs text-white/50">{booking.client.phone}</p>
          )}
        </div>

        {/* Financials + Status */}
        <div className="border border-white/10 rounded-xl p-5">
          <p className="text-xs text-white/40 mb-3">FINANCIALS</p>
          <div className="flex flex-col gap-1.5 mb-4">
            <div className="flex justify-between text-sm">
              <span className="text-white/50">Total</span>
              <span className={semibold.className}>{formatMoney(booking.quote_total)}</span>
            </div>
            <div className="flex justify-between text-sm">
              <span className="text-white/50">Deposit</span>
              <span>{formatMoney(booking.deposit_amount)}</span>
            </div>
            <div className="flex justify-between text-sm">
              <span className="text-white/50">Balance paid</span>
              <span className={booking.balance_paid ? "text-green-400" : "text-white/30"}>
                {booking.balance_paid ? "Yes" : "No"}
              </span>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <span className={`text-xs px-2.5 py-1 rounded-full border ${STATUS_COLOR[booking.status] ?? "text-white/40 bg-white/5 border-white/10"}`}>
              {booking.status.replace(/_/g, " ")}
            </span>
            <select
              value={booking.status}
              disabled={statusLoading || isTerminal}
              onChange={(e) => updateStatus(e.target.value)}
              aria-label="Change booking status"
              className="text-xs px-2 py-1 rounded-lg bg-white/5 border border-white/10 text-white focus:outline-none focus:border-white/30 disabled:opacity-50"
            >
              {statusOptions.map((st) => (
                <option key={st} value={st}>{st.replace(/_/g, " ")}</option>
              ))}
            </select>
            {statusLoading && <span className="text-xs text-white/30">saving…</span>}
          </div>
          {isTerminal && (
            <p className="text-xs text-white/30 mt-2">This status is final and can&apos;t be changed.</p>
          )}
          {statusError && (
            <p role="alert" className="text-xs text-red-400 mt-2">{statusError}</p>
          )}
        </div>
      </div>

      {/* Shoot details */}
      <div className="border border-white/10 rounded-xl p-5">
        <p className="text-xs text-white/40 mb-3">SHOOT DETAILS</p>
        <div className="grid sm:grid-cols-2 gap-3 text-sm">
          <div>
            <p className="text-white/40 text-xs mb-0.5">Location</p>
            <p>{booking.location}</p>
            {booking.group_size ? <p>{booking.group_size} people</p> : null}
          </div>
          {booking.addons.length > 0 && (
            <div>
              <p className="text-white/40 text-xs mb-0.5">Add-ons</p>
              <p>{booking.addons.map((a) => a.name).join(", ")}</p>
            </div>
          )}
          {booking.special_notes && (
            <div className="sm:col-span-2">
              <p className="text-white/40 text-xs mb-0.5">Special notes</p>
              <p className="text-white/70">{booking.special_notes}</p>
            </div>
          )}
        </div>
      </div>

      {/* Deliverables */}
      <div className="border border-white/10 rounded-xl p-5 flex flex-col gap-5">
        <p className="text-xs text-white/40">DELIVERABLES</p>

        {/* Current state */}
        {deliverable && (deliverable.gallery_url || deliverable.has_s3_download) && (
          <div className="text-sm flex flex-col gap-3">
            {deliverable.gallery_url && (
              <div>
                <p className="text-white/50 text-xs mb-1">Gallery link</p>
                <a href={deliverable.gallery_url} target="_blank" rel="noopener noreferrer"
                  className="text-blue-400 hover:underline break-all text-xs"
                >
                  {deliverable.gallery_url}
                </a>
              </div>
            )}
            {deliverable.has_s3_download && (
              <div>
                <p className="text-white/50 text-xs mb-1">Uploaded file</p>
                <div className="flex items-center justify-between gap-3 flex-wrap">
                  <p className="text-xs text-white/70 break-all">
                    {deliverable.original_filename ?? "File"}
                    <span className="text-white/30">
                      {[deliverable.content_type, formatBytes(deliverable.size_bytes)].filter(Boolean).length > 0 &&
                        ` · ${[deliverable.content_type, formatBytes(deliverable.size_bytes)].filter(Boolean).join(" · ")}`}
                    </span>
                  </p>
                  <button
                    onClick={downloadFile}
                    disabled={download.loading}
                    className="px-3 py-1.5 rounded-lg bg-white/10 hover:bg-white/15 text-xs disabled:opacity-40 transition-colors"
                  >
                    {download.loading ? "Preparing…" : "Download"}
                  </button>
                </div>
                {download.error && <p role="alert" className="text-xs text-red-400 mt-1">{download.error}</p>}
              </div>
            )}
            {deliverable.notes && (
              <p className="text-white/50 text-xs">Note to client: {deliverable.notes}</p>
            )}
          </div>
        )}

        {/* Gallery link (upsert) */}
        <div className="flex flex-col gap-2">
          <p className="text-xs text-white/40">Gallery link</p>
          <input
            type="url"
            value={galleryUrl}
            onChange={(e) => { setGalleryUrl(e.target.value); setGallerySave({ status: "idle" }); }}
            placeholder="https://gallery.example.com/..."
            className="w-full px-3 py-2 rounded-lg bg-white/5 border border-white/10 text-sm text-white placeholder:text-white/20 focus:outline-none focus:border-white/30"
          />
          <input
            type="text"
            value={galleryNotes}
            onChange={(e) => { setGalleryNotes(e.target.value); setGallerySave({ status: "idle" }); }}
            placeholder="Optional note to client…"
            className="w-full px-3 py-2 rounded-lg bg-white/5 border border-white/10 text-sm text-white placeholder:text-white/20 focus:outline-none focus:border-white/30"
          />
          <div className="flex items-center gap-3">
            <button
              onClick={saveGallery}
              disabled={gallerySave.status === "saving" || !galleryUrl.trim()}
              className="px-4 py-2 rounded-lg bg-white/10 hover:bg-white/15 text-sm disabled:opacity-40 transition-colors"
            >
              {gallerySave.status === "saving"
                ? "Saving…"
                : deliverable?.gallery_url
                ? "Update gallery link"
                : "Send gallery to client"}
            </button>
            {gallerySave.status === "saved" && <span className="text-xs text-green-400">Saved. Client can see it now.</span>}
            {gallerySave.status === "error" && (
              <span role="alert" className="text-xs text-red-400">{gallerySave.message}</span>
            )}
          </div>
        </div>

        {/* File upload (S3) */}
        <div className="flex flex-col gap-2 border-t border-white/10 pt-4">
          <p className="text-xs text-white/40">Upload a file</p>
          <p className="text-xs text-white/30">Image, video, zip or PDF, up to 2 GB. Uploaded directly to secure storage.</p>
          <input
            ref={fileInput}
            type="file"
            accept="image/*,video/*,application/zip,application/x-zip-compressed,application/pdf,.zip,.pdf"
            disabled={upload.status === "working"}
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) void handleFile(f);
            }}
            className="text-xs text-white/60 file:mr-3 file:px-3 file:py-1.5 file:rounded-lg file:border-0 file:bg-white/10 file:text-white file:text-xs hover:file:bg-white/15 disabled:opacity-50"
          />
          {upload.status === "working" && (
            <div className="flex flex-col gap-1" role="status">
              <p className="text-xs text-white/50">
                {upload.phase === "presigning" && `Preparing ${upload.filename}…`}
                {upload.phase === "uploading" && `Uploading ${upload.filename}… ${Math.round(upload.progress * 100)}%`}
                {upload.phase === "completing" && `Finalizing ${upload.filename}…`}
              </p>
              <div className="h-1 rounded bg-white/10 overflow-hidden">
                <div
                  className="h-full bg-white/60 transition-all"
                  style={{ width: `${Math.round(upload.progress * 100)}%` }}
                />
              </div>
            </div>
          )}
          {upload.status === "done" && (
            <p role="status" className="text-xs text-green-400">Uploaded {upload.filename}. The client can now download it.</p>
          )}
          {upload.status === "error" && (
            <p role="alert" className={`text-xs ${upload.notConfigured ? "text-amber-400" : "text-red-400"}`}>
              {upload.message}
            </p>
          )}
        </div>
      </div>

      {/* Messages */}
      <div className="border border-white/10 rounded-xl p-5">
        <p className="text-xs text-white/40 mb-3">MESSAGES</p>
        <div className="flex flex-col gap-3 mb-4 max-h-64 overflow-y-auto">
          {booking.messages.length === 0 && (
            <p className="text-xs text-white/30 text-center py-4">No messages yet.</p>
          )}
          {booking.messages.map((m) => (
            <div key={m.id} className={`flex gap-2 ${m.is_admin ? "flex-row-reverse" : ""}`}>
              <div className={`flex flex-col max-w-[80%] ${m.is_admin ? "items-end" : ""}`}>
                <p className={`text-xs text-white/30 mb-1 ${m.is_admin ? "text-right" : ""}`}>
                  {m.sender_name} · {timeAgo(m.created_at)}
                </p>
                <div className={`px-3 py-2 rounded-xl text-sm ${
                  m.is_admin ? "bg-white/10 text-white" : "bg-white/5 text-white/80"
                }`}>
                  {m.body}
                </div>
              </div>
            </div>
          ))}
        </div>
        <div className="flex gap-2">
          <input
            type="text"
            value={newMessage}
            onChange={(e) => setNewMessage(e.target.value)}
            onKeyDown={(e) => e.key === "Enter" && sendMessage()}
            placeholder="Message client…"
            className="flex-1 px-3 py-2 rounded-lg bg-white/5 border border-white/10 text-sm text-white placeholder:text-white/20 focus:outline-none focus:border-white/30"
          />
          <button
            onClick={sendMessage}
            disabled={sendingMsg || !newMessage.trim()}
            className="px-4 py-2 rounded-lg bg-white/10 hover:bg-white/15 text-sm disabled:opacity-40 transition-colors"
          >
            Send
          </button>
        </div>
      </div>

      {/* Event timeline */}
      {booking.events.length > 0 && (
        <div className="border border-white/10 rounded-xl p-5">
          <p className="text-xs tracking-[4px] text-white/40 mb-3">TIMELINE</p>
          <div className="flex flex-col gap-2">
            {booking.events.map((e, i) => (
              <div key={i} className="flex items-center gap-3 text-xs">
                <span className="text-white/20">{timeAgo(e.created_at)}</span>
                <span className="text-white/50">{e.event_type.replace(/_/g, " ")}</span>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}

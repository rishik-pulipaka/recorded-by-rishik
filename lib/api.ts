// Typed client for the FastAPI backend.
// API base comes from NEXT_PUBLIC_API_URL. FastAPI errors ({detail: ...}) are
// turned into readable Error messages (ApiError carries the HTTP status).
import type { PricingRule } from "@/lib/pricing";

const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "").replace(/\/$/, "");

export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

const NETWORK_ERROR = "Couldn't reach the server. Check your connection and try again.";

/** Turn a FastAPI error body into a single readable sentence. */
function readableDetail(body: unknown, fallback: string): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const parts = detail
      .map((d) => {
        const item = d as { loc?: unknown[]; msg?: string };
        if (!item?.msg) return null;
        const field = Array.isArray(item.loc)
          ? item.loc.filter((l) => l !== "body" && l !== "query").join(".")
          : "";
        return field ? `${field}: ${item.msg}` : item.msg;
      })
      .filter((s): s is string => !!s);
    if (parts.length) return parts.join("; ");
  }
  return fallback;
}

async function toApiError(res: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // non-JSON error body
  }
  return new ApiError(readableDetail(body, `Request failed (${res.status})`), res.status);
}

type FetchOptions = RequestInit & { next?: { revalidate?: number | false } };

async function apiFetch<T>(path: string, options: FetchOptions = {}): Promise<T> {
  const { headers, ...rest } = options;
  let res: Response;
  try {
    res = await fetch(`${API_URL}${path}`, {
      ...rest,
      headers: { "Content-Type": "application/json", ...(headers as Record<string, string>) },
    });
  } catch {
    throw new ApiError(NETWORK_ERROR, 0);
  }
  if (!res.ok) throw await toApiError(res);
  if (res.status === 204) return null as T;
  return res.json() as Promise<T>;
}

/** Same as apiFetch but sends a Clerk bearer token. */
async function authFetch<T>(path: string, token: string | null, options: FetchOptions = {}): Promise<T> {
  if (!token) throw new ApiError("You are signed out. Please sign in again.", 401);
  return apiFetch<T>(path, {
    ...options,
    cache: "no-store",
    headers: { ...(options.headers as Record<string, string>), Authorization: `Bearer ${token}` },
  });
}

// ── Pricing ─────────────────────────────────────────────────────────────────
export async function getPricing(options?: { revalidate?: number }): Promise<PricingRule[]> {
  return apiFetch<PricingRule[]>(
    "/api/v1/pricing",
    options?.revalidate !== undefined
      ? { next: { revalidate: options.revalidate } }
      : { cache: "no-store" }
  );
}

// ── Quotes ──────────────────────────────────────────────────────────────────
export interface QuoteRequest {
  session_id: string;
  shoot_type: string;
  /** Pricing rule slug or UUID */
  package_id: string;
  addon_ids: string[];
  /** YYYY-MM-DD */
  date: string;
  location: string;
  /** Required for per-person packages */
  group_size: number | null;
}

export interface QuoteLineItem {
  label: string;
  /** Decimal serialized as string or number */
  amount: number | string;
  unit: string;
}

export interface QuoteResponse {
  id: string;
  package_id: string;
  addon_ids: string[];
  line_items: QuoteLineItem[];
  modifiers: QuoteLineItem[];
  subtotal: number | string;
  total: number | string;
  currency: string;
  valid_until: string;
}

export async function createQuote(req: QuoteRequest, signal?: AbortSignal): Promise<QuoteResponse> {
  return apiFetch<QuoteResponse>("/api/v1/quotes", {
    method: "POST",
    body: JSON.stringify(req),
    cache: "no-store",
    signal,
  });
}

// ── Availability ────────────────────────────────────────────────────────────
export interface AvailabilitySlot {
  /** ISO datetime with offset (Pacific) */
  start: string;
  end: string;
  available: boolean;
}

export async function getAvailability(
  from: string,
  to: string,
  signal?: AbortSignal
): Promise<AvailabilitySlot[]> {
  const qs = new URLSearchParams({ from, to });
  return apiFetch<AvailabilitySlot[]>(`/api/v1/availability?${qs.toString()}`, {
    cache: "no-store",
    signal,
  });
}

// ── Bookings ────────────────────────────────────────────────────────────────
export interface BookingPayload {
  /** Real persisted quote UUID, or null */
  quote_id: string | null;
  shoot_type: string;
  package_id: string;
  addon_ids: string[];
  start_time: string;
  end_time: string;
  location: string;
  /** Required for per-person packages */
  group_size: number | null;
  special_notes: string | null;
  name: string;
  email: string;
  phone: string;
}

export interface BookingRead {
  id: string;
  status: string;
  [key: string]: unknown;
}

export async function submitBooking(
  payload: BookingPayload,
  idempotencyKey: string
): Promise<BookingRead> {
  return apiFetch<BookingRead>("/api/v1/bookings", {
    method: "POST",
    body: JSON.stringify(payload),
    headers: { "Idempotency-Key": idempotencyKey },
    cache: "no-store",
  });
}

// ── Contact ─────────────────────────────────────────────────────────────────
export async function submitContactForm(data: {
  name: string;
  email: string;
  phone?: string;
  subject: string;
  message: string;
}) {
  return apiFetch("/api/v1/contact", {
    method: "POST",
    body: JSON.stringify(data),
  });
}

// ── Deliverables ────────────────────────────────────────────────────────────
export interface Deliverable {
  id: string;
  booking_id: string;
  gallery_url: string | null;
  notes: string | null;
  delivered_at: string;
  original_filename: string | null;
  content_type: string | null;
  size_bytes: number | null;
  has_s3_download: boolean;
}

export interface DeliverableDownload {
  download_url: string;
  expires_in: number;
  filename: string;
  content_type: string | null;
  size_bytes: number | null;
}

export interface PresignResponse {
  key: string;
  upload_url: string;
  expires_in: number;
  max_size_bytes: number;
  headers: Record<string, string>;
}

/** Mirrors backend/app/services/storage.py */
export const MAX_UPLOAD_BYTES = 2 * 1024 ** 3;
const ALLOWED_EXACT_TYPES = new Set(["application/zip", "application/x-zip-compressed", "application/pdf"]);

export function isAllowedUploadType(contentType: string): boolean {
  const t = contentType.toLowerCase();
  return ALLOWED_EXACT_TYPES.has(t) || t.startsWith("image/") || t.startsWith("video/");
}

export function formatBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes < 0) return "";
  const units = ["B", "KB", "MB", "GB"];
  let n = bytes;
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return `${n >= 10 || i === 0 ? Math.round(n) : n.toFixed(1)} ${units[i]}`;
}

export function saveGalleryDeliverable(
  token: string | null,
  bookingId: string,
  data: { gallery_url: string; notes: string | null }
) {
  return authFetch<Deliverable>(`/api/v1/admin/bookings/${bookingId}/deliverables`, token, {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export function presignUpload(
  token: string | null,
  data: { booking_id: string; filename: string; content_type: string; size_bytes: number }
) {
  return authFetch<PresignResponse>("/api/v1/admin/uploads/presign", token, {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export function completeUpload(
  token: string | null,
  bookingId: string,
  data: { key: string; filename: string; content_type: string; size_bytes: number; notes?: string | null }
) {
  return authFetch<Deliverable>(`/api/v1/admin/bookings/${bookingId}/deliverables/complete`, token, {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export function getDeliverableDownload(
  token: string | null,
  bookingId: string,
  scope: "admin" | "client"
) {
  const base = scope === "admin" ? "/api/v1/admin/bookings" : "/api/v1/bookings";
  return authFetch<DeliverableDownload>(`${base}/${bookingId}/deliverables/download`, token);
}

/**
 * PUT the file bytes straight to S3 using the presigned URL. XHR is used for
 * upload progress. Content-Length is supplied by the browser from the File.
 */
export function putToPresignedUrl(
  file: File,
  presign: PresignResponse,
  contentType: string,
  onProgress: (fraction: number) => void
): Promise<void> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", presign.upload_url);
    const headers: Record<string, string> = {};
    for (const [k, v] of Object.entries(presign.headers ?? {})) {
      if (k.toLowerCase() === "content-length") continue; // browser-controlled
      headers[k.toLowerCase()] = v;
    }
    headers["content-type"] = contentType;
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(e.loaded / e.total);
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) resolve();
      else reject(new ApiError(`Upload to storage failed (${xhr.status}).`, xhr.status));
    };
    xhr.onerror = () => reject(new ApiError("Upload to storage failed. Check your connection and try again.", 0));
    xhr.onabort = () => reject(new ApiError("Upload cancelled.", 0));
    xhr.send(file);
  });
}

// ── Admin ───────────────────────────────────────────────────────────────────
export function updateBookingStatus(token: string | null, bookingId: string, status: string) {
  return authFetch<{ id: string; status: string }>(`/api/v1/admin/bookings/${bookingId}`, token, {
    method: "PATCH",
    body: JSON.stringify({ status }),
  });
}

export function updatePricingRuleBasePrice(token: string | null, ruleId: string, basePrice: number) {
  return authFetch<PricingRule>(`/api/v1/admin/pricing-rules/${ruleId}`, token, {
    method: "PATCH",
    body: JSON.stringify({ base_price: basePrice }),
  });
}

/** Open a short-lived presigned download URL (browser downloads the file straight from storage). */
export function openDownloadUrl(url: string) {
  const a = document.createElement("a");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

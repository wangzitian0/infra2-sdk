// Typed same-origin API client backed by `schema.ts` (generated via `npm run types`).
// Auth helpers follow `infra2_sdk.auth` routes mounted under `/api/auth`.

import type { paths } from "./schema";

type Json<Answer> = Answer extends { content: { "application/json": infer Body } } ? Body : undefined;
type Answer<Operation> = Operation extends { responses: infer Responses }
  ? Json<Responses[Extract<keyof Responses, 200 | 201 | 204>]>
  : never;
export type ItemRecord = Answer<paths["/api/items"]["get"]>[number];

export interface AuthUser {
  id: string;
  email: string;
  display_name: string;
  is_active: boolean;
  is_superuser: boolean;
  is_verified: boolean;
}

export type AuthState =
  | { status: "authenticated"; user: AuthUser }
  | { status: "unauthenticated" }
  | { status: "disabled" };

function errorMessage(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (detail && typeof detail === "object" && "reason" in detail) {
    const reason = (detail as { reason?: unknown }).reason;
    if (typeof reason === "string") return reason;
  }
  if (Array.isArray(detail)) {
    return detail
      .map((item: { loc?: string[]; msg?: string }) => `${item.loc?.at(-1) ?? "field"}: ${item.msg ?? "invalid"}`)
      .join("; ");
  }
  return `Request failed with HTTP ${status}`;
}

async function request(path: string, init: RequestInit = {}): Promise<Response> {
  const response = await fetch(path, {
    credentials: "same-origin",
    ...init,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
  return response;
}

export async function listItems(): Promise<ItemRecord[]> {
  const response = await request("/api/items");
  return (await response.json()) as ItemRecord[];
}

export async function getAuthState(): Promise<AuthState> {
  const response = await fetch("/api/auth/me", { credentials: "same-origin" });
  if (response.status === 404 || response.status === 405 || response.status === 503) {
    return { status: "disabled" };
  }
  if (response.status === 401) {
    return { status: "unauthenticated" };
  }
  if (!response.ok) {
    return { status: "unauthenticated" };
  }
  const user = (await response.json()) as AuthUser;
  return { status: "authenticated", user };
}

export async function login(email: string, password: string): Promise<void> {
  const form = new URLSearchParams({ username: email, password });
  const response = await fetch("/api/auth/login", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: form.toString(),
  });
  if (response.status === 404 || response.status === 405) {
    throw new Error("Accounts are not mounted on this backend (/api/auth).");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
}

export async function register(
  email: string,
  password: string,
  displayName: string,
): Promise<AuthUser> {
  const response = await fetch("/api/auth/register", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password, display_name: displayName }),
  });
  if (response.status === 404 || response.status === 405) {
    throw new Error("Accounts are not mounted on this backend (/api/auth).");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
  return (await response.json()) as AuthUser;
}

export async function logout(): Promise<void> {
  const response = await fetch("/api/auth/logout", {
    method: "POST",
    credentials: "same-origin",
  });
  if (!response.ok && response.status !== 401 && response.status !== 404) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
}

export async function resetPassword(token: string, password: string): Promise<void> {
  const response = await fetch("/api/auth/reset-password", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token, password }),
  });
  if (response.status === 404 || response.status === 405) {
    throw new Error("Password reset is not enabled on this backend (/api/auth).");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
}

export async function verifyEmail(token: string): Promise<AuthUser> {
  const response = await fetch("/api/auth/verify", {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token }),
  });
  if (response.status === 404 || response.status === 405) {
    throw new Error("Email verification is not enabled on this backend (/api/auth).");
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new Error(errorMessage(body, response.status));
  }
  return (await response.json()) as AuthUser;
}

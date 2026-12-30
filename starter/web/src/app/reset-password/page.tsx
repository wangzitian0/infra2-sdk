"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { type FormEvent, Suspense, useEffect, useState } from "react";
import { resetPassword } from "@/lib/api/client";

function ResetPasswordForm() {
  const searchParams = useSearchParams();
  const [token] = useState(() => searchParams.get("token") ?? "");
  const [password, setPassword] = useState("");
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (searchParams.has("token")) {
      window.history.replaceState(null, "", window.location.pathname);
    }
  }, [searchParams]);

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!token) {
      setError("Missing reset token. Open the link from your email again.");
      return;
    }
    setError(null);
    setBusy(true);
    try {
      await resetPassword(token, password);
      setPassword("");
      setDone(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Password reset failed");
    } finally {
      setBusy(false);
    }
  }

  if (done) {
    return (
      <section>
        <h1>Password updated</h1>
        <p>Your password has been reset and earlier sessions have been signed out.</p>
        <p className="muted">
          <Link href="/login">Sign in</Link>
        </p>
      </section>
    );
  }

  return (
    <section>
      <h1>Reset password</h1>
      {!token ? (
        <p role="alert" className="error">
          Missing reset token. Open the link from your email again.
        </p>
      ) : (
        <form onSubmit={onSubmit}>
          <label>
            New password
            <input
              type="password"
              name="password"
              autoComplete="new-password"
              minLength={8}
              maxLength={128}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              required
            />
          </label>
          <button type="submit" disabled={busy}>
            {busy ? "Resetting…" : "Reset password"}
          </button>
        </form>
      )}
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      <p className="muted">
        <Link href="/login">Back to sign in</Link>
      </p>
    </section>
  );
}

export default function ResetPasswordPage() {
  return (
    <Suspense
      fallback={
        <section>
          <h1>Reset password</h1>
          <p className="muted">Loading…</p>
        </section>
      }
    >
      <ResetPasswordForm />
    </Suspense>
  );
}

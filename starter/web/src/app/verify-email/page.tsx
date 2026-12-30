"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";
import { verifyEmail } from "@/lib/api/client";

function VerifyEmailContent() {
  const searchParams = useSearchParams();
  const [token] = useState(() => searchParams.get("token") ?? "");
  const [done, setDone] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (searchParams.has("token")) {
      window.history.replaceState(null, "", window.location.pathname);
    }
  }, [searchParams]);

  async function onVerify() {
    if (!token) {
      setError("Missing verification token. Open the link from your email again.");
      return;
    }
    setError(null);
    setBusy(true);
    try {
      await verifyEmail(token);
      setDone(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Email verification failed");
    } finally {
      setBusy(false);
    }
  }

  if (done) {
    return (
      <section>
        <h1>Email verified</h1>
        <p>Your email address is verified.</p>
        <p className="muted">
          <Link href="/login">Sign in</Link>
        </p>
      </section>
    );
  }

  return (
    <section>
      <h1>Verify email</h1>
      {!token ? (
        <p role="alert" className="error">
          Missing verification token. Open the link from your email again.
        </p>
      ) : (
        <p>
          <button type="button" onClick={onVerify} disabled={busy}>
            {busy ? "Verifying…" : "Verify email"}
          </button>
        </p>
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

export default function VerifyEmailPage() {
  return (
    <Suspense
      fallback={
        <section>
          <h1>Verify email</h1>
          <p className="muted">Loading…</p>
        </section>
      }
    >
      <VerifyEmailContent />
    </Suspense>
  );
}

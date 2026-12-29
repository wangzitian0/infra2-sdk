"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { type AuthState, getAuthState, logout } from "@/lib/api/client";

export function AuthStatus() {
  const [state, setState] = useState<AuthState | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    getAuthState()
      .then((next) => {
        if (active) setState(next);
      })
      .catch(() => {
        if (active) setState({ status: "disabled" });
      });
    return () => {
      active = false;
    };
  }, []);

  async function onSignOut() {
    setBusy(true);
    try {
      await logout();
      setState({ status: "unauthenticated" });
    } finally {
      setBusy(false);
    }
  }

  if (state === null) {
    return <nav aria-label="Account" className="muted">…</nav>;
  }

  if (state.status === "disabled") {
    return (
      <nav aria-label="Account">
        <span className="muted">Auth not mounted</span>
      </nav>
    );
  }

  if (state.status === "unauthenticated") {
    return (
      <nav aria-label="Account">
        <Link href="/login">Sign in</Link>
        <Link href="/register">Register</Link>
      </nav>
    );
  }

  return (
    <nav aria-label="Account">
      <span>{state.user.display_name}</span>
      <button type="button" onClick={onSignOut} disabled={busy}>
        {busy ? "Signing out…" : "Sign out"}
      </button>
    </nav>
  );
}

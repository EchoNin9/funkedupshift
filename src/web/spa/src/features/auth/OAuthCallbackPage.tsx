import React, { useEffect, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useAuth } from "../../shell/AuthContext";
import { safeReturnTo } from "./returnTo";

/**
 * /auth/callback — landing page for the Cognito hosted-UI (Google) redirect.
 * window.auth.handleOAuthCallback (src/web/auth.js) validates `state`, swaps
 * the code for tokens (PKCE) and stores them where amazon-cognito-identity-js
 * expects them; then we re-run the AuthContext bootstrap exactly like
 * AuthPage does after a password sign-in.
 */
const OAuthCallbackPage: React.FC = () => {
  const { refreshAuth } = useAuth();
  const navigate = useNavigate();
  const [error, setError] = useState<string | null>(null);
  // The code and PKCE verifier are single-use; guard against StrictMode's double effect.
  const started = useRef(false);

  useEffect(() => {
    if (started.current) return;
    started.current = true;
    const w = window as any;
    if (!w.auth || typeof w.auth.handleOAuthCallback !== "function") {
      setError("Sign-in is not configured on this site.");
      return;
    }
    (async () => {
      try {
        const result = await w.auth.handleOAuthCallback();
        await refreshAuth();
        navigate(safeReturnTo(result?.returnTo), { replace: true });
      } catch (err: any) {
        setError(err?.message || "Google sign-in failed. Please try again.");
      }
    })();
  }, [navigate, refreshAuth]);

  return (
    <div className="flex justify-center py-12">
      <section className="card w-full max-w-[430px] space-y-4 p-6 sm:p-8">
        <h1 className="text-2xl font-display font-semibold text-text-primary">
          {error ? "Sign-in failed" : "Signing you in…"}
        </h1>
        {error ? (
          <>
            <div role="alert" className="rounded-lg border-2 border-danger/70 bg-danger/10 px-3 py-2 text-sm text-danger">
              {error}
            </div>
            <Link to="/auth" className="btn-primary inline-block">
              Back to sign in
            </Link>
          </>
        ) : (
          <div className="flex items-center gap-3 text-sm text-text-secondary" role="status">
            <div className="h-5 w-5 rounded-full border-2 border-accent border-t-transparent motion-safe:animate-spin" />
            Finishing Google sign-in…
          </div>
        )}
      </section>
    </div>
  );
};

export default OAuthCallbackPage;

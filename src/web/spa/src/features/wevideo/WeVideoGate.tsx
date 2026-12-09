import React, { useEffect } from "react";
import { Link, Outlet, useNavigate } from "react-router-dom";
import { LockSimple } from "@phosphor-icons/react";
import { buttonClasses } from "../../components/buttonClasses";
import { hasRole, useAuth } from "../../shell/AuthContext";

/**
 * Gate for /wevideo. Signed-out visitors go to /auth; signed-in accounts
 * without a member role (no Cognito user/manager/admin group, i.e. frontend
 * role "guest") see an "ask an admin" notice -- the API returns 403 for them
 * too (src/lambda/wevideo/routes.py::_isMember).
 */
export function WeVideoGate() {
  const { user, isLoading } = useAuth();
  const navigate = useNavigate();

  useEffect(() => {
    if (!isLoading && !user) navigate("/auth?returnTo=%2Fwevideo");
  }, [user, isLoading, navigate]);

  if (isLoading) {
    return (
      <div className="flex min-h-[40vh] items-center justify-center" role="status" aria-label="Loading">
        <div className="h-8 w-8 rounded-full border-2 border-accent border-t-transparent motion-safe:animate-spin" />
      </div>
    );
  }

  if (!user) {
    return (
      <div className="flex flex-wrap items-center gap-4 rounded-ds-lg border border-[color:var(--color-divider)] bg-surface-2 p-6">
        <LockSimple size={26} aria-hidden="true" className="text-accent-text" />
        <div className="min-w-[220px] flex-1">
          <div className="font-bold text-text-primary">Sign in to use WeVideo Studio</div>
          <div className="text-sm text-text-secondary">Your projects and media stay private to your account.</div>
        </div>
        <Link to="/auth?returnTo=%2Fwevideo" className={buttonClasses("primary", "md")}>
          Sign in
        </Link>
      </div>
    );
  }

  if (!hasRole(user, "user")) {
    return (
      <div className="flex flex-wrap items-center gap-4 rounded-ds-lg border border-[color:var(--color-divider)] bg-surface-2 p-6">
        <LockSimple size={26} aria-hidden="true" className="text-accent-text" />
        <div className="min-w-[220px] flex-1">
          <div className="font-bold text-text-primary">WeVideo Studio requires a member account</div>
          <div className="text-sm text-text-secondary">Ask an admin for access.</div>
        </div>
      </div>
    );
  }

  return <Outlet />;
}

export default WeVideoGate;

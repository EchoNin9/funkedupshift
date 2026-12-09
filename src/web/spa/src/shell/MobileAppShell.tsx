import React, { lazy, Suspense } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import { UserAvatar } from "./AccountMenu";
import { useAuth } from "./AuthContext";
import { useBranding } from "./BrandingContext";
import { MobileBottomTabs } from "./MobileBottomTabs";
import { MobileModulesProvider } from "./MobileModulesContext";
import { AdminLayout } from "./AdminLayout";
import { pageTransition } from "../components/motion";
import { Marquee } from "./Marquee";
import { ThemeToggle } from "./ThemeToggle";

/* Eager-loaded */
import HomePage from "../features/home/HomePage";
import AuthPage from "../features/auth/AuthPage";
import OAuthCallbackPage from "../features/auth/OAuthCallbackPage";
import ProfilePage from "../features/profile/ProfilePage";
import MobileSettingsPage from "./MobileSettingsPage";
import MobileMorePage from "./MobileMorePage";

/* Lazy-loaded */
const WebsitesPage = lazy(() => import("../features/websites/WebsitesPage"));
const SiteDetailPage = lazy(() => import("../features/websites/SiteDetailPage"));
const MediaPage = lazy(() => import("../features/media/MediaPage"));
const MediaDetailPage = lazy(() => import("../features/media/MediaDetailPage"));
const DashboardPage = lazy(() => import("../features/dashboard/DashboardPage"));
const MyInfoPage = lazy(() => import("../features/myinfo/MyInfoPage"));
const OurPropertiesPage = lazy(() => import("../features/otherProperties/OurPropertiesPage"));
const HighestRatedPage = lazy(() => import("../features/otherProperties/HighestRatedPage"));
const AdminDashboard = lazy(() =>
  import("../features/admin/AdminDashboard").then((m) => ({ default: m.AdminDashboard }))
);
const BrandingPage = lazy(() => import("../features/admin/BrandingPage"));
const InternetDashboardAdminPage = lazy(() => import("../features/admin/InternetDashboardAdminPage"));
const RecommendedAdminPage = lazy(() => import("../features/admin/RecommendedAdminPage"));
const MembershipPage = lazy(() => import("../features/admin/MembershipPage"));
const WebsitesAdminPage = lazy(() => import("../features/admin/WebsitesAdminPage"));
const MediaAdminPage = lazy(() => import("../features/admin/MediaAdminPage"));
const EditSitePage = lazy(() => import("../features/admin/EditSitePage"));
const EditMediaPage = lazy(() => import("../features/admin/EditMediaPage"));
const EditUserPage = lazy(() => import("../features/admin/EditUserPage"));
const SquashSharePage = lazy(() => import("../features/squash/SquashSharePage"));
const SquashPage = lazy(() => import("../features/squash/SquashPage"));
const FinancesPage = lazy(() => import("../features/finances/FinancesPage"));
const VehiclesExpensesPage = lazy(() => import("../features/vehicles/VehiclesExpensesPage"));
const GeneralExpensesPage = lazy(() => import("../features/expenses/GeneralExpensesPage"));
const ContentAccountsPage = lazy(() => import("../features/content/ContentAccountsPage"));
const ContentIdeasPage = lazy(() => import("../features/content/ContentIdeasPage"));
const ContentSettingsPage = lazy(() => import("../features/content/ContentSettingsPage"));
const ContentApprovalPage = lazy(() => import("../features/content/ContentApprovalPage"));
const MemeBrowsePage = lazy(() => import("../features/memes/MemeBrowsePage"));
const MemeGeneratorPage = lazy(() => import("../features/memes/MemeGeneratorPage"));
const MemeDetailPage = lazy(() => import("../features/memes/MemeDetailPage"));
const EditMemePage = lazy(() => import("../features/memes/EditMemePage"));
const PrivacyPolicyPage = lazy(() => import("../features/legal/PrivacyPolicyPage"));
const FeedsGate = lazy(() => import("../features/feeds/FeedsGate"));
const WeVideoGate = lazy(() => import("../features/wevideo/WeVideoGate"));
const WeVideoPage = lazy(() => import("../features/wevideo/WeVideoPage"));
const FeedsLayout = lazy(() => import("../features/feeds/FeedsLayout"));
const FeedsHomeView = lazy(() => import("../features/feeds/FeedsHomeView"));
const FeedDayView = lazy(() => import("../features/feeds/FeedDayView"));
const FeedsStarredView = lazy(() => import("../features/feeds/FeedsStarredView"));
const FeedsSettingsView = lazy(() => import("../features/feeds/FeedsSettingsView"));

function PageLoader() {
  return (
    <div className="flex items-center justify-center min-h-[40vh]">
      <div className="w-8 h-8 border-2 border-accent-500 border-t-transparent rounded-full animate-spin" />
    </div>
  );
}

/** Native (Capacitor) shell. Still on MobileBottomTabs/MobileMorePage: adopting the web TabBar + sheet launcher
 *  needs the route table shared with AppLayout first (module list lives in MobileModulesContext here).
 *  Follow-up — see docs/design_handoff_app_shell/REDESIGN_STATE.md. */
export function MobileAppShell() {
  const { user } = useAuth();
  const { logo, siteName, bannerText } = useBranding();
  const location = useLocation();

  return (
    <MobileModulesProvider>
      <div
        className="relative min-h-screen bg-surface-0 text-text-primary flex flex-col"
        style={{ paddingTop: "env(safe-area-inset-top)" }}
      >
        <div className="relative z-10 flex-1 flex flex-col">
        {/* Compact top bar */}
        <header className="flex items-center justify-between px-4 py-2.5 bg-surface-1/80 backdrop-blur border-b border-border-default">
          <Link to="/" className="flex items-center gap-2">
            {logo?.url ? (
              <img
                src={logo.url}
                alt={logo.alt || siteName}
                className="h-7 w-auto rounded object-contain"
              />
            ) : (
              <div className="h-7 w-7 rounded bg-accent-500 flex items-center justify-center text-xs font-bold text-white">
                {(siteName || "F").charAt(0)}
              </div>
            )}
            <span className="text-sm font-semibold text-text-primary">{siteName}</span>
          </Link>
          <div className="flex items-center gap-2">
            <ThemeToggle />
            {user ? (
              <Link to="/profile" aria-label="Profile">
                <UserAvatar user={user} className="h-7 w-7 rounded-full" />
              </Link>
            ) : (
              <Link to="/auth" className="btn-primary text-xs !px-3 !py-1.5">
                Sign In
              </Link>
            )}
          </div>
        </header>

        <Marquee text={bannerText} className="border-b border-border-default bg-surface-1 py-2" />

        {/* Content area — bottom padding for tab bar */}
        <main className="flex-1 min-w-0 pb-20">
          <div className="px-4 py-4">
            <AnimatePresence mode="wait">
              <motion.div
                key={location.pathname.split("/").slice(0, 2).join("/")}
                variants={pageTransition}
                initial="initial"
                animate="animate"
                exit="exit"
              >
                <Suspense fallback={<PageLoader />}>
                  <Routes location={location}>
                    <Route path="/" element={<HomePage />} />
                    <Route path="/websites" element={<WebsitesPage />} />
                    <Route path="/websites/:id" element={<SiteDetailPage />} />
                    <Route path="/media" element={<MediaPage />} />
                    <Route path="/media/:id" element={<MediaDetailPage />} />
                    <Route path="/internet-dashboard" element={<DashboardPage />} />
                    <Route path="/my-info" element={<MyInfoPage />} />
                    <Route path="/recommended/highlights" element={<OurPropertiesPage />} />
                    <Route path="/recommended/highest-rated" element={<HighestRatedPage />} />
                    <Route path="/squash" element={<SquashPage />} />
                    <Route path="/squash/s/:id" element={<SquashSharePage />} />
                    <Route path="/memes" element={<MemeBrowsePage />} />
                    <Route path="/memes/create" element={<MemeGeneratorPage />} />
                    <Route path="/memes/:id/edit" element={<EditMemePage />} />
                    <Route path="/memes/:id" element={<MemeDetailPage />} />
                    <Route path="/finances/*" element={<FinancesPage />} />
                    {/* Financial dashboard retired (FUNK-20); keep old links working */}
                    <Route path="/financial" element={<Navigate to="/finances" replace />} />
                    <Route path="/vehicles-expenses" element={<VehiclesExpensesPage />} />
                    <Route path="/general-expenses" element={<GeneralExpensesPage />} />
                    <Route path="/content/accounts" element={<ContentAccountsPage />} />
                    <Route path="/content/ideas" element={<ContentIdeasPage />} />
                    <Route path="/content/settings" element={<ContentSettingsPage />} />
                    <Route path="/content/approvals" element={<ContentApprovalPage />} />
                    <Route path="/admin" element={<AdminLayout />}>
                      <Route index element={<AdminDashboard />} />
                      <Route path="branding" element={<BrandingPage />} />
                      <Route path="internet-dashboard" element={<InternetDashboardAdminPage />} />
                      <Route path="recommended" element={<RecommendedAdminPage />} />
                      <Route path="membership" element={<MembershipPage />} />
                      <Route path="users/edit" element={<EditUserPage />} />
                      <Route path="websites" element={<WebsitesAdminPage />} />
                      <Route path="sites/edit/:id" element={<EditSitePage />} />
                      <Route path="media" element={<MediaAdminPage />} />
                      <Route path="media/edit/:id" element={<EditMediaPage />} />
                      <Route path="*" element={<Navigate to="/admin" replace />} />
                    </Route>
                    <Route path="/profile" element={<ProfilePage />} />
                    <Route path="/more" element={<MobileMorePage />} />
                    <Route path="/mobile-settings" element={<MobileSettingsPage />} />
                    <Route path="/auth" element={<AuthPage />} />
                    <Route path="/auth/callback" element={<OAuthCallbackPage />} />
                    <Route path="/wevideo" element={<WeVideoGate />}>
                      <Route index element={<WeVideoPage />} />
                    </Route>
                    <Route path="/privacy-policy" element={<PrivacyPolicyPage />} />
                    <Route path="/feeds" element={<FeedsGate />}>
                      <Route element={<FeedsLayout showMobileHeading />}>
                        <Route index element={<FeedsHomeView />} />
                        <Route path="feed/:feedId" element={<FeedDayView />} />
                        <Route path="feed/:feedId/:day" element={<FeedDayView />} />
                        <Route path="starred" element={<FeedsStarredView />} />
                        <Route path="settings" element={<FeedsSettingsView />} />
                        <Route path="*" element={<Navigate to="/feeds" replace />} />
                      </Route>
                    </Route>
                    <Route path="*" element={<Navigate to="/" replace />} />
                  </Routes>
                </Suspense>
              </motion.div>
            </AnimatePresence>
          </div>
        </main>

        </div>
        <MobileBottomTabs />
      </div>
    </MobileModulesProvider>
  );
}

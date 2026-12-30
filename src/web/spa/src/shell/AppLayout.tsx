import React, { lazy, Suspense } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { AnimatePresence, motion } from "framer-motion";
import { useAuth } from "./AuthContext";
import { useBranding } from "./BrandingContext";
import { usePlatform } from "./PlatformContext";
import { AdminLayout } from "./AdminLayout";
import { SocialGate } from "../features/social/SocialGate";
import { LipsyncGate } from "../features/lipsync/LipsyncGate";
import ImpersonationBanner from "./ImpersonationBanner";
import { MobileAppShell } from "./MobileAppShell";
import { TopBar } from "./TopBar";
import { MobileTopBar } from "./MobileTopBar";
import { TabBar } from "./TabBar";
import { LauncherDrawer } from "./LauncherDrawer";
import { LauncherProvider } from "./LauncherContext";
import { UpdatesBanner } from "./UpdatesBanner";
import { pageTransition } from "../components/motion";
import { AppPageLayout } from "../components/AppPage";
import AppsSectionPage, { AllAppsPage } from "../components/AppsSectionPage";

/* Eager-loaded (above-the-fold) */
import HomePage from "../features/home/HomePage";
import AuthPage from "../features/auth/AuthPage";
import OAuthCallbackPage from "../features/auth/OAuthCallbackPage";
import ProfilePage from "../features/profile/ProfilePage";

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
const ThemesAdminPage = lazy(() => import("../features/admin/ThemesAdminPage"));
const InternetDashboardAdminPage = lazy(() => import("../features/admin/InternetDashboardAdminPage"));
const RecommendedAdminPage = lazy(() => import("../features/admin/RecommendedAdminPage"));
const MembershipPage = lazy(() => import("../features/admin/MembershipPage"));
const WebsitesAdminPage = lazy(() => import("../features/admin/WebsitesAdminPage"));
const MediaAdminPage = lazy(() => import("../features/admin/MediaAdminPage"));
const EditSitePage = lazy(() => import("../features/admin/EditSitePage"));
const EditMediaPage = lazy(() => import("../features/admin/EditMediaPage"));
const EditUserPage = lazy(() => import("../features/admin/EditUserPage"));
const StatsAdminPage = lazy(() => import("../features/admin/StatsAdminPage"));
const SiteHealthAdminPage = lazy(() => import("../features/admin/SiteHealthAdminPage"));
const SquashPage = lazy(() => import("../features/squash/SquashPage"));
const FinancesPage = lazy(() => import("../features/finances/FinancesPage"));
const InvestingPage = lazy(() => import("../features/investing/InvestingPage"));
const VehiclesExpensesPage = lazy(() => import("../features/vehicles/VehiclesExpensesPage"));
const GeneralExpensesPage = lazy(() => import("../features/expenses/GeneralExpensesPage"));
const ContentAccountsPage = lazy(() => import("../features/content/ContentAccountsPage"));
const ContentIdeasPage = lazy(() => import("../features/content/ContentIdeasPage"));
const ContentSettingsPage = lazy(() => import("../features/content/ContentSettingsPage"));
const ContentApprovalPage = lazy(() => import("../features/content/ContentApprovalPage"));
const PrivacyPolicyPage = lazy(() => import("../features/legal/PrivacyPolicyPage"));
const MemeBrowsePage = lazy(() => import("../features/memes/MemeBrowsePage"));
const MemeGeneratorPage = lazy(() => import("../features/memes/MemeGeneratorPage"));
const MemeDetailPage = lazy(() => import("../features/memes/MemeDetailPage"));
const EditMemePage = lazy(() => import("../features/memes/EditMemePage"));
const ShortenerPage = lazy(() => import("../features/tools/ShortenerPage"));
const ToolsIndexPage = lazy(() => import("../features/tools/ToolsIndexPage"));
const PasswordPage = lazy(() => import("../features/passwordgen/PasswordPage"));
const QrPage = lazy(() => import("../features/qrcode/QrPage"));
const EncodePage = lazy(() => import("../features/encode/EncodePage"));
const HashPage = lazy(() => import("../features/hash/HashPage"));
const CidrPage = lazy(() => import("../features/cidr/CidrPage"));
const CronPage = lazy(() => import("../features/cron/CronPage"));
const JsonPage = lazy(() => import("../features/json/JsonPage"));
const ImagePage = lazy(() => import("../features/imagetool/ImagePage"));
const CropPage = lazy(() => import("../features/croptool/CropPage"));
const RemoveBgPage = lazy(() => import("../features/removebg/RemoveBgPage"));
const EmailAuthPage = lazy(() => import("../features/emailauth/EmailAuthPage"));
const SslPage = lazy(() => import("../features/ssl/SslPage"));
const HttpTracePage = lazy(() => import("../features/httptrace/HttpTracePage"));
const FilesPage = lazy(() => import("../features/files/FilesPage"));
const FileViewPage = lazy(() => import("../features/files/FileViewPage"));
const DnsPage = lazy(() => import("../features/dnstool/DnsPage"));
const TextSharePage = lazy(() => import("../features/textshare/TextSharePage"));
const SquashSharePage = lazy(() => import("../features/squash/SquashSharePage"));
const TextViewPage = lazy(() => import("../features/textshare/TextViewPage"));
const ConvertersPage = lazy(() => import("../features/converters/ConvertersPage"));
const SocialCalendarPage = lazy(() => import("../features/social/CalendarPage"));
const SocialComposerPage = lazy(() => import("../features/social/ComposerPage"));
const LipsyncPage = lazy(() => import("../features/lipsync/LipsyncPage"));
const LipsyncBudgetsPage = lazy(() => import("../features/lipsync/LipsyncBudgetsPage"));
const WeVideoGate = lazy(() => import("../features/wevideo/WeVideoGate"));
const WeVideoPage = lazy(() => import("../features/wevideo/WeVideoPage"));
const FeedsGate = lazy(() => import("../features/feeds/FeedsGate"));
const FeedsLayout = lazy(() => import("../features/feeds/FeedsLayout"));
const FeedsHomeView = lazy(() => import("../features/feeds/FeedsHomeView"));
const FeedDayView = lazy(() => import("../features/feeds/FeedDayView"));
const FeedsStarredView = lazy(() => import("../features/feeds/FeedsStarredView"));
const FeedsSettingsView = lazy(() => import("../features/feeds/FeedsSettingsView"));

function PageLoader() {
  return (
    <div className="container-max section-padding flex items-center justify-center min-h-[40vh]">
      <div className="w-8 h-8 border-2 border-accent-500 border-t-transparent rounded-full animate-spin" />
    </div>
  );
}

const AppLayoutContent: React.FC = () => {
  const { user } = useAuth();
  const { siteName } = useBranding();
  const location = useLocation();

  React.useEffect(() => {
    if (siteName) document.title = siteName;
  }, [siteName]);

  return (
    <div className="relative min-h-screen bg-surface-0 text-text-primary flex flex-col">
      <div className="relative z-10 flex-1 flex flex-col min-h-screen">
      {/* Impersonation banner shows at every width; then desktop (>640px) TopBar or mobile (<=640px) MobileTopBar. */}
      <ImpersonationBanner />
      <TopBar />
      <MobileTopBar />
      <LauncherDrawer />

      <div className="flex-1 min-w-0 flex flex-col">
        <UpdatesBanner />
        <main className="flex-1 min-w-0">
          <div className="container-max py-6">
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
              <Route path="/apps" element={<AllAppsPage />} />
              <Route path="/apps/:group" element={<AppsSectionPage />} />
              {/* AppPageLayout frames each routed app from its path (breadcrumb, header, pin, "More in…");
                  paths with no module entry render unframed. Guarded routes below nest it inside their gate. */}
              <Route element={<AppPageLayout />}>
              <Route path="/websites" element={<WebsitesPage />} />
              <Route path="/websites/:id" element={<SiteDetailPage />} />
              <Route path="/media" element={<MediaPage />} />
              <Route path="/media/:id" element={<MediaDetailPage />} />
              <Route path="/internet-dashboard" element={<DashboardPage />} />
              <Route path="/my-info" element={<MyInfoPage />} />
              <Route path="/recommended/highlights" element={<OurPropertiesPage />} />
              <Route path="/recommended/highest-rated" element={<HighestRatedPage />} />
              <Route path="/squash" element={<SquashPage />} />
              <Route path="/memes" element={<MemeBrowsePage />} />
              <Route path="/memes/create" element={<MemeGeneratorPage />} />
              <Route path="/memes/:id/edit" element={<EditMemePage />} />
              <Route path="/memes/:id" element={<MemeDetailPage />} />
              <Route path="/finances/*" element={<FinancesPage />} />
              {/* Financial dashboard retired (FUNK-20); keep old links working */}
              <Route path="/financial" element={<Navigate to="/finances" replace />} />
              <Route path="/investing" element={<InvestingPage />} />
              <Route path="/vehicles-expenses" element={<VehiclesExpensesPage />} />
              <Route path="/general-expenses" element={<GeneralExpensesPage />} />
              <Route path="/content/accounts" element={<ContentAccountsPage />} />
              <Route path="/content/ideas" element={<ContentIdeasPage />} />
              <Route path="/content/settings" element={<ContentSettingsPage />} />
              <Route path="/content/approvals" element={<ContentApprovalPage />} />
              {/* Landing grid — public, guest-visible; the shortener itself lives at /shortener. */}
              <Route path="/tools" element={<ToolsIndexPage />} />
              <Route path="/shortener" element={<ShortenerPage />} />
              <Route path="/password" element={<PasswordPage />} />
              <Route path="/qr" element={<QrPage />} />
              <Route path="/encode" element={<EncodePage />} />
              <Route path="/hash" element={<HashPage />} />
              <Route path="/cidr" element={<CidrPage />} />
              <Route path="/cron" element={<CronPage />} />
              <Route path="/json" element={<JsonPage />} />
              <Route path="/emailauth" element={<EmailAuthPage />} />
              <Route path="/ssl" element={<SslPage />} />
              <Route path="/http" element={<HttpTracePage />} />
              <Route path="/files" element={<FilesPage />} />
              <Route path="/images" element={<ImagePage />} />
              <Route path="/crop" element={<CropPage />} />
              <Route path="/removebg" element={<RemoveBgPage />} />
              <Route path="/dns" element={<DnsPage />} />
              <Route path="/textshare" element={<TextSharePage />} />
              <Route path="/converters" element={<ConvertersPage />} />
              </Route>
              {/* Public — no auth gate. Recipients of a shared paste link
                  must be able to open it signed-out (see TextViewPage). */}
              <Route path="/t/:id" element={<TextViewPage />} />
              <Route path="/f/:id" element={<FileViewPage />} />
              <Route path="/squash/s/:id" element={<SquashSharePage />} />
              <Route path="/admin" element={<AdminLayout />}>
                <Route element={<AppPageLayout />}>
                <Route index element={<AdminDashboard />} />
                <Route path="branding" element={<BrandingPage />} />
                <Route path="themes" element={<ThemesAdminPage />} />
                <Route path="internet-dashboard" element={<InternetDashboardAdminPage />} />
                <Route path="recommended" element={<RecommendedAdminPage />} />
                <Route path="membership" element={<MembershipPage />} />
                <Route path="users/edit" element={<EditUserPage />} />
                <Route path="websites" element={<WebsitesAdminPage />} />
                <Route path="sites/edit/:id" element={<EditSitePage />} />
                <Route path="media" element={<MediaAdminPage />} />
                <Route path="media/edit/:id" element={<EditMediaPage />} />
                <Route path="stats" element={<StatsAdminPage />} />
                <Route path="site-health" element={<SiteHealthAdminPage />} />
                <Route path="lipsync-budgets" element={<LipsyncBudgetsPage />} />
                </Route>
                <Route path="*" element={<Navigate to="/admin" replace />} />
              </Route>
              {/* Admin-only social scheduler — gated by SocialGate (hasRole superadmin),
                  same check the rest of the admin surface uses; kept off /admin/* since
                  it's a top-level feature area. */}
              <Route path="/social" element={<SocialGate />}>
                <Route element={<AppPageLayout />}>
                  <Route index element={<SocialCalendarPage />} />
                  <Route path="compose" element={<SocialComposerPage />} />
                </Route>
              </Route>
              {/* Lip-sync studio -- open to any signed-in user (see LipsyncGate,
                  which only redirects guests to /auth, no role check). Kept off
                  /admin/* since it's a top-level feature area, mirroring /social.
                  The budgets management view stays admin-only, at /admin/lipsync-budgets
                  above (LipsyncBudgetsPage self-gates on hasRole superadmin, same as
                  BrandingPage/InternetDashboardAdminPage). */}
              <Route path="/lipsync" element={<LipsyncGate />}>
                <Route element={<AppPageLayout />}>
                  <Route index element={<LipsyncPage />} />
                </Route>
              </Route>
              {/* WeVideo studio -- any signed-in user (WeVideoGate sends guests to /auth). */}
              <Route path="/wevideo" element={<WeVideoGate />}>
                <Route element={<AppPageLayout />}>
                  <Route index element={<WeVideoPage />} />
                </Route>
              </Route>
              <Route path="/feeds" element={<FeedsGate />}>
                <Route element={<AppPageLayout />}>
                  <Route element={<FeedsLayout />}>
                    <Route index element={<FeedsHomeView />} />
                    <Route path="feed/:feedId" element={<FeedDayView />} />
                    <Route path="feed/:feedId/:day" element={<FeedDayView />} />
                    <Route path="starred" element={<FeedsStarredView />} />
                    <Route path="settings" element={<FeedsSettingsView />} />
                    <Route path="*" element={<Navigate to="/feeds" replace />} />
                  </Route>
                </Route>
              </Route>
              <Route element={<AppPageLayout />}>
                <Route path="/profile" element={<ProfilePage />} />
              </Route>
              <Route path="/auth" element={<AuthPage />} />
              <Route path="/auth/callback" element={<OAuthCallbackPage />} />
              {/* /privacy is the canonical URL given to Meta app review.
                  /privacy-policy is kept because external listings already
                  point at it -- both render the same page. */}
              <Route path="/privacy" element={<PrivacyPolicyPage />} />
              <Route path="/privacy-policy" element={<PrivacyPolicyPage />} />
              {/* Unknown paths bounce to the root (CloudFront already serves index.html for S3 404s). */}
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
            </Suspense>
            </motion.div>
            </AnimatePresence>
          </div>
        </main>

      {/* Footer */}
      <footer className="border-t border-border-default bg-surface-0">
        <div className="container-max py-8">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-8">
            <div>
              <Link to="/" className="font-sans font-semibold text-text-primary">
                {siteName}
              </Link>
              <p className="mt-1 text-sm text-text-tertiary">
                Shared internet intelligence. All data public, admin-managed curation.
              </p>
            </div>
            <div>
              <h3 className="text-xs font-medium text-text-tertiary uppercase tracking-wider mb-3">
                Navigate
              </h3>
              <nav className="flex flex-wrap gap-x-4 gap-y-2 text-sm text-text-tertiary">
                <Link to="/" className="min-h-[44px] flex items-center hover:text-text-primary transition-colors duration-150">
                  Home
                </Link>
                <Link to="/websites" className="min-h-[44px] flex items-center hover:text-text-primary transition-colors duration-150">
                  Websites
                </Link>
                <Link to="/media" className="min-h-[44px] flex items-center hover:text-text-primary transition-colors duration-150">
                  Media
                </Link>
                {user && (
                  <Link to="/profile" className="min-h-[44px] flex items-center hover:text-text-primary transition-colors duration-150">
                    Profile
                  </Link>
                )}
              </nav>
            </div>
          </div>
          <div className="mt-8 pt-6 border-t border-border-subtle text-center text-xs text-text-tertiary">
            &copy; {new Date().getFullYear()} {siteName}. All data public.
          </div>
        </div>
      </footer>
      {/* Mobile: keeps the footer clear of the fixed tab bar (62px + safe-area inset). */}
      <div className="only-narrow shrink-0" style={{ height: "calc(68px + env(safe-area-inset-bottom))" }} aria-hidden="true" />
      </div>
      </div>
      <TabBar />
    </div>
  );
};

const AppLayout: React.FC = () => {
  const { isNative } = usePlatform();

  if (isNative) {
    return <MobileAppShell />;
  }

  return (
    <LauncherProvider>
      <AppLayoutContent />
    </LauncherProvider>
  );
};

export default AppLayout;

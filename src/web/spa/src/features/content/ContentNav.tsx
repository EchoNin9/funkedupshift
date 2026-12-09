import React from "react";
import { NavLink } from "react-router-dom";

/* Small tab strip shared by the Content Studio pages. */

const LINKS = [
  { to: "/content/accounts", label: "Accounts" },
  { to: "/content/ideas", label: "Ideas" },
  { to: "/content/approvals", label: "Approvals" },
  { to: "/content/settings", label: "Settings" },
];

const ContentNav: React.FC = () => (
  <nav aria-label="Content Studio" className="flex flex-wrap gap-1 border-b border-border-hover">
    {LINKS.map((l) => (
      <NavLink
        key={l.to}
        to={l.to}
        className={({ isActive }) =>
          `-mb-px border-b-2 px-3 py-2 text-sm ${
            isActive
              ? "border-accent-500 font-medium text-text-primary"
              : "border-transparent text-text-secondary hover:text-text-primary"
          }`
        }
      >
        {l.label}
      </NavLink>
    ))}
  </nav>
);

export default ContentNav;

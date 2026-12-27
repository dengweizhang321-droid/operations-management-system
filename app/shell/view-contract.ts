import type { PageId } from "@/lib/auth/page-catalog";
import type { ImportSourceKey, ModuleKey } from "./navigation-catalog";

export type AppCurrentUser = {
  email: string;
  displayName: string;
  role: "viewer" | "analyst" | "operator" | "admin";
  roleLabel: string;
  scopeRestricted?: boolean;
  /** Present on store-bound / staff-entry accounts. */
  pages?: PageId[];
  canViewCost?: boolean;
  scopeStores?: string[];
  jobLabel?: string;
  staffMode?: boolean;
};

export type AppNavigate = (key: ModuleKey, importSource?: ImportSourceKey) => void;

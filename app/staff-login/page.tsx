import "./staff-login.css";

export const dynamic = "force-dynamic";

export const metadata = {
  title: "员工登录 · 智能管理系统",
};

export default async function StaffLoginPage({
  searchParams,
}: {
  searchParams: Promise<{ error?: string }>;
}) {
  const params = await searchParams;
  const error = params?.error;
  const alertState =
    error === "unavailable"
      ? { kind: "unavailable" as const, text: "登录服务暂时不可用，请稍后重试。" }
      : error === "denied"
        ? { kind: "denied" as const, text: "没有访问权限，请联系管理员。" }
        : null;

  return (
    <main className="staff-login-shell">
      <section className="staff-login-cover" aria-label="系统封面">
        <div className="staff-login-orb staff-login-orb-top" aria-hidden="true" />
        <div className="staff-login-orb staff-login-orb-bottom" aria-hidden="true" />

        <div className="staff-login-brand">
          <div className="staff-login-mark" aria-hidden="true">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none">
              <path
                d="M4.5 16.5L10 11L13.8 14.8L19.5 8"
                stroke="#fff"
                strokeWidth="2.2"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
              <circle cx="19.5" cy="8" r="2" fill="#cce8d9" />
            </svg>
          </div>
          <span className="staff-login-brand-name">智能管理系统</span>
        </div>

        <div className="staff-login-art" aria-hidden="true">
          <svg viewBox="0 0 480 340" fill="none">
            <defs>
              <linearGradient id="staffCoverHill1" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="#87b89a" stopOpacity="0.34" />
                <stop offset="100%" stopColor="#396149" stopOpacity="0" />
              </linearGradient>
              <linearGradient id="staffCoverHill2" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="#cce8d9" stopOpacity="0.22" />
                <stop offset="100%" stopColor="#274232" stopOpacity="0" />
              </linearGradient>
              <linearGradient
                id="staffCoverLine"
                x1="40"
                y1="240"
                x2="420"
                y2="85"
                gradientUnits="userSpaceOnUse"
              >
                <stop offset="0%" stopColor="#7ca88d" stopOpacity="0.4" />
                <stop offset="55%" stopColor="#b9dec8" />
                <stop offset="100%" stopColor="#eef7f1" />
              </linearGradient>
            </defs>
            <circle cx="265" cy="175" r="142" stroke="rgba(204,232,217,0.10)" strokeWidth="1" />
            <circle
              cx="265"
              cy="175"
              r="98"
              stroke="rgba(204,232,217,0.12)"
              strokeWidth="1"
              strokeDasharray="3 6"
            />
            <rect
              x="36"
              y="54"
              width="408"
              height="232"
              rx="22"
              fill="rgba(255,255,255,0.035)"
              stroke="rgba(204,232,217,0.14)"
            />
            <line
              x1="68"
              y1="118"
              x2="412"
              y2="118"
              stroke="rgba(204,232,217,0.08)"
              strokeDasharray="3 5"
            />
            <line
              x1="68"
              y1="176"
              x2="412"
              y2="176"
              stroke="rgba(204,232,217,0.08)"
              strokeDasharray="3 5"
            />
            <line x1="68" y1="234" x2="412" y2="234" stroke="rgba(204,232,217,0.12)" />
            <rect x="86" y="196" width="18" height="38" rx="5" fill="rgba(204,232,217,0.10)" />
            <rect x="134" y="178" width="18" height="56" rx="5" fill="rgba(204,232,217,0.13)" />
            <rect x="182" y="186" width="18" height="48" rx="5" fill="rgba(204,232,217,0.11)" />
            <rect x="230" y="156" width="18" height="78" rx="5" fill="rgba(204,232,217,0.18)" />
            <rect x="278" y="166" width="18" height="68" rx="5" fill="rgba(204,232,217,0.14)" />
            <rect x="326" y="136" width="18" height="98" rx="5" fill="rgba(204,232,217,0.22)" />
            <rect x="374" y="114" width="18" height="120" rx="5" fill="rgba(204,232,217,0.30)" />
            <path
              d="M68 214 C128 202, 166 164, 224 172 C282 180, 314 132, 368 118 C392 112, 404 104, 412 98 L412 234 L68 234 Z"
              fill="url(#staffCoverHill1)"
            />
            <path
              d="M68 224 C140 218, 194 190, 260 194 C318 198, 354 158, 412 146 L412 234 L68 234 Z"
              fill="url(#staffCoverHill2)"
            />
            <path
              d="M68 214 C128 202, 166 164, 224 172 C282 180, 314 132, 368 118 C392 112, 404 104, 412 98"
              stroke="url(#staffCoverLine)"
              strokeWidth="2.6"
              strokeLinecap="round"
            />
            <g className="staff-login-pulse">
              <circle cx="368" cy="118" r="14" fill="rgba(204,232,217,0.18)" />
              <circle cx="368" cy="118" r="5.5" fill="#eef7f1" />
            </g>
          </svg>
        </div>

        <div className="staff-login-cover-foot">仅限企业内网授权访问</div>
      </section>

      <section className="staff-login-panel">
        <div className="staff-login-box">
          <h1 className="staff-login-title">员工登录</h1>
          <p className="staff-login-sub">使用企业钉钉扫码进入门店工作台</p>

          {alertState && (
            <div
              role="alert"
              className={`staff-login-alert ${
                alertState.kind === "denied"
                  ? "staff-login-alert-denied"
                  : "staff-login-alert-unavailable"
              }`}
            >
              {alertState.kind === "denied" ? (
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                  <circle cx="12" cy="12" r="9.5" stroke="#c43a49" strokeWidth="1.9" />
                  <path d="M12 7.5V13" stroke="#c43a49" strokeWidth="1.9" strokeLinecap="round" />
                  <circle cx="12" cy="16.5" r="1.1" fill="#c43a49" />
                </svg>
              ) : (
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
                  <path
                    d="M12 3.5L21 19.5H3L12 3.5Z"
                    stroke="#a45f12"
                    strokeWidth="1.9"
                    strokeLinejoin="round"
                  />
                  <path d="M12 9.5V13.8" stroke="#a45f12" strokeWidth="1.9" strokeLinecap="round" />
                </svg>
              )}
              <span>{alertState.text}</span>
            </div>
          )}

          <a href="/api/auth/dingtalk/start" className="staff-login-btn">
            <svg width="19" height="19" viewBox="0 0 24 24" fill="none" aria-hidden="true">
              <path
                d="M19.8 6.4C18.5 5.6 12.6 3.5 9.6 3.1C8.8 3 8.1 3.5 8.2 4.3C8.4 5.7 9.6 7.5 11.4 8.8C8.3 8.3 5.5 7.4 4.1 6.7C3.4 6.4 2.7 7 2.9 7.8C3.5 9.9 5.6 12.1 8.9 13.4C7.3 13.5 5.9 13.3 5 13C4.4 12.8 3.9 13.4 4.2 14C5.3 16 7.8 17.4 11.2 17.7L9.9 20.5C9.6 21.1 10.2 21.7 10.8 21.3L16.8 16.9C19.3 15 21 12.1 21 9.2C21 7.9 20.6 6.9 19.8 6.4Z"
                fill="#ffffff"
              />
            </svg>
            <span>钉钉扫码登录</span>
          </a>

          <p className="staff-login-foot">12 小时有效 · 按授权门店只读</p>
        </div>
      </section>
    </main>
  );
}

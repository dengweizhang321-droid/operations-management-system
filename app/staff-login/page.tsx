export const dynamic = "force-dynamic";

export default function StaffLoginPage({
  searchParams,
}: {
  searchParams?: Promise<{ error?: string }> | { error?: string };
}) {
  const error = searchParams && "error" in searchParams ? searchParams.error : undefined;
  const message =
    error === "unavailable"
      ? "登录暂时不可用，请稍后再试或联系管理员。"
      : error === "denied"
        ? "没有访问权限，请联系管理员。"
        : "";

  return (
    <main style={{
      minHeight: "100vh",
      display: "grid",
      placeItems: "center",
      background: "#f4f6f8",
      padding: "24px",
      fontFamily: "-apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif",
    }}>
      <section style={{
        width: "100%",
        maxWidth: "400px",
        background: "#fff",
        borderRadius: "14px",
        border: "1px solid #e2e8f0",
        padding: "32px 28px",
        boxShadow: "0 12px 32px rgba(15, 23, 42, 0.06)",
        textAlign: "center",
      }}>
        <div style={{
          width: "44px", height: "44px", borderRadius: "10px", margin: "0 auto 14px",
          background: "#0f766e", color: "#fff", display: "grid", placeItems: "center", fontWeight: 700,
        }}>T</div>
        <h1 style={{ fontSize: "20px", margin: "0 0 8px", color: "#0f172a" }}>志高运营管理系统 · 员工入口</h1>
        <p style={{ fontSize: "13px", color: "#64748b", margin: "0 0 22px", lineHeight: 1.6 }}>
          仅限已开通权限的公司同事在办公室内网使用。每次登录有效期 12 小时。
        </p>
        {message && (
          <div role="alert" style={{
            marginBottom: "16px", padding: "10px 12px", borderRadius: "8px",
            background: "#fef2f2", border: "1px solid #fecaca", color: "#b91c1c", fontSize: "13px",
          }}>{message}</div>
        )}
        <a href="/api/auth/dingtalk/start" style={{
          display: "block", width: "100%", padding: "12px 16px", borderRadius: "8px",
          background: "#007fff", color: "#fff", textDecoration: "none", fontWeight: 600, fontSize: "14px",
        }}>使用钉钉扫码登录</a>
        <p style={{ fontSize: "12px", color: "#94a3b8", margin: "18px 0 0" }}>
          离开办公室无法打开属正常现象；如离职或换店请联系管理员。
        </p>
      </section>
    </main>
  );
}

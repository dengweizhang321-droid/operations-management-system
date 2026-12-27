#!/bin/bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CONFIG_DIR="$APP_ROOT/.runtime/mac-pg-runtime/config"
TARGET="$CONFIG_DIR/staff-login.env"

mkdir -p "$CONFIG_DIR"

echo "=== 配置钉钉登录密钥（输入不回显，仅写入本机 600 权限文件） ==="
read -r -p "企业 CorpId: " CORP_ID
read -r -p "登录应用 ClientId (AppKey): " APP_KEY
read -r -s -p "登录应用 ClientSecret (AppSecret): " APP_SECRET
echo ""
read -r -p "回调地址 (例 https://ops.example.com:8443/api/auth/dingtalk/callback): " REDIRECT_URI

if [[ -z "$CORP_ID" || -z "$APP_KEY" || -z "$APP_SECRET" || -z "$REDIRECT_URI" ]]; then
  echo "四项均为必填，已取消，未修改文件。"
  exit 1
fi

TMP="$(mktemp "$CONFIG_DIR/.staff-login.XXXXXX")"
cat > "$TMP" <<EOF
TERUISI_DINGTALK_LOGIN_CORP_ID=$CORP_ID
TERUISI_DINGTALK_LOGIN_APP_KEY=$APP_KEY
TERUISI_DINGTALK_LOGIN_APP_SECRET=$APP_SECRET
TERUISI_DINGTALK_LOGIN_REDIRECT_URI=$REDIRECT_URI
EOF
chmod 600 "$TMP"
mv "$TMP" "$TARGET"

mask4() {
  local v="$1"
  if [[ ${#v} -le 4 ]]; then echo "****$v"; else echo "****${v: -4}"; fi
}

echo "已保存（权限 600）：$TARGET"
echo "  CorpId:       $(mask4 "$CORP_ID")"
echo "  ClientId:     $(mask4 "$APP_KEY")"
echo "  ClientSecret: $(mask4 "$APP_SECRET")"
echo "  RedirectURI:  $REDIRECT_URI"

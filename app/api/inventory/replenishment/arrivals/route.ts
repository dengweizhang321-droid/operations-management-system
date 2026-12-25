// 回退“到货核销”后的占位。发布脚本不会删运行副本里的旧文件，留着原文件会引用到已经去掉的导出。
export function GET() {
  return Response.json({ error: "到货核销已回退" }, { status: 404 });
}

export const POST = GET;

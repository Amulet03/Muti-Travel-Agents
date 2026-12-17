import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "收藏变行程 · 个性化旅游 Agent",
  description: "把小红书收藏变成可执行、可校验、可动态调整的行程",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="zh-CN" className="h-full antialiased">
      <body className="min-h-full">{children}</body>
    </html>
  );
}

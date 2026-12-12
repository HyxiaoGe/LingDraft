// 按地址栏分流：/auth/callback 是登录回跳页（见 login.jsx），其余是对话与工作台（/chat/new、/work/new、/chat/<线程 id> 等）
import React from "react";
import { CALLBACK_PATH } from "./auth.js";
import { AuthCallbackPage } from "./login.jsx";
import Workspace from "./workspace.jsx";

export default function App() {
  return location.pathname === CALLBACK_PATH ? <AuthCallbackPage /> : <Workspace />;
}
